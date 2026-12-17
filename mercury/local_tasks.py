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
import shlex
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from uuid import uuid4

from .control_room import ControlRoomClient, ControlRoomError

logger = logging.getLogger(__name__)
HOME = Path.home()
CONFIG_PATH = HOME / ".local/share/mercury/config.json"
DEFAULT_STATE_DB = HOME / ".local/share/mercury/mercury.sqlite3"
ACTIVE_STATES = ("STARTING_LOCAL_TASK", "LOCAL_TASK_ACTIVE", "FINALIZING_LOCAL_TASK")
TERMINAL_STATUS = ("completed", "cancelled", "blocked", "failed")
RESUME_QUESTION = "Resume from your verified checkpoint."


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
        "preset_id": os.environ.get("MERCURY_PRESET_ID") or data.get("preset_id"),
        "preset_name": os.environ.get("MERCURY_PRESET_NAME") or data.get("preset_name") or "Mercury · DeepSeek",
        "local_workspace_path": os.environ.get("MERCURY_LOCAL_WORKSPACE_PATH") or data.get("local_workspace_path")
        or str(HOME / ".local/share/mercury-local-workspace"),
        "local_workspace_id": os.environ.get("MERCURY_LOCAL_WORKSPACE_ID") or data.get("local_workspace_id") or "",
        "local_runtime_id": os.environ.get("MERCURY_LOCAL_RUNTIME_ID") or data.get("local_runtime_id") or "",
        "state_db": os.environ.get("MERCURY_STATE_DB") or str(DEFAULT_STATE_DB),
    }


class LocalStore:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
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
                    originating_conversation_id, authorization_reference, workspace_id, runtime_id):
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
                "originating_conversation_id,authorization_reference,workspace_id,runtime_id,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (task_id, thread_key, "STARTING_LOCAL_TASK", objective, agreed_scope, completion_criteria,
                 originating_conversation_id, authorization_reference, workspace_id, runtime_id, now, now),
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

    def update(self, task_id, **fields):
        allowed = {
            "state", "answer", "outcome", "verified_results", "outstanding_items", "final_status",
            "error", "checkpoint_turn_id", "checkpoint_state", "approval_request_id", "approval_detail",
            "approval_kind", "approval_notified", "awaiting_user", "cancel_requested",
            "completion_sent", "task_conversation_id", "session_id", "turn_id", "cursor", "finished_at",
            "runtime_id",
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

    def next_queued(self, thread_key):
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM local_task_queue WHERE thread_key=? AND processed=0 ORDER BY id LIMIT 1",
                (thread_key,),
            ).fetchone()
        return dict(row) if row else None

    def mark_queued(self, queue_id, error=None):
        with self.lock, self._db() as db:
            db.execute("UPDATE local_task_queue SET processed=1, error=? WHERE id=?", (error, queue_id))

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


def _upstream_key():
    value = os.environ.get("MERCURY_UPSTREAM_API_KEY", "")
    if value:
        return value
    try:
        for line in (HOME / ".hermes/.env").read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.strip().startswith("OPENROUTER_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def _fallback_upstream(messages, tools):
    key = _upstream_key()
    if not key:
        raise RuntimeError("No upstream API key is available for the local fallback runner.")
    base = os.environ.get("MERCURY_UPSTREAM_BASE", "https://openrouter.ai/api/v1").rstrip("/")
    model = (os.environ.get("MERCURY_FALLBACK_MODEL")
             or os.environ.get("MERCURY_UPSTREAM_MODEL")
             or "deepseek/deepseek-v4.1-flash-1214")
    payload = {"model": model, "messages": messages, "tools": tools, "tool_choice": "auto", "stream": False}
    request = urllib.request.Request(
        base + "/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json",
                 "User-Agent": "Mercury/0.1 local-fallback", "Authorization": f"Bearer {key}"},
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=90) as response:
        raw = response.read(8_000_001)
    if len(raw) > 8_000_000:
        raise RuntimeError("Fallback upstream response exceeded the limit.")
    return json.loads(raw.decode("utf-8"))


