"""Vesta's workshop note: the host read, its tolerance, its cache, the turn's prompt.

Every case drives a fake loopback Control Room over real HTTP through the real
``ControlRoomClient`` with a synthetic pairing store: the strict v1 payload, an
absent route, malformed bodies, a misconfigured binding and an unreachable host
must all yield no note, and a note that is found must reach the turn's system
prompt beside ``MERCURY_PROMPT``.
"""

from contextlib import closing
import json
import os
import socket
import sqlite3
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mercury import proxy, workshop
from mercury.control_room import PAIRING_APP_ID
from mercury.tool_surface import MERCURY_PROMPT

PATH = "/srv/control-room/workshops/vesta"
INSTRUCTION = f"Your workshop is {PATH}. Keep working files there and maintain HOUSEHOLD.md."
NOTE = "\n\n" + INSTRUCTION


def payload(**overrides):
    body = {"version": 1, "workshop": PATH, "mind": {"id": "c" * 32, "name": "Vesta"},
            "instruction": INSTRUCTION}
    body.update(overrides)
    return body


class FakeControlRoom:
    """A loopback stand-in for Control Room's workshop route."""

    def __init__(self, routes=None):
        self.routes = {} if routes is None else routes
        self.requests = []
        outer = self

        class Route(BaseHTTPRequestHandler):
            def do_GET(self):
                status, body = outer.routes.get(self.path, (404, {"error": "not found"}))
                outer.requests.append({"method": self.command, "path": self.path,
                                       "cookie": self.headers.get("Cookie")})
                raw = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Route)
        self.server.daemon_threads = True
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)


def closed_port():
    with closing(socket.socket()) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _WorkshopTest(unittest.TestCase):
    """Shared harness: a synthetic pairing store pointed at a fake Control Room."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = patch.dict(os.environ, {})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("MERCURY_PERSONAL_ROOT", None)
        os.environ.pop("MERCURY_PERSONAL_PORT", None)
        workshop.clear()
        self.addCleanup(workshop.clear)

    def _pairing_root(self, port, *, key=b"K" * 32):
        root = Path(tempfile.mkdtemp(dir=self.tmp.name, prefix="host-")) / "mycelium"
        root.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(root / "browser-pairing.sqlite3")
        db.execute(f"PRAGMA application_id = {PAIRING_APP_ID}")
        db.execute("CREATE TABLE pairing(id INTEGER PRIMARY KEY, key BLOB, port INTEGER)")
        db.execute("INSERT INTO pairing(id,key,port) VALUES(1,?,?)", (key, port))
        db.commit()
        db.close()
        return root

    def _point_at(self, port):
        """Bind this test's client to *port*, with a pairing store that names it."""
        patcher = patch.dict(os.environ, {
            "MERCURY_PERSONAL_ROOT": str(self._pairing_root(port)),
            "MERCURY_PERSONAL_PORT": str(port)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _serve(self, **overrides):
        room = FakeControlRoom({"/api/workshop": (200, payload(**overrides))})
        self.addCleanup(room.stop)
        self._point_at(room.port)
        return room


class WorkshopNoteTest(_WorkshopTest):
    """The note itself: what the host answers, and every way it answers nothing."""

    def test_the_note_names_the_hosts_own_workshop(self):
        room = self._serve()
        self.assertEqual(workshop.note(), NOTE)
        self.assertIn(PATH, workshop.note())
        self.assertEqual([request["path"] for request in room.requests], ["/api/workshop"])

    def test_a_host_without_the_route_yields_no_note(self):
        room = FakeControlRoom({})
        self.addCleanup(room.stop)
        self._point_at(room.port)
        self.assertEqual(workshop.note(), "")

    def test_a_host_with_no_mind_yields_no_note(self):
        for overrides in ({"workshop": None, "mind": None, "instruction": None},
                          {"version": 2},
                          {"instruction": ""},
                          {"instruction": 7},
                          {"mind": {"id": "c" * 32}}):
            workshop.clear()
            self._serve(**overrides)
            self.assertEqual(workshop.note(), "", overrides)

    def test_an_unreachable_host_yields_no_note(self):
        port = closed_port()
        self._point_at(port)
        self.assertEqual(workshop.note(), "")

    def test_a_misconfigured_binding_yields_no_note(self):
        self._point_at(closed_port())
        with patch.dict(os.environ, {"MERCURY_PERSONAL_PORT": "not-a-port"}):
            self.assertEqual(workshop.note(), "")

    def test_the_note_is_read_once_and_held(self):
        room = self._serve()
        self.assertEqual(workshop.note(), NOTE)
        self.assertEqual(workshop.note(), NOTE)
        self.assertEqual(len(room.requests), 1)
        workshop.clear()
        self.assertEqual(workshop.note(), NOTE)
        self.assertEqual(len(room.requests), 2)


class TurnPromptTest(_WorkshopTest):
    """The note reaches the turn's system prompt, in both composition branches."""

    def _compose(self, messages):
        captured = {}

        def keyer(composed):
            captured["messages"] = composed
            return "key"

        with patch.object(proxy, "_request_key", keyer), \
                patch.object(proxy, "STATE",
                             SimpleNamespace(take_turn=lambda *args: {"response": {"ok": True}})):
            self.assertEqual(proxy._chat_turn({"messages": messages}, None), {"ok": True})
        return captured["messages"]

    def test_a_turn_without_a_system_message_gains_both_prompts(self):
        self._serve()
        system = self._compose([{"role": "user", "content": "hi"}])[0]
        self.assertEqual(system["role"], "system")
        self.assertIn(MERCURY_PROMPT.strip(), system["content"])
        self.assertIn(PATH, system["content"])

    def test_an_existing_system_message_keeps_its_own_text_and_gains_both(self):
        self._serve()
        system = self._compose([{"role": "system", "content": "existing"},
                                {"role": "user", "content": "hi"}])[0]
        self.assertTrue(system["content"].startswith("existing"))
        self.assertIn(MERCURY_PROMPT.strip(), system["content"])
        self.assertIn(PATH, system["content"])

    def test_a_turn_with_no_workshop_gains_only_the_mercury_prompt(self):
        room = FakeControlRoom({})
        self.addCleanup(room.stop)
        self._point_at(room.port)
        system = self._compose([{"role": "user", "content": "hi"}])[0]
        self.assertEqual(system["content"], MERCURY_PROMPT.strip())


if __name__ == "__main__":
    unittest.main()
