"""Verify Control Room's host-issued conversation and turn identity.

A conversation-profile turn reaches the card endpoint through Control Room's loopback identity
bridge. The bridge keeps the endpoint bearer host-side, proves the sandbox's per-turn capability,
and adds eight headers signed with that bearer: the admitted mycelium, conversation, turn and
issue stamp, the optional core registry id and its endpoint id (empty for a personal card), the
destination fingerprint that route resolves to (empty for a personal card), and the signature.
This module owns the wire shape (the canonical string, the HMAC and the identifier grammar), the
clock window, and the live-turn ledger that turns a verified identity into an admission decision.

The contract is ``docs/architecture/MERCURY-TOOL-PROXY-IDENTITY-CONTRACT.md`` in the Control Room
checkout. Nothing here trusts prompt text, and a request without any identity header is not an
identity claim at all: the legacy direct route keeps working unchanged.

Signing key. The bearer is the card endpoint's saved provider key, the same secret the bridge
signs with. Mercury has no default and no fallback secret: :func:`configured_bearer` reads
``MERCURY_ENDPOINT_BEARER`` or ``endpoint_bearer`` in Mercury's own config, and an empty value
makes every identity claim fail closed. ``scripts/setup_stage_b.py`` provisions the value on both
sides.
"""
from __future__ import annotations

import hmac
import json
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path

VERSION = "3"
MYCELIUM_HEADER = "X-Control-Room-Mycelium"
CONVERSATION_HEADER = "X-Control-Room-Conversation"
TURN_HEADER = "X-Control-Room-Turn"
ISSUED_HEADER = "X-Control-Room-Issued"
REGISTRY_HEADER = "X-Control-Room-Core-Registry"
ENDPOINT_HEADER = "X-Control-Room-Core-Endpoint"
DESTINATION_HEADER = "X-Control-Room-Core-Destination"
SIGNATURE_HEADER = "X-Control-Room-Signature"
IDENTITY_HEADERS = (MYCELIUM_HEADER, CONVERSATION_HEADER, TURN_HEADER, ISSUED_HEADER,
                    REGISTRY_HEADER, ENDPOINT_HEADER, DESTINATION_HEADER, SIGNATURE_HEADER)

IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
SIGNATURE = re.compile(r"[a-f0-9]{64}\Z")
ISSUED = re.compile(r"[0-9]{1,12}\Z")
# The core registry id and its endpoint id: both empty for a personal (non-registry) card, or
# both non-empty to route the turn inside this proxy; never one without the other.
ROUTE_FIELD = re.compile(r"[A-Za-z0-9_.-]{0,64}\Z")
# The trusted upstream base URL the route resolves to, as a sha256 hex: empty for a personal
# card, exactly 64 lowercase hex for a routed turn, and never present without a route.
DESTINATION = re.compile(r"(?:[a-f0-9]{64})?\Z")

# Control Room turn budgets run to 30 minutes and a turn's issued stamp is fixed when its bridge
# is built. A new turn must be fresh within this window; an already-admitted turn stays live for
# as long as the ledger holds it, so a long turn is not expired by its original stamp.
PAST_WINDOW = 3600
FUTURE_SKEW = 60


class IdentityRejection(Exception):
    """A refused identity claim, with the HTTP status the proxy answers with."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)


@dataclass(frozen=True)
class Admission:
    """A verified identity, before the ledger decides whether the turn may be served."""

    mycelium: str
    conversation: str
    turn: str
    issued: str
    signature: str
    # The registry id and the registry's own endpoint id for a routed turn; both empty for a
    # personal (non-registry) card, which keeps today's default upstream.
    registry: str = ""
    endpoint: str = ""
    # The fingerprint of the trusted upstream base URL the route resolves to, empty for a
    # personal card. The proxy posts a routed turn only when it still resolves here.
    destination: str = ""

    @property
    def route(self):
        """``(registry, endpoint)`` for a routed turn, or ``None`` for the default upstream."""
        return (self.registry, self.endpoint) if self.registry else None

    @property
    def key(self):
        """The conversation this identity is bound to, across turn rollover."""
        return f"{self.mycelium}:{self.conversation}"

    @property
    def scope(self):
        """The retry/receipt namespace: one admitted turn, never a conversation-wide key."""
        return f"{self.mycelium}:{self.conversation}:{self.turn}"

    @property
    def issued_seconds(self):
        return int(self.issued)

    def as_dict(self):
        return {"mycelium": self.mycelium, "conversation": self.conversation,
                "turn": self.turn}


def canonical(mycelium, conversation, turn, issued, registry, endpoint, destination,
              version=VERSION):
    """The versioned canonical string the host's signature covers."""
    return (f"control-room-identity:{version}:{mycelium}:{conversation}:{turn}:{issued}:"
            f"{registry}:{endpoint}:{destination}")


