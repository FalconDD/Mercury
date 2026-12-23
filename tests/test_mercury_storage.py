"""Mercury's read-only storage projection and its operator surface.

Every case drives a fake loopback Control Room over real HTTP through the real
``ControlRoomClient`` (with a synthetic pairing store): the projection's happy
path, its degraded states, its allowlisted shape, and the whole failure taxonomy
that must answer ``unavailable`` with a reason instead of a healthy default. A
settings link on a foreign origin must never be offered.
"""
import json
import hmac
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from mercury import proxy, settings, storage
from mercury.control_room import PAIRING_APP_ID

CAPABILITIES = {
    "capabilityVersion": 1,
    "storage": {"summary": 1, "readOnly": False, "adoptDestination": True,
                "legacyArchives": True},
    "effort": {"policy": 1},
    "activation": {"version": 1, "drain": 1},
}
VERSION = {"build": "b" * 40, "version": "0.6.0", "capabilities": CAPABILITIES,
           "recorded": "2026-12-22T00:00:00Z", "schemaVersion": 1}
MIND_ID = "a" * 32
BACKUP = {"root": "/srv/backups", "external": False, "available": True, "verified": True,
          "intervalHours": 24, "retention": 7}


def mind(*, name="Astra", active=True, available=True, last_backup="2026-12-22T00:00:00Z",
         verified=True, recovery=(), destination=True, unavailable_archives=0):
    return {"id": MIND_ID, "name": name, "active": active, "available": available,
            "lastBackup": last_backup, "verified": verified, "lastAttempt": last_backup,
            "recoveryRequired": list(recovery), "destinationAvailable": destination,
            "unavailableArchives": unavailable_archives}


def summary(port, *, version=1, minds=(), volume=True, settings_url=None, backup=None):
    return {
        "version": version,
        "settingsUrl": (f"http://127.0.0.1:{port}/#storage-settings"
                        if settings_url is None else settings_url),
        "myceliumRoot": "/srv/mycelium",
        "volumeAvailable": volume,
        "backup": dict(BACKUP) if backup is None else backup,
        "automaticScheduling": False,
        "pruning": False,
        "minds": list(minds),
    }


def personal_root(base, port, *, key=b"K" * 32):
    """A synthetic personal root plus the session value its pairing key derives."""
    root = Path(tempfile.mkdtemp(dir=base, prefix="personal-")) / "mycelium"
    root.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(root / "browser-pairing.sqlite3")
    db.execute(f"PRAGMA application_id = {PAIRING_APP_ID}")
    db.execute("CREATE TABLE pairing(id INTEGER PRIMARY KEY, key BLOB, port INTEGER)")
    db.execute("INSERT INTO pairing(id,key,port) VALUES(1,?,?)", (key, port))
    db.commit()
    db.close()
    host = "127.0.0.1" if port == 80 else f"127.0.0.1:{port}"
    session = hmac.digest(key, f"browser-session:{host}:".encode("ascii"), "sha256").hex()
    return root, session


class _FakeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        room = self.server.room
        room.requests.append((self.command, urlsplit(self.path).path))
        if room.delay:
            time.sleep(room.delay)  # health: allow HX013 -- the delay IS the timeout under test
        if room.closing:
            self.close_connection = True
            return
        route = room.routes.get(urlsplit(self.path).path)
        if route is None:
            self._send(404, {"error": "Unknown route."})
            return
        self._send(*route)

    def _send(self, status, body):
        if isinstance(body, (dict, list)):
            payload, ctype = json.dumps(body).encode("utf-8"), "application/json"
        elif isinstance(body, bytes):
            payload, ctype = body, "application/json"
        else:
            payload, ctype = str(body).encode("utf-8"), "text/plain"
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        try:
            self.wfile.write(payload)
        except OSError:
            pass


class FakeControlRoom:
    """A loopback stand-in for Control Room's version and storage-summary routes."""

    def __init__(self, *, closing=False, delay=0.0):
        self.routes = {}
        self.closing = closing
        self.delay = delay
        self.requests = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeHandler)
        self.server.daemon_threads = True
        self.server.room = self
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)


