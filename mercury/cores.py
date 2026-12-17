"""Control Room core-card directory and explicit Mercury core selections.

Control Room is the single source of truth for available cores. Mercury does not
keep a model/provider registry: it reads the active cards from the personal and
worker Control Room instances and stores only which card the operator explicitly
selected for each role (conversation, local agentic mode, worker delegation).

Changing a selected card never changes the personal Mycelium mind identity.
Conversation mappings are kept per (Discord thread, core card), so changing a
core neither mixes card conversations nor destroys the old conversation.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path

from .control_room import ControlRoomClient, ControlRoomError

HOME = Path.home()
DEFAULT_CONFIG = HOME / ".local/share/mercury/config.json"
DEFAULT_STATE_DB = HOME / ".local/share/mercury/mercury.sqlite3"
SCOPES = ("conversation", "local", "worker")
SCOPE_LABELS = {"conversation": "Conversation core", "local": "Local agentic core", "worker": "Worker core"}


def load_core_config(config=None):
    if config is not None:
        data = dict(config)
    else:
        data = {}
        try:
            data = json.loads(DEFAULT_CONFIG.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    return {
        "personal_root": os.environ.get("MERCURY_PERSONAL_ROOT") or data.get("personal_root")
        or str(HOME / ".local/share/mercury/mycelium"),
        "personal_port": int(os.environ.get("MERCURY_PERSONAL_PORT") or data.get("personal_port") or 8877),
        "worker_root": os.environ.get("MERCURY_WORKER_ROOT") or data.get("worker_root")
        or str(HOME / ".local/share/control-room/personal"),
        "worker_port": int(os.environ.get("MERCURY_WORKER_PORT") or data.get("worker_port") or 8765),
        "state_db": os.environ.get("MERCURY_STATE_DB") or data.get("state_db") or str(DEFAULT_STATE_DB),
    }


class CoreSelectionStore:
    def __init__(self, path=DEFAULT_STATE_DB):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        with self._connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS core_selections(
                scope TEXT PRIMARY KEY,
                core_id TEXT NOT NULL,
                core_name TEXT NOT NULL,
                host TEXT NOT NULL,
                updated REAL NOT NULL)""")

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=8)
        db.row_factory = sqlite3.Row
        return db

    def select(self, scope, card, host):
        with self.lock, self._connect() as db:
            db.execute(
                "INSERT INTO core_selections(scope,core_id,core_name,host,updated) VALUES(?,?,?,?,?) "
                "ON CONFLICT(scope) DO UPDATE SET core_id=excluded.core_id, core_name=excluded.core_name, "
                "host=excluded.host, updated=excluded.updated",
                (scope, str(card["id"]), str(card.get("name") or ""), host, time.time()),
            )

    def get(self, scope):
        with self._connect() as db:
            row = db.execute("SELECT * FROM core_selections WHERE scope=?", (scope,)).fetchone()
        return dict(row) if row else None

    def all(self):
        with self._connect() as db:
            rows = db.execute("SELECT * FROM core_selections").fetchall()
        return {row["scope"]: dict(row) for row in rows}


def _card_view(card):
    return {
        "id": card.get("id"), "name": card.get("name"),
        "model": card.get("model"), "provider": card.get("provider"),
        "endpoint": card.get("endpoint"), "cli": card.get("cli"),
        "runtimeId": card.get("runtimeId"), "internet": bool(card.get("internet")),
    }


def _tiny(value, limit=16):
    text = str(value or "")
    return text[:limit] + ("…" if len(text) > limit else "")


def card_line(card):
    details = []
    if card.get("model"):
        details.append(str(card["model"]))
    if card.get("provider"):
        details.append(str(card["provider"]))
    if card.get("cli"):
        details.append("cli=" + str(card["cli"]))
    return f"{card.get('name')} [{_tiny(card.get('id'))}]" + (" · " + " · ".join(details) if details else "")


