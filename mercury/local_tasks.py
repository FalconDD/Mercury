"""Host-owned durable local-task state and Control Room native-runtime runner.

Mercury's ordinary chat is fresh-turn Control Room simple-chat. A local task is
an explicit exception: a validated request transitions the thread through
STARTING_LOCAL_TASK -> LOCAL_TASK_ACTIVE -> FINALIZING_LOCAL_TASK -> CHAT.
The personal Control Room native route owns execution, ripcord/rollover,
steering and its own Mycelium capture. This module owns the durable host state,
Discord message queue, on-demand status, cancellation and finalization.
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
from uuid import uuid4

from . import proxy
from .control_room import ControlRoomClient, ControlRoomError, turn_core_fields
from .cores import CoreDirectory

logger = logging.getLogger(__name__)
HOME = Path.home()
CONFIG_PATH = HOME / ".local/share/mercury/config.json"
DEFAULT_STATE_DB = HOME / ".local/share/mercury/mercury.sqlite3"
ACTIVE_STATES = ("STARTING_LOCAL_TASK", "LOCAL_TASK_ACTIVE", "FINALIZING_LOCAL_TASK")
TERMINAL_STATUS = ("completed", "cancelled", "blocked", "failed")
RESUME_QUESTION = "Resume from your verified checkpoint."
# Control Room's continuation ownership. A local task's continuation is Mercury's own ripcord
# resume, so Mercury declares itself the owner of every rollover it asks for; a Control Room that
# does not carry the field is never sent it.
CALLER_OWNER = "caller"


def _now():
    return time.time()


def load_config():
    data = {}
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    return {
        "personal_root": os.environ.get("MERCURY_PERSONAL_ROOT") or data.get("personal_root")
        or str(HOME / ".local/share/mercury/mycelium"),
        "personal_port": int(os.environ.get("MERCURY_PERSONAL_PORT") or data.get("personal_port") or 8877),
        "worker_root": os.environ.get("MERCURY_WORKER_ROOT") or data.get("worker_root")
        or str(HOME / ".local/share/control-room/personal"),
        "worker_port": int(os.environ.get("MERCURY_WORKER_PORT") or data.get("worker_port") or 8765),
        "local_workspace_path": os.environ.get("MERCURY_LOCAL_WORKSPACE_PATH") or data.get("local_workspace_path")
        or str(HOME / ".local/share/mercury-local-workspace"),
        "local_workspace_id": os.environ.get("MERCURY_LOCAL_WORKSPACE_ID") or data.get("local_workspace_id") or "",
        "state_db": os.environ.get("MERCURY_STATE_DB") or data.get("state_db") or str(DEFAULT_STATE_DB),
    }


class LocalStore:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self._inflight: set = set()  # queue rows this process claimed and has not settled
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""CREATE TABLE IF NOT EXISTS local_task_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                origin_question TEXT NOT NULL,
                objective TEXT NOT NULL,
                agreed_scope TEXT NOT NULL,
                completion_criteria TEXT NOT NULL,
                authorization_reference TEXT,
                created_at REAL NOT NULL,
                consumed INTEGER NOT NULL DEFAULT 0,
                thread_key TEXT
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS local_tasks (
                task_id TEXT PRIMARY KEY,
                thread_key TEXT NOT NULL,
                state TEXT NOT NULL,
                objective TEXT NOT NULL,
                agreed_scope TEXT NOT NULL,
                completion_criteria TEXT NOT NULL,
                originating_conversation_id TEXT,
                authorization_reference TEXT,
                workspace_id TEXT,
                runtime_id TEXT,
                core_id TEXT,
                core_snapshot TEXT,
                task_conversation_id TEXT,
                session_id TEXT,
                turn_id TEXT,
                cursor INTEGER NOT NULL DEFAULT 0,
                answer TEXT NOT NULL DEFAULT '',
                outcome TEXT,
                verified_results TEXT,
                outstanding_items TEXT,
                final_status TEXT,
                error TEXT,
                checkpoint_turn_id TEXT,
                checkpoint_state TEXT,
                approval_request_id TEXT,
                approval_detail TEXT,
                approval_kind TEXT,
                approval_notified INTEGER NOT NULL DEFAULT 0,
                awaiting_user INTEGER NOT NULL DEFAULT 0,
                cancel_requested INTEGER NOT NULL DEFAULT 0,
                completion_sent INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                finished_at REAL
            )""")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS local_tasks_one_active
                ON local_tasks(thread_key) WHERE state IN
                ('STARTING_LOCAL_TASK','LOCAL_TASK_ACTIVE','FINALIZING_LOCAL_TASK')""")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(local_tasks)")}
            for name, definition in (
                ("approval_request_id", "TEXT"), ("approval_detail", "TEXT"),
                ("approval_kind", "TEXT"), ("approval_notified", "INTEGER NOT NULL DEFAULT 0"),
                ("core_id", "TEXT"),
                # The exact registry execution fields the task started with, re-sent verbatim on
                # every rollover/resume: a registry edit mid-task must not change its execution.
                ("core_snapshot", "TEXT"),
            ):
                if name not in columns:
                    db.execute(f"ALTER TABLE local_tasks ADD COLUMN {name} {definition}")
            db.execute("""CREATE TABLE IF NOT EXISTS local_task_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                thread_key TEXT NOT NULL,
                text TEXT NOT NULL,
                files_json TEXT,
                message_id TEXT,
                user_id TEXT,
                created_at REAL NOT NULL,
                processed INTEGER NOT NULL DEFAULT 0,
                error TEXT
            )""")
            queue_columns = {row["name"] for row in db.execute("PRAGMA table_info(local_task_queue)")}
            for name, definition in (("status", "TEXT NOT NULL DEFAULT 'queued'"), ("started_at", "REAL")):
                if name not in queue_columns:
                    db.execute(f"ALTER TABLE local_task_queue ADD COLUMN {name} {definition}")
            db.execute("""CREATE TABLE IF NOT EXISTS local_task_steers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL,
                text TEXT NOT NULL,
                created_at REAL NOT NULL,
                delivered INTEGER NOT NULL DEFAULT 0
            )""")

    def _db(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def record_request(self, origin_question, objective, agreed_scope, completion_criteria,
                       authorization_reference=""):
        fields = [str(value or "").strip() for value in (origin_question, objective, agreed_scope, completion_criteria)]
        if not all(fields):
            raise ValueError("Local task request needs objective, agreed scope, completion criteria and the originating question.")
        with self.lock, self._db() as db:
            cur = db.execute(
                "INSERT INTO local_task_requests(origin_question,objective,agreed_scope,completion_criteria,"
                "authorization_reference,created_at) VALUES(?,?,?,?,?,?)",
                (*fields, str(authorization_reference or "")[:2000], _now()),
            )
        return cur.lastrowid

    def pending_request(self, question):
        with self.lock, self._db() as db:
            row = db.execute(
                "SELECT * FROM local_task_requests WHERE origin_question=? AND consumed=0 "
                "AND created_at >= ? ORDER BY id DESC LIMIT 1",
                (str(question or ""), _now() - 900),
            ).fetchone()
        return dict(row) if row else None

    def consume_request(self, request_id, thread_key):
        with self.lock, self._db() as db:
            db.execute("UPDATE local_task_requests SET consumed=1, thread_key=? WHERE id=?",
                       (thread_key, request_id))

    def create_task(self, *, thread_key, objective, agreed_scope, completion_criteria,
                    originating_conversation_id, authorization_reference, workspace_id, runtime_id,
                    core_id=None, core_snapshot=None):
        task_id = uuid4().hex
        now = _now()
        with self.lock, self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            active = db.execute(
                "SELECT task_id FROM local_tasks WHERE thread_key=? AND state IN (?,?,?) LIMIT 1",
                (thread_key, *ACTIVE_STATES),
            ).fetchone()
            if active:
                db.rollback()
                raise RuntimeError("An active local task already owns this conversation.")
            db.execute(
                "INSERT INTO local_tasks(task_id,thread_key,state,objective,agreed_scope,completion_criteria,"
                "originating_conversation_id,authorization_reference,workspace_id,runtime_id,core_id,"
                "core_snapshot,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (task_id, thread_key, "STARTING_LOCAL_TASK", objective, agreed_scope, completion_criteria,
                 originating_conversation_id, authorization_reference, workspace_id, runtime_id, core_id,
                 core_snapshot, now, now),
            )
        return self.get_task(task_id)

    def get_task(self, task_id):
        with self._db() as db:
            row = db.execute("SELECT * FROM local_tasks WHERE task_id=?", (str(task_id or ""),)).fetchone()
        return dict(row) if row else None

    def active_task(self, thread_key):
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM local_tasks WHERE thread_key=? AND state IN (?,?,?) ORDER BY created_at DESC LIMIT 1",
                (thread_key, *ACTIVE_STATES),
            ).fetchone()
        return dict(row) if row else None

    def list_active(self):
        with self._db() as db:
            rows = db.execute("SELECT * FROM local_tasks WHERE state IN (?,?,?)", ACTIVE_STATES).fetchall()
        return [dict(row) for row in rows]

    def recorded_turn(self):
        """A task turn Control Room can be asked about, newest first, or None.

        Used only to learn whether the personal Control Room carries the checkpoint continuation
        contract: a task that recorded both a conversation and a turn is one Control Room can be
        asked for by id, and its row answers whether the field exists on that host.
        """
        with self._db() as db:
            row = db.execute(
                "SELECT task_conversation_id, turn_id FROM local_tasks "
                "WHERE task_conversation_id IS NOT NULL AND task_conversation_id <> '' "
                "AND turn_id IS NOT NULL AND turn_id <> '' "
                "ORDER BY created_at DESC LIMIT 1").fetchone()
        return dict(row) if row else None

    def update(self, task_id, **fields):
        allowed = {
            "state", "answer", "outcome", "verified_results", "outstanding_items", "final_status",
            "error", "checkpoint_turn_id", "checkpoint_state", "approval_request_id", "approval_detail",
            "approval_kind", "approval_notified", "awaiting_user", "cancel_requested",
            "completion_sent", "task_conversation_id", "session_id", "turn_id", "cursor", "finished_at",
            "runtime_id", "core_id", "core_snapshot",
        }
        values = {key: value for key, value in fields.items() if key in allowed}
        if not values:
            return
        values["updated_at"] = _now()
        assignments = ", ".join(f"{key}=?" for key in values)
        with self.lock, self._db() as db:
            db.execute(f"UPDATE local_tasks SET {assignments} WHERE task_id=?", (*values.values(), task_id))

    def append_answer(self, task_id, text, cursor):
        with self.lock, self._db() as db:
            db.execute("UPDATE local_tasks SET answer=COALESCE(answer,'') || ?, cursor=?, updated_at=? WHERE task_id=?",
                       (text, cursor, _now(), task_id))

    def claim_completion(self, task_id):
        with self.lock, self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT completion_sent, state FROM local_tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is None or row["completion_sent"]:
                db.rollback()
                return False
            db.execute("UPDATE local_tasks SET completion_sent=1, state='FINALIZING_LOCAL_TASK', updated_at=? WHERE task_id=?",
                       (_now(), task_id))
        return True

    def enqueue(self, thread_key, text, files, message_id, user_id):
        with self.lock, self._db() as db:
            cur = db.execute(
                "INSERT INTO local_task_queue(thread_key,text,files_json,message_id,user_id,created_at) "
                "VALUES(?,?,?,?,?,?)",
                (thread_key, text, json.dumps(files or [], ensure_ascii=False), message_id, user_id, _now()),
            )
        return cur.lastrowid

    def start_inflight(self, thread_key, text, files, message_id, user_id):
        """Record a message that is about to start a turn, already claimed (``started``).

        A busy follow-up is recorded before it waits and claimed when its turn runs
        (:meth:`claim_queued`); the message that STARTS a turn used to leave no local trace, so a
        host that died inside it could not tell an interrupted turn from one that never ran. The row
        goes in ``started`` — never ``queued`` — so no claimer takes it for a run and this message
        can never be delivered twice; a restart reports it interrupted (:meth:`started_queued`)
        instead of re-running it.
        """
        with self.lock, self._db() as db:
            cur = db.execute(
                "INSERT INTO local_task_queue(thread_key,text,files_json,message_id,user_id,created_at,"
                "status,started_at) VALUES(?,?,?,?,?,?,'started',?)",
                (thread_key, text, json.dumps(files or [], ensure_ascii=False), message_id, user_id,
                 _now(), _now()),
            )
            self._inflight.add(cur.lastrowid)
        return cur.lastrowid

    def queued_head(self, thread_key):
        """The oldest message still queued for *thread_key* (read-only; the claim follows it)."""
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM local_task_queue WHERE thread_key=? AND status='queued' ORDER BY id LIMIT 1",
                (thread_key,),
            ).fetchone()
        return dict(row) if row else None

    def claim_queued(self, thread_key, queue_id=None):
        """Claim one queued message for *thread_key*: the named row, or the oldest.

        The write lock is held across the read and the claim, so two claimers — a conversation's
        next turn and the restart replay — can never both claim the same row. ``None`` means it was
        not claimable: another claimer took it, it was already settled, or it does not exist.
        """
        with self.lock, self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if queue_id is None:
                head = db.execute(
                    "SELECT id FROM local_task_queue WHERE thread_key=? AND status='queued' ORDER BY id LIMIT 1",
                    (thread_key,)).fetchone()
                queue_id = head["id"] if head else None
            if queue_id is None:
                db.rollback()
                return None
            claimed = db.execute(
                "UPDATE local_task_queue SET status='started', started_at=? "
                "WHERE id=? AND thread_key=? AND status='queued'",
                (_now(), queue_id, thread_key)).rowcount
            if claimed != 1:
                db.rollback()
                return None
            row = db.execute("SELECT * FROM local_task_queue WHERE id=?", (queue_id,)).fetchone()
            self._inflight.add(queue_id)
        return dict(row) if row else None

    def finish_queued(self, queue_id, error=None, status="done"):
        """Settle a claimed message. ``interrupted`` marks one the host died inside — reported,
        never re-run; a failed turn is settled too, so it is not retried forever."""
        with self.lock, self._db() as db:
            db.execute("UPDATE local_task_queue SET status=?, processed=1, error=? WHERE id=? AND status='started'",
                       (status, error, queue_id))
        self._inflight.discard(queue_id)

    def started_queued(self, thread_key):
        """Messages claimed by a process that then died: started, and not claimed by this one."""
        with self._db() as db:
            rows = db.execute("SELECT * FROM local_task_queue WHERE thread_key=? AND status='started' ORDER BY id",
                              (thread_key,)).fetchall()
        return [dict(row) for row in rows if row["id"] not in self._inflight]

    def queued_thread_keys(self):
        """Conversations still owed a queued turn (the restart replay reads this)."""
        with self._db() as db:
            rows = db.execute(
                "SELECT DISTINCT thread_key FROM local_task_queue WHERE processed=0 ORDER BY thread_key"
            ).fetchall()
        return [row["thread_key"] for row in rows]

    def queue_count(self, thread_key):
        with self._db() as db:
            row = db.execute("SELECT COUNT(*) FROM local_task_queue WHERE thread_key=? AND processed=0",
                             (thread_key,)).fetchone()
        return int(row[0]) if row else 0

    def add_steer(self, task_id, text):
        with self.lock, self._db() as db:
            cur = db.execute("INSERT INTO local_task_steers(task_id,text,created_at) VALUES(?,?,?)",
                             (task_id, text, _now()))
        return cur.lastrowid

    def next_steer(self, task_id):
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM local_task_steers WHERE task_id=? AND delivered=0 ORDER BY id LIMIT 1",
                (task_id,),
            ).fetchone()
        return dict(row) if row else None

    def mark_steer(self, steer_id):
        with self.lock, self._db() as db:
            db.execute("UPDATE local_task_steers SET delivered=1 WHERE id=?", (steer_id,))


def _checkpoint_question(answer):
    match = re.search(r"Waiting for your reply:\s*(.+)$", answer or "", re.DOTALL)
    return match.group(1).strip() if match else ""


def _structured_report(answer):
    text = str(answer or "").strip()
    fields = {}
    for label in ("Outcome", "Verified", "Outstanding"):
        match = re.search(
            rf"(?ims)^\s*{label}\s*:\s*(.*?)(?=^\s*(?:Outcome|Verified|Outstanding)\s*:|\Z)",
            text,
        )
        if match:
            value = match.group(1).strip()
            if value:
                fields[label.lower()] = value
    return fields


class MercuryTaskService:
    def __init__(self, config=None, client=None, cores=None):
        self.config = config or load_config()
        self.store = LocalStore(self.config["state_db"])
        self.client = client or ControlRoomClient(self.config["personal_root"], port=self.config["personal_port"])
        self.cores = cores or CoreDirectory(config=self.config, personal=self.client)
        self.watchers = {}
        self._mind_cache = {}

    def _mind(self):
        mind = self.client.personal_ai()
        if not mind:
            raise ControlRoomError(503, "The personal mind has not been created on the dedicated personal host.")
        return mind

    def _mind_id(self):
        return self._mind()["id"]

    def _local_core(self):
        """Resolve the explicitly selected local core card; no automatic fallback."""
        try:
            return self.cores.resolve_selected("local")
        except ControlRoomError as error:
            if error.status == 503:
                raise ControlRoomError(503, "Personal Control Room is unavailable; local agentic mode cannot start. Mercury chat is temporarily unavailable until the personal instance is restored. (" + str(error) + ")") from None
            raise ValueError(f"Local agentic mode needs an explicit local core selection: {error}")

    def _host_key(self):
        """The personal Control Room this service talks to, as the capability cache key."""
        return f"{self.config['personal_root']}:{self.config['personal_port']}"

    def _host_continuation(self):
        """Whether this host is known to carry the continuation contract: True/False/None.

        ``None`` is "not known right now" — no evidence yet, or a verdict old enough to re-check —
        and every caller then keeps the previous behaviour: no field this Mercury has not seen the
        host speak is ever sent to it.
        """
        known = proxy.DISPATCHES.host_capability(self._host_key())
        if known is None:
            return None
        supported, checked = known
        if supported or (time.time() - checked) < proxy.CONTINUATION_RETRY_AFTER:
            return supported
        return None

    def _learn_host_continuation(self):
        """Settle this host's verdict from one recorded turn row. Blocking: run it off the loop."""
        verdict = self._host_continuation()
        if verdict is not None:
            return verdict
        recorded = self.store.recorded_turn()
        if recorded is None:
            return None
        try:
            turn = self.client.turn(self._mind_id(), recorded["task_conversation_id"],
                                    recorded["turn_id"])
        except ControlRoomError:
            return None
        if turn is None:
            return None
        supported = proxy.carries_contract(turn)
        proxy.DISPATCHES.set_host_capability(self._host_key(), supported)
        return supported

    def _note_host_contract(self, response):
        """Positive evidence from a start or rollover response: the host reports continuationOwner.

        Only a Control Room that carries the continuation contract reports that key, and its absence
        is no evidence at all, so this only ever records a host as supporting it.
        """
        if not isinstance(response, dict) or "continuationOwner" not in response:
            return
        if self._host_continuation() is True:
            return
        proxy.DISPATCHES.set_host_capability(self._host_key(), True)

    def _native_start_body(self, task, question, *, conversation_id=None, rollover=True, resume_from=None):
        """One Control Room start body for a Mercury-managed local task.

        Mercury drives this task's own continuation — the ripcord resume below — so every request
        that asks for a rollover declares Mercury the continuation owner: the host never arms a
        competing continuation of its own for these turns. The owner travels only with a rollover
        or resumeFrom request (Control Room refuses an owner without one) and only to a host that
        has shown it knows the field.
        """
        route = {"workspaceId": self.config["local_workspace_id"]}
        if task.get("core_id"):
            route["presetId"] = task["core_id"]
        elif task.get("runtime_id") and task.get("runtime_id") != "local-fallback":
            route.update({"runtimeId": task["runtime_id"], "provider": "configured"})
        else:
            raise ValueError("The local task has no recorded core.")
        body = {**route, "question": question, "rollover": bool(rollover)}
        stored = task.get("core_snapshot")
        if stored:
            try:
                fields = json.loads(stored)
            except ValueError:
                raise ValueError("The local task's recorded core snapshot is unreadable; reselect the local core.")
            if not isinstance(fields, dict):
                raise ValueError("The local task's recorded core snapshot is unreadable; reselect the local core.")
            body.update(fields)
        if conversation_id:
            body["conversationId"] = conversation_id
        if resume_from:
            body["resumeFrom"] = resume_from
        if (body["rollover"] or resume_from) and self._host_continuation() is True:
            body["continuationOwner"] = CALLER_OWNER
        return body

    def _native_path(self, scope, suffix=""):
        return f"/api/mycelia/{scope}/native/{suffix}"

    # -- request and transition from chat ---------------------------------------
    def record_request(self, origin_question, objective, agreed_scope, completion_criteria,
                       authorization_reference=""):
        return self.store.record_request(origin_question, objective, agreed_scope, completion_criteria,
                                         authorization_reference)

    def start_requested_task(self, runner, source, thread_key, request, originating_conversation_id):
        objective = request["objective"].strip()
        scope = request["agreed_scope"].strip()
        criteria = request["completion_criteria"].strip()
        if not objective or not scope or not criteria:
            raise ValueError("Local task request is incomplete.")
        if not self.config["local_workspace_id"]:
            raise ValueError("The Mercury local workspace is not configured.")
        workspace = Path(self.config["local_workspace_path"])
        if not workspace.is_dir() or workspace.is_symlink():
            raise ValueError("The Mercury local workspace is unavailable.")
        card = self._local_core()
        scope_id = self._mind_id()
        core_fields = turn_core_fields(card)
        auth = request.get("authorization_reference") or (
            f"discord message {getattr(source, 'message_id', '') or ''} by {source.user_id} in {source.chat_id}")
        task = self.store.create_task(
            thread_key=thread_key, objective=objective, agreed_scope=scope,
            completion_criteria=criteria, originating_conversation_id=originating_conversation_id,
            authorization_reference=auth, workspace_id=self.config["local_workspace_id"],
            runtime_id=card.get("runtimeId") or card.get("cli") or "", core_id=card["id"],
            core_snapshot=json.dumps(core_fields, ensure_ascii=False, sort_keys=True) if core_fields else None,
        )
        question = (
            "[Mercury local maintenance task]\n"
            f"Objective: {objective}\n"
            f"Agreed scope: {scope}\n"
            f"Completion criteria: {criteria}\n"
            f"Authorization reference: {auth}\n\n"
            "This is a deliberate local agentic task in Mercury's disposable local workspace. "
            "The granted workspace is mounted at /workspace and is your working directory. "
            "Work only within the agreed scope and do not expand permissions or objective. "
            "Use the ripcord tool if you need a verified handoff to fresh context. "
            "End your final reply with labelled lines exactly: "
            "Outcome: ... / Verified: ... / Outstanding: ... (write none if nothing remains)."
        )
        if self._host_continuation() is None:
            self._learn_host_continuation()
        body = self._native_start_body(task, question)
        try:
            response = self.client.request("POST", self._native_path(scope_id, "start"), body, timeout=60)
        except ControlRoomError as error:
            self.store.update(task["task_id"], state="CHAT", final_status="failed",
                              error=str(error), outcome=f"Local task could not start: {error}",
                              finished_at=_now(), completion_sent=1)
            self.store.consume_request(request["id"], thread_key)
            raise
        self._note_host_contract(response)
        self.store.consume_request(request["id"], thread_key)
        self.store.update(
            task["task_id"], state="LOCAL_TASK_ACTIVE",
            task_conversation_id=response.get("conversationId"),
            session_id=response.get("sessionId"), turn_id=response.get("turnId"),
        )
        task = self.store.get_task(task["task_id"])
        self.ensure_watcher(runner, source, task["task_id"])
        return task

    # -- event handling / watcher ------------------------------------------------
    def ensure_watcher(self, runner, source, task_id):
        current = self.watchers.get(task_id)
        if current is not None and not current.done():
            return current
        task = asyncio.create_task(self._watch(runner, source, task_id),
                                   name=f"mercury-local-task-{task_id[:8]}")
        self.watchers[task_id] = task
        task.add_done_callback(lambda _task: self.watchers.pop(task_id, None))
        return task

    async def _send(self, runner, source, text):
        if not text:
            return
        adapter = runner._delivery_adapter_for(source)
        if adapter is None:
            return
        try:
            await adapter.send(source.chat_id, text)
        except Exception:
            logger.exception("Mercury local task notification delivery failed")

    def _apply_events(self, task, events, cursor):
        task_id = task["task_id"]
        answer_addition = []
        state = {
            "cursor": cursor,
        }
        for event in events:
            event_type = event.get("type")
            if event_type == "message":
                answer_addition.append(str(event.get("text") or ""))
                state["cursor"] = max(state["cursor"], int(event.get("cursor") or 0))
            elif event_type == "error":
                self.store.update(task_id, error=str(event.get("message") or "")[:2000])
            elif event_type == "approval":
                state["approval_request_id"] = str(event.get("requestId") or "")
                state["approval_detail"] = str(event.get("detail") or "")[:4000]
                state["approval_kind"] = str(event.get("kind") or "")[:200]
                state["approval_notified"] = 0
            elif event_type == "rollover":
                stage = event.get("stage")
                state["checkpoint_state"] = stage
                if stage in ("checkpoint", "awaiting_user"):
                    state["checkpoint_turn_id"] = event.get("turnId") or task["turn_id"]
                    if stage == "awaiting_user":
                        state["awaiting_user"] = 1
                elif stage == "requested":
                    state["checkpoint_state"] = "requested"
            if int(event.get("cursor") or 0) > state["cursor"]:
                state["cursor"] = int(event.get("cursor") or 0)
        if answer_addition:
            self.store.append_answer(task_id, "".join(answer_addition), state["cursor"])
            state.pop("cursor", None)
        self.store.update(task_id, **state)
        return state

    async def _maybe_rollover(self, runner, source, task):
        turn_id = task.get("checkpoint_turn_id")
        if not turn_id:
            return False
        scope = self._mind_id()
        workspace = self.config["local_workspace_id"]
        for attempt in range(30):
            current = self.store.get_task(task["task_id"])
            if current is None or current.get("cancel_requested"):
                return False
            try:
                result = await asyncio.to_thread(
                    self.client.request, "POST", self._native_path(scope, f"{turn_id}/rollover"),
                    {"workspaceId": workspace}, timeout=30,
                )
            except ControlRoomError as error:
                if attempt < 3:
                    await asyncio.sleep(1)
                    continue
                self.store.update(task["task_id"], error=f"Ripcord verification failed: {error}")
                return False
            if result.get("ready") is True:
                self._note_host_contract(result)
                if self._host_continuation() is None:
                    await asyncio.to_thread(self._learn_host_continuation)
                try:
                    resume = self._native_start_body(
                        current, RESUME_QUESTION,
                        conversation_id=current.get("task_conversation_id"),
                        rollover=True, resume_from=turn_id,
                    )
                except ValueError as error:
                    self.store.update(task["task_id"], error=f"Ripcord resume failed: {error}")
                    return False
                try:
                    started = await asyncio.to_thread(
                        self.client.request, "POST", self._native_path(scope, "start"), resume, timeout=60
                    )
                except ControlRoomError as error:
                    self.store.update(task["task_id"], error=f"Ripcord resume failed: {error}")
                    return False
                self._note_host_contract(started)
                self.store.update(
                    task["task_id"], session_id=started.get("sessionId"), turn_id=started.get("turnId"),
                    cursor=0, answer="", checkpoint_turn_id=None, checkpoint_state="resumed",
                    awaiting_user=0, error=None,
                )
                await self._send(runner, source, "Ripcord checkpoint verified. Resumed the same local task in a fresh context.")
                return True
            if result.get("ready") is False:
                await asyncio.sleep(1)
                continue
            self.store.update(task["task_id"], error="Ripcord checkpoint verification returned an invalid response.")
            return False
        self.store.update(task["task_id"], error="Ripcord checkpoint was not sealed before verification timeout.")
        return False

    async def _maybe_decide(self, runner, source, task):
        request_id = task.get("approval_request_id")
        if not request_id:
            return False
        detail = str(task.get("approval_detail") or "")
        safe_internal = detail.startswith("python3 /runtime/ripcord.py")
        if safe_internal:
            try:
                await asyncio.to_thread(
                    self.client.request, "POST", self._native_path(self._mind_id(), f"{task['session_id']}/decide"),
                    {"requestId": request_id, "decision": "approve"}, timeout=30,
                )
            except ControlRoomError as error:
                self.store.update(task["task_id"], error=f"Could not approve internal ripcord step: {error}")
                return False
            self.store.update(task["task_id"], approval_request_id=None, approval_detail=None,
                              approval_kind=None, approval_notified=0)
            return True
        if not task.get("approval_notified"):
            self.store.update(task["task_id"], approval_notified=1)
            await self._send(runner, source,
                             "Local task needs approval for: " + (detail or "an agent tool") +
                             "\nUse /approve or /deny.")
        return False

    async def _watch(self, runner, source, task_id):
        while True:
            task = self.store.get_task(task_id)
            if task is None:
                return
            if task["state"] == "FINALIZING_LOCAL_TASK":
                await self._finalize(runner, source, task_id)
                return
            if task["state"] not in ("STARTING_LOCAL_TASK", "LOCAL_TASK_ACTIVE"):
                return
            if task.get("awaiting_user"):
                return
            scope = self._mind_id()
            try:
                result = await asyncio.to_thread(
                    self.client.request, "GET",
                    self._native_path(scope, f"{task['session_id']}/events?after={int(task.get('cursor') or 0)}"),
                    None, timeout=30,
                )
            except ControlRoomError as error:
                self.store.update(task_id, state="FINALIZING_LOCAL_TASK", final_status="failed",
                                  error=f"Local task interrupted: {error}",
                                  outcome=f"Local task interrupted before completion: {error}")
                await self._finalize(runner, source, task_id)
                return
            events = result.get("events") or []
            cursor = int(result.get("cursor") or task.get("cursor") or 0)
            self._apply_events(task, events, cursor)
            task = self.store.get_task(task_id)
            if task is None:
                return
            if task.get("awaiting_user"):
                question = _checkpoint_question(task.get("answer") or "")
                await self._send(runner, source,
                                 "Local task checkpoint is waiting for your reply.\n\n" + question)
                return
            if task.get("checkpoint_turn_id"):
                resumed = await self._maybe_rollover(runner, source, task)
                if resumed:
                    continue
                task = self.store.get_task(task_id)
                if task and task.get("error"):
                    # Leave the task observable and recoverable; the error is
                    # surfaced on status and the user can cancel or retry.
                    await self._send(runner, source,
                                     "Local task checkpoint needs attention: " + task["error"])
                    return
            if task.get("approval_request_id"):
                decided = await self._maybe_decide(runner, source, task)
                if decided:
                    continue
                task = self.store.get_task(task_id)
            status = result.get("status")
            if status in ("completed", "failed", "cancelled"):
                final_status = {"completed": "completed", "cancelled": "cancelled", "failed": "failed"}[status]
                if task.get("cancel_requested"):
                    final_status = "cancelled"
                pending_steer = self.store.next_steer(task_id)
                if pending_steer is not None and final_status == "completed":
                    try:
                        body = self._native_start_body(
                            task, "User steering for the active local task:\n\n" + pending_steer["text"],
                            conversation_id=task.get("task_conversation_id"), rollover=True,
                        )
                    except ValueError as error:
                        self.store.update(task_id, state="FINALIZING_LOCAL_TASK", final_status="blocked",
                                          error=f"Could not deliver queued steering: {error}",
                                          outcome=task.get("answer") or "")
                        await self._finalize(runner, source, task_id)
                        return
                    try:
                        started = await asyncio.to_thread(
                            self.client.request, "POST", self._native_path(scope, "start"), body, timeout=60
                        )
                    except ControlRoomError as error:
                        self.store.update(task_id, state="FINALIZING_LOCAL_TASK", final_status="blocked",
                                          error=f"Could not deliver queued steering: {error}",
                                          outcome=task.get("answer") or "")
                        await self._finalize(runner, source, task_id)
                        return
                    self.store.mark_steer(pending_steer["id"])
                    self.store.update(task_id, session_id=started.get("sessionId"),
                                      turn_id=started.get("turnId"), cursor=0, answer="",
                                      checkpoint_turn_id=None, checkpoint_state=None, error=None)
                    await self._send(runner, source, "Applied queued steering as the next local-task step.")
                    continue
                report = _structured_report(task.get("answer") or "")
                outcome = report.get("outcome") or task.get("outcome") or task.get("answer") or ""
                self.store.update(task_id, state="FINALIZING_LOCAL_TASK",
                                  final_status=final_status, outcome=outcome,
                                  verified_results=report.get("verified") or task.get("verified_results") or "",
                                  outstanding_items=report.get("outstanding") or task.get("outstanding_items") or "")
                await self._finalize(runner, source, task_id)
                return
            await asyncio.sleep(1.5)

    # -- on-demand commands ------------------------------------------------------
    async def refresh(self, runner, source, task):
        if task["state"] != "LOCAL_TASK_ACTIVE" or task.get("awaiting_user") or not task.get("session_id"):
            return task
        scope = self._mind_id()
        try:
            result = await asyncio.to_thread(
                self.client.request, "GET",
                self._native_path(scope, f"{task['session_id']}/events?after={int(task.get('cursor') or 0)}"),
                None, timeout=30,
            )
        except ControlRoomError:
            return task
        events = result.get("events") or []
        cursor = int(result.get("cursor") or task.get("cursor") or 0)
        self._apply_events(task, events, cursor)
        task = self.store.get_task(task["task_id"])
        if task and task.get("checkpoint_turn_id") and result.get("status") in ("completed", "failed", "cancelled"):
            resumed = await self._maybe_rollover(runner, source, task)
            if resumed:
                return self.store.get_task(task["task_id"])
            task = self.store.get_task(task["task_id"])
        if task and result.get("status") in ("completed", "failed", "cancelled") and not task.get("checkpoint_turn_id"):
            final_status = {"completed": "completed", "cancelled": "cancelled", "failed": "failed"}[
                result.get("status")]
            if task.get("cancel_requested"):
                final_status = "cancelled"
            report = _structured_report(task.get("answer") or "")
            self.store.update(task["task_id"], state="FINALIZING_LOCAL_TASK",
                              final_status=final_status,
                              outcome=report.get("outcome") or task.get("answer") or "",
                              verified_results=report.get("verified") or "",
                              outstanding_items=report.get("outstanding") or "")
            await self._finalize(runner, source, task["task_id"])
            return self.store.get_task(task["task_id"])
        if task and task["state"] == "LOCAL_TASK_ACTIVE":
            self.ensure_watcher(runner, source, task["task_id"])
        return task

    async def status_text(self, runner, source, thread_key):
        task = self.store.active_task(thread_key)
        if task is None:
            return "Chat mode — no active local task."
        task = await self.refresh(runner, source, task)
        state = task.get("state")
        if state == "CHAT":
            return f"Local task finished ({task.get('final_status')}). Back in chat."
        lines = [
            f"Local task: {state.replace('_', ' ').lower()}",
            f"Objective: {task.get('objective')}",
            f"Agreed scope: {task.get('agreed_scope')}",
        ]
        if task.get("checkpoint_state"):
            lines.append(f"Checkpoint: {task.get('checkpoint_state')}")
        if task.get("approval_request_id"):
            lines.append(f"Approval pending: {task.get('approval_detail') or 'agent tool'}")
        if task.get("awaiting_user"):
            lines.append("Waiting for your reply to the checkpoint.")
        if task.get("cancel_requested"):
            lines.append("Cancellation requested.")
        if task.get("error"):
            lines.append(f"Attention: {task.get('error')}")
        queued = self.store.queue_count(thread_key)
        if queued:
            lines.append(f"Queued chat messages: {queued}")
        if task.get("answer"):
            lines.append("Latest: " + task["answer"][-800:])
        return "\n".join(lines)

    async def steer(self, runner, source, thread_key, message):
        task = self.store.active_task(thread_key)
        if task is None:
            return "No active local task to steer."
        if task.get("awaiting_user"):
            return "The local task is waiting for your reply to its checkpoint; send a normal message to continue."
        if task["state"] != "LOCAL_TASK_ACTIVE" or not task.get("session_id"):
            return "The local task is not running."
        try:
            await asyncio.to_thread(
                self.client.request, "POST", self._native_path(self._mind_id(), f"{task['session_id']}/steer"),
                {"message": message}, timeout=30,
            )
        except ControlRoomError as error:
            if "does not support mid-turn steering" in str(error):
                self.store.add_steer(task["task_id"], message)
                return "This runtime does not support mid-turn steering; I queued that instruction for the next local-task step."
            return f"Could not steer the local task: {error}"
        return "Steer sent to the active local task."

    async def decide(self, runner, source, thread_key, decision):
        task = self.store.active_task(thread_key)
        if task is None:
            return "No active local task."
        request_id = task.get("approval_request_id")
        if not request_id or not task.get("session_id"):
            return "No approval is pending for the local task."
        try:
            await asyncio.to_thread(
                self.client.request, "POST", self._native_path(self._mind_id(), f"{task['session_id']}/decide"),
                {"requestId": request_id, "decision": decision}, timeout=30,
            )
        except ControlRoomError as error:
            return f"Could not {decision} the local task approval: {error}"
        self.store.update(task["task_id"], approval_request_id=None, approval_detail=None,
                          approval_kind=None, approval_notified=0)
        self.ensure_watcher(runner, source, task["task_id"])
        return f"Local task approval {decision}d."

    async def ripcord(self, runner, source, thread_key):
        task = self.store.active_task(thread_key)
        if task is None:
            return "No active local task."
        if task.get("awaiting_user"):
            return "The local task is already waiting at a checkpoint."
        if task["state"] != "LOCAL_TASK_ACTIVE" or not task.get("session_id"):
            return "The local task is not running."
        try:
            await asyncio.to_thread(
                self.client.request, "POST", self._native_path(self._mind_id(), f"{task['session_id']}/ripcord"),
                {}, timeout=30,
            )
        except ControlRoomError as error:
            return f"Could not request ripcord: {error}"
        return "Ripcord requested for the active local task."

    async def cancel(self, runner, source, thread_key):
        task = self.store.active_task(thread_key)
        if task is None:
            return "No active local task to cancel."
        if task["state"] == "FINALIZING_LOCAL_TASK":
            return "The local task is already finishing."
        if task.get("awaiting_user"):
            self.store.update(task["task_id"], state="FINALIZING_LOCAL_TASK",
                              final_status="cancelled", outcome="Local task cancelled by the user.",
                              cancel_requested=1)
            await self._finalize(runner, source, task["task_id"])
            return "Local task cancelled. Returning to chat."
        if not task.get("session_id"):
            self.store.update(task["task_id"], state="FINALIZING_LOCAL_TASK",
                              final_status="cancelled", outcome="Local task cancelled by the user.",
                              cancel_requested=1)
            await self._finalize(runner, source, task["task_id"])
            return "Local task cancelled. Returning to chat."
        self.store.update(task["task_id"], cancel_requested=1)
        try:
            await asyncio.to_thread(
                self.client.request, "POST", self._native_path(self._mind_id(), f"{task['session_id']}/cancel"),
                {}, timeout=30,
            )
        except ControlRoomError as error:
            self.store.update(task["task_id"], error=str(error))
            return "Cancellation requested; the runtime reported: " + str(error)
        self.ensure_watcher(runner, source, task["task_id"])
        return "Cancelling the active local task. I'll return to chat when it stops."

    async def resume_after_user(self, runner, source, thread_key, text):
        task = self.store.active_task(thread_key)
        if task is None or not task.get("awaiting_user"):
            return None
        scope = self._mind_id()
        try:
            body = self._native_start_body(task, text,
                                           conversation_id=task.get("task_conversation_id"),
                                           rollover=True)
        except ValueError as error:
            return f"Could not resume the local task: {error}"
        try:
            started = await asyncio.to_thread(
                self.client.request, "POST", self._native_path(scope, "start"), body, timeout=60
            )
        except ControlRoomError as error:
            self.store.update(task["task_id"], error=f"Could not resume local task: {error}")
            return f"Could not resume the local task: {error}"
        self.store.update(task["task_id"], session_id=started.get("sessionId"), turn_id=started.get("turnId"),
                          cursor=0, answer="", awaiting_user=0, checkpoint_turn_id=None,
                          checkpoint_state=None, error=None)
        self.ensure_watcher(runner, source, task["task_id"])
        return "Continuing the local task with your reply."

    # -- finalization and return to chat ----------------------------------------
    async def recover_queued(self, runner, source, thread_key):
        """Run what the durable queue still holds for this conversation, oldest first.

        A message the host died inside (claimed, never settled) is reported and retired rather than
        re-run — it may have been partly actioned. Every message that never started runs, exactly
        once: each row is claimed atomically before its turn, so a second pass finds nothing.
        """
        from .gateway import MercuryChat
        chat = MercuryChat()
        for stale in self.store.started_queued(thread_key):
            await self._send(runner, source,
                             "A message queued before the restart may have been partly actioned, so I "
                             "did not run it again. Send it again if the answer never arrived.")
            self.store.finish_queued(stale["id"], error="Host restarted during this queued message",
                                     status="interrupted")
        while True:
            queued = self.store.claim_queued(thread_key)
            if queued is None:
                return
            await self._run_queued(runner, source, chat, queued)

    async def _run_queued(self, runner, source, chat, queued):
        try:
            files = json.loads(queued.get("files_json") or "[]")
            result = await asyncio.to_thread(chat.send, queued["thread_key"], queued["text"], files)
            reply = str(result.get("reply") or "")
            if result.get("memoryWarning") and reply:
                reply += "\n\n*(Note: this exchange could not be saved to memory.)*"
            if not reply.strip():
                reply = "I couldn't produce a reply to the queued message. Nothing was claimed as saved."
            await self._send(runner, source, reply)
        except (ControlRoomError, OSError, RuntimeError, ValueError) as error:
            await self._send(runner, source,
                             f"I couldn't answer the queued message; it was not saved: {error}")
            self.store.finish_queued(queued["id"], error=str(error)[:2000], status="failed")
            return
        self.store.finish_queued(queued["id"])

    async def _finalize(self, runner, source, task_id):
        task = self.store.get_task(task_id)
        if task is None:
            return
        if not self.store.claim_completion(task_id):
            # Another finalizer already sent completion. Still make sure a
            # persisted FINALIZING state returns to CHAT without a second notice.
            if task.get("state") == "FINALIZING_LOCAL_TASK":
                self.store.update(task_id, state="CHAT", finished_at=_now())
            return
        task = self.store.get_task(task_id) or task
        status = task.get("final_status") or "completed"
        label = {"completed": "Local task completed.", "cancelled": "Local task cancelled.",
                 "blocked": "Local task blocked.", "failed": "Local task failed."}.get(status, "Local task finished.")
        lines = [label, f"Objective: {task.get('objective')}"]
        if task.get("outcome"):
            lines.append("Outcome: " + task["outcome"].strip()[:6000])
        if task.get("verified_results"):
            lines.append("Verified: " + task["verified_results"][:2000])
        if task.get("outstanding_items"):
            lines.append("Outstanding: " + task["outstanding_items"][:2000])
        if task.get("error"):
            lines.append("Error: " + task["error"][:2000])
        lines.append("Returned to chat.")
        await self._send(runner, source, "\n\n".join(lines))
        updates = {"state": "CHAT", "finished_at": _now()}
        if status == "cancelled":
            # A cancelled task is terminal: no decision is pending and no checkpoint will be
            # continued, so none of that state may outlive it in the row a restart reads.
            updates.update(
                approval_request_id=None, approval_detail=None, approval_kind=None,
                approval_notified=0, awaiting_user=0,
                checkpoint_turn_id=None, checkpoint_state=None)
        self.store.update(task_id, **updates)
        await self.recover_queued(runner, source, task["thread_key"])

    async def recover(self, runner, source, thread_key):
        task = self.store.active_task(thread_key)
        if task is None:
            return
        if task["state"] == "STARTING_LOCAL_TASK":
            self.store.update(task["task_id"], state="FINALIZING_LOCAL_TASK", final_status="blocked",
                              outcome="Local task was interrupted during the start transition.",
                              error="Host restarted before the runtime started.", finished_at=_now())
            await self._finalize(runner, source, task["task_id"])
            return
        if task["state"] == "FINALIZING_LOCAL_TASK":
            await self._finalize(runner, source, task["task_id"])
            return
        if task.get("awaiting_user"):
            return
        if task.get("runtime_id") == "local-fallback":
            watcher = self.watchers.get(task["task_id"])
            if watcher is not None and not watcher.done():
                return
            self.store.update(task["task_id"], state="FINALIZING_LOCAL_TASK", final_status="failed",
                              outcome="The obsolete Control Room-down fallback task was interrupted.",
                              error="Personal Control Room is a hard dependency; fallback mode is not run.")
            await self._finalize(runner, source, task["task_id"])
            return
        watcher = self.watchers.get(task["task_id"])
        if watcher is None or watcher.done():
            self.ensure_watcher(runner, source, task["task_id"])
