"""Mercury dashboard settings: the operator settings API behind Control Room.

The dashboard settings page is served by the personal Control Room, but the
core selections it edits live in Mercury's own ``core_selections`` store. A
small, closed API on Mercury's existing proxy bridges the two:

- Authentication is the **operator's** Control Room browser session, never a
  model or runtime credential. The presented ``control_room_session_<port>``
  cookie must be the HMAC the personal host derives from its private pairing key
  for the same loopback ``Host``; the endpoint bearer that authorises a model
  turn is deliberately not enough (and is never read here).
- Only three routes exist (``GET /settings/cores``, ``POST /settings/select`` and
  the read-only ``GET /settings/storage``); this is not a general-purpose proxy.

The storage route is a projection, never an edit: ``storage_payload`` reads
Control Room's own ``GET /api/storage/summary`` (contract v1), so the dashboard
shows what Control Room reports. Storage management, roots and destinations are
not configured here, and Control Room remains the single storage writer.

Persistence stays in Mercury's existing ``core_selections`` table via the same
``CoreDirectory``/``CoreSelectionStore`` used everywhere else; nothing new is
written and Control Room never touches that SQLite file.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from .control_room import PAIRING_APP_ID
from .cores import ControlRoomError, CoreDirectory, _card_view, load_core_config
from .storage import storage_status

# The two scopes the dashboard exposes. The worker scope is deliberately absent:
# a worker selection is a different role and its credentials never reach here.
SETTINGS_SCOPES = ("conversation", "local")
# A core id is the registry's own 32-lowercase-hex identifier, never a display name.
CORE_ID = re.compile(r"[a-f0-9]{32}\Z")


class SettingsError(RuntimeError):
    """A refused settings request, carrying the HTTP status to answer with."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)


@dataclass(frozen=True)
class OperatorSession:
    """A verified operator browser session, as proven by the pairing HMAC."""

    host: str
    port: int
    cookie_name: str
    session: str


def personal_root() -> Path:
    """The personal Control Room's data root, where its pairing store lives."""
    return Path(load_core_config()["personal_root"]).expanduser()


def _cookie_value(cookie_header, name: str) -> str:
    for part in str(cookie_header or "").split(";"):
        key, sep, value = part.strip().partition("=")
        if sep and key == name:
            return value
    return ""


def operator_session(headers) -> OperatorSession:
    """Verify the operator's Control Room browser session from *headers*.

    Reads the ``Cookie`` header's ``control_room_session_<port>`` value and the
    ``Host`` header, opens the personal host's ``browser-pairing.sqlite3``
    read-only, and compares the presented cookie in constant time to the exact
    HMAC the host derives for that loopback host. A missing or mismatched
    cookie, a malformed ``Host`` or a foreign cookie name is a 401; a pairing
    store that is absent or unreadable is a 503. The endpoint bearer is not a
    credential this accepts.
    """
    cookie_header = headers.get("Cookie") or ""
    host_header = str(headers.get("Host") or "").strip()
    path = personal_root() / "browser-pairing.sqlite3"
    try:
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    except sqlite3.Error as error:
        raise SettingsError(503, f"The Control Room pairing store is unreadable: {error}") from None
    try:
        app_id = db.execute("PRAGMA application_id").fetchone()[0]
        if app_id != PAIRING_APP_ID:
            raise SettingsError(503, "The Control Room pairing file has an unexpected format.")
        row = db.execute("SELECT key, port FROM pairing WHERE id=1").fetchone()
    except sqlite3.Error as error:
        raise SettingsError(503, f"The Control Room pairing store is unreadable: {error}") from None
    finally:
        db.close()
    if not row or not isinstance(row[0], bytes) or len(row[0]) != 32:
        raise SettingsError(503, "The Control Room pairing state is unavailable.")
    key, port = row
    host = "127.0.0.1" if int(port) == 80 else f"127.0.0.1:{int(port)}"
    cookie_name = f"control_room_session_{int(port)}"
    expected = hmac.digest(key, f"browser-session:{host}:".encode("ascii"), "sha256").hex()
    presented = _cookie_value(cookie_header, cookie_name)
    if host_header != host or not presented or not hmac.compare_digest(presented, expected):
        raise SettingsError(401, "The Control Room operator session is not authorized.")
    return OperatorSession(host=host, port=int(port), cookie_name=cookie_name, session=expected)


def cores_payload(directory: CoreDirectory) -> dict:
    """The dashboard's core listing: conversation and local scopes only."""
    summary = directory.summary()
    return {
        "registry_id": summary.get("registry_id"),
        "registry_available": summary.get("registry_available"),
        "registry_error": summary.get("registry_error"),
        "personal_available": summary.get("personal_available"),
        "personal_error": summary.get("personal_error"),
        "scopes": {scope: summary["scopes"][scope] for scope in SETTINGS_SCOPES
                   if scope in summary.get("scopes", {})},
    }


def storage_payload() -> dict:
    """The dashboard's read-only storage projection (Control Room's summary contract v1).

    Mirrors :func:`cores_payload`: the dashboard serves exactly this, and Control
    Room remains the only writer. A host that cannot be read answers
    ``{"state": "unavailable", "reason": ...}`` rather than a healthy default.
    """
    return storage_status()


def select_core(directory: CoreDirectory, scope, core_id) -> dict:
    """Persist one explicit dashboard selection to Mercury's existing store.

    *scope* must be ``conversation`` or ``local`` and *core_id* the registry's
    own 32-lowercase-hex id (a display name is never accepted). The resolved
    card is written by ``CoreDirectory.select`` through ``CoreSelectionStore``;
    an unknown or ineligible id surfaces its own ``ControlRoomError`` status.
    """
    if scope not in SETTINGS_SCOPES:
        raise SettingsError(400, "Scope must be conversation or local.")
    if not CORE_ID.match(str(core_id or "")):
        raise SettingsError(400, "coreId must be a 32-character lowercase hex id.")
    try:
        card = directory.select(scope, core_id)
    except ControlRoomError as error:
        raise SettingsError(error.status, str(error)) from None
    return {"scope": scope, "selected": _card_view(card)}
