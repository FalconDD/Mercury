"""Ordinary Mercury chat on Control Room's native ``conversation`` profile.

A conversation turn is a host-owned native turn, not a card simple-chat request:
Control Room resolves the profile, keeps the conversation's Mycelium capture,
and owns the continuation chain (``continuationOwner="host"``). Mercury starts
each user turn, records the recall selection it sent (G4), follows the host's
own ``continuation.sessionId`` link to the deepest turn, and delivers the final
answer exactly once through the gateway's delivery path.

Rollover ownership (G3): a conversation uses host-owned continuation only.
Mercury never starts a successor for a conversation; a control-room restart is
recovered through the host's durable decision/answer route. Caller-owned
continuation remains only in the pre-existing local-task path.

Recall (G5): Control Room does not persist a caller's per-turn recall selection
across turns, so Mercury selects once per conversation, records those ids in its
own row, and re-sends them on every start it issues. A host-owned continuation is
started by Control Room itself and carries the turn's ids only in-process; this
module deliberately does not work around that by taking continuation ownership.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sqlite3
import threading
import time
from pathlib import Path

from . import terminal_outcome
from .control_room import ControlRoomClient, ControlRoomError, turn_core_fields
from .cores import CoreDirectory
from .notify import (bind_dispatch_origins, claim_notify_requests, delivery_evidence,
                     notifier_for, origin_from_source)
from .yolo import YoloStore, operator_key

logger = logging.getLogger(__name__)
PROFILE = "conversation"
HOST_OWNER = "host"
RECALL_LIMIT = 8
CHAIN_LIMIT = 16
PENDING_STATES = ("starting", "watching", "awaiting_decision", "awaiting_approval")
TERMINAL_STATES = ("done", "cancelled", "failed")
# Delivery is a bounded, receipt-checked step separate from the turn's own settlement: a
# failed send stays owed and is retried a few times, and only an adapter-confirmed send
# records ``delivered``. A claim held longer than the grace window was a process that died
# mid-send, so its send is ambiguous and must be reconciled against adapter evidence.
DELIVERY_MAX_ATTEMPTS = 5
DELIVERY_CLAIM_GRACE_SECONDS = 300.0
DELIVERY_RETRY_BASE_SECONDS = 5.0
DELIVERY_RETRY_MAX_SECONDS = 300.0
_HEX_ID = re.compile(r"[a-f0-9]{32}")
# Control Room's live native-turn approval contract, from the host's own event log: the page
# ``status`` is ``approval`` exactly while the host holds an approval; an ``approval`` event adds a
# request (``requestId``/``kind``/``detail``) and an ``approvalResolved`` event drops one. The
# requestId is the host's own identity for the pause, so /approve and /deny address it verbatim.
APPROVAL_STATUS = "approval"
APPROVAL_EVENT = "approval"
APPROVAL_RESOLVED_EVENT = "approvalResolved"
# The card's buttons: Mercury resolves them itself (never the gateway approval queue), so the
# labels and the action keys are Mercury's own, and the styles are the adapter-neutral vocabulary.
APPROVAL_ACTIONS = (("Approve", "approve", "success"), ("Deny", "deny", "danger"))
YOLO_WARNING_ACTIONS = (("Continue", "yolo_continue", "success"),
                        ("Disable YOLO", "yolo_disable", "danger"))
# A host ``detail`` longer than this is posted as its own message ahead of the card, so a full
# command or patch is never silently truncated by the card's size cap.
DETAIL_INLINE_LIMIT = 1500


def _now():
    return time.time()


def _json_list(raw):
    """A stored JSON list from a column (absent or unreadable reads as empty)."""
    try:
        items = json.loads(raw) if isinstance(raw, str) and raw else (raw or [])
    except (TypeError, ValueError):
        return []
    return list(items) if isinstance(items, list) else []


def _auto_approvable(item):
    """Whether the host positively marked this request eligible for an automatic approval.

    Only the host's own strict ``true`` counts. A missing, ``false``, malformed or unknown value
    is a mandatory human confirmation, so a legacy host (or a future verdict Mercury does not
    understand) always gets the ordinary interactive approval card.
    """
    return item.get("autoApprovable") is True


def _pending_approvals(raw):
    """The pending native approval requests a stored row carries, each ``{requestId, kind, detail,
    autoApprovable}``. Malformed entries are dropped rather than invented; the requestId is
    required, and ``autoApprovable`` is preserved as the host's own strict verdict (anything but
    ``true`` is ineligible).
    """
    out = []
    for item in _json_list(raw):
        if not isinstance(item, dict):
            continue
        request_id = str(item.get("requestId") or "").strip()
        if request_id:
            out.append({"requestId": request_id,
                        "kind": str(item.get("kind") or ""),
                        "detail": str(item.get("detail") or ""),
                        "autoApprovable": _auto_approvable(item)})
    return out


def _host_pending_request(page, request_id):
    """Whether the host's own event page still holds ``request_id`` as a pending approval.

    ``True``/``False`` when the page answers and ``None`` when it cannot: a page whose log was
    trimmed may not mention a request it still holds, so absence there is not proof.
    """
    if not isinstance(page, dict):
        return None
    pending = set()
    for item in page.get("events") or []:
        if not isinstance(item, dict):
            continue
        rid = str(item.get("requestId") or "").strip()
        if not rid:
            continue
        if item.get("type") == APPROVAL_RESOLVED_EVENT:
            pending.discard(rid)
        elif item.get("type") == APPROVAL_EVENT:
            pending.add(rid)
    if request_id in pending:
        return True
    if page.get("status") != APPROVAL_STATUS:
        return False
    if page.get("truncated"):
        return None
    return False


def host_request_resolved(client, mind_id, session_id, request_id):
    """Whether the host no longer holds ``request_id``, read from its own event log.

    The decide route answers a refusal with a bare 400 that does not say whether the request was
    consumed or is still pending, so a refusal is never assumed to settle it: the host's own log is
    the authority. Returns ``True`` (settled), ``False`` (still pending) or ``None`` (the host
    cannot be read), and the caller must treat ``None`` as possibly pending.
    """
    if not session_id or not request_id:
        return None
    try:
        page = client.native_events(mind_id, session_id, after=0)
    except ControlRoomError:
        return None
    pending = _host_pending_request(page, request_id)
    return None if pending is None else (not pending)


def drop_pending_approval(store, thread_key, request_id):
    """Remove one answered request from a conversation row's stored set and settle its state.

    Shared with the out-of-band button resolver (``mercury.buttons``), which answers a request from
    a Discord press without a live service instance.
    """
    row = store.get(thread_key) or {}
    pending = [item for item in _pending_approvals(row.get("pending_approvals"))
               if item["requestId"] != request_id]
    store.update(
        thread_key,
        pending_approvals=json.dumps(pending, ensure_ascii=False) if pending else None,
        state="awaiting_approval" if pending else "watching")


def _event_cursor(page):
    """The highest sequence a native event page advanced to: its own cursor or any event's.

    The host serves the page cursor as the high-water mark, but an event carrying its own cursor
    is honoured too, so the stored offset never re-reads an event the host already returned.
    """
    cursors = [value for value in (page.get("cursor"),) if isinstance(value, (int, float))]
    for item in page.get("events") or []:
        if isinstance(item, dict) and isinstance(item.get("cursor"), (int, float)):
            cursors.append(item["cursor"])
    return int(max(cursors)) if cursors else 0


def load_config():
    home = Path.home()
    data = {}
    try:
        data = json.loads((home / ".local/share/mercury/config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    return {
        "personal_root": os.environ.get("MERCURY_PERSONAL_ROOT") or data.get("personal_root")
        or str(home / ".local/share/mercury/mycelium"),
        "personal_port": int(os.environ.get("MERCURY_PERSONAL_PORT") or data.get("personal_port") or 8877),
        "state_db": os.environ.get("MERCURY_STATE_DB") or data.get("state_db")
        or str(home / ".local/share/mercury/mercury.sqlite3"),
    }


class ConversationStore:
    """Mercury's own record of a conversation's turns, recall ids and delivery claim.

    Kept apart from ``DISPATCHES`` (worker dispatches) and the local-task tables:
    a conversation is neither a delegation nor a local task, and conflating the
    namespaces would let one path settle the other's rows.
    """

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.inflight = set()
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""CREATE TABLE IF NOT EXISTS conversation_turns (
                thread_key TEXT PRIMARY KEY,
                conversation_id TEXT,
                session_id TEXT,
                turn_id TEXT,
                core_id TEXT,
                core_snapshot TEXT,
                question TEXT NOT NULL DEFAULT '',
                answer TEXT NOT NULL DEFAULT '',
                recall_ids TEXT,
                grant_workspace TEXT,
                grant_mode TEXT,
                pending_decision TEXT,
                decision_notified INTEGER NOT NULL DEFAULT 0,
                event_session TEXT,
                event_cursor INTEGER NOT NULL DEFAULT 0,
                pending_approvals TEXT,
                announced_approvals TEXT,
                message_id TEXT,
                state TEXT NOT NULL DEFAULT 'watching',
                delivered INTEGER NOT NULL DEFAULT 0,
                error TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )""")
            # Additive on a row written before native approvals existed. ``event_session`` is the
            # live session the stored ``event_cursor`` belongs to: a session change (a rollover, a
            # next turn) invalidates the cursor, so it is reset rather than read against the wrong
            # log. ``pending_approvals`` is the JSON set of requests the host is holding, and
            # ``announced_approvals`` the ids already announced, so each is announced once. A
            # database written before this change tolerates the duplicate ALTER of a fresh one.
            for name, definition in (("event_session", "TEXT"),
                                     ("event_cursor", "INTEGER NOT NULL DEFAULT 0"),
                                     ("pending_approvals", "TEXT"),
                                     ("announced_approvals", "TEXT"),
                                     # The exact registry definition the turn was started with, so a
                                     # later turn or restart can re-send it verbatim rather than
                                     # re-resolve a card the registry may have since changed.
                                     ("core_snapshot", "TEXT"),
                                     # Delivery is tracked apart from the turn's state: ``delivered``
                                     # is the acknowledgement, these describe the attempt that is
                                     # owed, in flight, or awaiting a bounded retry.
                                     ("delivery_status", "TEXT NOT NULL DEFAULT 'pending'"),
                                     ("delivery_attempts", "INTEGER NOT NULL DEFAULT 0"),
                                     ("delivery_claim_at", "REAL"),
                                     ("delivery_next_at", "REAL"),
                                     ("delivery_error", "TEXT")):
                self._add_column(db, name, definition)
            db.execute("""CREATE TABLE IF NOT EXISTS conversation_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                thread_key TEXT NOT NULL,
                text TEXT NOT NULL,
                message_id TEXT,
                status TEXT NOT NULL DEFAULT 'queued',
                error TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )""")

    def _db(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def _add_column(db, name, definition):
        """Add an additive column, tolerating a migration that already ran."""
        try:
            db.execute(f"ALTER TABLE conversation_turns ADD COLUMN {name} {definition}")
        except sqlite3.OperationalError as exc:
            if "duplicate column name" not in str(exc).lower():
                raise

    def get(self, thread_key):
        with self._db() as db:
            row = db.execute("SELECT * FROM conversation_turns WHERE thread_key=?",
                             (str(thread_key),)).fetchone()
        return dict(row) if row else None

    def start(self, thread_key, *, conversation_id, session_id, turn_id, core_id, question,
              recall_ids, message_id, grant_workspace, grant_mode, core_snapshot=None):
        now = _now()
        with self.lock, self._db() as db:
            db.execute(
                "INSERT INTO conversation_turns(thread_key,conversation_id,session_id,turn_id,core_id,"
                "core_snapshot,question,recall_ids,message_id,grant_workspace,grant_mode,state,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,'watching',?,?) "
                "ON CONFLICT(thread_key) DO UPDATE SET conversation_id=excluded.conversation_id,"
                "session_id=excluded.session_id, turn_id=excluded.turn_id, core_id=excluded.core_id,"
                "core_snapshot=excluded.core_snapshot, "
                "question=excluded.question, recall_ids=excluded.recall_ids, answer='', "
                "pending_decision=NULL, decision_notified=0, event_session=NULL, event_cursor=0, "
                "pending_approvals=NULL, announced_approvals=NULL, "
                "message_id=excluded.message_id, "
                "grant_workspace=excluded.grant_workspace, grant_mode=excluded.grant_mode, "
                "state='watching', delivered=0, delivery_status='pending', delivery_attempts=0, "
                "delivery_claim_at=NULL, delivery_next_at=NULL, delivery_error=NULL, error=NULL, "
                "updated_at=excluded.updated_at",
                (str(thread_key), conversation_id, session_id, turn_id, core_id, core_snapshot,
                 str(question or ""), json.dumps(list(recall_ids or [])), message_id,
                 grant_workspace, grant_mode, now, now),
            )
        return self.get(thread_key)

    def update(self, thread_key, **fields):
        allowed = {
            "conversation_id", "session_id", "turn_id", "core_id", "core_snapshot", "question", "answer",
            "recall_ids", "grant_workspace", "grant_mode", "pending_decision",
            "decision_notified", "event_session", "event_cursor", "pending_approvals",
            "announced_approvals", "message_id", "state", "delivered", "error",
            "delivery_status", "delivery_attempts", "delivery_claim_at", "delivery_next_at",
            "delivery_error",
        }
        values = {key: value for key, value in fields.items() if key in allowed}
        if not values:
            return
        values["updated_at"] = _now()
        assignments = ", ".join(f"{key}=?" for key in values)
        with self.lock, self._db() as db:
            db.execute(f"UPDATE conversation_turns SET {assignments} WHERE thread_key=?",
                       (*values.values(), str(thread_key)))

    def claim_delivery(self, thread_key):
        """Claim one bounded delivery attempt and return its row, or ``None``.

        The claim never records success: only :meth:`ack_delivery` does, after the
        adapter confirms the send. A claim left by a live process is left alone; one
        older than the grace window was a process that died mid-send, so the returned
        row carries ``delivery_ambiguous`` and the caller reconciles it against the
        adapter's own delivery evidence before resending. Attempts beyond the bound
        retire the answer as ``failed`` while leaving it recoverable by hand.
        """
        now = _now()
        with self.lock, self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT delivered, delivery_status, delivery_attempts, delivery_claim_at, "
                "delivery_next_at FROM conversation_turns WHERE thread_key=?",
                (str(thread_key),)).fetchone()
            if row is None or row["delivered"]:
                db.rollback()
                return None
            status = str(row["delivery_status"] or "pending")
            if status == "failed":
                db.rollback()
                return None
            claimed_at = float(row["delivery_claim_at"] or 0)
            ambiguous = status == "claimed" and now - claimed_at >= DELIVERY_CLAIM_GRACE_SECONDS
            if status == "claimed" and not ambiguous:
                db.rollback()
                return None
            if float(row["delivery_next_at"] or 0) > now:
                db.rollback()
                return None
            attempts = int(row["delivery_attempts"] or 0) + 1
            if attempts > DELIVERY_MAX_ATTEMPTS:
                db.execute(
                    "UPDATE conversation_turns SET delivery_status='failed', delivery_claim_at=NULL, "
                    "delivery_next_at=NULL, updated_at=? WHERE thread_key=?",
                    (now, str(thread_key)))
                db.rollback()
                return None
            db.execute(
                "UPDATE conversation_turns SET delivery_status='claimed', delivery_attempts=?, "
                "delivery_claim_at=?, delivery_error=NULL, updated_at=? WHERE thread_key=?",
                (attempts, now, now, str(thread_key)))
            claimed = db.execute("SELECT * FROM conversation_turns WHERE thread_key=?",
                                 (str(thread_key),)).fetchone()
        result = dict(claimed)
        result["delivery_ambiguous"] = ambiguous
        return result

    def ack_delivery(self, thread_key):
        """Record an adapter-confirmed send: the answer is delivered exactly once."""
        with self.lock, self._db() as db:
            db.execute(
                "UPDATE conversation_turns SET delivered=1, delivery_status='sent', "
                "delivery_claim_at=NULL, delivery_next_at=NULL, delivery_error=NULL, updated_at=? "
                "WHERE thread_key=?", (_now(), str(thread_key)))

    def fail_delivery(self, thread_key, error):
        """Release a failed attempt for a bounded later retry, or retire it.

        ``delivery_attempts`` was incremented by the claim. Retries back off and stop
        at the bound; the answer stays stored and undelivered either way, so nothing
        re-runs inference to redeliver it and a retired row can be recovered explicitly.
        """
        now = _now()
        with self.lock, self._db() as db:
            row = db.execute("SELECT delivery_attempts FROM conversation_turns WHERE thread_key=?",
                             (str(thread_key),)).fetchone()
            attempts = int(row["delivery_attempts"] or 0) if row else 0
            retired = attempts >= DELIVERY_MAX_ATTEMPTS
            delay = 0.0 if retired else min(
                DELIVERY_RETRY_BASE_SECONDS * (2 ** max(attempts - 1, 0)),
                DELIVERY_RETRY_MAX_SECONDS)
            db.execute(
                "UPDATE conversation_turns SET delivery_status=?, delivery_claim_at=NULL, "
                "delivery_next_at=?, delivery_error=?, updated_at=? WHERE thread_key=?",
                ("failed" if retired else "pending", now + delay, str(error)[:2000], now,
                 str(thread_key)))

    def pending_thread_keys(self):
        """Conversations whose answer is still owed (the restart recovery reads this)."""
        with self._db() as db:
            rows = db.execute(
                "SELECT thread_key FROM conversation_turns WHERE delivered=0 "
                "AND COALESCE(delivery_status,'pending') IN ('pending','claimed') "
                "ORDER BY updated_at").fetchall()
        return [row["thread_key"] for row in rows]

    def busy(self, thread_key):
        """A turn whose answer is still owed: a new message must queue behind it.

        A finished turn whose answer has not been acknowledged keeps the conversation
        busy too, so the next message cannot overwrite an answer that is still owed.
        """
        row = self.get(thread_key)
        if row is None or row["delivered"]:
            return False
        if row["state"] in PENDING_STATES:
            return True
        return str(row.get("delivery_status") or "pending") != "failed"

    # -- durable ingress behind the live turn ------------------------------------
    def enqueue(self, thread_key, text, message_id=None):
        now = _now()
        with self.lock, self._db() as db:
            cur = db.execute(
                "INSERT INTO conversation_queue(thread_key,text,message_id,status,created_at,updated_at) "
                "VALUES(?,?,?,'queued',?,?)",
                (str(thread_key), str(text or ""), message_id, now, now))
        return cur.lastrowid

    def claim_queued(self, thread_key):
        """Claim the oldest queued message; ``None`` when another claimer won."""
        with self.lock, self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM conversation_queue WHERE thread_key=? AND status='queued' "
                "ORDER BY id LIMIT 1", (str(thread_key),)).fetchone()
            if row is None:
                db.rollback()
                return None
            db.execute("UPDATE conversation_queue SET status='started', updated_at=? WHERE id=?",
                       (_now(), row["id"]))
        return dict(row)

    def settle_queued(self, queue_id, error=None, status="done"):
        with self.lock, self._db() as db:
            db.execute("UPDATE conversation_queue SET status=?, error=?, updated_at=? "
                       "WHERE id=? AND status='started'",
                       (status, error, _now(), queue_id))

    def queued_thread_keys(self):
        """Conversations with an unstarted or crashed queued message."""
        with self._db() as db:
            rows = db.execute(
                "SELECT DISTINCT thread_key FROM conversation_queue "
                "WHERE status IN ('queued','started') ORDER BY thread_key").fetchall()
        return [row["thread_key"] for row in rows]

    def started_queued(self, thread_key):
        """Claimed messages this process did not start: a dead process may have actioned them."""
        with self._db() as db:
            rows = db.execute(
                "SELECT * FROM conversation_queue WHERE thread_key=? AND status='started' "
                "ORDER BY id", (str(thread_key),)).fetchall()
        return [dict(row) for row in rows if row["id"] not in self.inflight]