def sign(key, mycelium, conversation, turn, issued, registry, endpoint, destination):
    """Lowercase hex HMAC-SHA256, exactly as ``personal/identity_bridge.py`` computes it."""
    return hmac.digest(key.encode("ascii"),
                       canonical(mycelium, conversation, turn, issued, registry, endpoint,
                                 destination).encode("ascii"),
                       "sha256").hex()


def config():
    """Mercury's operational config, or ``{}`` when it is missing or unreadable."""
    path = Path(os.environ.get("MERCURY_CONFIG",
                               Path.home() / ".local/share/mercury/config.json"))
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def configured_bearer():
    """The configured endpoint bearer, or ``""`` when none is configured.

    No default and no hardcoded fallback: the value is a secret shared with Control Room, and
    ``scripts/setup_stage_b.py`` writes it to the config file when it provisions the provider.
    """
    value = os.environ.get("MERCURY_ENDPOINT_BEARER", "")
    if value:
        return value
    value = config().get("endpoint_bearer")
    return value if isinstance(value, str) else ""


def _values(headers, name):
    """Every value of one header, case-insensitively, from HTTPMessage or a plain mapping."""
    get_all = getattr(headers, "get_all", None)
    if get_all is not None:
        return [str(value) for value in (get_all(name) or [])]
    lowered = name.lower()
    return [str(value) for key, value in headers.items() if str(key).lower() == lowered]


_LEGACY_HEADERS = (MYCELIUM_HEADER, CONVERSATION_HEADER, TURN_HEADER, ISSUED_HEADER,
                   SIGNATURE_HEADER)


def _is_version_one(values):
    """Whether a claim has the version 1 shape: the five original headers and no route field.

    Version 1 predates the core registry/endpoint fields, so an un-upgraded Control Room sends
    exactly those five headers. A version 2 claim always carries both route headers, at least
    one of which is present here — even when both are empty for a personal card.
    """
    return (not values[REGISTRY_HEADER] and not values[ENDPOINT_HEADER]
            and not values[DESTINATION_HEADER]
            and all(values[name] for name in _LEGACY_HEADERS))


def _is_version_two(values):
    """Whether a claim has the version 2 shape: route fields present, no destination field.

    Version 2 predates the destination fingerprint; an un-upgraded Control Room sends the
    registry/endpoint headers (both empty for a personal card) but never the destination header.
    A version 3 claim always carries the destination header, at least present here — even when
    empty for a personal card.
    """
    return not values[DESTINATION_HEADER] and bool(
        values[REGISTRY_HEADER] or values[ENDPOINT_HEADER])


def verify(headers, *, key, now=None):
    """Verify one request's identity claim, or return ``None`` when it makes none.

    Field grammar and signature are checked here; the clock window is the ledger's decision
    (:meth:`AdmissionLedger.admit`), because an already-admitted turn stays live past its
    original stamp. Every documented rejection is represented: incomplete fields, bad grammar,
    a version 1 claim, a route that names only one of the two registry fields, unknown bearer,
    bad signature.
    """
    values = {name: _values(headers, name) for name in IDENTITY_HEADERS}
    if not any(values.values()):
        return None
    if _is_version_one(values):
        raise IdentityRejection(401, f"Mercury requires Control Room identity version {VERSION}; "
                                     "version 1 is no longer accepted.")
    if _is_version_two(values):
        raise IdentityRejection(401, f"Mercury requires Control Room identity version {VERSION}; "
                                     "version 2 is no longer accepted.")
    if any(len(found) != 1 for found in values.values()):
        raise IdentityRejection(401, "Mercury refuses an incomplete or ambiguous Control Room "
                                     "identity claim.")
    mycelium, conversation, turn, issued, registry, endpoint, destination, signature = (
        values[name][0] for name in IDENTITY_HEADERS)
    if not (IDENTIFIER.fullmatch(mycelium) and IDENTIFIER.fullmatch(conversation)
            and IDENTIFIER.fullmatch(turn)):
        raise IdentityRejection(401, "Mercury refuses a malformed Control Room identity.")
    if not ISSUED.fullmatch(issued):
        raise IdentityRejection(401, "Mercury refuses a malformed Control Room identity.")
    if not (ROUTE_FIELD.fullmatch(registry) and ROUTE_FIELD.fullmatch(endpoint)):
        raise IdentityRejection(401, "Mercury refuses a malformed Control Room identity.")
    if not DESTINATION.fullmatch(destination):
        raise IdentityRejection(401, "Mercury refuses a malformed Control Room identity.")
    if bool(registry) != bool(endpoint):
        raise IdentityRejection(401, "Mercury refuses a Control Room identity that names only "
                                     "one of the core registry and its endpoint.")
    if bool(registry) != bool(destination):
        raise IdentityRejection(401, "Mercury refuses a Control Room identity whose core "
                                     "destination does not match its route.")
    if not SIGNATURE.fullmatch(signature):
        raise IdentityRejection(401, "Mercury refuses a malformed Control Room identity.")
    if not isinstance(key, str) or not key or not key.isascii():
        raise IdentityRejection(401, "Mercury cannot verify Control Room identity: the endpoint "
                                     "bearer is not configured on this host.")
    expected = sign(key, mycelium, conversation, turn, issued, registry, endpoint, destination)
    if not hmac.compare_digest(expected, signature):
        raise IdentityRejection(401, "Mercury refuses Control Room identity with an invalid "
                                     "signature.")
    return Admission(mycelium, conversation, turn, issued, signature, registry, endpoint,
                     destination)


