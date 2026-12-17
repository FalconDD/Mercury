import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mercury import gateway, proxy
from mercury.control_room import ControlRoomError
from mercury.cores import CoreDirectory, CoreSelectionStore, format_cores


class FakeHost:
    def __init__(self, cards, *, down=False, runtimes=None):
        self.cards = cards
        self.down = down
        self.runtimes = runtimes or [
            {"id": "codex", "family": None, "available": True},
            {"id": "oh-my-pi", "family": "oh-my-pi", "available": True},
            {"id": "omp-model-1", "family": "oh-my-pi", "available": True},
        ]
        self.requests = []

    def presets(self):
        if self.down:
            raise ControlRoomError(503, "Control Room is unavailable: refused")
        return [dict(card) for card in self.cards]

    def request(self, method, path, body=None, timeout=None):
        self.requests.append((method, path, body))
        if path == "/api/ide-runtimes":
            return {"runtimes": self.runtimes}
        raise AssertionError(path)


def card(core_id, name, *, endpoint="p1", model="m1", cli=None, provider="openai-compatible"):
    return {"id": core_id, "name": name, "endpoint": endpoint, "model": model,
            "cli": cli, "provider": provider, "runtimeId": endpoint if endpoint else cli,
            "internet": True, "archived": False}


class CoreDirectoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = CoreSelectionStore(Path(self.tmp.name) / "state.sqlite3")
        self.personal = FakeHost([
            card("p-conv-a", "Mercury · A", endpoint="p1", model="m-a"),
            card("p-conv-b", "Mercury · B", endpoint="p1", model="m-b"),
            card("p-local", "Mercury Local · Qwen4", endpoint=None, model=None,
                 cli="omp-model-1", provider="configured"),
            card("p-unusable", "Plain CLI", endpoint=None, model=None, cli="missing", provider="configured"),
        ])
        self.worker = FakeHost([
            card("w-a", "Worker A", endpoint="w1", model="qm", cli="oh-my-pi"),
            card("w-b", "Worker B", endpoint="w1", model="dm", cli="oh-my-pi"),
        ])
        self.directory = CoreDirectory(personal=self.personal, worker=self.worker, store=self.store)

    def tearDown(self):
        self.tmp.cleanup()

    def test_discovers_from_control_room_cards_not_a_local_registry(self):
        summary = self.directory.summary()
        self.assertTrue(summary["personal_available"])
        self.assertTrue(summary["worker_available"])
        conv = summary["scopes"]["conversation"]
        self.assertEqual([c["id"] for c in conv["cards"]], ["p-conv-a", "p-conv-b"])
        local = summary["scopes"]["local"]
        self.assertEqual([c["id"] for c in local["cards"]], ["p-local"])
        worker = summary["scopes"]["worker"]
        self.assertEqual([c["id"] for c in worker["cards"]], ["w-a", "w-b"])
        text = format_cores(summary)
        self.assertIn("Mercury · A", text)
        self.assertIn("Worker B", text)
        self.assertIn("No automatic routing", text)

    def test_explicit_selection_is_required_and_switches_without_mind_change(self):
        with self.assertRaises(ControlRoomError) as missing:
            self.directory.resolve_selected("conversation")
        self.assertIn("No conversation core selected", str(missing.exception))
        chosen = self.directory.select("conversation", "Mercury · B")
        self.assertEqual(chosen["id"], "p-conv-b")
        self.assertEqual(self.directory.resolve_selected("conversation")["id"], "p-conv-b")
        local = self.directory.select("local", "p-local")
        self.assertEqual(local["id"], "p-local")
        worker = self.directory.select("worker", "Worker A")
        self.assertEqual(worker["id"], "w-a")
        self.assertNotIn("mind", self.store.get("conversation"))

    def test_archived_or_missing_selection_is_not_auto_replaced(self):
        self.directory.select("conversation", "p-conv-a")
        self.personal.cards = [c for c in self.personal.cards if c["id"] != "p-conv-a"]
        with self.assertRaises(ControlRoomError) as error:
            self.directory.resolve_selected("conversation")
        self.assertIn("no longer available", str(error.exception))

    def test_worker_unavailable_does_not_block_personal_discovery(self):
        self.worker.down = True
        summary = self.directory.summary()
        self.assertTrue(summary["personal_available"])
        self.assertFalse(summary["worker_available"])
        self.assertEqual(len(summary["scopes"]["conversation"]["cards"]), 2)
        self.assertEqual(summary["scopes"]["worker"]["cards"], [])
        self.assertIn("Worker Control Room: unavailable", format_cores(summary))


