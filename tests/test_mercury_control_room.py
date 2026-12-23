"""The Control Room client's wire contract: build handshake, version negotiation, taxonomy.

The host's build handshake admits an unstamped write only from a non-browser external client
presenting ``X-Control-Room-Client: control-room-external-client`` with no ``Sec-Fetch-*``
header; every other unstamped write is refused 409 (the S6 defect). These tests drive a real
loopback HTTP server through ``ControlRoomClient`` and assert what reached the wire, plus the
version-capability refusal and the error classification callers branch on.
"""
import json
import socket
import sqlite3
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from mercury import control_room
from mercury.control_room import (
    KIND_DRAINING,
    KIND_INCOMPATIBLE,
    KIND_REFUSED,
    KIND_TIMEOUT,
    KIND_UNAVAILABLE,
    PAIRING_APP_ID,
    ControlRoomClient,
    ControlRoomError,
)

# The capability set Control Room's ``build_identity.capabilities()`` advertises.
CAPABILITIES = {
    "capabilityVersion": 1,
    "storage": {"summary": 1, "readOnly": False, "adoptDestination": True, "legacyArchives": True},
    "effort": {"policy": 1},
    "activation": {"version": 1, "drain": 1},
}
VERSION_BODY = {"build": "b-2026-12-22", "version": "0.6.0", "capabilities": CAPABILITIES,
                "recorded": "2026-12-22T00:00:00Z", "schemaVersion": 1}


def _write_pairing(root: Path, port: int):
    """The host's read-only pairing database, in the format ControlRoomClient reads."""
    db = sqlite3.connect(Path(root) / "browser-pairing.sqlite3")
    try:
        db.execute(f"PRAGMA application_id = {PAIRING_APP_ID}")
        db.execute("CREATE TABLE IF NOT EXISTS pairing(id INTEGER PRIMARY KEY, key BLOB NOT NULL, "
                   "port INTEGER NOT NULL)")
        db.execute("DELETE FROM pairing")
        db.execute("INSERT INTO pairing(id, key, port) VALUES(1, ?, ?)", (b"\x02" * 32, int(port)))
        db.commit()
    finally:
        db.close()


class _FakeControlRoom:
    """A loopback Control Room that records every request and replays scripted answers."""

    def __init__(self):
        outer = self
        self.requests = []
        self.respond = lambda method, path: (200, {})

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _handle(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                outer.requests.append({
                    "method": self.command,
                    "path": self.path,
                    "headers": {name.lower(): value for name, value in self.headers.items()},
                    "body": json.loads(raw.decode("utf-8")) if raw else None,
                })
                status, payload = outer.respond(self.command, urlsplit(self.path).path)
                data = b"" if payload is None else json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_DELETE = _handle

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_port
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=3)


class _ClientCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.host = _FakeControlRoom()
        self.addCleanup(self.host.close)
        _write_pairing(self.root, self.host.port)
        self.client = ControlRoomClient(self.root, port=self.host.port, timeout=5)


class OptionalVersionTest(_ClientCase):
    """``GET /api/version`` as an optional contract: an absent route is not an outage."""

    def test_a_host_without_the_route_reports_no_advertisement(self):
        self.host.respond = lambda method, path: (404, {"error": "Unknown route."})
        self.assertIsNone(self.client.optional_version())
        self.assertEqual(self.host.requests[-1]["path"], "/api/version")

    def test_a_failed_version_read_still_raises(self):
        self.host.respond = lambda method, path: (503, {"error": "unavailable"})
        with self.assertRaises(ControlRoomError) as caught:
            self.client.optional_version()
        self.assertEqual(caught.exception.status, 503)

    def test_advertisement_uses_the_same_rule_as_version(self):
        self.host.respond = lambda method, path: (200, VERSION_BODY)
        payload = self.client.optional_version()
        self.assertTrue(control_room.advertises(payload, "effort.policy", 1))
        self.assertFalse(control_room.advertises(payload, "effort.policy", 2))
        self.assertFalse(control_room.advertises(payload, "storage.summary", 2))
        self.assertFalse(control_room.advertises(None, "effort.policy", 1))
        self.assertFalse(control_room.advertises({"capabilities": {"capabilityVersion": 2,
                                                                  "effort": {"policy": 1}}},
                                                 "effort.policy", 1))