def _too_old(admission, now):
    return admission.issued_seconds < int(now) - PAST_WINDOW


def _too_new(admission, now):
    return admission.issued_seconds > int(now) + FUTURE_SKEW


class AdmissionLedger:
    """One live turn per (mycelium, conversation), with replay and cross-conversation refusal.

    A turn id is bound to exactly one conversation for its life. A successor turn on the same
    conversation replaces its predecessor; the predecessor's later requests are refused. The
    conversation's first turn must be fresh within :data:`PAST_WINDOW`; an admitted turn is
    identified by the ledger, not by its original stamp, so a turn that runs longer than the
    window keeps working. Only a future stamp beyond :data:`FUTURE_SKEW` is refused mid-turn.

    ``TTL`` governs only retired turn records: a live conversation entry is never purged by age,
    because Control Room stamps a turn once and the turn stays live until its bridge closes.
    """

    TTL = 3600.0

    def __init__(self):
        self._lock = threading.Lock()
        self._conversations = {}
        self._turns = {}

    def _purge(self, now):
        for turn, entry in list(self._turns.items()):
            if entry["retired"] and now - entry["at"] > self.TTL:
                del self._turns[turn]

    def _window_ok(self, admission, now):
        return not (_too_old(admission, now) or _too_new(admission, now))

    def admit(self, admission, *, now=None):
        """Record one verified identity or raise :class:`IdentityRejection`."""
        now = time.time() if now is None else now
        with self._lock:
            self._purge(now)
            seen = self._turns.get(admission.turn)
            if seen is not None and (seen["mycelium"], seen["conversation"]) != (
                    admission.mycelium, admission.conversation):
                raise IdentityRejection(403, "Mercury refuses a turn id issued for another "
                                             "conversation.")
            current = self._conversations.get(admission.key)
            # A fresh signed turn may select another endpoint in this registry.
            # Keep each endpoint pinned across switches, including A -> B -> A.
            destinations = current["destinations"] if current else {}
            if current and (current["registry"] != admission.registry or
                            (seen and current["route"] != admission.route)):
                raise IdentityRejection(403, "Mercury refuses a change of registry or live turn route.")
            if destinations.get(admission.route, admission.destination) != admission.destination:
                raise IdentityRejection(403, "Mercury refuses a changed endpoint destination.")
            if seen is not None:
                if seen["retired"]:
                    raise IdentityRejection(403, "Mercury refuses a superseded conversation "
                                                 "turn.")
                # A repeat on the already admitted live turn: only future skew is re-checked. Its
                # original stamp is never re-aged out, however long the turn runs.
                if _too_new(admission, now):
                    raise IdentityRejection(401, "Mercury refuses a Control Room identity issued "
                                                 "outside the accepted clock window.")
                seen["at"] = now
            elif current is None:
                if not self._window_ok(admission, now):
                    raise IdentityRejection(401, "Mercury refuses a Control Room identity issued "
                                                 "outside the accepted clock window.")
            else:
                # A distinct turn id on the same conversation is a rollover successor. It needs a
                # fresh admission under the full window; the predecessor is retired for good.
                if not self._window_ok(admission, now):
                    raise IdentityRejection(401, "Mercury refuses a Control Room identity issued "
                                                 "outside the accepted clock window.")
                previous = self._turns.get(current["turn"])
                if previous is not None:
                    previous["retired"] = True
                    previous["at"] = now
            self._turns[admission.turn] = {
                "mycelium": admission.mycelium, "conversation": admission.conversation,
                "at": now, "retired": False,
            }
            destinations[admission.route] = admission.destination
            self._conversations[admission.key] = {
                "turn": admission.turn, "issued": str(admission.issued_seconds), "at": now,
                "mycelium": admission.mycelium, "conversation": admission.conversation,
                "registry": admission.registry, "route": admission.route,
                "destinations": destinations,
            }

    def clear(self):
        with self._lock:
            self._conversations.clear()
            self._turns.clear()
