"""Vesta's workshop path, read from the personal Control Room.

Control Room owns the workshop location, so Mercury keeps no second
configuration: it asks the host that owns the mind. The answer becomes a short
note in the turn's system prompt, beside ``MERCURY_PROMPT``.

Every failure is a silent absence — a host too old to have the route (404), an
unreachable or misconfigured host, an unreadable body — because the note is
housekeeping guidance for the model, not an execution contract: a turn must not
break because a scratch directory could not be named.
"""

from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import threading
import time

from .control_room import ControlRoomClient, ControlRoomError

PERSONAL_ROOT_ENV = "MERCURY_PERSONAL_ROOT"
PERSONAL_PORT_ENV = "MERCURY_PERSONAL_PORT"
#: The personal host's default binding, mirroring the proxy's own constants.
DEFAULT_ROOT = Path.home() / ".local/share/mercury/mycelium"
DEFAULT_PORT = 8877
WORKSHOP_PATH = "/api/workshop"
WORKSHOP_VERSION = 1
#: A loopback read is quick: a host that does not answer promptly is unavailable.
TIMEOUT_SECONDS = 5
#: The workshop only changes when the operator renames the mind, so the note is
#: held rather than re-read on every turn.
CACHE_SECONDS = 300.0

_lock = threading.Lock()
_cache = {"at": 0.0, "note": ""}


def _connection():
    """The configured personal host, or None when its binding is unusable."""
    root = (os.environ.get(PERSONAL_ROOT_ENV) or "").strip()
    raw_port = (os.environ.get(PERSONAL_PORT_ENV) or "").strip()
    if raw_port:
        try:
            port = int(raw_port)
        except ValueError:
            return None
        if not 0 < port < 65536:
            return None
    else:
        port = DEFAULT_PORT
    try:
        return (Path(root).expanduser() if root else DEFAULT_ROOT), port
    except (RuntimeError, ValueError):
        return None


def _note(payload):
    """The prompt note for one strict v1 payload, or "" for any other answer."""
    if not isinstance(payload, dict) or payload.get("version") != WORKSHOP_VERSION:
        return ""
    workshop, mind, instruction = (payload.get("workshop"), payload.get("mind"),
                                   payload.get("instruction"))
    if not isinstance(workshop, str) or not workshop:
        return ""
    if not isinstance(mind, dict) or not isinstance(mind.get("name"), str) or not mind["name"]:
        return ""
    if not isinstance(instruction, str) or not instruction.strip():
        return ""
    return "\n\n" + instruction.strip()


def _read():
    """Ask the personal host for its mind's workshop note, or "" when it has none."""
    connection = _connection()
    if connection is None:
        return ""
    root, port = connection
    client = ControlRoomClient(root, port=port, timeout=TIMEOUT_SECONDS)
    try:
        return _note(client.request("GET", WORKSHOP_PATH))
    except (ControlRoomError, OSError, sqlite3.Error, RuntimeError, ValueError):
        # Unreachable, refused, or a pairing store that cannot be read: no note.
        return ""


def note():
    """The system-prompt note naming Vesta's workshop, or "" when it is unknown."""
    with _lock:
        cached = _cache["note"] if _cache["at"] and time.monotonic() - _cache["at"] < CACHE_SECONDS else None
    if cached is not None:
        return cached
    fresh = _read()
    with _lock:
        _cache["at"], _cache["note"] = time.monotonic(), fresh
    return fresh


def clear():
    """Forget the cached note: a renamed mind, or a test's own host."""
    with _lock:
        _cache["at"], _cache["note"] = 0.0, ""
