"""Mercury dashboard settings: the operator settings API and its /settings command.

Run with scripts/run_tests.sh tests/test_mercury_settings.py.

The settings API rides the existing proxy: the operator's personal Control Room
browser session authorises it (proven against a synthetic pairing database),
only conversation/local are exposed, and a selection is persisted through the
real ``CoreSelectionStore``. The Discord ``/settings`` (and ``/options``) command
replies with the dashboard link.
"""
import asyncio
import hmac
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from mercury import gateway, proxy, settings
from mercury.control_room import PAIRING_APP_ID
from mercury.cores import CoreDirectory, CoreSelectionStore
from tests.test_mercury_cores import FakeHost, card

CONV = "1" * 32
LOCAL = "2" * 32
UNKNOWN = "3" * 32
INELIGIBLE = "4" * 32


def _personal_root(tmp, port, key=b"K" * 32):
    """A synthetic personal-root pairing store, plus its derived session cookie value."""
    root = Path(tmp) / "mycelium"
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


class _Proxy:
    """The real proxy Handler on a loopback port, with full header control."""

    def __init__(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), proxy.Handler)
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def request(self, method, path, body=None, *, host=None, headers=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        sent = dict(headers or {})
        if host is not None:
            sent["Host"] = host
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            sent["Content-Type"] = "application/json"
        conn.request(method, path, data, sent)
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        try:
            payload = json.loads(raw.decode("utf-8"))
        except ValueError:
            payload = raw.decode("utf-8", "replace")
        return response.status, payload

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)