class BuildHandshakeTest(_ClientCase):
    """The header the host's handshake needs, on writes and never on reads."""

    def test_every_write_presents_the_external_client_marker(self):
        for method in ("POST", "PUT", "DELETE"):
            with self.subTest(method=method):
                self.host.requests.clear()
                self.client.request(method, "/api/mycelia/mind-1/simple-chat", {"a": 1})
                record = self.host.requests[-1]
                # Control Room's dispatch: an unstamped write is admitted only when the marker
                # matches exactly and no Sec-Fetch-* header is present.
                self.assertEqual(record["headers"].get("x-control-room-client"),
                                 "control-room-external-client")
                self.assertEqual(
                    [name for name in record["headers"] if name.startswith("sec-fetch-")], [])
                self.assertEqual(record["headers"].get("host"), f"127.0.0.1:{self.host.port}")
                self.assertTrue(record["headers"]["cookie"].startswith(
                    f"control_room_session_{self.host.port}="))
                self.assertEqual(record["body"], {"a": 1})

    def test_a_read_carries_no_marker_and_is_unchanged(self):
        self.client.request("GET", "/api/personal-ai")
        record = self.host.requests[-1]
        self.assertNotIn("x-control-room-client", record["headers"])
        self.assertEqual([name for name in record["headers"] if name.startswith("sec-fetch-")], [])
        self.assertEqual(record["headers"].get("host"), f"127.0.0.1:{self.host.port}")
        self.assertTrue(record["headers"]["cookie"].startswith(
            f"control_room_session_{self.host.port}="))


class VersionNegotiationTest(_ClientCase):
    """``GET /api/version`` and the capability refusal — no silent fallback."""

    def _advertise(self, body):
        self.host.respond = lambda method, path: (200, body)
        return body

    def test_version_returns_a_host_that_advertises_the_required_capabilities(self):
        self._advertise(VERSION_BODY)
        self.assertEqual(self.client.version(), VERSION_BODY)
        self.assertEqual(self.host.requests[-1]["path"], "/api/version")

    def test_a_missing_capability_is_refused_by_name_and_build(self):
        body = dict(VERSION_BODY, capabilities={"capabilityVersion": 1,
                                                "effort": {"policy": 1},
                                                "activation": {"version": 1}})
        self._advertise(body)
        with self.assertRaises(ControlRoomError) as caught:
            self.client.version()
        error = caught.exception
        self.assertEqual((error.kind, error.status), (KIND_INCOMPATIBLE, 409))
        self.assertIn("storage.summary", str(error))
        self.assertIn("b-2026-12-22", str(error))
        self.assertIn("0.6.0", str(error))

    def test_a_lower_capability_is_refused_by_name_and_value(self):
        self._advertise(dict(VERSION_BODY, capabilities=dict(
            CAPABILITIES, effort={"policy": 0})))
        with self.assertRaises(ControlRoomError) as caught:
            self.client.version()
        self.assertEqual(caught.exception.kind, KIND_INCOMPATIBLE)
        self.assertIn("effort.policy", str(caught.exception))
        self.assertIn("advertised 0", str(caught.exception))

    def test_an_unknown_capability_version_is_refused(self):
        self._advertise(dict(VERSION_BODY, capabilities=dict(CAPABILITIES, capabilityVersion=2)))
        with self.assertRaises(ControlRoomError) as caught:
            self.client.version()
        self.assertEqual(caught.exception.kind, KIND_INCOMPATIBLE)
        self.assertIn("capabilityVersion", str(caught.exception))

    def test_a_non_numeric_capability_is_unknown_and_refused(self):
        self._advertise(dict(VERSION_BODY, capabilities={
            "capabilityVersion": 1, "storage": {"summary": "1"}, "effort": {"policy": 1},
            "activation": {"version": 1}}))
        with self.assertRaises(ControlRoomError) as caught:
            self.client.version()
        self.assertIn("storage.summary", str(caught.exception))
        self.assertIn("advertised '1'", str(caught.exception))

    def test_a_host_without_any_capabilities_is_refused(self):
        self._advertise({"build": "old", "version": "0.1.0"})
        with self.assertRaises(ControlRoomError) as caught:
            self.client.version()
        self.assertIn("capabilityVersion", str(caught.exception))
        self.assertIn("old", str(caught.exception))

    def test_a_version_body_that_is_not_an_object_is_refused(self):
        self.host.respond = lambda method, path: (200, ["not", "a", "version", "object"])
        with self.assertRaises(ControlRoomError) as caught:
            self.client.version()
        self.assertEqual(caught.exception.kind, KIND_INCOMPATIBLE)
        self.assertIn("capabilityVersion", str(caught.exception))

    def test_activation_reads_the_activation_route(self):
        body = {"draining": True, "started": 1.0, "busy": True}
        self.host.respond = lambda method, path: (200, body)
        self.assertEqual(self.client.activation(), body)
        record = self.host.requests[-1]
        self.assertEqual((record["method"], record["path"]), ("GET", "/api/activation"))


