"""Behaviour contract for the adapter's turn loop (``BaseAdapter.handle_message``).

The messenger side of the transport seam: one message runs one turn through Mercury's
dispatcher and its answer goes back as the ledgered final reply; messages that arrive
while a turn holds the conversation are parked (first in the pending slot, later ones in
the host's overflow FIFO), recorded durably and acknowledged, then run in arrival order.
"""
from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import mercury.gateway
from mercury.host import MercuryHost
from mercury.platform import Platform
from mercury.source import SessionSource
from mercury.transport import BaseAdapter, MessageEvent, SendResult

CONVERSATION = "chan-1"
KEY = f"discord|{CONVERSATION}||user-1"


class RecordingAdapter(BaseAdapter):
    """A concrete adapter that records every send instead of reaching a platform."""

    def __init__(self, platform=Platform.DISCORD, *, refuse=False):
        super().__init__(platform)
        self.sent: list[tuple[str, str, object, dict]] = []
        self.refuse = refuse

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        self._connected = True
        return True

    async def disconnect(self) -> None:
        self._connected = False

    async def _send_impl(self, chat_id, content, *, reply_to=None, metadata=None):
        self.sent.append((chat_id, content, reply_to, dict(metadata or {})))
        if self.refuse:
            return SendResult(success=False, error="channel closed")
        return SendResult(success=True, message_id=f"sent-{len(self.sent)}")


class StubStore:
    """The durable queue, in memory: enough to see a follow-up recorded before its ack."""

    def __init__(self):
        self.rows: list[dict] = []

    def enqueue(self, thread_key, text, files, message_id, user_id):
        self.rows.append({"thread_key": thread_key, "text": text, "message_id": message_id})
        return len(self.rows)

    def active_task(self, thread_key):
        return None


def _event(text, message_id):
    return MessageEvent(
        text=text,
        source=SessionSource(platform=Platform.DISCORD, chat_id=CONVERSATION, user_id="user-1"),
        message_id=message_id,
    )


async def _wait_for(predicate, timeout=5.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return predicate()


class TurnLoopTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.host = MercuryHost()
        self.adapter = RecordingAdapter()
        self.store = StubStore()
        self.host._mercury_task_service = SimpleNamespace(store=self.store)

    def _bind(self, dispatcher):
        """Bind the adapter and stand in for Mercury's dispatcher for the whole test.

        The patch must outlive ``handle_message``: the turn runs in its own task, which
        would otherwise reach the real dispatcher after ``handle_message`` returned.
        """
        self.host.register_adapter(self.adapter)
        patcher = patch.object(mercury.gateway, "handle_mercury_inbound", dispatcher)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_a_message_runs_a_turn_and_sends_the_ledgered_reply(self):
        seen = []

        async def dispatcher(runner, event, source, is_internal=False):
            seen.append((event.text, source.chat_id))
            return f"reply:{event.text}"

        self._bind(dispatcher)
        await self.adapter.handle_message(_event("hello", "m-1"))
        self.assertTrue(await _wait_for(lambda: self.adapter.sent), self.adapter.sent)
        self.assertEqual(seen, [("hello", CONVERSATION)])
        self.assertEqual(self.adapter.sent, [(CONVERSATION, "reply:hello", "m-1", {"notify": True})])
        self.assertEqual(self.adapter._session_tasks, {})  # the conversation is free again

    async def test_follow_ups_wait_in_the_slot_then_the_overflow_and_run_in_order(self):
        release = asyncio.Event()
        seen = []

        async def dispatcher(runner, event, source, is_internal=False):
            seen.append(event.text)
            if event.text == "first":
                await release.wait()
            return f"reply:{event.text}"

        second, third = _event("second", "m-2"), _event("third", "m-3")
        self._bind(dispatcher)
        await self.adapter.handle_message(_event("first", "m-1"))
        self.assertTrue(await _wait_for(lambda: seen == ["first"]), seen)

        await self.adapter.handle_message(second)
        await self.adapter.handle_message(third)
        # The first follow-up takes the single slot, the next one the host's FIFO overflow.
        self.assertIs(self.adapter._pending_messages[KEY], second)
        self.assertEqual(self.host._overflow_queue(KEY), [third])
        # Both were recorded durably before their ack promised a next turn.
        self.assertEqual([row["text"] for row in self.store.rows], ["second", "third"])
        acks = [content for _, content, _, _ in self.adapter.sent if content.startswith("Queued")]
        self.assertEqual(len(acks), 2, self.adapter.sent)

        release.set()
        self.assertTrue(await _wait_for(lambda: seen == ["first", "second", "third"]), seen)
        self.assertTrue(await _wait_for(lambda: len(self.adapter.sent) == 5), self.adapter.sent)
        replies = [c for _, c, _, _ in self.adapter.sent if c.startswith("reply:")]
        self.assertEqual(replies, ["reply:first", "reply:second", "reply:third"])
        # Every remembered turn is answered once, in arrival order, and nothing is stranded.
        self.assertEqual(self.adapter._pending_messages, {})
        self.assertEqual(self.host._overflow_queue(KEY), [])
        self.assertEqual(self.adapter._session_tasks, {})

    async def test_a_turn_that_raises_still_answers_and_frees_the_conversation(self):
        async def dispatcher(runner, event, source, is_internal=False):
            raise RuntimeError("the host is down")

        self._bind(dispatcher)
        with self.assertLogs("mercury.transport.base", level="ERROR"):
            await self.adapter.handle_message(_event("hello", "m-1"))
            self.assertTrue(await _wait_for(lambda: self.adapter.sent), self.adapter.sent)
        (_, content, reply_to, metadata) = self.adapter.sent[0]
        self.assertTrue(content.strip())
        self.assertEqual(reply_to, "m-1")
        self.assertEqual(metadata, {"notify": True})
        self.assertEqual(self.adapter._session_tasks, {})

    async def test_an_unbound_adapter_drops_inbound_without_running_anything(self):
        adapter = RecordingAdapter()
        with self.assertLogs("mercury.transport.base", level="ERROR"):
            await adapter.handle_message(_event("hello", "m-1"))
        self.assertEqual(adapter.sent, [])
        self.assertEqual(adapter._session_tasks, {})

    async def test_a_refused_reply_is_logged_not_raised(self):
        self.adapter.refuse = True

        async def dispatcher(runner, event, source, is_internal=False):
            return "reply:hello"

        self._bind(dispatcher)
        with self.assertLogs("mercury.transport.base", level="ERROR") as logs:
            await self.adapter.handle_message(_event("hello", "m-1"))
            self.assertTrue(await _wait_for(lambda: self.adapter.sent), self.adapter.sent)
        self.assertTrue(any("refused" in line for line in logs.output), logs.output)

    async def test_stop_cancels_an_inflight_turn(self):
        started = asyncio.Event()

        async def dispatcher(runner, event, source, is_internal=False):
            started.set()
            await asyncio.sleep(3600)

        self._bind(dispatcher)
        await self.adapter.handle_message(_event("hello", "m-1"))
        await asyncio.wait_for(started.wait(), 5.0)
        self.assertIn(KEY, self.adapter._session_tasks)
        await self.host.stop()
        self.assertEqual(self.adapter._session_tasks, {})
        self.assertEqual(self.adapter.sent, [])  # a cancelled turn answers nothing
