"""Small client for an existing Control Room host (no new server endpoints).

This talks only to the established loopback HTTP routes. Authentication uses the
existing browser-pairing HMAC contract by reading that host's private pairing
database read-only; credentials are never stored in this repository.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

PAIRING_APP_ID = 0x43525031
# The immutable per-turn view of a card the personal host resolves against. A
# worker card carries none: the worker host resolves its own registry, and the
# execution contract exists only for the personal host.
SNAPSHOT_FIELDS = ("id", "name", "endpoint", "model", "cli", "internet", "provider", "runtimeId")


def turn_core_fields(core):
    """The registry-execution fields a personal-scope turn body carries.

    The host resolves ``coreRegistry``/``coreDigest`` once and freezes
    ``coreSnapshot`` for the turn, so a rename or a later registry edit cannot
    change a running turn's execution. Empty for a worker card or no card.
    """
    if not core or core.get("registry") in (None, "worker"):
        return {}
    return {
        "coreRegistry": core.get("registry"),
        "coreDigest": core.get("digest"),
        "coreSnapshot": {field: core.get(field) for field in SNAPSHOT_FIELDS},
    }


class ControlRoomError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _pairing(data_root: Path):
    path = Path(data_root) / "browser-pairing.sqlite3"
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)
    try:
        if db.execute("PRAGMA application_id").fetchone()[0] != PAIRING_APP_ID:
            raise ControlRoomError(503, "The Control Room pairing file has an unexpected format.")
        row = db.execute("SELECT key, port FROM pairing WHERE id=1").fetchone()
    finally:
        db.close()
    if not row or not isinstance(row[0], bytes) or len(row[0]) != 32:
        raise ControlRoomError(503, "The Control Room pairing state is unavailable.")
    key, port = row
    host = "127.0.0.1" if port == 80 else f"127.0.0.1:{port}"
    session = hmac.digest(key, f"browser-session:{host}:".encode("ascii"), "sha256").hex()
    return host, port, f"control_room_session_{port}", session


class ControlRoomClient:
    def __init__(self, data_root: str | Path, *, port: int | None = None, timeout: int = 420):
        self.data_root = Path(data_root).expanduser()
        self._requested_port = port
        self.timeout = timeout

    def _connection(self):
        host, port, cookie_name, session = _pairing(self.data_root)
        if self._requested_port is not None and self._requested_port != port:
            raise ControlRoomError(503, "The configured Control Room port does not match its pairing state.")
        return host, port, cookie_name, session

    def request(self, method: str, path: str, body: dict | None = None, *, timeout: int | None = None):
        host, port, cookie_name, session = self._connection()
        conn = HTTPConnection("127.0.0.1", port, timeout=self.timeout if timeout is None else timeout)
        try:
            headers = {
                "Host": host,
                "Cookie": f"{cookie_name}={session}",
                "Accept": "application/json",
            }
            payload = None
            if body is not None:
                headers["Content-Type"] = "application/json"
                payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            conn.request(method, path, payload, headers)
            response = conn.getresponse()
            raw = response.read()
            status = response.status
            try:
                result = json.loads(raw.decode("utf-8")) if raw else {}
            except (ValueError, UnicodeError):
                result = {"error": "The Control Room returned an unreadable response."}
            if status not in (200, 201):
                message = result.get("error") if isinstance(result, dict) else None
                raise ControlRoomError(status, str(message or f"Control Room HTTP {status}"))
            return result
        except TimeoutError as error:
            # Distinct from an unreachable host: the host (or the provider behind it) did not answer
            # in time. Callers must be able to tell a timeout from a genuine outage.
            raise ControlRoomError(504, f"Control Room timed out: {error}") from None
        except (OSError, HTTPException) as error:
            raise ControlRoomError(503, f"Control Room is unavailable: {error}") from None
        finally:
            conn.close()

    # -- Established public routes ------------------------------------------------
    def personal_ai(self):
        return self.request("GET", "/api/personal-ai").get("mind")

    def presets(self):
        return self.request("GET", "/api/core-presets").get("presets", [])

    def registry_status(self):
        """The execution host's core-registry contract, or raise when it predates it.

        ``GET /api/core-registry`` advertises the trusted registry ids this host
        will resolve a turn's ``coreRegistry`` against. A host without the route
        answers 404; callers must treat that as "cannot execute registry cores",
        never as permission to fall back to a local card.
        """
        return self.request("GET", "/api/core-registry", timeout=5)

    def preset(self, preset_id: str):
        return self.request("GET", f"/api/core-presets/{preset_id}")

    def simple_chat(self, mind_id: str, preset_id: str, question: str, *,
                    conversation_id: str | None = None, files: list | None = None,
                    remember: bool = True, new_conversation: bool = False,
                    conversation_uid: str | None = None, core: dict | None = None):
        body = {
            "presetId": preset_id,
            "question": question,
            "remember": bool(remember),
            "requestId": str(uuid4()),
        }
        body.update(turn_core_fields(core))
        if new_conversation:
            body["conversationId"] = None
        elif conversation_uid:
            body["conversationId"] = conversation_uid
            body["conversationUid"] = conversation_uid
        elif conversation_id:
            body["conversationId"] = conversation_id
        if files:
            body["files"] = files
        return self.request("POST", f"/api/mycelia/{mind_id}/simple-chat", body)

    def simple_chat_thread(self, mind_id: str, preset_id: str, conversation_id: str):
        path = f"/api/mycelia/{mind_id}/simple-chat/{preset_id}?conversationId={conversation_id}"
        return self.request("GET", path)

    def conversation(self, mind_id: str, conversation_id: str, timeout: int = 30):
        return self.request("GET", f"/api/mycelia/{mind_id}/conversations/{conversation_id}",
                            timeout=timeout)

    def turn(self, mind_id: str, conversation_id: str, turn_id: str, timeout: int = 30):
        """One turn of a conversation, or None when the host has no record of it yet.

        The turn row is the host's own record of the exchange: its state, and the
        whole final answer the runtime captured before any presentation.
        """
        for turn in self.conversation(mind_id, conversation_id, timeout=timeout).get("turns") or []:
            if isinstance(turn, dict) and turn.get("id") == turn_id:
                return turn
        return None

    def lifecycle_events(self, mind_id: str, *, conversation=None, turn=None, after=None,
                         since=None, limit=None, order=None, timeout: int = 30):
        """One page of Control Room's lifecycle event log (GET only; the host owns recording).

        ``after`` is the exclusive sequence cursor, ``since`` an ISO lower bound and ``order``
        ``asc`` (the only order a cursor read uses here). Only the parameters the caller actually
        set are sent, so the host's own defaults stay the defaults.
        """
        params = {name: value for name, value in (
            ("conversation", conversation), ("turn", turn), ("after", after), ("since", since),
            ("limit", limit), ("order", order)) if value is not None}
        path = f"/api/mycelia/{mind_id}/lifecycle-events"
        if params:
            path += "?" + urlencode(params)
        return self.request("GET", path, timeout=timeout)

    def native_events(self, mind_id: str, session_id: str, after: int = 0, timeout: int = 30):
        """One page of a live native turn's own event log (GET only; the host owns recording).

        ``after`` is the exclusive cursor. Only a turn whose session is still live answers this;
        a session that no longer holds the turn refuses the read, and the caller must treat that
        as "no events" — never as evidence about the turn itself.
        """
        return self.request(
            "GET", f"/api/mycelia/{mind_id}/native/{session_id}/events?after={int(after)}",
            timeout=timeout)

    def native_decide(self, mind_id: str, session_id: str, request_id: str, decision: str, *,
                      approval: str | None = None, timeout: int = 30):
        """Answer one pending native approval request on the live turn that raised it.

        ``decision`` is ``approve`` or ``decline``; the host refuses a request that is no longer
        pending rather than answering it twice. ``approval`` names who answered: omit it for the
        operator's own authenticated decision — the host's ``"operator"`` default, which a host
        that predates the field still accepts, so an existing client is unchanged — or pass
        ``"auto"`` for the operator-scoped YOLO window acting on its own. The host refuses
        ``"auto"`` for any request it did not mark auto-approvable.
        """
        body = {"requestId": str(request_id), "decision": str(decision)}
        if approval is not None:
            body["approval"] = str(approval)
        return self.request(
            "POST", f"/api/mycelia/{mind_id}/native/{session_id}/decide", body, timeout=timeout)

    def memory_access_check(self, preset_id: str):
        return self.request("POST", "/api/memory-access/check", {"presetId": preset_id})

    def worker_memory(self, mind_id: str, query: str = "", *, limit: int = 6):
        from urllib.parse import quote
        return self.request(
            "GET",
            f"/api/mycelia/{mind_id}/memories?q={quote(query)}",
            timeout=60,
        )

    def worker_memories_route(self, mind_id: str, query: str = ""):
        return f"/api/mycelia/{mind_id}/memories?q={query}"