class ErrorTaxonomyTest(_ClientCase):
    """Each failure mode is a distinct, stable classification with an actionable message."""

    def _fail(self, status, payload):
        self.host.respond = lambda method, path: (status, payload)

    def test_a_build_mismatch_is_incompatible(self):
        self._fail(409, {"error": "This tab is from a different build.", "build": "b-9",
                         "clientBuild": "b-1", "recovery": "Reload the page."})
        with self.assertRaises(ControlRoomError) as caught:
            self.client.request("POST", "/api/mycelia/mind-1/simple-chat", {})
        error = caught.exception
        self.assertEqual((error.status, error.kind), (409, KIND_INCOMPATIBLE))
        self.assertIn("b-9", str(error))
        self.assertNotIn("control_room_session", str(error))

    def test_a_drain_is_draining_not_unavailable(self):
        self._fail(503, {"error": "Control Room is finishing active work for an update.",
                         "draining": True})
        with self.assertRaises(ControlRoomError) as caught:
            self.client.request("POST", "/api/mycelia/mind-1/simple-chat", {})
        self.assertEqual((caught.exception.status, caught.exception.kind),
                         (503, KIND_DRAINING))

    def test_a_plain_503_is_unavailable(self):
        self._fail(503, {"error": "the host is restarting"})
        with self.assertRaises(ControlRoomError) as caught:
            self.client.request("GET", "/api/personal-ai")
        self.assertEqual((caught.exception.status, caught.exception.kind),
                         (503, KIND_UNAVAILABLE))

    def test_a_504_is_timeout(self):
        self._fail(504, {"error": "gateway timeout"})
        with self.assertRaises(ControlRoomError) as caught:
            self.client.request("GET", "/api/personal-ai")
        self.assertEqual((caught.exception.status, caught.exception.kind), (504, KIND_TIMEOUT))

    def test_a_plain_refusal_keeps_the_hosts_own_text(self):
        self._fail(404, {"error": "no /api/core-registry route"})
        with self.assertRaises(ControlRoomError) as caught:
            self.client.request("GET", "/api/core-registry")
        self.assertEqual((caught.exception.status, caught.exception.kind), (404, KIND_REFUSED))
        self.assertEqual(str(caught.exception), "no /api/core-registry route")

    def test_an_unreadable_body_is_refused_without_echoing_it(self):
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                data = b"<html>internal trace: token=leaked-secret</html>"
                self.send_response(500)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        _write_pairing(self.root, server.server_port)
        client = ControlRoomClient(self.root, port=server.server_port, timeout=5)
        with self.assertRaises(ControlRoomError) as caught:
            client.request("GET", "/api/personal-ai")
        error = caught.exception
        self.assertEqual((error.status, error.kind), (500, KIND_REFUSED))
        self.assertNotIn("leaked-secret", str(error))
        self.assertNotIn("html", str(error))

    def test_an_unreachable_host_is_unavailable(self):
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]
        probe.close()
        _write_pairing(self.root, closed_port)
        client = ControlRoomClient(self.root, port=closed_port, timeout=5)
        with self.assertRaises(ControlRoomError) as caught:
            client.request("GET", "/api/personal-ai")
        self.assertEqual((caught.exception.status, caught.exception.kind),
                         (503, KIND_UNAVAILABLE))

    def test_a_silent_host_is_timeout(self):
        class _SilentConnection:
            def __init__(self, *args, **kwargs):
                pass

            def request(self, *args, **kwargs):
                raise TimeoutError("timed out")

            def close(self):
                pass

        _write_pairing(self.root, 9999)
        client = ControlRoomClient(self.root, port=9999, timeout=1)
        with patch.object(control_room, "HTTPConnection", _SilentConnection):
            with self.assertRaises(ControlRoomError) as caught:
                client.request("GET", "/api/personal-ai")
        self.assertEqual((caught.exception.status, caught.exception.kind), (504, KIND_TIMEOUT))

    def test_the_two_argument_constructor_keeps_its_contract(self):
        # Existing callers construct ControlRoomError(status, message) positionally; the
        # classification is then derived from the status and nothing else changes.
        for status, kind in ((409, KIND_REFUSED), (503, KIND_UNAVAILABLE),
                             (504, KIND_TIMEOUT), (400, KIND_REFUSED), (404, KIND_REFUSED),
                             (502, KIND_REFUSED)):
            with self.subTest(status=status):
                error = ControlRoomError(status, "kept verbatim")
                self.assertEqual(error.status, status)
                self.assertEqual(error.kind, kind)
                self.assertEqual(str(error), "kept verbatim")


if __name__ == "__main__":
    unittest.main()