class ConversationService:
    """Starts host-owned conversation turns and delivers each final answer once."""

    def __init__(self, config=None, client=None, cores=None, dispatches=None, *, poll_interval=1.0):
        self.config = config or load_config()
        self.store = ConversationStore(self.config["state_db"])
        self.yolo = YoloStore(self.config["state_db"])
        self.client = client or ControlRoomClient(self.config["personal_root"],
                                                  port=self.config["personal_port"])
        self.cores = cores or CoreDirectory(config=self.config, personal=self.client)
        # The per-card conversation map lives in the process's dispatch registry
        # (``DISPATCHES.core_conversations``); a caller may point the service at its own.
        self.dispatches = dispatches
        self.poll_interval = poll_interval
        self.watchers = {}
        self.inflight = self.store.inflight
        self._launch_locks = {}
        self._launch_locks_guard = threading.Lock()

    def _launch_lock(self, thread_key):
        with self._launch_locks_guard:
            return self._launch_locks.setdefault(str(thread_key), threading.Lock())

    def _mind(self):
        mind = self.client.personal_ai()
        if not mind:
            raise ControlRoomError(503, "The personal mind has not been created on the dedicated personal host.")
        return mind

    def _mind_id(self):
        return self._mind()["id"]

    def _core(self):
        return self.cores.resolve_selected("conversation")

    def _native(self, scope, suffix=""):
        return f"/api/mycelia/{scope}/native/{suffix}"

    def _dispatches(self):
        """The dispatch registry that holds the per-card conversation map.

        Resolved at call time, so the map is the running process's own registry
        rather than one bound at import.
        """
        if self.dispatches is not None:
            return self.dispatches
        from . import proxy
        return proxy.DISPATCHES

    def _card_conversation(self, thread_key, core_id):
        """The conversation this thread already ran under one card, if any.

        Control Room keeps each card's conversations in that card's own runtime
        database, so only this map can name the conversation a card's thread was on.
        """
        return self._dispatches().conversation_for(str(thread_key), str(core_id))

    def _bind_card_conversation(self, thread_key, core_id, conversation_id):
        """Record one card's own conversation for this thread.

        The turn row is per thread and can name only the card that last ran, so this
        map is what a later switch back to a card resumes.
        """
        if conversation_id and core_id:
            self._dispatches().set_conversation_for(
                str(thread_key), str(core_id), str(conversation_id))

    # -- starting one user turn --------------------------------------------------
    def _select_recall(self, mind_id, question):
        """The per-conversation recall selection Mercury sends (G5/G4).

        Selected once, from the first question, through the host's own memory
        search. A failure selects nothing rather than failing the turn; the
        selection is always recorded in Mercury's own row, never read back from
        host turn evidence.
        """
        try:
            result = self.client.worker_memory(mind_id, str(question or ""), limit=RECALL_LIMIT)
        except (ControlRoomError, OSError, RuntimeError, ValueError):
            return []
        memories = result.get("memories") if isinstance(result, dict) else None
        ids = []
        for item in memories or []:
            value = item.get("id") if isinstance(item, dict) else None
            if isinstance(value, str) and _HEX_ID.fullmatch(value) and value not in ids:
                ids.append(value)
            if len(ids) >= 16:
                break
        return ids

    def _grant_for(self, mind_id, conversation_id):
        """The host's own execution grant for one conversation, or ``None``.

        A grant is a property of one conversation and outlives a turn, so the host
        answers this for a conversation this thread is resuming as for one it is
        already on. Read from the host, never from a turn's evidence.
        """
        if not conversation_id:
            return None
        result = self.client.request("GET", self._native(mind_id, f"{conversation_id}/grant"), timeout=30)
        grant = result.get("grant") if isinstance(result, dict) else None
        return grant if isinstance(grant, dict) else None

    def _selected_grant(self, mind_id, row):
        """The stored grant, verified against the host before it is used.

        Expired or revoked grants are absent on the host. Mercury then refuses
        the turn as an ordinary refusal instead of silently falling back to a
        scopeless or differently scoped turn.
        """
        stored = (row or {}).get("grant_workspace")
        if not stored:
            return None
        conversation_id = (row or {}).get("conversation_id")
        if not conversation_id:
            raise ControlRoomError(403, "This conversation's execution grant can no longer be resolved; "
                                        "grant the workspace again.")
        grant = self._grant_for(mind_id, conversation_id)
        if not grant or grant.get("workspaceId") != stored:
            raise ControlRoomError(
                403, "The execution grant for this conversation expired or was revoked. "
                     "Grant the workspace again to run there; I did not fall back to an ungranted turn.")
        return grant

    def start_turn(self, thread_key, question, *, message_id=None):
        """Start one host-owned conversation turn and record it durably.

        A conversation belongs to one card: Control Room keeps a card's
        conversations in that card's own runtime database, so the conversation id in
        the stored thread row does not exist under another card and replaying it
        there is refused. When the row's card is not the selected card, the turn
        starts that card's own conversation instead — the one this thread already ran
        under it, or a fresh one — carrying neither the row's recall selection nor
        its workspace grant, both of which belong to the other card's conversation.
        The row stays per thread: one turn is live at a time.
        """
        mind = self._mind()
        mind_id = mind["id"]
        core = self._core()
        row = self.store.get(thread_key)
        switched = bool(row) and row.get("core_id") not in (None, core["id"])
        if switched:
            conversation_id = self._card_conversation(thread_key, core["id"])
            recall_ids = []
            grant = self._grant_for(mind_id, conversation_id)
            carried = None
        else:
            # ``core_id`` records the card of the last turn Mercury started. A row
            # without it (written before the column, or by another tool) keeps the
            # conversation it names rather than being replayed nowhere.
            conversation_id = row["conversation_id"] if row else None
            recall_ids = json.loads(row["recall_ids"] or "[]") if row else []
            grant = self._selected_grant(mind_id, row)
            carried = row
        if not recall_ids:
            recall_ids = self._select_recall(mind_id, question)
        fields = turn_core_fields(core)
        body = {
            "workspaceId": grant["workspaceId"] if grant else None,
            "question": str(question or ""),
            "presetId": core["id"],
            "profile": PROFILE,
            "rollover": True,
            "continuationOwner": HOST_OWNER,
            **fields,
        }
        if conversation_id:
            body["conversationId"] = conversation_id
        if recall_ids:
            body["recallIds"] = recall_ids
        response = self.client.request("POST", self._native(mind_id, "start"), body, timeout=60)
        conversation_id = response.get("conversationId") or conversation_id
        if not conversation_id or not response.get("sessionId"):
            raise ControlRoomError(502, "Control Room did not return this conversation turn.")
        row = self.store.start(
            thread_key, conversation_id=conversation_id,
            session_id=response.get("sessionId"), turn_id=response.get("turnId"),
            core_id=core["id"], question=question, recall_ids=recall_ids,
            message_id=message_id,
            core_snapshot=json.dumps(fields.get("coreSnapshot"), ensure_ascii=False, sort_keys=True)
            if fields else None,
            grant_workspace=(grant or {}).get("workspaceId") if grant else (carried or {}).get("grant_workspace"),
            grant_mode=(grant or {}).get("mode") if grant else (carried or {}).get("grant_mode"),
        )
        self._bind_card_conversation(thread_key, core["id"], conversation_id)
        return row

    def submit_turn(self, thread_key, question, *, message_id=None):
        """Start a turn, or durably queue behind the one still running.

        A native start returns as soon as the host accepts it, so the gateway's
        ordinary busy machinery never sees this conversation as busy. The queue
        (and the per-conversation lock around the check and the start) keeps a
        second message from overwriting the row of a turn whose answer is owed.
        Blocking: the caller runs it off-loop.
        """
        with self._launch_lock(thread_key):
            if self.store.busy(thread_key):
                return {"queued": True, "queue_id": self.store.enqueue(
                    thread_key, question, message_id=message_id)}
            return {"queued": False, "row": self.start_turn(
                thread_key, question, message_id=message_id)}

    def _start_next_blocking(self, thread_key):
        """Claim and start the oldest queued message; ``("started"|"failed"|None, row, error)``."""
        with self._launch_lock(thread_key):
            if self.store.busy(thread_key):
                return None, None, None
            queued = self.store.claim_queued(thread_key)
            if queued is None:
                return None, None, None
            self.inflight.add(queued["id"])
            try:
                self.start_turn(thread_key, queued["text"], message_id=queued["message_id"])
            except (ControlRoomError, OSError, RuntimeError, ValueError, sqlite3.Error) as error:
                self.store.settle_queued(queued["id"], str(error)[:2000], "failed")
                return "failed", queued, error
            else:
                self.store.settle_queued(queued["id"])
            finally:
                self.inflight.discard(queued["id"])
            return "started", queued, None

    async def drain_next(self, runner, source, thread_key):
        """Start queued messages behind a settled turn, one at a time, and watch each."""
        while True:
            outcome, queued, error = await asyncio.to_thread(
                self._start_next_blocking, thread_key)
            if outcome is None:
                return
            if outcome == "failed":
                await self._send(
                    runner, source,
                    f"I couldn't start the queued conversation turn: {error}",
                    reply_to=queued["message_id"])
                continue
            self.ensure_watcher(runner, source, thread_key)
            return

    # -- routing commands to the live turn ---------------------------------------
    def command(self, command, args, thread_key):
        """Answer one conversation command. Blocking: the caller runs it off-loop."""
        row = self.store.get(thread_key)
        if command == "grant":
            return self._grant_command(args, row)
        # Before the terminal-state guard: an approval's own refusal ("nothing is pending") is the
        # honest answer, not the generic "not available" an unhandled command would get.
        if command in ("approve", "deny"):
            return self._approval_command(command, args, row, thread_key)
        if row is None or row.get("state") in TERMINAL_STATES or not row.get("conversation_id"):
            return {
                "steer": "No active conversation turn to steer.",
                "cancel": "No active conversation turn to cancel.",
                "answer": "No conversation checkpoint is waiting for an answer.",
            }.get(command, "That command is not available.")
        mind_id = self._mind_id()
        if command == "steer":
            if not args:
                return "Usage: /steer <message>"
            result = self.client.request(
                "POST", self._native(mind_id, f"{row['session_id']}/steer"), {"message": args}, timeout=30)
            return f"Steer sent to the conversation. ({result.get('status') or 'running'})"
        if command == "cancel":
            self.client.request(
                "POST", self._native(mind_id, f"{row['session_id']}/cancel"), {}, timeout=30)
            self.store.update(thread_key, state="cancelled", delivered=1, pending_decision=None)
            return "Conversation turn cancelled."
        decision_id, _, answer = str(args or "").strip().partition(" ")
        if not _HEX_ID.fullmatch(decision_id) or not answer.strip():
            return "Usage: /answer <decisionId> <text> (the checkpoint announces its decision id)."
        result = self.client.request(
            "POST", self._native(mind_id, f"{row['session_id']}/answer"),
            {"decisionId": decision_id, "answer": answer.strip()}, timeout=60)
        conversation_id = result.get("conversationId") or row["conversation_id"]
        self.store.update(
            thread_key, conversation_id=conversation_id,
            session_id=result.get("sessionId") or row["session_id"],
            turn_id=result.get("turnId") or result.get("sessionId") or row["turn_id"],
            state="watching", answer="", delivered=0, pending_decision=None,
            decision_notified=0)
        # The answered conversation is the row's card's own: keep the map agreeing with it.
        self._bind_card_conversation(thread_key, row.get("core_id"), conversation_id)
        return "Answer sent; the conversation continues."

    def _grant_command(self, args, row):
        parts = str(args or "").split()
        if not parts:
            if not row or not row.get("grant_workspace"):
                return "No workspace is granted to this conversation. Use /grant <workspace> [read|write]."
            return (f"Conversation workspace {row['grant_workspace']} is granted "
                    f"({row.get('grant_mode') or 'read'}), expiring per the host lease.")
        if not row or not row.get("conversation_id"):
            return "Start a conversation before granting it a workspace."
        mind_id = self._mind_id()
        if parts[0].lower() == "off":
            self.client.request("DELETE", self._native(mind_id, f"{row['conversation_id']}/grant"),
                                None, timeout=30)
            self.store.update(row["thread_key"], grant_workspace=None, grant_mode=None)
            return "Conversation execution grant revoked."
        workspace = parts[0]
        mode = parts[1].lower() if len(parts) > 1 else "read"
        if mode not in ("read", "write"):
            return "Usage: /grant <workspace> [read|write]"
        result = self.client.request(
            "POST", self._native(mind_id, f"{row['conversation_id']}/grant"),
            {"workspaceId": workspace, "mode": mode}, timeout=30)
        grant = result.get("grant") if isinstance(result, dict) else None
        if not isinstance(grant, dict) or grant.get("workspaceId") != workspace:
            return "Control Room did not record that execution grant."
        self.store.update(row["thread_key"], grant_workspace=workspace, grant_mode=grant.get("mode") or mode)
        expiry = grant.get("expiresAt")
        return (f"Conversation workspace {workspace} granted ({grant.get('mode') or mode})."
                + (f" Expires {expiry}." if expiry else ""))

    def _approval_command(self, command, args, row, thread_key):
        """Answer one pending native approval on the live session that raised it.

        The requestId is the host's own identity for the pause, so it is addressed verbatim: an
        explicit first argument names it, a sole pending request needs no argument, and several
        pending requests are refused with their ids named rather than guessed between. This is the
        authenticated manual path, so the decision carries no ``approval`` source and takes the
        host's own ``"operator"`` default. The host refuses an id that is no longer pending; a
        refusal is verified against the host's own event log, never assumed to have settled it, and
        the refusal is honest, never a claim that something was answered.
        """
        decision = "approve" if command == "approve" else "decline"
        pending = _pending_approvals((row or {}).get("pending_approvals"))
        if row is None or row.get("state") in TERMINAL_STATES or not pending:
            return "No conversation approval is pending."
        ids = [item["requestId"] for item in pending]
        request_id = str(args or "").strip().split(" ")[0] if str(args or "").strip() else ""
        if request_id:
            if request_id not in ids:
                return (f"Approval request {request_id} is not pending. Pending: "
                        + ", ".join(ids) + ".")
        elif len(ids) == 1:
            request_id = ids[0]
        else:
            return ("Several approvals are pending; name the one to answer: "
                    + ", ".join(f"/{command} {item}" for item in ids) + ".")
        session_id = str(row.get("event_session") or row.get("session_id") or "")
        try:
            self.client.native_decide(self._mind_id(), session_id, request_id, decision)
        except ControlRoomError as error:
            if error.status != 400:
                raise
            return self._refusal_reply(thread_key, session_id, request_id)
        self._drop_pending_approval(thread_key, request_id)
        return f"Approval request {request_id} {'approved' if decision == 'approve' else 'denied'}."

    def _refusal_reply(self, thread_key, session_id, request_id):
        """The honest reply to a refused decision, after verifying the host's own state.

        A 400 says only that the decision was refused; it does not say whether the request is
        settled or still pending (a refusal that leaves it answerable, or a body the host could not
        parse). The host's event log is the authority: only a settled request is dropped, and an
        unreadable host leaves the request pending rather than claim it was answered.
        """
        resolved = host_request_resolved(self.client, self._mind_id(), session_id, request_id)
        if resolved is None:
            return (f"Control Room refused to answer approval request {request_id}, and its state "
                    "could not be read; the request may still be pending.")
        if not resolved:
            return (f"Control Room refused approval request {request_id}; it is still pending on "
                    "the host.")
        self._drop_pending_approval(thread_key, request_id)
        return (f"Approval request {request_id} is no longer pending on the host; "
                "nothing was answered.")

    def _drop_pending_approval(self, thread_key, request_id):
        """Remove one answered request from the stored set and settle the turn's state."""
        drop_pending_approval(self.store, thread_key, request_id)

    # -- following the host-owned chain ------------------------------------------
    def _read_chain(self, mind_id, conversation_id, head):
        """The host's own continuation chain, deepest last, and whether it ended."""
        chain, seen = [], set()
        turn = head
        while isinstance(turn, dict) and len(chain) < CHAIN_LIMIT:
            turn_id = turn.get("id")
            if turn_id in seen:
                break
            seen.add(turn_id)
            chain.append(turn)
            continuation = turn.get("continuation")
            continuation = continuation if isinstance(continuation, dict) else {}
            if str(continuation.get("state") or "") in ("pending", "starting"):
                return chain, False
            successor = continuation.get("sessionId")
            if not successor:
                return chain, True
            try:
                turn = self.client.turn(mind_id, conversation_id, successor)
            except ControlRoomError:
                return chain, False
            if turn is None:
                return chain, False
        return chain, False

    async def _bind_turn_requests(self, runner, source, thread_key, row):
        """Bind the notification and dispatch-origin rows this conversation turn recorded.

        The turn's model calls run through the proxy process, which stamps every row it records
        with the admitted (mycelium, conversation, turn); this host side alone knows the thread key
        and the verified inbound origin, so it binds them here. Legacy prompt-text rows are bound
        by the same call, so nothing depends on the proxy having served an identity. Idempotent: a
        bound row is consumed, and a later poll finds nothing to bind.
        """
        conversation_id = str(row.get("conversation_id") or "")
        question = str(row.get("question") or "")
        origin = origin_from_source(source)
        try:
            await notifier_for(runner).bind_requests(
                runner, question=question, thread_key=thread_key, origin=origin,
                requests=claim_notify_requests(question, conversation_id))
        except Exception:
            logger.exception("Mercury conversation notification binding failed")
        try:
            bound = bind_dispatch_origins(thread_key, origin, question=question,
                                          conversation_id=conversation_id)
        except Exception:
            logger.exception("Mercury conversation dispatch-origin binding failed")
            bound = []
        # The acceptance receipt goes off its own dispatch-keyed claim, independently of the
        # completion-notification registration above: a refused registration never undoes it.
        try:
            await notifier_for(runner).deliver_receipts(runner, bound)
        except Exception:
            logger.exception("Mercury conversation acceptance receipt delivery failed")

    async def _send(self, runner, source, text, *, reply_to=None):
        """Send one outbound reply and report whether the adapter confirmed it.

        A ``SendResult`` that reports a failure is a not-delivered reply: the caller must keep it
        owed rather than record a success the platform never gave (the Discord adapter returns a
        failed, retryable result when its transport is down).
        """
        if not text:
            return False
        adapter = runner._delivery_adapter_for(source)
        if adapter is None:
            return False
        result = await adapter.send(source.chat_id, text, reply_to=reply_to,
                                    metadata={"notify": True})
        if getattr(result, "success", True) is False:
            logger.warning("Mercury conversation reply rejected: %s",
                           getattr(result, "error", None))
            return False
        return True

    async def _deliver_answer(self, runner, source, thread_key):
        """Deliver one settled answer exactly once, with a bounded, receipt-checked retry.

        The claim is taken before the send but records no success; only an adapter-confirmed send
        (or, for a send a dead process left ambiguous, the adapter's own recovery evidence) records
        ``delivered``. A failure is released for a backed-off retry, and the STORED answer is what
        is re-sent, so inference never runs again to redeliver it. Returning True means nothing more
        will be sent (delivered, retired, or already claimed); False keeps the answer owed.
        """
        adapter = runner._delivery_adapter_for(source)
        if adapter is None:
            # No transport answers this conversation: nothing to attempt, and the answer stays
            # owed so a later boot that can reach the bot delivers it. This is not an attempt.
            return False
        claimed = self.store.claim_delivery(thread_key)
        if claimed is None:
            row = self.store.get(thread_key)
            if row is None or row.get("delivered"):
                return True
            # A retired answer is settled; anything else (a live claim, or one waiting out its
            # backoff) is still owed, so the caller keeps polling.
            return str(row.get("delivery_status") or "pending") == "failed"
        if claimed.get("delivery_ambiguous") and delivery_evidence(adapter, claimed.get("message_id")):
            # A previous process died mid-send and the adapter itself attests the reply went out.
            self.store.ack_delivery(thread_key)
            return True
        try:
            delivered = await self._send(runner, source, str(claimed.get("answer") or ""),
                                         reply_to=claimed.get("message_id"))
        except Exception as error:
            logger.exception("Mercury conversation answer delivery failed")
            self.store.fail_delivery(thread_key, error)
            return False
        if not delivered:
            self.store.fail_delivery(thread_key, "the adapter reported a failed send")
            return False
        self.store.ack_delivery(thread_key)
        return True

    async def poll_once(self, runner, source, thread_key):
        """Read the chain once, deliver its final answer, and report whether it settled."""
        row = self.store.get(thread_key)
        if row is None:
            return True
        # Bind before any short-circuit: a turn that is already terminal or delivered may still owe
        # the notification and dispatch-origin rows it recorded (a request made and honoured within
        # the same turn, or a first-turn race), and binding is idempotent.
        await self._bind_turn_requests(runner, source, thread_key, row)
        if row.get("delivered"):
            return True
        if row.get("state") in TERMINAL_STATES:
            # The turn already settled; only its acknowledgement is still owed. Delivering the
            # stored answer never re-runs inference, so a restart, a late transport or a backed-off
            # retry lands here rather than through the chain read below.
            return await self._deliver_answer(runner, source, thread_key)
        if not row.get("conversation_id") or not row.get("turn_id"):
            return False
        mind_id = self._mind_id()
        try:
            head = await asyncio.to_thread(
                self.client.turn, mind_id, row["conversation_id"], row["turn_id"])
        except ControlRoomError:
            return False
        if head is None:
            return False
        chain, complete = await asyncio.to_thread(
            self._read_chain, mind_id, row["conversation_id"], head)
        last = chain[-1]
        if last.get("id") and last["id"] != row.get("turn_id"):
            self.store.update(thread_key, session_id=last["id"], turn_id=last["id"])
            row = self.store.get(thread_key) or row
        pending = last.get("pendingDecision")
        if isinstance(pending, dict):
            await self._announce_decision(runner, source, thread_key, row, pending)
            return False
        # Native approvals are read on the live session before the terminal check: a page whose
        # status is no longer an approval clears a stale pending set, and a fresh request is
        # surfaced the moment the turn raises it.
        await self._poll_approvals(runner, source, thread_key, row)
        if not complete or not last.get("terminal"):
            return False
        answer = str(last.get("answer") or "").strip()
        if not answer:
            # The terminal record itself says why there is nothing to deliver (a failed
            # inference, a cancelled or interrupted turn, a delegated task that owes the
            # answer, a failed memory write); one generic sentence hid those causes.
            outcome = terminal_outcome.for_turn(last)
            logger.warning("Mercury conversation turn %s ended without an answer: %s",
                           row.get("turn_id"), outcome.diagnostic())
            answer = outcome.text
        self.store.update(thread_key, state="done", answer=answer, pending_approvals=None)
        return await self._deliver_answer(runner, source, thread_key)

    async def _poll_approvals(self, runner, source, thread_key, row):
        """Surface the native approvals a live turn is holding, and clear them when it stops.

        Control Room's own event log is the only authority on a pending native approval, so it is
        read on the live session before the turn is treated as settled: an ``approval`` event adds
        a request and an ``approvalResolved`` event drops one, and the page's own ``status`` being
        anything but ``approval`` means the host holds nothing, which clears a stale set. A session
        that no longer holds the turn refuses the read; that is "no events", never evidence about
        the turn, so the stored set is left as it was. The stored cursor belongs to one session, so
        a session change (a rollover, the next turn) resets it rather than reading the new log from
        the old offset. Each fresh request is announced once, keyed by its requestId.
        """
        session_id = str(row.get("session_id") or "")
        if not session_id:
            return row
        cursor = int(row.get("event_cursor") or 0)
        if str(row.get("event_session") or "") != session_id:
            cursor = 0
        try:
            page = await asyncio.to_thread(
                self.client.native_events, self._mind_id(), session_id, after=cursor)
        except ControlRoomError:
            return row
        page = page if isinstance(page, dict) else {}
        pending = {item["requestId"]: item
                   for item in _pending_approvals(row.get("pending_approvals"))}
        for item in page.get("events") or []:
            if not isinstance(item, dict):
                continue
            request_id = str(item.get("requestId") or "").strip()
            if not request_id:
                continue
            if item.get("type") == APPROVAL_RESOLVED_EVENT:
                pending.pop(request_id, None)
            elif item.get("type") == APPROVAL_EVENT:
                # The host's own autoApprovable verdict is recorded with the request, so a later
                # poll (or the out-of-band button resolver) reads the same eligibility.
                pending[request_id] = {"requestId": request_id,
                                       "kind": str(item.get("kind") or ""),
                                       "detail": str(item.get("detail") or ""),
                                       "autoApprovable": _auto_approvable(item)}
        if page.get("status") != APPROVAL_STATUS:
            pending = {}
        announced = set(_json_list(row.get("announced_approvals")))
        fresh = [item for request_id, item in pending.items() if request_id not in announced]
        announced.update(item["requestId"] for item in fresh)
        self.store.update(
            thread_key, event_session=session_id,
            event_cursor=max(cursor, _event_cursor(page)),
            pending_approvals=(json.dumps(list(pending.values()), ensure_ascii=False)
                               if pending else None),
            announced_approvals=json.dumps(sorted(announced), ensure_ascii=False) if announced else None,
            state="awaiting_approval" if pending else "watching")
        # Marked announced before the send, exactly as the decision announcement is: a request is
        # surfaced at most once, never a duplicate on a later poll.
        operator = operator_key(thread_key)
        # The toggle is a Mercury-side read; a database error there must never suppress an approval
        # prompt, so an unreadable toggle reads as off (and the ordinary card is presented).
        try:
            eligible = self.yolo.eligible(operator)
            enabled = bool((self.yolo.state(operator) or {}).get("enabled"))
        except sqlite3.Error:
            logger.exception("Mercury YOLO state could not be read; presenting the approval card")
            eligible = enabled = False
        for item in fresh:
            if not _auto_approvable(item):
                # The host did not positively mark this request auto-approvable (missing, false,
                # malformed, or a future value Mercury does not understand): it is a mandatory
                # human confirmation, so it always gets the ordinary card. YOLO neither answers it
                # nor offers to reconfirm for it.
                await self._announce_approval(runner, source, thread_key, row, item)
                continue
            if eligible:
                # The operator opted in, is inside the confirmation window, and the host marked
                # this request eligible: answer on their behalf without a prompt. A refusal falls
                # through to the ordinary card below, so an unanswered request is never dropped.
                if await self._auto_approve(thread_key, row, item):
                    continue
            elif enabled:
                # Enabled but stale, and this request is otherwise auto-approvable: reconfirm the
                # window once before answering anything.
                await self._warn_yolo(runner, source, thread_key, row, item, operator)
                continue
            await self._announce_approval(runner, source, thread_key, row, item)
        return self.store.get(thread_key) or row

    def _approval_lines(self, thread_key, approval):
        """The shared header/detail lines for an approval prompt (usage line left to the caller)."""
        request_id = approval["requestId"]
        several = len(_pending_approvals((self.store.get(thread_key) or {}).get("pending_approvals"))) > 1
        lines = ["The conversation turn is waiting for your approval.",
                 f"Approval request: {request_id}"]
        if approval.get("kind"):
            lines.append(f"Kind: {approval['kind']}")
        if approval.get("detail"):
            lines.append("Detail (verbatim, as Control Room recorded it):")
            lines.append(approval["detail"])
        return lines, several

    async def _announce_approval(self, runner, source, thread_key, row, approval):
        """Surface one fresh native approval with the exact id /approve and /deny address.

        The requestId is the host's own identity for the pause, so it is named verbatim; the
        host's ``detail`` is quoted unedited, never paraphrased. When several requests are pending
        the usage line names this one, because the bare command would be ambiguous. A button
        adapter gets the actionable card; otherwise the plain-text prompt is the fallback.
        """
        request_id = approval["requestId"]
        lines, several = self._approval_lines(thread_key, approval)
        lines.append(f"Use /approve {request_id} or /deny {request_id}." if several
                     else "Use /approve or /deny.")
        text = "\n".join(lines)
        if await self._send_approval_card(runner, source, thread_key, row, approval, text,
                                          APPROVAL_ACTIONS):
            return
        try:
            await self._send(runner, source, text, reply_to=row.get("message_id"))
        except Exception:
            logger.exception("Mercury conversation approval announcement failed")

    async def _send_approval_card(self, runner, source, thread_key, row, approval, text, actions):
        """Send the actionable card when the adapter renders one; False to fall back to text.

        A ``detail`` longer than the card can hold is posted as its own message first, so the full
        command or patch is never silently truncated.
        """
        adapter = runner._delivery_adapter_for(source)
        supports = getattr(adapter, "supports_conversation_approval_buttons", None)
        if adapter is None or supports is None or not supports():
            return False
        detail = str(approval.get("detail") or "")
        card_text = text
        if detail and len(detail) > DETAIL_INLINE_LIMIT:
            posted = await self._send(
                runner, source,
                f"Approval request {approval['requestId']} detail (verbatim, as Control Room "
                f"recorded it):\n{detail}",
                reply_to=row.get("message_id"))
            if posted:
                card_text = text.replace(detail, "(the full detail was posted above)")
        metadata = {"thread_id": source.thread_id} if getattr(source, "thread_id", None) else None
        session_id = str(row.get("event_session") or row.get("session_id") or "")
        try:
            result = await adapter.send_conversation_approval(
                source.chat_id, thread_key=thread_key, text=card_text, actions=actions,
                request_id=approval.get("requestId"), session_id=session_id,
                kind=approval.get("kind"), detail=detail, metadata=metadata)
        except Exception:
            logger.exception("Mercury conversation approval card failed")
            return False
        return bool(getattr(result, "success", False))

    async def _auto_approve(self, thread_key, row, approval):
        """Approve one request on the operator's behalf (YOLO). True when it is no longer pending."""
        request_id = approval["requestId"]
        session_id = str(row.get("event_session") or row.get("session_id") or "")
        try:
            await asyncio.to_thread(
                self.client.native_decide, self._mind_id(), session_id, request_id, "approve",
                approval="auto")
        except ControlRoomError as error:
            if error.status == 400:
                # A refusal does not say whether the request settled, so it is never assumed: the
                # host's own event log is the authority. Only a settled request is dropped; a
                # still-pending or unreadable one returns False, so the caller presents the
                # ordinary interactive card rather than silently losing the request.
                resolved = await asyncio.to_thread(
                    host_request_resolved, self.client, self._mind_id(), session_id, request_id)
                if resolved:
                    self._drop_pending_approval(thread_key, request_id)
                    return True
                logger.warning("Mercury YOLO auto-approval refused for %s (settled=%s)",
                               request_id, resolved)
                return False
            logger.warning("Mercury YOLO auto-approval failed for %s: %s", request_id, error)
            return False
        except (OSError, RuntimeError, ValueError):
            logger.exception("Mercury YOLO auto-approval failed for %s", request_id)
            return False
        self._drop_pending_approval(thread_key, request_id)
        return True

    async def _warn_yolo(self, runner, source, thread_key, row, item, operator):
        """Surface the once-per-request YOLO reconfirmation card; approve nothing without an answer.

        The request is marked announced by the caller and warned here, so a later poll never warns
        it again — no answer means no approval and no repeat prompt. The card's Continue renews the
        toggle and approves this request; Disable YOLO disables the toggle and re-announces the
        still-pending request as an ordinary approval.
        """
        request_id = item["requestId"]
        if self.yolo.was_warned(operator, request_id):
            return
        self.yolo.mark_warned(operator, request_id)
        lines, several = self._approval_lines(thread_key, item)
        lines.append("YOLO mode is still enabled, but its 3-hour confirmation window has passed, so "
                     "it is no longer auto-approving.")
        lines.append("Continue without individual tool approvals? Continuing renews YOLO for another "
                     "3 hours and approves this request.")
        card_text = "\n".join(lines)
        if await self._send_approval_card(runner, source, thread_key, row, item, card_text,
                                          YOLO_WARNING_ACTIONS):
            return
        # No card: fall back to the plain approval prompt so the request can still be answered, and
        # name the commands that renew or disable the stale toggle.
        lines[-1] = (f"Use /approve {request_id} or /deny {request_id} to answer this request, "
                     "/yolo confirm to renew YOLO, or /yolo off to disable it." if several else
                     "Use /approve or /deny to answer this request, /yolo confirm to renew YOLO, "
                     "or /yolo off to disable it.")
        try:
            await self._send(runner, source, "\n".join(lines), reply_to=row.get("message_id"))
        except Exception:
            logger.exception("Mercury YOLO reconfirmation announcement failed")

    async def _announce_decision(self, runner, source, thread_key, row, pending):
        if row.get("decision_notified"):
            return
        self.store.update(thread_key, state="awaiting_decision",
                          pending_decision=json.dumps(pending, ensure_ascii=False),
                          decision_notified=1)
        question = str(pending.get("question") or "").strip()
        decision_id = str(pending.get("id") or "")
        text = ("The conversation checkpoint is waiting for your reply."
                + (f"\n\n{question}" if question else "")
                + f"\n\nUse /answer {decision_id} <text>.")
        try:
            await self._send(runner, source, text, reply_to=row.get("message_id"))
        except Exception:
            logger.exception("Mercury conversation decision announcement failed")

    def ensure_watcher(self, runner, source, thread_key):
        current = self.watchers.get(thread_key)
        if current is not None and not current.done():
            return current
        task = asyncio.create_task(self._watch(runner, source, thread_key),
                                   name=f"mercury-conversation-{thread_key[:24]}")
        self.watchers[thread_key] = task

        def _forget(done):
            # Only forget this task: a settled watcher starts the queued successor
            # before it returns, and that successor must keep the slot.
            if self.watchers.get(thread_key) is done:
                self.watchers.pop(thread_key, None)

        task.add_done_callback(_forget)
        return task

    async def _watch(self, runner, source, thread_key):
        while True:
            try:
                settled = await self.poll_once(runner, source, thread_key)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Mercury conversation watcher failed; retrying")
                settled = False
            if settled:
                if self.watchers.get(thread_key) is asyncio.current_task():
                    self.watchers.pop(thread_key, None)
                try:
                    await self.drain_next(runner, source, thread_key)
                except Exception:
                    logger.exception("Mercury queued conversation turn failed to start")
                return
            await asyncio.sleep(self.poll_interval)

    async def recover(self, runner, source_for_key):
        """Resume owed answers and start queued messages whose turn never began."""
        for thread_key in self.store.pending_thread_keys():
            source = source_for_key(thread_key)
            if source is not None and runner._delivery_adapter_for(source) is not None:
                self.ensure_watcher(runner, source, thread_key)
        for thread_key in self.store.queued_thread_keys():
            source = source_for_key(thread_key)
            if source is None or runner._delivery_adapter_for(source) is None:
                continue
            for stale in self.store.started_queued(thread_key):
                await self._send(
                    runner, source,
                    "A message queued before the restart may have been partly actioned, so I "
                    "did not run it again. Send it again if the answer never arrived.")
                self.store.settle_queued(
                    stale["id"], error="Host restarted during this queued message",
                    status="interrupted")
            await self.drain_next(runner, source, thread_key)
