"""Behaviour contract for the host runner Mercury's core is written against.

``mercury.host.MercuryHost`` is the object the ported core reaches for: the
delivery-adapter lookup (fail-closed), the supervised background tasks, and the
busy-path overflow queue. These tests exercise each of those in isolation — no
messenger, no gateway, no donor tree.
"""
from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import mercury.host as host_module
from mercury.host import MercuryHost
from mercury.platform import Platform
from mercury.transport import BaseAdapter, SendResult


class FakeAdapter(BaseAdapter):
    """A minimal connected-able adapter; enough for lookup and queueing."""

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        self._connected = True
        return True

    async def disconnect(self) -> None:
        self._connected = False

    async def _send_impl(self, chat_id, content, *, reply_to=None, metadata=None):
        return SendResult(success=True, message_id="msg-1")


def _source(platform):
    """A bare inbound-source stand-in: the host only reads ``.platform``."""
    return SimpleNamespace(platform=platform)


class DeliveryAdapterLookupTests(unittest.TestCase):
    def test_adapter_answers_only_while_connected(self):
        host = MercuryHost()
        adapter = FakeAdapter(Platform.DISCORD)
        host.register_adapter(adapter)
        # Registered but not connected: fail closed rather than queue against a dead bot.
        self.assertIsNone(host._delivery_adapter_for(_source(Platform.DISCORD)))
        adapter._connected = True
        self.assertIs(host._delivery_adapter_for(_source(Platform.DISCORD)), adapter)

    def test_another_platform_never_borrows_the_adapter(self):
        host = MercuryHost()
        adapter = FakeAdapter(Platform.DISCORD)
        adapter._connected = True
        host.register_adapter(adapter)
        self.assertIsNone(host._delivery_adapter_for(_source(Platform.TELEGRAM)))

    def test_source_without_a_platform_answers_nothing(self):
        host = MercuryHost()
        adapter = FakeAdapter(Platform.DISCORD)
        adapter._connected = True
        host.register_adapter(adapter)
        self.assertIsNone(host._delivery_adapter_for(None))
        self.assertIsNone(host._delivery_adapter_for(SimpleNamespace()))

    def test_a_plain_string_platform_resolves_like_the_enum(self):
        host = MercuryHost()
        adapter = FakeAdapter(Platform.DISCORD)
        adapter._connected = True
        host.register_adapter(adapter)
        self.assertIs(host._delivery_adapter_for(_source("discord")), adapter)

    def test_registration_keyed_by_platform(self):
        host = MercuryHost()
        discord = FakeAdapter(Platform.DISCORD)
        telegram = FakeAdapter(Platform.TELEGRAM)
        host.register_adapter(discord)
        host.register_adapter(telegram)
        # Re-registering a platform replaces the previous adapter (one bot per platform).
        replacement = FakeAdapter(Platform.DISCORD)
        host.register_adapter(replacement)
        self.assertEqual(set(host.adapters()), {replacement, telegram})
        self.assertIs(host.adapter_for_platform(Platform.DISCORD), replacement)
        self.assertIs(host.adapter_for_platform("discord"), replacement)
        self.assertIsNone(host.adapter_for_platform(Platform.SLACK))


class OverflowQueueTests(unittest.TestCase):
    def setUp(self):
        self.host = MercuryHost()
        self.adapter = FakeAdapter(Platform.DISCORD)

    def test_queue_is_per_conversation_and_stable(self):
        first = self.host._overflow_queue("chan-1")
        first.append("a")
        self.assertEqual(self.host._overflow_queue("chan-1"), ["a"])
        self.assertEqual(self.host._overflow_queue("chan-2"), [])

    def test_stage_moves_the_head_into_the_pending_slot_in_order(self):
        overflow = self.host._overflow_queue("chan-1")
        overflow.extend(["first", "second"])
        self.assertTrue(self.host._stage_next_queued_event("chan-1", self.adapter))
        self.assertEqual(self.adapter._pending_messages["chan-1"], "first")
        self.assertEqual(overflow, ["second"])
        # The slot is occupied, so the second follow-up waits — that item is the next turn.
        self.assertFalse(self.host._stage_next_queued_event("chan-1", self.adapter))
        self.assertEqual(overflow, ["second"])
        del self.adapter._pending_messages["chan-1"]
        self.assertTrue(self.host._stage_next_queued_event("chan-1", self.adapter))
        self.assertEqual(self.adapter._pending_messages["chan-1"], "second")
        self.assertEqual(overflow, [])

    def test_stage_does_nothing_without_work_or_a_slot(self):
        self.assertFalse(self.host._stage_next_queued_event("empty", self.adapter))
        self.host._overflow_queue("chan-1").append("waits")
        self.assertFalse(self.host._stage_next_queued_event("chan-1", None))
        self.assertFalse(self.host._stage_next_queued_event("chan-1", SimpleNamespace()))
        # A rejected stage leaves the item in the overflow: it is never dropped.
        self.assertEqual(self.host._overflow_queue("chan-1"), ["waits"])


class SupervisionTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_clean_return_is_not_respawned(self):
        host = MercuryHost()
        host._running = True
        calls = []

        async def body():
            calls.append(1)

        host._spawn_supervised(body, "t")
        await asyncio.sleep(0.05)
        self.assertEqual(calls, [1])
        self.assertEqual(host._background_tasks, set())

    async def test_a_crash_while_stopped_is_not_respawned(self):
        host = MercuryHost()  # _running stays False
        calls = []

        async def body():
            calls.append(1)
            raise RuntimeError("boom")

        with patch.object(host_module, "_SUPERVISED_BACKOFF_SECONDS", 0.0):
            host._spawn_supervised(body, "t")
            await asyncio.sleep(0.05)
        self.assertEqual(calls, [1])

    async def test_a_crash_is_logged_and_respawned(self):
        host = MercuryHost()
        host._running = True
        recovered = asyncio.Event()
        calls = []

        async def body():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("boom")
            recovered.set()

        with patch.object(host_module, "_SUPERVISED_BACKOFF_SECONDS", 0.0):
            with self.assertLogs("mercury.host", level="ERROR") as logs:
                host._spawn_supervised(body, "t")
                await asyncio.wait_for(recovered.wait(), 5.0)
        self.assertEqual(calls, [1, 1])
        self.assertTrue(any("died" in line for line in logs.output), logs.output)

    async def test_a_rapid_crash_loop_gives_up_and_reports(self):
        host = MercuryHost()
        host._running = True
        gave_up = asyncio.Event()
        calls = []

        async def body():
            calls.append(1)
            raise RuntimeError("boom")

        def on_give_up(name):
            gave_up.set()

        with patch.object(host_module, "_SUPERVISED_BACKOFF_SECONDS", 0.0):
            host._spawn_supervised(body, "t", on_give_up=on_give_up)
            await asyncio.wait_for(gave_up.wait(), 5.0)
        # The original attempt plus every respawn the budget allowed, then no more.
        self.assertEqual(len(calls), host_module._MAX_SUPERVISED_RESTARTS + 1)
        await asyncio.sleep(0.05)
        self.assertEqual(len(calls), host_module._MAX_SUPERVISED_RESTARTS + 1)

    async def test_a_healthy_run_resets_the_crash_budget(self):
        host = MercuryHost()
        host._running = True
        recovered = asyncio.Event()
        calls = []

        async def body():
            calls.append(1)
            if len(calls) == 1:
                await asyncio.sleep(0.02)  # a healthy run before the crash
                raise RuntimeError("late crash")
            recovered.set()

        with patch.object(host_module, "_SUPERVISED_BACKOFF_SECONDS", 0.0):
            with patch.object(host_module, "_SUPERVISED_HEALTHY_SECONDS", 0.0):
                # Budget already spent, but the healthy run resets it, so a respawn still comes.
                host._spawn_supervised(body, "t", _attempt=host_module._MAX_SUPERVISED_RESTARTS)
                await asyncio.wait_for(recovered.wait(), 5.0)
        self.assertEqual(calls, [1, 1])

    async def test_stop_cancels_tasks_and_disconnects_adapters(self):
        host = MercuryHost()
        adapter = FakeAdapter(Platform.DISCORD)
        await adapter.connect()
        host.register_adapter(adapter)
        started = asyncio.Event()

        async def forever():
            started.set()
            await asyncio.sleep(3600)

        host._running = True
        task = host._spawn_supervised(forever, "watcher")
        await asyncio.wait_for(started.wait(), 5.0)
        await host.stop()
        await asyncio.sleep(0)
        self.assertFalse(host._running)
        self.assertTrue(task.cancelled(), "a supervised task must be cancelled on stop")
        self.assertFalse(adapter.connected)

    async def test_stop_survives_a_failing_disconnect(self):
        class BadDisconnect(FakeAdapter):
            async def disconnect(self):
                raise RuntimeError("socket already gone")

        host = MercuryHost()
        host.register_adapter(BadDisconnect(Platform.DISCORD))
        with self.assertLogs("mercury.host", level="ERROR"):
            await host.stop()  # one adapter's failure must not abort the shutdown
