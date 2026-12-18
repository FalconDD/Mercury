import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mercury.control_room import ControlRoomError
from mercury.local_tasks import LocalStore, MercuryTaskService, _structured_report
from mercury.gateway import handle_mercury_inbound, _thread_key


class FakeCores:
    def resolve_selected(self, scope, *, key=None):
        if scope == "local":
            if key and key != "local-card":
                raise ControlRoomError(400, "Unknown local core card")
            return {"id": "local-card-1", "name": "Local Core", "runtimeId": "r1",
                    "cli": "r1", "provider": "configured"}
        if scope == "worker":
            if key and key != "worker-card":
                raise ControlRoomError(400, "Unknown worker core card")
            return {"id": "worker-card-1", "name": "Worker Core", "model": "m",
                    "provider": "openai-compatible", "cli": "oh-my-pi"}
        raise AssertionError(scope)


class FakeClient:
    def __init__(self):
        self.calls = []
        self.steer_error = None
        self.start_session = "session-1"
        self.events = {"events": [], "cursor": 0, "status": "running"}

    def personal_ai(self):
        return {"id": "mind-1", "name": "Hermes"}

    def request(self, method, path, body=None, timeout=None):
        self.calls.append((method, path, body))
        if path.endswith("/native/start"):
            return {"sessionId": self.start_session, "turnId": self.start_session,
                    "conversationId": "conv-native-1"}
        if path.endswith("/steer"):
            if self.steer_error:
                raise self.steer_error
            return {"status": "running", "pending": 1}
        if path.endswith("/ripcord"):
            return {"status": "requested"}
        if path.endswith("/cancel"):
            return {"status": "cancelling"}
        if path.endswith("/decide"):
            return {"status": "running"}
        if "/events?after=" in path:
            return self.events
        if path.endswith("/rollover"):
            return {"ready": True}
        raise AssertionError(path)


class LocalStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = LocalStore(Path(self.tmp.name) / "state.sqlite3")

    def tearDown(self):
        self.tmp.cleanup()

    def test_request_task_state_queue_and_steer(self):
        rid = self.store.record_request("question", "objective", "scope", "criteria")
        pending = self.store.pending_request("question")
        self.assertEqual(pending["id"], rid)
        self.store.consume_request(rid, "thread")
        task = self.store.create_task(
            thread_key="thread", objective="objective", agreed_scope="scope",
            completion_criteria="criteria", originating_conversation_id="conv",
            authorization_reference="auth", workspace_id="w", runtime_id="r",
        )
        self.assertEqual(task["state"], "STARTING_LOCAL_TASK")
        self.assertIsNotNone(self.store.active_task("thread"))
        with self.assertRaises(RuntimeError):
            self.store.create_task(
                thread_key="thread", objective="o", agreed_scope="s", completion_criteria="c",
                originating_conversation_id="conv", authorization_reference="a",
                workspace_id="w", runtime_id="r",
            )
        self.store.update(task["task_id"], state="CHAT", final_status="completed")
        self.assertIsNone(self.store.active_task("thread"))
        queue_id = self.store.enqueue("thread", "queued question", [], "m1", "u1")
        self.assertEqual(self.store.queue_count("thread"), 1)
        self.assertEqual(self.store.queued_head("thread")["id"], queue_id)
        # Exactly once: the claim takes the row, a second claimer gets nothing, and settling a
        # failed turn leaves the queue empty rather than retrying it forever.
        claimed = self.store.claim_queued("thread")
        self.assertEqual(claimed["id"], queue_id)
        self.assertIsNotNone(claimed["started_at"])
        self.assertIsNone(self.store.claim_queued("thread"))
        # A row this process still holds is no stale claim: only a dead host's started row is replayed.
        self.assertEqual(self.store.started_queued("thread"), [])
        self.store.finish_queued(queue_id, error="retry", status="failed")
        self.assertEqual(self.store.queue_count("thread"), 0)
        self.assertEqual(self.store.started_queued("thread"), [])
        steer_id = self.store.add_steer(task["task_id"], "steer text")
        self.assertEqual(self.store.next_steer(task["task_id"])["id"], steer_id)
        self.store.mark_steer(steer_id)
        self.assertIsNone(self.store.next_steer(task["task_id"]))
        self.assertTrue(self.store.claim_completion(task["task_id"]))
        self.assertFalse(self.store.claim_completion(task["task_id"]))

    def test_structured_report_parses_labels(self):
        text = "Done.\n\nOutcome: token local-ok-42\nVerified: read probe.txt\nOutstanding: none"
        parsed = _structured_report(text)
        self.assertEqual(parsed["outcome"], "token local-ok-42")
        self.assertEqual(parsed["verified"], "read probe.txt")
        self.assertEqual(parsed["outstanding"], "none")


