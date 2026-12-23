"""Mercury's read-only projection of the personal Control Room's storage summary.

Control Room owns storage: it manages roots, destinations, archives, the
scheduler and the journals. Mercury consumes only the versioned, allowlisted view
Control Room publishes for a cooperating client, ``GET /api/storage/summary``
(contract v1), and reports it as-is. Nothing here writes, adopts a destination,
prunes, schedules or proxies a storage operation, and no other
``/api/storage/...`` route is ever called — the full ``/api/storage`` view stays
the personal dashboard's own.

``storage_status()`` reads the loopback connection from ``MERCURY_STORAGE_ROOT``
and ``MERCURY_STORAGE_PORT`` and returns the v1 fields plus a ``state``:

* ``ready`` — the volume is available, the routine backup is usable (an available
  and verified destination) and every active mind has a verified routine backup;
* ``degraded`` — Control Room answered, but the routine backup is not usable: no
  usable destination, an unverified one, or an active mind with no verified
  backup, an unavailable destination or a recovery still required;
* ``unavailable`` with a ``reason`` — the projection could not be established at
  all: a missing configuration, an unsupported capability or version, a malformed
  body, a pairing error, a timeout or a disconnection.

A failure is never reported as a healthy default, and a stale success is never
carried forward: each call reads Control Room afresh or says why it could not.
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from urllib.parse import urlsplit

from .control_room import ControlRoomClient, ControlRoomError

STORAGE_ROOT_ENV = "MERCURY_STORAGE_ROOT"
STORAGE_PORT_ENV = "MERCURY_STORAGE_PORT"
# The only storage route Mercury reads. The generic /api/storage view is the
# personal dashboard's own and deliberately not Mercury's.
SUMMARY_PATH = "/api/storage/summary"
VERSION_PATH = "/api/version"
SUMMARY_VERSION = 1
CAPABILITY_VERSION = 1
#: Seconds allowed for each Control Room read. Small on purpose: a storage status
#: is an operator glance, so a host that does not answer promptly must surface as
#: unavailable rather than hang the surface that asked.
TIMEOUT_SECONDS = 10

_SUMMARY_FIELDS = {
    "version": int,
    "settingsUrl": (str, type(None)),
    "myceliumRoot": str,
    "volumeAvailable": bool,
    "backup": dict,
    "automaticScheduling": bool,
    "pruning": bool,
    "minds": list,
}
_BACKUP_FIELDS = ("root", "external", "available", "verified", "intervalHours", "retention")
_BACKUP_BOOLS = ("available", "verified")
_MIND_FIELDS = ("id", "name", "active", "available", "lastBackup", "verified",
                "lastAttempt", "recoveryRequired", "destinationAvailable",
                "unavailableArchives")
_MIND_BOOLS = ("active", "available", "verified", "destinationAvailable")


class _Unavailable(RuntimeError):
    """An internal refusal: the projection cannot be established. Carries the
    operator-facing reason; ``storage_status`` never lets it escape."""


def _connection():
    """The configured loopback Control Room, or a refusal naming what is missing."""
    root = (os.environ.get(STORAGE_ROOT_ENV) or "").strip()
    if not root:
        raise _Unavailable(f"{STORAGE_ROOT_ENV} is not configured.")
    raw_port = (os.environ.get(STORAGE_PORT_ENV) or "").strip()
    if not raw_port:
        raise _Unavailable(f"{STORAGE_PORT_ENV} is not configured.")
    try:
        port = int(raw_port)
    except ValueError:
        raise _Unavailable(f"{STORAGE_PORT_ENV} is not a port number.") from None
    if not 0 < port < 65536:
        raise _Unavailable(f"{STORAGE_PORT_ENV} is not a port number.")
    return Path(root).expanduser(), port


def _require_capability(client):
    """Refuse a host that advertises capabilities without the storage summary.

    A capability is required, never assumed: a host whose ``capabilities`` omit
    ``storage.summary`` must fail closed here rather than be trusted to have
    answered a route it never advertised. A host that predates ``/api/version``
    answers 404 and advertises nothing at all; the summary's own ``version``
    field is then the contract it does offer, and ``_project`` validates it
    strictly (version, allowlisted fields, typed values) before any field is
    used. A failed version read that is not that absence is a refusal, so an
    outage is never mistaken for a legacy host.
    """
    try:
        payload = client.request("GET", VERSION_PATH)
    except ControlRoomError as error:
        if error.status == 404:
            return
        raise
    if not isinstance(payload, dict):
        raise _Unavailable("The Control Room version response was unreadable.")
    capabilities = payload.get("capabilities")
    if not isinstance(capabilities, dict):
        raise _Unavailable("The Control Room advertises no capabilities.")
    advertised = capabilities.get("capabilityVersion")
    if advertised != CAPABILITY_VERSION:
        raise _Unavailable(
            f"The Control Room advertises capability version {advertised!r}; Mercury requires "
            f"version {CAPABILITY_VERSION}.")
    storage = capabilities.get("storage")
    summary = storage.get("summary") if isinstance(storage, dict) else None
    if not isinstance(summary, int) or summary < 1:
        raise _Unavailable(
            "The Control Room does not advertise the storage summary capability "
            f"(storage.summary {summary!r}).")


def _kind(kinds):
    if isinstance(kinds, tuple):
        return " or ".join(getattr(kind, "__name__", str(kind)) for kind in kinds)
    return kinds.__name__


def _require_fields(mapping, fields, label):
    for key, kinds in fields.items():
        if key not in mapping:
            raise _Unavailable(f"The Control Room {label} is missing the {key!r} field.")
        if not isinstance(mapping[key], kinds):
            raise _Unavailable(
                f"The Control Room {label} field {key!r} is not a {_kind(kinds)}.")


def _settings_url(raw, port):
    """The storage settings link, offered only when it points at this same
    configured loopback connection.

    A link on any other origin is refused (``None``): the operator is never
    handed a foreign host from a storage projection. The offered link is also
    credential-free — it is the host's own URL, unmodified, and Mercury never
    appends its pairing session to it.
    """
    if not isinstance(raw, str) or not raw:
        return None
    parts = urlsplit(raw)
    if parts.scheme != "http" or parts.username or parts.password:
        return None
    if parts.hostname != "127.0.0.1":
        return None
    try:
        link_port = parts.port or 80
    except ValueError:
        return None
    if link_port != port:
        return None
    return raw


def _state(projection):
    """``ready`` only when the routine backup is usable for everything present."""
    if not projection["volumeAvailable"]:
        return "degraded"
    backup = projection["backup"]
    if not (backup["available"] and backup["verified"]):
        return "degraded"
    for mind in projection["minds"]:
        if not mind["active"]:
            continue
        if not (mind["available"] and mind["verified"] and mind["lastBackup"]
                and mind["destinationAvailable"] and not mind["recoveryRequired"]):
            return "degraded"
    return "ready"


def _project(summary, *, port):
    """Validate and allowlist one v1 summary, then attach its state."""
    if not isinstance(summary, dict):
        raise _Unavailable("The Control Room returned no storage summary.")
    if "version" not in summary:
        raise _Unavailable("The Control Room storage summary carried no version.")
    advertised = summary["version"]
    if advertised != SUMMARY_VERSION:
        raise _Unavailable(
            f"The Control Room storage summary is version {advertised!r}; Mercury understands "
            f"version {SUMMARY_VERSION}.")
    _require_fields(summary, _SUMMARY_FIELDS, "storage summary")
    backup = summary["backup"]
    for key in _BACKUP_FIELDS:
        if key not in backup:
            raise _Unavailable(f"The Control Room storage summary backup is missing {key!r}.")
    for key in _BACKUP_BOOLS:
        if not isinstance(backup[key], bool):
            raise _Unavailable(
                f"The Control Room storage summary backup field {key!r} is not a bool.")
    minds = []
    for mind in summary["minds"]:
        if not isinstance(mind, dict):
            raise _Unavailable("A Control Room storage summary mind entry is not an object.")
        for key in _MIND_FIELDS:
            if key not in mind:
                raise _Unavailable(f"The Control Room storage summary mind is missing {key!r}.")
        for key in _MIND_BOOLS:
            if not isinstance(mind[key], bool):
                raise _Unavailable(
                    f"The Control Room storage summary mind field {key!r} is not a bool.")
        if not isinstance(mind["recoveryRequired"], list):
            raise _Unavailable(
                "The Control Room storage summary mind field 'recoveryRequired' is not a list.")
        minds.append({key: mind[key] for key in _MIND_FIELDS})
    projection = {
        "version": SUMMARY_VERSION,
        "settingsUrl": _settings_url(summary.get("settingsUrl"), port),
        "myceliumRoot": summary["myceliumRoot"],
        "volumeAvailable": summary["volumeAvailable"],
        "backup": {key: backup[key] for key in _BACKUP_FIELDS},
        "automaticScheduling": summary["automaticScheduling"],
        "pruning": summary["pruning"],
        "minds": minds,
    }
    projection["state"] = _state(projection)
    return projection


def storage_status():
    """Control Room's v1 storage projection as a read-only Mercury view.

    Every outcome is explicit: a reachable host yields ``ready``/``degraded``,
    and anything that prevents the read — a missing configuration, an
    unsupported capability or version, a malformed body, a pairing error, a
    timeout or a disconnection — yields ``unavailable`` with a non-empty reason.
    """
    try:
        root, port = _connection()
        client = ControlRoomClient(root, port=port, timeout=TIMEOUT_SECONDS)
        _require_capability(client)
        summary = client.request("GET", SUMMARY_PATH)
        return _project(summary, port=port)
    except _Unavailable as error:
        return {"state": "unavailable", "reason": str(error)}
    except ControlRoomError as error:
        return {"state": "unavailable", "reason": str(error)}
    except sqlite3.Error as error:
        return {"state": "unavailable",
                "reason": f"The Control Room pairing store is unavailable: {error}"}
    except (OSError, RuntimeError, ValueError) as error:
        # OSError: the connection closed or the socket failed. ValueError: a
        # configured port or URL that cannot be parsed. RuntimeError: a configured
        # root whose ``~user`` cannot be expanded.
        return {"state": "unavailable",
                "reason": f"The Control Room storage summary could not be read: {error}"}


def format_storage_status(projection=None):
    """Render a storage projection (or read a fresh one) as operator-facing text."""
    projection = storage_status() if projection is None else projection
    if projection.get("state") == "unavailable":
        return f"Mercury storage: unavailable — {projection.get('reason')}"
    backup = projection["backup"]
    lines = [
        f"Mercury storage: {projection['state']}",
        f"Mycelium root: {projection['myceliumRoot']}",
        "Volume available." if projection["volumeAvailable"] else "Volume unavailable.",
        "Routine backup: " + ("available and verified"
                              if backup["available"] and backup["verified"] else "not usable"),
    ]
    active = [mind for mind in projection["minds"] if mind["active"]]
    if not active:
        lines.append("No active mind to back up.")
    for mind in active:
        protected = (mind["available"] and mind["verified"] and mind["lastBackup"]
                     and mind["destinationAvailable"] and not mind["recoveryRequired"])
        detail = f"last backup {mind['lastBackup']}" if protected else "no usable routine backup"
        lines.append(f"{mind['name']}: {detail}")
    if projection.get("settingsUrl"):
        lines.append(f"Settings: {projection['settingsUrl']}")
    return "\n".join(lines)