def _fallback_allowed_read(path, workspace):
    try:
        resolved = Path(path).expanduser().resolve(strict=True)
    except OSError:
        raise ValueError("That path is unavailable.")
    roots = [
        Path(workspace).resolve(),
        (HOME / ".local/share/mercury").resolve(),
        (HOME / ".local/share/control-room").resolve(),
        (HOME / "Control-Room").resolve(),
        (HOME / ".config/systemd/user").resolve(),
        (HOME / ".hermes/logs").resolve(),
    ]
    if not any(resolved == root or resolved.is_relative_to(root) for root in roots):
        raise ValueError("That path is outside the local maintenance read scope.")
    if not resolved.is_file() or resolved.is_symlink():
        raise ValueError("Choose a regular file in the maintenance scope.")
    return resolved


def _fallback_tool(name, arguments, workspace):
    try:
        if name == "read_file":
            path = _fallback_allowed_read(arguments.get("path", ""), workspace)
            text = path.read_text(encoding="utf-8", errors="replace")
            return text[:80_000] + ("\n[truncated]" if len(text) > 80_000 else "")
        if name == "list_dir":
            directory = Path(arguments.get("path", "")).expanduser().resolve(strict=True)
            if not any(directory == root or directory.is_relative_to(root) for root in [
                Path(workspace).resolve(), (HOME / ".local/share/mercury").resolve(),
                (HOME / "Control-Room").resolve(), (HOME / ".config/systemd/user").resolve(),
                (HOME / ".hermes/logs").resolve(),
            ]):
                raise ValueError("That directory is outside the local maintenance read scope.")
            entries = sorted(entry.name + ("/" if entry.is_dir() else "")
                             for entry in directory.iterdir())[:200]
            return "\n".join(entries)
        if name == "run_command":
            command = str(arguments.get("command", "")).strip()
            if any(token in command for token in (";", "|", "&", ">", "<", "`", "$(", "\n", "\\")):
                raise ValueError("Shell composition is not allowed in the fallback runner.")
            argv = shlex.split(command)
            if not argv:
                raise ValueError("Enter a command.")
            allowed_programs = {"systemctl", "journalctl", "ps", "ss", "df", "free"}
            if argv[0] not in allowed_programs:
                raise ValueError("Only read-only status/diagnostic commands are allowed in the fallback runner.")
            if argv[0] == "systemctl" and not (len(argv) >= 4 and argv[1] == "--user"
                                              and argv[2] in {"status", "is-active", "is-enabled", "list-units"}):
                raise ValueError("Only systemctl --user status/is-active/is-enabled is allowed.")
            result = subprocess.run(argv, shell=False, capture_output=True, text=True, timeout=15,
                                    cwd=workspace, stdin=subprocess.DEVNULL)
            output = (result.stdout + result.stderr)[:12_000]
            return f"exit={result.returncode}\n{output}"
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return f"error: {error}"
    return "error: unknown fallback tool"