class CoreDirectory:
    def __init__(self, config=None, *, personal=None, worker=None, store=None, timeout=15):
        self.config = load_core_config(config)
        self.personal = personal or ControlRoomClient(
            self.config["personal_root"], port=self.config["personal_port"], timeout=timeout,
        )
        self.worker = worker or ControlRoomClient(
            self.config["worker_root"], port=self.config["worker_port"], timeout=timeout,
        )
        self.store = store or CoreSelectionStore(self.config["state_db"])

    def _host(self, scope):
        if scope not in SCOPES:
            raise ControlRoomError(400, "Scope must be conversation, local, or worker.")
        return "worker" if scope == "worker" else "personal"

    def _client(self, scope):
        return self.worker if self._host(scope) == "worker" else self.personal

    def personal_runtimes(self):
        return self.personal.request("GET", "/api/ide-runtimes", timeout=15).get("runtimes", [])

    def _eligible(self, scope, card, runtimes=None):
        if scope == "conversation":
            return bool(card.get("endpoint") and card.get("model")
                        and card.get("provider") == "openai-compatible")
        if scope == "local":
            cli = card.get("cli")
            if not cli:
                return False
            if card.get("provider") not in ("configured", "openai-compatible"):
                return False
            if runtimes is not None:
                ids = {str(r.get("id")) for r in runtimes}
                if ids and str(cli) not in ids:
                    return False
            return True
        if scope == "worker":
            return bool(card.get("model") or card.get("runtimeId") or card.get("endpoint"))
        return False

    def cards(self, scope):
        self._host(scope)
        cards = self._client(scope).presets()
        runtimes = self.personal_runtimes() if scope == "local" else None
        return [dict(card) for card in cards if self._eligible(scope, card, runtimes)]

    def find(self, scope, key, *, cards=None):
        self._host(scope)
        key = str(key or "").strip()
        if not key:
            raise ControlRoomError(400, "Enter a core card name or id.")
        cards = self.cards(scope) if cards is None else cards
        folded = key.casefold()
        exact = [c for c in cards if folded in (str(c.get("id", "")).casefold(), str(c.get("name", "")).casefold())]
        found = exact or [c for c in cards if folded in str(c.get("name", "")).casefold()]
        if len(found) == 1:
            return found[0]
        if not found:
            raise ControlRoomError(400, f"Unknown {scope} core card: {key}. Use /cores or /core {scope} <name>.")
        names = ", ".join(str(c.get("name")) for c in found)
        raise ControlRoomError(400, f"Ambiguous {scope} core card '{key}': matches {names}. Use the full name or id.")

    def select(self, scope, key):
        self._host(scope)
        card = self.find(scope, key)
        self.store.select(scope, card, self._host(scope))
        return card

    def selected_record(self, scope):
        self._host(scope)
        return self.store.get(scope)

    def resolve_selected(self, scope, *, key=None):
        """Resolve an explicit per-call key, or the stored explicit selection.

        No automatic router or fallback to another card: missing, archived, or
        ambiguous selections raise a clear error for the operator to resolve.
        """
        self._host(scope)
        if key:
            return self.find(scope, key)
        record = self.store.get(scope)
        if record is None:
            raise ControlRoomError(
                400, f"No {scope} core selected. Use /cores to see available cards and /core {scope} <name>.")
        cards = self.cards(scope)
        match = next((c for c in cards if str(c.get("id")) == record["core_id"]), None)
        if match is None:
            raise ControlRoomError(
                400, f"The selected {scope} core '{record.get('core_name')}' is no longer available. "
                     f"Choose another with /core {scope} <name>.")
        return match

    def summary(self):
        out = {"scopes": {}, "personal_available": True, "worker_available": True,
               "personal_error": None, "worker_error": None}
        personal_cards = []
        personal_error = None
        try:
            personal_cards = [dict(c) for c in self.personal.presets()]
        except ControlRoomError as error:
            personal_error = str(error)
            out["personal_available"] = False
            out["personal_error"] = personal_error
        worker_cards = []
        worker_error = None
        try:
            worker_cards = [dict(c) for c in self.worker.presets()]
        except ControlRoomError as error:
            worker_error = str(error)
            out["worker_available"] = False
            out["worker_error"] = worker_error
        runtimes = None
        if not personal_error:
            try:
                runtimes = self.personal_runtimes()
            except ControlRoomError:
                runtimes = None
        selections = self.store.all()
        for scope in SCOPES:
            source_cards = worker_cards if scope == "worker" else personal_cards
            available = (not worker_error) if scope == "worker" else (not personal_error)
            eligible = [dict(c) for c in source_cards if self._eligible(scope, c, runtimes)]
            record = selections.get(scope)
            chosen = None
            valid = False
            if record:
                chosen = next((c for c in eligible if c.get("id") == record.get("core_id")), None)
                if chosen is None and record.get("core_name"):
                    chosen = {"id": record.get("core_id"), "name": record.get("core_name")}
                valid = any(c.get("id") == record.get("core_id") for c in eligible) if available else True
            out["scopes"][scope] = {
                "available": available, "cards": [_card_view(c) for c in eligible],
                "selected": {**_card_view(chosen), "id": chosen.get("id"), "name": chosen.get("name"),
                             "valid": valid} if chosen else None,
                "selected_id": record.get("core_id") if record else None,
            }
        return out


def format_cores(summary, max_chars=1900):
    lines = []
    personal_state = "available" if summary.get("personal_available") else f"unavailable ({summary.get('personal_error')})"
    worker_state = "available" if summary.get("worker_available") else f"unavailable ({summary.get('worker_error')})"
    lines.append(f"Personal Control Room: {personal_state}")
    for scope in ("conversation", "local"):
        info = summary["scopes"][scope]
        selected = info.get("selected")
        if selected:
            mark = "" if selected.get("valid") else " (not currently available — reselect)"
            lines.append(f"{SCOPE_LABELS[scope]}: {selected.get('name')}{mark}")
        else:
            lines.append(f"{SCOPE_LABELS[scope]}: none selected")
        for card in info.get("cards", []):
            prefix = "* " if selected and card.get("id") == selected.get("id") else "  - "
            lines.append(prefix + card_line(card))
        if not info.get("cards"):
            lines.append("  (no eligible cards on the personal host)")
    lines.append(f"Worker Control Room: {worker_state}")
    winfo = summary["scopes"]["worker"]
    selected = winfo.get("selected")
    lines.append(f"{SCOPE_LABELS['worker']}: " + (
        f"{selected.get('name')}" + ("" if selected.get("valid") else " (not currently available — reselect)")
        if selected else "none selected"))
    for card in winfo.get("cards", []):
        prefix = "* " if selected and card.get("id") == selected.get("id") else "  - "
        lines.append(prefix + card_line(card))
    if not winfo.get("cards"):
        lines.append("  (worker cards unavailable or none configured)")
    lines.append("Selections are explicit only: /core conversation|local|worker <name-or-id>. No automatic routing.")
    text = "\n".join(lines)
    if len(text) > max_chars:
        text = text[:max_chars - 20].rstrip() + "\n… (truncated)"
    return text
