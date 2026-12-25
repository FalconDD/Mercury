"""The durable delivery ledger: one adapter's record of the final replies it owes.

Hermes ledgers a final reply in the gateway delivery path
(``gateway/platforms/base_delivery_ledger.py``), keyed to its session machinery.
Mercury's core reaches the adapter directly (``mercury/local_tasks.py`` calls
``adapter.send(..., metadata={'notify': True})`` for a turn's final reply), so
Mercury's ledger lives on the adapter and brackets :meth:`BaseAdapter.send`.

The contract, end to end:

- Before the wire call, ``record_attempt`` writes an ``attempted`` row keyed by the
  inbound ``reply_to`` message. A crash between the wire call and its settlement
  leaves that row ``attempted`` — the send is *ambiguous*, and
  ``is_persistently_complete`` answers False so the caller re-sends.
- On the platform ACK, ``settle`` marks the row ``delivered``; then
  ``is_persistently_complete`` answers True and
  ``mercury.local_tasks.MercuryTaskService`` acknowledges the queued reply instead
  of re-sending it (once delivered, always delivered — a later attempt never makes
  the reply un-delivered).
- On a refused or raised send, ``settle`` marks it ``failed`` and the caller keeps
  the reply owed.

SQLite on its own file so a host restart keeps the evidence.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS delivery_obligations (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    reply_to    TEXT NOT NULL,
    chat_id     TEXT NOT NULL DEFAULT '',
    content     TEXT NOT NULL DEFAULT '',
    state       TEXT NOT NULL DEFAULT 'attempted',
    message_id  TEXT NOT NULL DEFAULT '',
    error       TEXT NOT NULL DEFAULT '',
    attempts    INTEGER NOT NULL DEFAULT 1,
    created     REAL NOT NULL,
    updated     REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_delivery_reply_to ON delivery_obligations(reply_to);
"""

# A ``reply_to`` that delivered stays delivered; a fresh attempt does not un-deliver
# it, so the evidence probe reads "is there a delivered row for this inbound message".
_DELIVERED = "delivered"


class DeliveryLedger:
    """Durable per-adapter delivery evidence (see module docstring)."""

    def __init__(self, path: os.PathLike[str] | str) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(_SCHEMA)

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> "DeliveryLedger":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def record_attempt(self, chat_id: str, reply_to: str, content: str) -> int:
        """Record an obligation for *reply_to* before the wire call; its row id.

        A second attempt for the same inbound message (a resend after an ambiguous
        crash) reuses and bumps the existing row rather than adding a duplicate, so
        the ledger stays one row per owed reply.
        """
        now = time.time()
        existing = self._db.execute(
            "SELECT id, state FROM delivery_obligations WHERE reply_to=? ORDER BY updated DESC LIMIT 1",
            (str(reply_to),)).fetchone()
        if existing is not None:
            if existing["state"] == _DELIVERED:
                # Once delivered, always delivered: a redundant later attempt must not reopen
                # the obligation and make the evidence read False again.
                return int(existing["id"])
            self._db.execute(
                "UPDATE delivery_obligations SET chat_id=?, content=?, state='attempted', "
                "message_id='', error='', attempts=attempts+1, updated=? WHERE id=?",
                (str(chat_id), str(content), now, existing["id"]))
            return int(existing["id"])
        cursor = self._db.execute(
            "INSERT INTO delivery_obligations (reply_to, chat_id, content, state, created, updated) "
            "VALUES (?, ?, ?, 'attempted', ?, ?)",
            (str(reply_to), str(chat_id), str(content), now, now))
        return int(cursor.lastrowid)

    def settle(self, obligation_id: int, *, delivered: bool, message_id: str = "",
               error: str = "") -> None:
        """Mark an obligation delivered (platform ACK) or failed."""
        self._db.execute(
            "UPDATE delivery_obligations SET state=?, message_id=?, error=?, updated=? WHERE id=?",
            (_DELIVERED if delivered else "failed", str(message_id or ""), str(error or "")[:2000],
             time.time(), int(obligation_id)))

    def is_persistently_complete(self, reply_to: str) -> bool:
        """Whether the reply owed to inbound *reply_to* is attested delivered.

        True only once a row for that message reached ``delivered``. An obligation
        left ``attempted`` (the process died mid-send) reads False — ambiguous, so
        the caller re-sends.
        """
        row = self._db.execute(
            "SELECT 1 FROM delivery_obligations WHERE reply_to=? AND state=? LIMIT 1",
            (str(reply_to), _DELIVERED)).fetchone()
        return row is not None

    def row_for(self, reply_to: str) -> Optional[dict[str, Any]]:
        """The latest obligation row for *reply_to* (diagnostics / boot redelivery)."""
        row = self._db.execute(
            "SELECT * FROM delivery_obligations WHERE reply_to=? ORDER BY updated DESC LIMIT 1",
            (str(reply_to),)).fetchone()
        return dict(row) if row is not None else None

    def pending(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """Every obligation not yet delivered and not yet failed (a boot sweep's work)."""
        rows = self._db.execute(
            "SELECT * FROM delivery_obligations WHERE state='attempted' ORDER BY created ASC "
            "LIMIT ?", (int(limit),)).fetchall()
        return [dict(row) for row in rows]
