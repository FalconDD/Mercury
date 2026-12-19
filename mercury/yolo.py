"""Mercury's operator-scoped YOLO toggle.

The host's own YOLO (``personal/yolo.py``) deliberately excludes the ``conversation`` profile, so a
conversation turn can never be auto-approved by it. Mercury therefore keeps its own operator-scoped
toggle on its state database: one row per operator (``platform|user_id``), enabled by an explicit
operator action and reconfirmed within a fixed window. A conversation turn that raises an approval
while the toggle is eligible is approved on the operator's behalf; an enabled-but-stale toggle
surfaces a reconfirmation card instead and approves nothing until the operator answers. Only
operator commands and operator button presses ever write here — a model turn has no path to it.
"""
from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

CONFIRMATION_WINDOW = 3 * 3600


def _parts(thread_key):
    return (list(str(thread_key or "").split("|")) + [""] * 4)[:4]


def operator_key(thread_key):
    """The operator's scope key from a conversation thread key.

    ``_thread_key`` is ``platform|chat_id|thread_id|user_id``; the operator is that platform's
    user, independent of the chat or thread the conversation runs in.
    """
    platform, _chat_id, _thread_id, user_id = _parts(thread_key)
    return f"{platform}|{user_id}"


def operator_user_id(thread_key):
    """The operator's user id embedded in a conversation thread key."""
    return _parts(thread_key)[3]


def _humanize(seconds):
    seconds = int(max(0, seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes = remainder // 60
    if hours and minutes:
        return f"{hours}h {minutes}m"
    if hours:
        return f"{hours}h"
    if minutes:
        return f"{minutes}m"
    return f"{seconds}s"


def describe(state, now=None):
    """The operator-facing YOLO state line for a stored row (or ``None``)."""
    now = time.time() if now is None else now
    if not state or not state.get("enabled"):
        return ("YOLO mode is off. Conversation tool requests ask for approval before they run. "
                "Use /yolo on to enable it.")
    confirmed = state.get("confirmed_at")
    if not isinstance(confirmed, (int, float)):
        return ("YOLO mode is ON, but it has no confirmation time and will not auto-approve. "
                "Use /yolo confirm to reconfirm it.")
    remaining = CONFIRMATION_WINDOW - (now - confirmed)
    if remaining <= 0:
        return ("YOLO mode is ON but its 3-hour confirmation window has passed, so it is not "
                "auto-approving. Use /yolo confirm to renew it, or /yolo off to disable it.")
    return (f"YOLO mode is ON: it auto-approves conversation tool requests for another "
            f"{_humanize(remaining)}. Use /yolo off to disable it.")


class YoloStore:
    """The operator YOLO toggle and its once-per-request reconfirmation marks, on the Mercury DB."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        with self._db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS mercury_yolo (
                operator_key TEXT PRIMARY KEY,
                enabled INTEGER NOT NULL DEFAULT 0,
                confirmed_at REAL,
                updated_at REAL NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS mercury_yolo_warned (
                operator_key TEXT NOT NULL,
                request_id TEXT NOT NULL,
                warned_at REAL NOT NULL,
                PRIMARY KEY (operator_key, request_id)
            )""")

    def _db(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def state(self, operator_key):
        with self._db() as db:
            row = db.execute("SELECT * FROM mercury_yolo WHERE operator_key=?",
                             (str(operator_key),)).fetchone()
        return dict(row) if row else None

    def enable(self, operator_key):
        """Enable (or renew) the toggle and stamp the confirmation time."""
        now = time.time()
        with self.lock, self._db() as db:
            db.execute(
                "INSERT INTO mercury_yolo(operator_key,enabled,confirmed_at,updated_at) "
                "VALUES(?,1,?,?) ON CONFLICT(operator_key) DO UPDATE SET "
                "enabled=1, confirmed_at=excluded.confirmed_at, updated_at=excluded.updated_at",
                (str(operator_key), now, now))
        return self.state(operator_key)

    def confirm(self, operator_key):
        """Renew an already-enabled toggle (the same effect as ``enable``; named for the card)."""
        return self.enable(operator_key)

    def disable(self, operator_key):
        now = time.time()
        with self.lock, self._db() as db:
            db.execute(
                "INSERT INTO mercury_yolo(operator_key,enabled,confirmed_at,updated_at) "
                "VALUES(?,0,NULL,?) ON CONFLICT(operator_key) DO UPDATE SET "
                "enabled=0, confirmed_at=excluded.confirmed_at, updated_at=excluded.updated_at",
                (str(operator_key), now))
        return self.state(operator_key)

    def eligible(self, operator_key, now=None):
        """True while the toggle is enabled and its confirmation is inside the window."""
        state = self.state(operator_key)
        if not state or not state.get("enabled"):
            return False
        confirmed = state.get("confirmed_at")
        if not isinstance(confirmed, (int, float)):
            return False
        now = time.time() if now is None else now
        return (now - confirmed) <= CONFIRMATION_WINDOW

    def was_warned(self, operator_key, request_id):
        with self._db() as db:
            row = db.execute(
                "SELECT 1 FROM mercury_yolo_warned WHERE operator_key=? AND request_id=?",
                (str(operator_key), str(request_id))).fetchone()
        return row is not None

    def mark_warned(self, operator_key, request_id):
        with self.lock, self._db() as db:
            db.execute(
                "INSERT OR REPLACE INTO mercury_yolo_warned(operator_key,request_id,warned_at) "
                "VALUES(?,?,?)", (str(operator_key), str(request_id), time.time()))

    def forget_warning(self, operator_key, request_id):
        with self.lock, self._db() as db:
            db.execute("DELETE FROM mercury_yolo_warned WHERE operator_key=? AND request_id=?",
                       (str(operator_key), str(request_id)))
