"""Every ordinary conversational turn is one stateless Control Room simple-chat request.

Task 3 (D1/A8). Mercury used to keep a second, host-owned conversational engine
(``mercury.conversation.ConversationService``) that resumed one model execution context across
Discord turns, and an ordinary turn took that path whenever ``MERCURY_CONVERSATION_RUNTIME`` was
set. That engine is deleted: an ordinary turn is always one ``MercuryChat.send`` — one simple-chat
request from a fresh model context, carrying only the conversation's stable UID, the selected core
card and the turn's own attachments. Consecutive turns share the UID and nothing else, so changing a
core, a routing preference or a memory reminder cannot invalidate the conversation.

The agentic local-task path and the Task 1 durable queue/delivery machinery are untouched; the
tests below pin that the stateless chat turn still routes through them unchanged. Their own
behaviour stays covered by ``tests/test_mercury_stage_c.py`` and ``tests/test_mercury_notifications.py``.

Run with scripts/run_tests.sh tests/test_mercury_stateless_chat.py (or
``python3 -m unittest tests.test_mercury_stateless_chat``).
"""
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mercury import gateway, proxy
from mercury.control_room import ControlRoomClient

THREAD = "discord|chan||u"


class _Cores:
    """The selected conversation core, as ``CoreDirectory.resolve_selected`` returns it."""

    def __init__(self, card):
        self.card = card

    def resolve_selected(self, scope, *, key=None):
        return self.card


class _Client:
    """A personal host whose chat answers are canned and whose request shape is recorded."""

    def __init__(self):
        self.calls = []

    def personal_ai(self, timeout=None):
        return {"id": "mind-1", "name": "Hermes"}

    def simple_chat(self, mind_id, preset_id, question, **kwargs):
        self.calls.append({"mind_id": mind_id, "preset_id": preset_id, "question": question,
                           **kwargs})
        uid = kwargs.get("conversation_uid") or "uid-stable-1"
        return {"conversationId": uid, "conversationUid": uid, "reply": "ok",
                "memoryWarning": False}


class StatelessTurnTests(unittest.TestCase):
    """One ordinary turn is one simple-chat request; only the UID survives between turns."""

    def _chat(self, tmp, *, dispatches=None, legacy_preset_id=None, card=None):
        dispatches = dispatches or proxy.Dispatches(Path(tmp) / "mercury.sqlite3")
        patcher = patch.object(gateway, "DISPATCHES", dispatches)
        patcher.start()
        self.addCleanup(patcher.stop)
        chat = gateway.MercuryChat(
            config={"personal_root": tmp, "personal_port": 1, "state_db": str(dispatches.path),
                    "legacy_preset_id": legacy_preset_id},
            cores=_Cores(card or {"id": "core-a", "name": "Core A"}))
        chat.client = _Client()
        return chat, dispatches

    def test_a_turn_forwards_its_attachments_and_remembers_under_the_stable_uid(self):
        with tempfile.TemporaryDirectory() as tmp:
            chat, dispatches = self._chat(tmp)
            files = [{"url": "https://cdn.example/x.png", "filename": "x.png",
                      "content_type": "image/png"}]

            first = chat.send(THREAD, "hello", files)
            second = chat.send(THREAD, "next", files)

            calls = chat.client.calls
            self.assertEqual(len(calls), 2)
            # A8: the conversational submission path still carries the attachments, and every turn
            # is a remembering turn.
            self.assertTrue(all(call["files"] == files for call in calls))
            self.assertTrue(all(call["remember"] is True for call in calls))
            self.assertEqual(first["conversationId"], "uid-stable-1")
            self.assertEqual(dispatches.thread_uid(THREAD), "uid-stable-1")
            # The first turn opens the conversation; every later turn references that same UID.
            self.assertTrue(calls[0]["new_conversation"])
            self.assertIsNone(calls[0].get("conversation_id"))
            self.assertEqual(second["conversationId"], "uid-stable-1")
            self.assertEqual(calls[1]["conversation_uid"], "uid-stable-1")
            self.assertEqual(calls[1]["conversation_id"], "uid-stable-1")
            self.assertFalse(calls[1].get("new_conversation", False))

    def test_no_model_execution_context_is_carried_between_turns(self):
        with tempfile.TemporaryDirectory() as tmp:
            chat, _dispatches = self._chat(tmp)

            chat.send(THREAD, "hello")
            chat.send(THREAD, "next")

            for call in chat.client.calls:
                carried = set(call) - {"mind_id", "preset_id", "question"}
                # The only cross-turn state is the conversation UID: never a session, a turn id, a
                # summary or a reminder preference a previous model context could be resumed from.
                self.assertNotIn("session", " ".join(carried).lower())
                self.assertNotIn("turn", " ".join(carried).lower())
                self.assertNotIn("reminder", " ".join(carried).lower())
            # Each turn is its own question, from a fresh context; the UID alone is shared.
            self.assertEqual([call["question"] for call in chat.client.calls], ["hello", "next"])
            self.assertEqual(chat.client.calls[1]["conversation_uid"], "uid-stable-1")

    def test_a_changed_routing_preference_never_changes_the_conversation_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            first_chat, dispatches = self._chat(tmp, legacy_preset_id=None)
            first_chat.send(THREAD, "hello")
            uid = dispatches.thread_uid(THREAD)
            self.assertEqual(uid, "uid-stable-1")

            # A different legacy preset preference, and a different selected card: the conversation
            # keeps its identity and the turn still names the card that is selected now.
            second_chat, _same = self._chat(tmp, dispatches=dispatches,
                                            legacy_preset_id="an-old-preset",
                                            card={"id": "core-b", "name": "Core B"})
            second_chat.send(THREAD, "next")

            call = second_chat.client.calls[0]
            self.assertEqual(dispatches.thread_uid(THREAD), uid)
            self.assertEqual(call["conversation_uid"], uid)
            self.assertEqual(call["conversation_id"], uid)
            self.assertEqual(call["preset_id"], "core-b")
            self.assertEqual(call["core"]["id"], "core-b")