class ServiceUnitTests(unittest.IsolatedAsyncioTestCase):
    def make_service(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        workspace = root / "workspace"
        workspace.mkdir()
        config = {
            "state_db": str(root / "state.sqlite3"),
            "personal_root": str(root / "unused"),
            "personal_port": 8877,
            "local_workspace_path": str(workspace),
            "local_workspace_id": "w1",
        }
        client = FakeClient()
        service = MercuryTaskService(config, client=client, cores=FakeCores())
        service.ensure_watcher = lambda *args, **kwargs: None
        return service, client, root

    async def test_validation_start_and_steer_fallback(self):
        service, client, _ = self.make_service()
        service.record_request("origin", "objective", "scope", "criteria")
        request = service.store.pending_request("origin")
        source = SimpleNamespace(platform="discord", chat_id="c", thread_id=None,
                                 user_id="u", message_id="m")
        task = service.start_requested_task(None, source, "discord|c||u", request, "conv-chat")
        self.assertEqual(task["state"], "LOCAL_TASK_ACTIVE")
        self.assertEqual(task["session_id"], "session-1")
        self.assertEqual(task["task_conversation_id"], "conv-native-1")
        self.assertEqual(task["originating_conversation_id"], "conv-chat")
        self.assertEqual(task["core_id"], "local-card-1")
        start_call = next(call for call in client.calls if call[1].endswith("/native/start"))
        self.assertEqual(start_call[2].get("presetId"), "local-card-1")
        self.assertNotIn("runtimeId", start_call[2])
        client.steer_error = ControlRoomError(400, "This runtime does not support mid-turn steering.")
        result = await service.steer(None, source, "discord|c||u", "be brief")
        self.assertIn("queued that instruction", result)
        self.assertIsNotNone(service.store.next_steer(task["task_id"]))

    async def test_decide_and_cancel_cleanup(self):
        service, client, _ = self.make_service()
        task = service.store.create_task(
            thread_key="thread", objective="o", agreed_scope="s", completion_criteria="c",
            originating_conversation_id="conv", authorization_reference="a",
            workspace_id="w1", runtime_id="r1",
        )
        service.store.update(task["task_id"], state="LOCAL_TASK_ACTIVE",
                             session_id="session-1", task_conversation_id="conv-native-1",
                             approval_request_id="req-1", approval_detail="ls")
        result = await service.decide(None, None, "thread", "approve")
        self.assertIn("approved", result)
        self.assertIsNone(service.store.get_task(task["task_id"])["approval_request_id"])


class GatewayCommandUnitTests(unittest.IsolatedAsyncioTestCase):
    def make_runner(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        workspace = root / "workspace"
        workspace.mkdir()
        config = {
            "state_db": str(root / "state.sqlite3"),
            "personal_root": str(root / "unused"),
            "personal_port": 8877,
            "local_workspace_path": str(workspace),
            "local_workspace_id": "w1",
        }
        client = FakeClient()
        service = MercuryTaskService(config, client=client, cores=FakeCores())
        service.ensure_watcher = lambda *args, **kwargs: None

        class Adapter:
            def __init__(self): self.sent = []
            async def send(self, chat_id, content, reply_to=None, metadata=None, **kw):
                self.sent.append(content)

        class Runner:
            def __init__(self):
                self.adapter = Adapter()
                self._mercury_task_service = service
            def _delivery_adapter_for(self, source):
                return self.adapter

        return Runner(), service, client

    def source(self):
        return SimpleNamespace(platform="discord", chat_id="c", thread_id=None,
                               user_id="u", message_id="m")

    async def test_chat_mode_commands_do_not_reach_native_or_chat(self):
        runner, service, _ = self.make_runner()
        event = SimpleNamespace(text="/status", media_urls=[], media_types=[],
                                media_filenames=[], message_id="m")
        with patch("mercury.gateway.MercuryChat") as chat:
            reply = await handle_mercury_inbound(runner, event, self.source(), False)
        self.assertIn("Chat mode", reply)
        chat.assert_not_called()

    async def test_active_task_queues_ordinary_messages_and_answers_commands(self):
        runner, service, client = self.make_runner()
        task = service.store.create_task(
            thread_key=_thread_key(self.source()), objective="Read probe", agreed_scope="read only",
            completion_criteria="report token", originating_conversation_id="conv",
            authorization_reference="auth", workspace_id="w1", runtime_id="r1",
        )
        service.store.update(task["task_id"], state="LOCAL_TASK_ACTIVE",
                             session_id="session-1", task_conversation_id="conv-native-1")
        event = SimpleNamespace(text="An unrelated chat message", media_urls=[], media_types=[],
                                media_filenames=[], message_id="q")
        with patch("mercury.gateway.MercuryChat") as chat:
            reply = await handle_mercury_inbound(runner, event, self.source(), False)
        self.assertIn("Queued", reply)
        self.assertEqual(service.store.queue_count(_thread_key(self.source())), 1)
        chat.assert_not_called()
        steer = SimpleNamespace(text="/steer be brief", media_urls=[], media_types=[],
                                media_filenames=[], message_id="s")
        self.assertIn("Steer sent", await handle_mercury_inbound(runner, steer, self.source(), False))
        status = SimpleNamespace(text="/status", media_urls=[], media_types=[],
                                 media_filenames=[], message_id="t")
        reply = await handle_mercury_inbound(runner, status, self.source(), False)
        self.assertIn("Read probe", reply)
        self.assertIn("Queued chat messages: 1", reply)


if __name__ == "__main__":
    unittest.main()