FALLBACK_TOOLS = [
    {"type": "function", "function": {
        "name": "read_file", "description": "Read a local maintenance file inside the allowed read scope.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "list_dir", "description": "List a directory inside the local maintenance read scope.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "run_command", "description": "Run a read-only diagnostic command (systemctl --user status, journalctl, ps, ss, df, free).",
        "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}}},
]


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
    def __init__(self, config=None, client=None):
        self.config = config or load_config()
        self.store = LocalStore(self.config["state_db"])
        self.client = client or ControlRoomClient(self.config["personal_root"], port=self.config["personal_port"])
        self.watchers = {}
        self._mind_cache = {}

    def _mind(self):
        mind = self.client.personal_ai()
        if not mind:
            raise ControlRoomError(503, "The personal mind has not been created on the dedicated personal host.")
        return mind

    def _mind_id(self):
        return self._mind()["id"]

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
        if not self.config["local_workspace_id"] or not self.config["local_runtime_id"]:
            raise ValueError("The Mercury local workspace or local runtime is not configured.")
        workspace = Path(self.config["local_workspace_path"])
        if not workspace.is_dir() or workspace.is_symlink():
            raise ValueError("The Mercury local workspace is unavailable.")
        auth = request.get("authorization_reference") or (
            f"discord message {getattr(source, 'message_id', '') or ''} by {source.user_id} in {source.chat_id}")
        task = self.store.create_task(
            thread_key=thread_key, objective=objective, agreed_scope=scope,
            completion_criteria=criteria, originating_conversation_id=originating_conversation_id,
            authorization_reference=auth, workspace_id=self.config["local_workspace_id"],
            runtime_id=self.config["local_runtime_id"],
        )
        try:
            scope_id = self._mind_id()
        except ControlRoomError as error:
            scope_id = None
            if error.status not in (503, 404):
                raise
        if scope_id is not None:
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
            body = {
                "workspaceId": self.config["local_workspace_id"],
                "runtimeId": self.config["local_runtime_id"],
                "provider": "configured",
                "question": question,
                "rollover": True,
            }
            try:
                response = self.client.request("POST", self._native_path(scope_id, "start"), body, timeout=60)
            except ControlRoomError as error:
                if error.status not in (503, 404):
                    self.store.update(task["task_id"], state="CHAT", final_status="failed",
                                      error=str(error), outcome=f"Local task could not start: {error}",
                                      finished_at=_now(), completion_sent=1)
                    self.store.consume_request(request["id"], thread_key)
                    raise
                response = None
        else:
            response = None
        self.store.consume_request(request["id"], thread_key)
        if response is None:
            self.store.update(task["task_id"], state="LOCAL_TASK_ACTIVE",
                              runtime_id="local-fallback", session_id="local-fallback-" + task["task_id"])
            task = self.store.get_task(task["task_id"])
            self.ensure_watcher(runner, source, task["task_id"])
            return task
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
        task_record = self.store.get_task(task_id)
        coro = (self._watch_fallback(runner, source, task_id)
                if task_record and task_record.get("runtime_id") == "local-fallback"
                else self._watch(runner, source, task_id))
        task = asyncio.create_task(coro, name=f"mercury-local-task-{task_id[:8]}")
        self.watchers[task_id] = task
        task.add_done_callback(lambda _task: self.watchers.pop(task_id, None))
        return task

    def _run_fallback(self, task):
        workspace = self.config["local_workspace_path"]
        system = (
            "You are Hermes in Mercury's local maintenance fallback. The personal Control Room/"
            "Mycelium host is unavailable, so you cannot use Mycelium or Control Room workers. "
            "Work only within the agreed objective and scope in this message. You have read_file, "
            "list_dir and a read-only run_command diagnostic tool. Do not claim to restart services "
            "or change files. If you cannot complete safely, report a blocker. End with labelled "
            "lines: Outcome: ... / Verified: ... / Outstanding: ..."
        )
        user = (
            f"Objective: {task['objective']}\nAgreed scope: {task['agreed_scope']}\n"
            f"Completion criteria: {task['completion_criteria']}\n"
            f"Local workspace: {workspace}\n"
        )
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        answer = ""
        for _ in range(8):
            current = self.store.get_task(task["task_id"])
            if current is None or current.get("cancel_requested"):
                return "cancelled", "Local task cancelled by the user."
            response = _fallback_upstream(messages, FALLBACK_TOOLS)
            message = (response.get("choices") or [{}])[0].get("message") or {}
            calls = message.get("tool_calls") or []
            if not calls:
                answer = str(message.get("content") or "").strip()
                return "completed", answer or "The fallback runner returned no result."
            messages.append(message)
            for call in calls:
                function = call.get("function") or {}
                try:
                    arguments = json.loads(function.get("arguments") or "{}")
                except (ValueError, TypeError):
                    arguments = {}
                result = _fallback_tool(function.get("name"), arguments, workspace)
                messages.append({"role": "tool", "tool_call_id": call.get("id"),
                                 "content": result[:12_000]})
        return "failed", answer or "The fallback runner exceeded its tool-step limit."

    async def _watch_fallback(self, runner, source, task_id):
        task = self.store.get_task(task_id)
        if task is None or task["state"] != "LOCAL_TASK_ACTIVE":
            return
        try:
            status, answer = await asyncio.to_thread(self._run_fallback, task)
        except Exception as error:
            status, answer = "failed", f"Fallback runner failed: {error}"
        current = self.store.get_task(task_id)
        if current and current.get("cancel_requested"):
            status = "cancelled"
        report = _structured_report(answer)
        self.store.update(task_id, state="FINALIZING_LOCAL_TASK", final_status=status,
                          outcome=report.get("outcome") or answer,
                          verified_results=report.get("verified") or "",
                          outstanding_items=report.get("outstanding") or "")
        await self._finalize(runner, source, task_id)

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
                resume = {
                    "workspaceId": workspace,
                    "runtimeId": self.config["local_runtime_id"],
                    "provider": "configured",
                    "conversationId": current.get("task_conversation_id"),
                    "question": RESUME_QUESTION,
                    "rollover": True,
                    "resumeFrom": turn_id,
                }
                try:
                    started = await asyncio.to_thread(
                        self.client.request, "POST", self._native_path(scope, "start"), resume, timeout=60
                    )
                except ControlRoomError as error:
                    self.store.update(task["task_id"], error=f"Ripcord resume failed: {error}")
                    return False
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
                    body = {
                        "workspaceId": self.config["local_workspace_id"],
                        "runtimeId": self.config["local_runtime_id"],
                        "provider": "configured",
                        "conversationId": task.get("task_conversation_id"),
                        "question": "User steering for the active local task:\n\n" + pending_steer["text"],
                        "rollover": True,
                    }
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
        if task.get("runtime_id") == "local-fallback":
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
        if task.get("runtime_id") == "local-fallback":
            return "Ripcord is unavailable while the personal Control Room host is down."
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
        body = {
            "workspaceId": self.config["local_workspace_id"],
            "runtimeId": self.config["local_runtime_id"],
            "provider": "configured",
            "conversationId": task.get("task_conversation_id"),
            "question": text,
            "rollover": True,
        }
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
    async def _process_queue(self, runner, source, thread_key, thread_store):
        from .gateway import MercuryChat
        chat = MercuryChat()
        while True:
            queued = self.store.next_queued(thread_key)
            if queued is None:
                return
            try:
                files = json.loads(queued.get("files_json") or "[]")
                result = await asyncio.to_thread(
                    chat.send, thread_key, queued["text"], files,
                )
                reply = str(result.get("reply") or "")
                if result.get("memoryWarning") and reply:
                    reply += "\n\n*(Note: this exchange could not be saved to memory.)*"
                if not reply.strip():
                    reply = "I couldn't produce a reply to the queued message. Nothing was claimed as saved."
                await self._send(runner, source, reply)
                self.store.mark_queued(queued["id"])
            except (ControlRoomError, OSError, RuntimeError, ValueError) as error:
                self.store.mark_queued(queued["id"], error=str(error)[:2000])
                await self._send(runner, source,
                                 f"I couldn't answer the queued message; it was not saved: {error}")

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
        self.store.update(task_id, state="CHAT", finished_at=_now())
        await self._process_queue(runner, source, task["thread_key"], self.store)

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
                              outcome="The local fallback task was interrupted when the gateway restarted.",
                              error="Gateway restarted during a Control Room-down fallback task.")
            await self._finalize(runner, source, task["task_id"])
            return
        watcher = self.watchers.get(task["task_id"])
        if watcher is None or watcher.done():
            self.ensure_watcher(runner, source, task["task_id"])