class StatelessRoutingTests(unittest.IsolatedAsyncioTestCase):
    """The inbound pipeline routes an ordinary message to the stateless chat turn, always."""

    def _source(self):
        return SimpleNamespace(platform="discord", chat_id="chan", thread_id=None,
                               user_id="u", message_id="m")

    def _event(self, text="hi"):
        return SimpleNamespace(text=text, media_urls=[], media_types=[],
                               media_filenames=[], message_id="m")

    def _runner(self, store=None):
        store = store or SimpleNamespace(active_task=lambda key: None,
                                         pending_request=lambda text: None)
        return SimpleNamespace(
            _mercury_task_service=SimpleNamespace(recover=AsyncMock(), store=store),
            # A stub: the real ReviewService would open the deployment's state database.
            _mercury_review_service=SimpleNamespace(recover=lambda: None))

    async def test_an_ordinary_turn_reaches_the_stateless_chat_turn_whatever_the_flag_says(self):
        for value in ("1", "0", ""):
            with self.subTest(flag=value), \
                 patch.dict(os.environ, {"MERCURY_CONVERSATION_RUNTIME": value}), \
                 patch.object(gateway, "handle_mercury_event",
                              AsyncMock(return_value="REPLY")) as event:
                reply = await gateway.dispatch_mercury_input(
                    self._runner(), self._event(), self._source(), {"id": None})
                self.assertEqual(reply, "REPLY")
                event.assert_awaited_once()

    def test_the_competing_conversation_engine_no_longer_exists(self):
        # The flag and the module it selected are gone, so no configuration can bring the
        # persistent-context engine back alongside the stateless turn.
        self.assertFalse(hasattr(gateway, "CONVERSATION_RUNTIME_ENV"))
        self.assertIsNone(importlib.util.find_spec("mercury.conversation"))

    async def test_an_active_local_task_still_owns_the_conversation(self):
        queued = []
        store = SimpleNamespace(active_task=lambda key: {"task_id": "t", "state": "RUNNING"},
                                pending_request=lambda text: None,
                                enqueue=lambda *args: queued.append(args))

        reply = await gateway.dispatch_mercury_input(
            self._runner(store), self._event(), self._source(), {"id": None})

        self.assertIn("Queued for conversation", reply)
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0][1], "hi")

    async def test_a_queued_message_is_claimed_and_settled_exactly_once(self):
        settled = []
        store = SimpleNamespace(
            active_task=lambda key: None, pending_request=lambda text: None,
            claim_queued=lambda thread_key, queue_id: {"id": queue_id},
            finish_queued=lambda queue_id, error=None, status="done":
                settled.append((queue_id, error, status)))
        event = self._event()
        event._mercury_queue_id = 7

        with patch.object(gateway, "handle_mercury_event", AsyncMock(return_value="REPLY")):
            reply = await gateway.handle_mercury_inbound(self._runner(store), event, self._source())

        self.assertEqual(reply, "REPLY")
        self.assertEqual(settled, [(7, None, "done")])


class WorkerMemoryLimitTests(unittest.TestCase):
    """A caller's memory limit is honoured, whatever page the host returns."""

    def test_the_host_page_is_capped_to_the_caller_limit(self):
        client = ControlRoomClient(Path("/nonexistent"))
        client.request = lambda *args, **kwargs: {"memories": [{"id": str(i)} for i in range(10)]}

        capped = client.worker_memory("mind-1", "q", limit=3)

        self.assertEqual([memory["id"] for memory in capped["memories"]], ["0", "1", "2"])

    def test_the_proxy_read_normalises_and_passes_the_limit_through(self):
        captured = {}

        def fake(mind_id, query="", *, limit=6):
            captured.update(mind_id=mind_id, query=query, limit=limit)
            return {"memories": [{"id": str(i), "text": "t"} for i in range(20)]}

        with patch.object(proxy, "WORKER", SimpleNamespace(worker_memory=fake)), \
             patch.object(proxy, "WORKER_MIND", "mind-1"):
            bounded = proxy.worker_memory_read("q", limit=4)
            clamped = proxy.worker_memory_read("q", limit=99)

        self.assertEqual(captured["limit"], 12)
        self.assertEqual(bounded["count"], 4)
        self.assertEqual(clamped["count"], 12)


if __name__ == "__main__":
    unittest.main()