class SettingsRouteTest(unittest.TestCase):
    """The two proxy routes, driven over loopback HTTP against a real directory."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = CoreSelectionStore(Path(self.tmp.name) / "mercury.sqlite3")
        self.directory = CoreDirectory(
            registry=FakeHost([
                card(CONV, "Mercury · A", endpoint="p1", model="m-a"),
                card(LOCAL, "Mercury Local · Qwen", endpoint=None, model=None,
                     cli="omp-model-1", provider="configured"),
                card(INELIGIBLE, "Plain CLI", endpoint=None, model=None,
                     cli="missing", provider="configured"),
            ]),
            personal=FakeHost([]),
            worker=FakeHost([]),
            store=self.store,
        )
        self.client = _Proxy()
        self.addCleanup(self.client.close)
        self.root, self.session = _personal_root(self.tmp.name, self.client.port)
        self.cookie = f"control_room_session_{self.client.port}={self.session}"
        for patcher in (
            patch.dict(os.environ, {"MERCURY_PERSONAL_ROOT": str(self.root)}),
            patch.object(proxy, "settings_directory", return_value=self.directory),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_bridges_require_operator_and_forward_only_after_auth(self):
        with patch("mercury.bridges.request", return_value={"bridges": {}}) as request:
            for method in ("GET", "POST"):
                status, _ = self.client.request(method, "/settings/bridges", {"action": "list"})
                self.assertEqual(status, 401)
            request.assert_not_called()
            status, result = self.client.request("POST", "/settings/bridges", {"action": "list"},
                                                  headers={"Cookie": self.cookie})
            self.assertEqual((status, result), (200, {"bridges": {}}))
            request.assert_called_once_with({"action": "list"})

    def test_a_valid_browser_session_cookie_authorises(self):
        status, body = self.client.request("GET", "/settings/cores", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200)
        self.assertEqual(set(body["scopes"]), {"conversation", "local"})

    def test_a_wrong_cookie_is_refused(self):
        bad = f"control_room_session_{self.client.port}=" + "f" * 64
        status, body = self.client.request("GET", "/settings/cores", headers={"Cookie": bad})
        self.assertEqual(status, 401)
        self.assertEqual(body["error"]["type"], "mercury_proxy_error")

    def test_a_missing_cookie_is_refused(self):
        status, _ = self.client.request("GET", "/settings/cores")
        self.assertEqual(status, 401)

    def test_the_endpoint_bearer_does_not_authorise_settings(self):
        status, _ = self.client.request(
            "GET", "/settings/cores",
            headers={"Authorization": "Bearer the-model-endpoint-bearer"})
        self.assertEqual(status, 401)

    def test_a_malformed_host_is_refused(self):
        status, _ = self.client.request(
            "GET", "/settings/cores", host="evil.example", headers={"Cookie": self.cookie})
        self.assertEqual(status, 401)

    def test_select_is_refused_before_its_body_is_read(self):
        # A wrong cookie with a well-formed body still answers 401 and persists nothing.
        status, _ = self.client.request(
            "POST", "/settings/select", {"scope": "conversation", "coreId": CONV},
            headers={"Cookie": f"control_room_session_{self.client.port}=" + "0" * 64})
        self.assertEqual(status, 401)
        self.assertIsNone(self.store.get("conversation"))

    def test_cores_returns_conversation_and_local_only(self):
        status, body = self.client.request("GET", "/settings/cores", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200)
        self.assertEqual([c["id"] for c in body["scopes"]["conversation"]["cards"]], [CONV])
        self.assertEqual([c["id"] for c in body["scopes"]["local"]["cards"]], [LOCAL])
        self.assertNotIn("worker", body["scopes"])
        self.assertNotIn("worker_available", body)
        self.assertEqual(body["registry_id"], "main")

    def test_cores_names_why_a_card_is_excluded_per_scope(self):
        status, body = self.client.request("GET", "/settings/cores", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200)
        local_excluded = {row["id"]: row for row in body["scopes"]["local"]["excluded"]}
        self.assertIn(INELIGIBLE, local_excluded)
        self.assertIn("runtime missing", local_excluded[INELIGIBLE]["reason"])
        # A subscription card is excluded from chat with the provider named, so
        # the dashboard shows the restriction rather than a bare "unavailable".
        self.directory.registry.cards.append(
            card("5" * 32, "Astra", endpoint=None, model="gpt-plan", cli="codex", provider="chatgpt-plan"))
        status, body = self.client.request("GET", "/settings/cores", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200)
        conv_excluded = {row["id"]: row for row in body["scopes"]["conversation"]["excluded"]}
        self.assertIn("chatgpt-plan", conv_excluded["5" * 32]["reason"])

    def test_unreachable_registry_is_a_clear_503(self):
        self.directory.registry.down = True
        status, body = self.client.request("GET", "/settings/cores", headers={"Cookie": self.cookie})
        self.assertEqual(status, 503)
        self.assertIn("Mercury settings", body["error"]["message"])

    def test_select_persists_to_the_real_store(self):
        status, body = self.client.request(
            "POST", "/settings/select", {"scope": "conversation", "coreId": CONV},
            headers={"Cookie": self.cookie})
        self.assertEqual(status, 200)
        self.assertEqual(body["scope"], "conversation")
        self.assertEqual(body["selected"]["id"], CONV)
        record = self.store.get("conversation")
        self.assertEqual(record["core_id"], CONV)
        self.assertEqual(record["host"], "personal")

    def test_select_rejects_an_unknown_id(self):
        status, body = self.client.request(
            "POST", "/settings/select", {"scope": "conversation", "coreId": UNKNOWN},
            headers={"Cookie": self.cookie})
        self.assertEqual(status, 400)
        self.assertIn("Unknown", body["error"]["message"])

    def test_select_rejects_an_ineligible_id(self):
        status, _ = self.client.request(
            "POST", "/settings/select", {"scope": "local", "coreId": INELIGIBLE},
            headers={"Cookie": self.cookie})
        self.assertEqual(status, 400)
        self.assertIsNone(self.store.get("local"))

    def test_select_rejects_a_bad_scope(self):
        status, body = self.client.request(
            "POST", "/settings/select", {"scope": "worker", "coreId": CONV},
            headers={"Cookie": self.cookie})
        self.assertEqual(status, 400)
        self.assertIn("conversation or local", body["error"]["message"])


class SettingsModuleTest(unittest.TestCase):
    """The module's own validation, independent of the HTTP layer."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = CoreSelectionStore(Path(self.tmp.name) / "mercury.sqlite3")
        self.directory = CoreDirectory(
            registry=FakeHost([card(CONV, "Mercury · A", endpoint="p1", model="m-a")]),
            personal=FakeHost([]), worker=FakeHost([]), store=self.store)

    def test_operator_session_derives_and_verifies_the_host_session(self):
        root, session = _personal_root(self.tmp.name, 8877)
        headers = {"Cookie": f"control_room_session_8877={session}", "Host": "127.0.0.1:8877"}
        with patch.dict(os.environ, {"MERCURY_PERSONAL_ROOT": str(root)}):
            verified = settings.operator_session(headers)
        self.assertEqual(verified.host, "127.0.0.1:8877")
        self.assertEqual(verified.port, 8877)

    def test_a_missing_pairing_store_is_a_503(self):
        with patch.dict(os.environ, {"MERCURY_PERSONAL_ROOT": str(Path(self.tmp.name) / "absent")}):
            with self.assertRaises(settings.SettingsError) as raised:
                settings.operator_session({"Host": "127.0.0.1:8877"})
        self.assertEqual(raised.exception.status, 503)

    def test_select_core_validates_scope_and_id(self):
        with self.assertRaises(settings.SettingsError) as bad_scope:
            settings.select_core(self.directory, "worker", CONV)
        self.assertEqual(bad_scope.exception.status, 400)
        with self.assertRaises(settings.SettingsError) as bad_id:
            settings.select_core(self.directory, "conversation", "Mercury · A")
        self.assertEqual(bad_id.exception.status, 400)

    def test_select_core_maps_a_control_room_error_to_its_status(self):
        with self.assertRaises(settings.SettingsError) as raised:
            settings.select_core(self.directory, "conversation", UNKNOWN)
        self.assertEqual(raised.exception.status, 400)


class DashboardCommandTest(unittest.IsolatedAsyncioTestCase):
    """/settings and its /options alias answer with the personal dashboard link."""

    def _runner(self):
        class Runner:
            _mercury_task_service = SimpleNamespace(
                recover=AsyncMock(),
                store=SimpleNamespace(active_task=lambda key: None),
            )
            _mercury_review_service = SimpleNamespace(recover=lambda: None, status_text=lambda: "")

        return Runner()

    def _source(self):
        return SimpleNamespace(platform="discord", chat_id="c", thread_id=None,
                               user_id="u", message_id="m")

    async def test_settings_and_options_reply_with_the_dashboard_link(self):
        runner = self._runner()
        for text in ("/settings", "/options"):
            event = SimpleNamespace(text=text, media_urls=[], media_types=[],
                                    media_filenames=[], message_id="m")
            reply = await gateway.handle_mercury_inbound(runner, event, self._source(), False)
            self.assertIn("http://127.0.0.1:8877", reply)
            self.assertIn("dashboard", reply.lower())
            self.assertNotIn("isn't available", reply)


if __name__ == "__main__":
    unittest.main()