class ConversationMappingTests(unittest.TestCase):
    def test_changing_core_keeps_mind_and_current_conversation_uid_continuity(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = CoreSelectionStore(Path(tmp.name) / "state.sqlite3")
        personal = FakeHost([
            card("core-a", "Core A", endpoint="p1", model="ma"),
            card("core-b", "Core B", endpoint="p1", model="mb"),
        ])
        directory = CoreDirectory(personal=personal, worker=FakeHost([]), store=store)
        directory.select("conversation", "core-a")
        calls = []
        dispatches = proxy.Dispatches(Path(tmp.name) / "mercury.sqlite3")

        class Client:
            def personal_ai(self):
                return {"id": "mind-identity-1", "name": "Hermes"}

            def simple_chat(self, mind_id, preset_id, question, *, conversation_id=None, files=None,
                            remember=True, new_conversation=False, conversation_uid=None):
                calls.append((mind_id, preset_id, conversation_id, question, conversation_uid, new_conversation))
                uid = conversation_uid or conversation_id or "uid-stable-1"
                return {"conversationId": uid, "conversationUid": uid, "reply": "ok", "memoryWarning": False}

        config = {"personal_root": tmp.name, "personal_port": 1, "state_db": str(dispatches.path),
                  "worker_root": tmp.name, "worker_port": 1, "legacy_preset_id": None}
        with patch.object(gateway, "DISPATCHES", dispatches):
            chat = gateway.MercuryChat(config=config, cores=directory)
            chat.client = Client()
            first = chat.send("discord|chat|t|u", "hello")
            self.assertEqual(first["conversationId"], "uid-stable-1")
            self.assertEqual(dispatches.thread_uid("discord|chat|t|u"), "uid-stable-1")
            directory.select("conversation", "core-b")
            second = chat.send("discord|chat|t|u", "next")
            self.assertEqual(second["conversationId"], "uid-stable-1")
            self.assertEqual(calls[1][2], "uid-stable-1")
            self.assertEqual(calls[1][4], "uid-stable-1")
            # The UID is conversation-level, not a per-card branch.
            self.assertEqual(dispatches.thread_uid("discord|chat|t|u"), "uid-stable-1")
            directory.select("conversation", "core-a")
            third = chat.send("discord|chat|t|u", "back")
            self.assertEqual(third["conversationId"], "uid-stable-1")
            self.assertEqual(calls[2][2], "uid-stable-1")
            self.assertEqual(calls[2][4], "uid-stable-1")
            # First turn creates the UID; every later turn carries it across cards.
            self.assertTrue(calls[0][5] is True)
            self.assertIsNone(calls[0][2])
            self.assertEqual([call[1] for call in calls], ["core-a", "core-b", "core-a"])
            self.assertTrue(all(call[0] == "mind-identity-1" for call in calls))


class WorkerUnavailableTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = CoreSelectionStore(Path(self.tmp.name) / "state.sqlite3")
        self.dispatches = proxy.Dispatches(Path(self.tmp.name) / "mercury.sqlite3")
        self.personal = FakeHost([card("p-conv-a", "Mercury · A")])
        self.worker = FakeHost([card("w-a", "Worker A", endpoint="w1", model="qm")])
        self.directory = CoreDirectory(personal=self.personal, worker=self.worker, store=self.store)
        self.directory.select("conversation", "p-conv-a")
        self.directory.select("worker", "w-a")

    def test_worker_down_returns_clear_error_and_chat_selection_still_works(self):
        self.worker.down = True
        with patch.object(proxy, "CORE_DIRECTORY", self.directory), \
             patch.object(proxy, "DISPATCHES", self.dispatches):
            result = proxy.lantern_start("do a thing", "workbench")
            self.assertIn("error", result)
            self.assertIn("Worker Control Room is unavailable", result["error"])
            self.directory.resolve_selected("conversation")
            listed = proxy.cores_list()
        self.assertEqual(listed["scopes"]["conversation"]["selected"]["id"], "p-conv-a")


if __name__ == "__main__":
    unittest.main()