class _ControlRoomTest(unittest.TestCase):
    """Shared harness: a loopback fake Control Room, its pairing store and its env."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = patch.dict(os.environ, {})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("MERCURY_STORAGE_ROOT", None)
        os.environ.pop("MERCURY_STORAGE_PORT", None)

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

    def _serve(self, *, version_body=VERSION, summary_body=None, closing=False, delay=0.0,
               advertise=True):
        room = FakeControlRoom(closing=closing, delay=delay)
        self.addCleanup(room.stop)
        room.routes = {"/api/version": (200, version_body)} if advertise else {}
        if summary_body is not None:
            body = summary_body(room.port) if callable(summary_body) else summary_body
            room.routes["/api/storage/summary"] = (200, body)
        patcher = patch.dict(os.environ, {
            "MERCURY_STORAGE_ROOT": str(self._pairing_root(room.port)),
            "MERCURY_STORAGE_PORT": str(room.port)})
        patcher.start()
        self.addCleanup(patcher.stop)
        return room

    @staticmethod
    def _v1(**overrides):
        return lambda port: summary(port, **overrides)


class StorageProjectionTest(_ControlRoomTest):

    # -- the projection's states ------------------------------------------------
    def test_a_v1_summary_with_a_mind_and_no_routine_backup_is_degraded(self):
        self._serve(summary_body=self._v1(
            minds=[mind(last_backup=None, verified=False, destination=False)]))
        status = storage.storage_status()
        self.assertEqual(status["state"], "degraded")
        self.assertEqual(status["version"], 1)
        self.assertEqual([row["id"] for row in status["minds"]], [MIND_ID])

    def test_a_v1_summary_with_no_mind_is_ready(self):
        self._serve(summary_body=self._v1())
        status = storage.storage_status()
        self.assertEqual(status["state"], "ready")
        self.assertEqual(status["minds"], [])
        self.assertEqual(status["backup"]["root"], "/srv/backups")

    def test_a_protected_mind_is_ready(self):
        self._serve(summary_body=self._v1(minds=[mind()]))
        self.assertEqual(storage.storage_status()["state"], "ready")

    def test_an_unusable_backup_destination_is_degraded(self):
        self._serve(summary_body=self._v1(
            minds=[mind()], backup={**BACKUP, "verified": False}))
        self.assertEqual(storage.storage_status()["state"], "degraded")

    def test_an_unusable_destination_is_degraded_even_with_no_mind(self):
        # The routine backup itself is not usable: "ready" would be a healthy
        # default inferred from the absence of minds, and it is refused.
        self._serve(summary_body=self._v1(backup={**BACKUP, "available": False}))
        self.assertEqual(storage.storage_status()["state"], "degraded")

    def test_an_unavailable_volume_is_degraded(self):
        self._serve(summary_body=self._v1(minds=[mind()], volume=False))
        self.assertEqual(storage.storage_status()["state"], "degraded")

    def test_a_pending_recovery_is_degraded(self):
        self._serve(summary_body=self._v1(minds=[mind(recovery=["restore"])]))
        self.assertEqual(storage.storage_status()["state"], "degraded")

    # -- failure taxonomy -------------------------------------------------------
    def test_an_unsupported_version_is_unavailable(self):
        self._serve(summary_body=self._v1(version=2))
        status = storage.storage_status()
        self.assertEqual(status["state"], "unavailable")
        self.assertTrue(status["reason"])

    def test_a_missing_capability_is_unavailable(self):
        self._serve(version_body={**VERSION, "capabilities": {"capabilityVersion": 1,
                                                             "effort": {"policy": 1}}},
                    summary_body=self._v1())
        status = storage.storage_status()
        self.assertEqual(status["state"], "unavailable")
        self.assertIn("storage summary", status["reason"])

    def test_a_host_without_the_version_route_uses_the_summarys_own_version(self):
        # The accepted stable host serves no /api/version. The v1 summary's own
        # version field is then the whole contract it offers, and it is honoured.
        self._serve(advertise=False, summary_body=self._v1(minds=[mind()]))
        status = storage.storage_status()
        self.assertEqual(status["state"], "ready")
        self.assertEqual(status["version"], 1)
        self.assertEqual([row["id"] for row in status["minds"]], [MIND_ID])

    def test_a_host_without_the_version_route_still_refuses_an_unsupported_summary(self):
        self._serve(advertise=False, summary_body=self._v1(version=2))
        status = storage.storage_status()
        self.assertEqual(status["state"], "unavailable")
        self.assertIn("version 2", status["reason"])

    def test_a_host_without_the_version_route_that_serves_no_summary_is_unavailable(self):
        self._serve(advertise=False)
        status = storage.storage_status()
        self.assertEqual(status["state"], "unavailable")
        self.assertTrue(status["reason"])

    def test_a_malformed_body_is_unavailable(self):
        self._serve(summary_body={"version": 1})
        status = storage.storage_status()
        self.assertEqual(status["state"], "unavailable")
        self.assertTrue(status["reason"])

    def test_a_wrongly_typed_field_is_unavailable(self):
        body = summary(0)
        body["volumeAvailable"] = "yes"
        self._serve(summary_body=body)
        status = storage.storage_status()
        self.assertEqual(status["state"], "unavailable")
        self.assertIn("volumeAvailable", status["reason"])

    def test_a_non_json_body_is_unavailable(self):
        self._serve(summary_body=b"<html>not json</html>")
        status = storage.storage_status()
        self.assertEqual(status["state"], "unavailable")
        self.assertTrue(status["reason"])

    def test_a_missing_configuration_is_unavailable(self):
        status = storage.storage_status()
        self.assertEqual(status["state"], "unavailable")
        self.assertIn("MERCURY_STORAGE_ROOT", status["reason"])

    def test_a_pairing_failure_is_unavailable(self):
        patcher = patch.dict(os.environ, {
            "MERCURY_STORAGE_ROOT": str(Path(self.tmp.name) / "absent"),
            "MERCURY_STORAGE_PORT": "9999"})
        patcher.start()
        self.addCleanup(patcher.stop)
        status = storage.storage_status()
        self.assertEqual(status["state"], "unavailable")
        self.assertTrue(status["reason"])

    def test_a_timeout_is_unavailable(self):
        self._serve(delay=0.5)
        with patch.object(storage, "TIMEOUT_SECONDS", 0.2):
            status = storage.storage_status()
        self.assertEqual(status["state"], "unavailable")
        self.assertTrue(status["reason"])

    def test_a_closed_connection_is_unavailable(self):
        self._serve(closing=True)
        status = storage.storage_status()
        self.assertEqual(status["state"], "unavailable")
        self.assertTrue(status["reason"])

    # -- the settings link ------------------------------------------------------
    def test_a_foreign_settings_url_is_refused(self):
        for link in ("http://evil.example/#storage-settings",
                     "http://127.0.0.1:1/#storage-settings",
                     "http://localhost:8877/#storage-settings",
                     "https://127.0.0.1:8877/#storage-settings"):
            with self.subTest(link=link):
                self._serve(summary_body=self._v1(settings_url=link))
                self.assertIsNone(storage.storage_status()["settingsUrl"])

    def test_a_credentialed_settings_url_is_refused(self):
        self._serve(summary_body=lambda port: summary(
            port, settings_url=f"http://operator:secret@127.0.0.1:{port}/#storage-settings"))
        self.assertIsNone(storage.storage_status()["settingsUrl"])

    def test_a_same_origin_settings_url_is_offered_unmodified(self):
        room = self._serve(summary_body=self._v1())
        link = f"http://127.0.0.1:{room.port}/#storage-settings"
        status = storage.storage_status()
        self.assertEqual(status["settingsUrl"], link)
        self.assertNotIn("@", link)

    # -- read-only and allowlisted ----------------------------------------------
    def test_only_the_version_and_summary_routes_are_read(self):
        room = self._serve(summary_body=self._v1(minds=[mind()]))
        storage.storage_status()
        self.assertEqual(room.requests, [("GET", "/api/version"),
                                         ("GET", "/api/storage/summary")])

    def test_the_projection_allowlists_the_v1_fields(self):
        body = summary(0, minds=[mind()])
        body["journal"] = [{"operation": "restore", "path": "/secret/journal"}]
        self._serve(summary_body=body)
        status = storage.storage_status()
        self.assertEqual(
            set(status), {"version", "settingsUrl", "myceliumRoot", "volumeAvailable",
                          "backup", "automaticScheduling", "pruning", "minds", "state"})
        self.assertNotIn("journal", status)


class OperatorSurfaceTest(_ControlRoomTest):
    """The dashboard payload and the operator rendering of the same projection."""

    def test_the_settings_payload_is_the_projection(self):
        self._serve(summary_body=self._v1(minds=[mind()]))
        self.assertEqual(settings.storage_payload(), storage.storage_status())

    def test_the_settings_payload_reports_an_unavailable_host(self):
        payload = settings.storage_payload()
        self.assertEqual(payload["state"], "unavailable")
        self.assertTrue(payload["reason"])

    def test_the_renderer_reports_a_degraded_mind(self):
        self._serve(summary_body=self._v1(
            minds=[mind(last_backup=None, verified=False, destination=False)]))
        text = storage.format_storage_status()
        self.assertIn("degraded", text)
        self.assertIn("Astra", text)
        self.assertIn("no usable routine backup", text)

    def test_the_renderer_names_an_unavailable_reason(self):
        text = storage.format_storage_status()
        self.assertTrue(text.startswith("Mercury storage: unavailable — "))
        self.assertIn("MERCURY_STORAGE_ROOT", text)


class StorageRouteTest(_ControlRoomTest):
    """The dashboard route, driven over loopback HTTP against the real proxy."""

    def setUp(self):
        super().setUp()
        self.proxy_server = ThreadingHTTPServer(("127.0.0.1", 0), proxy.Handler)
        self.proxy_port = self.proxy_server.server_port
        self.proxy_thread = threading.Thread(target=self.proxy_server.serve_forever, daemon=True)
        self.proxy_thread.start()
        self.addCleanup(self._close_proxy)
        root, session = personal_root(self.tmp.name, self.proxy_port)
        self.cookie = f"control_room_session_{self.proxy_port}={session}"
        patcher = patch.dict(os.environ, {"MERCURY_PERSONAL_ROOT": str(root)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _close_proxy(self):
        self.proxy_server.shutdown()
        self.proxy_server.server_close()
        self.proxy_thread.join(timeout=3)

    def _get(self, path, *, headers=None):
        conn = HTTPConnection("127.0.0.1", self.proxy_port, timeout=5)
        conn.request("GET", path, None, dict(headers or {}))
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        return response.status, json.loads(raw.decode("utf-8"))

    def test_the_route_serves_the_projection_to_the_operator(self):
        self._serve(summary_body=self._v1(minds=[mind()]))
        status, body = self._get("/settings/storage", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200)
        self.assertEqual(body["version"], 1)
        self.assertEqual(body["state"], "ready")

    def test_the_route_refuses_a_request_without_the_operator_session(self):
        self._serve(summary_body=self._v1())
        status, body = self._get("/settings/storage")
        self.assertEqual(status, 401)
        self.assertEqual(body["error"]["type"], "mercury_proxy_error")

    def test_the_route_reports_an_unreadable_host_as_unavailable(self):
        patcher = patch.dict(os.environ, {
            "MERCURY_STORAGE_ROOT": str(Path(self.tmp.name) / "absent"),
            "MERCURY_STORAGE_PORT": "9999"})
        patcher.start()
        self.addCleanup(patcher.stop)
        status, body = self._get("/settings/storage", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200)
        self.assertEqual(body["state"], "unavailable")
        self.assertTrue(body["reason"])

    def test_the_route_does_not_offer_a_foreign_settings_url(self):
        self._serve(summary_body=self._v1(settings_url="http://evil.example/#storage-settings"))
        status, body = self._get("/settings/storage", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200)
        self.assertIsNone(body["settingsUrl"])


if __name__ == "__main__":
    unittest.main()
