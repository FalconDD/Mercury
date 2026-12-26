"""Lifecycle restart notices: the two user-visible messages a Mercury restart posts.

Covers ``mercury.notify``'s bounded lifecycle sender and both hook points: the shutdown notice on
``MercuryHost.stop()`` (before turns are cancelled and adapters disconnected) and the startup
notice after Discord READY (``mercury.gateway.announce_online_when_ready``, exactly once per
startup). Deterministic synchronisation only: ``asyncio.Event`` and call-order recording — the one
``sleep(0)`` is a loop yield so a coroutine can reach its await, never wall-clock timing.
"""
from __future__ import annotations

import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from mercury import gateway as gateway_module
from mercury import notify as notify_module
from mercury.gateway import announce_online_when_ready
from mercury.host import MercuryHost
from mercury.notify import RESTART_NOTICE_ONLINE, RESTART_NOTICE_SHUTDOWN
from mercury.platform import Platform
from mercury.transport import BaseAdapter, SendResult

HOME_ENV = {"DISCORD_HOME_CHANNEL": "home-channel-id"}


class RecordingAdapter(BaseAdapter):
    """A connected adapter that records every outbound call in order."""

    def __init__(self, *, send_error=None, wedge=False) -> None:
        super().__init__(Platform.DISCORD, name="recording")
        self.calls: list[tuple] = []
        self.send_error = send_error
        self.wedge = wedge
        self._ready = asyncio.Event()
        self._connected = True

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        self._connected = True
        return True

    async def disconnect(self) -> None:
        self.calls.append(("disconnect",))
        self._connected = False

    async def cancel_session_turns(self) -> None:
        self.calls.append(("cancel_turns",))
        await super().cancel_session_turns()

    async def _send_impl(self, chat_id, content, *, reply_to=None, metadata=None):  # noqa: ANN001
        self.calls.append(("send", str(chat_id), content))
        if self.wedge:
            await asyncio.Event().wait()  # never resolves; the caller's bound must fire
        if self.send_error is not None:
            raise self.send_error
        return SendResult(success=True, message_id="msg-1")


def _host(adapter) -> MercuryHost:
    host = MercuryHost({})
    host._running = True
    host.register_adapter(adapter)
    return host


def _sends(adapter) -> list[tuple]:
    return [call for call in adapter.calls if call[0] == "send"]


class ShutdownNoticeTests(unittest.IsolatedAsyncioTestCase):
    async def test_notice_sent_once_before_turns_cancelled_and_disconnect(self):
        adapter = RecordingAdapter()
        host = _host(adapter)
        with patch.dict(os.environ, HOME_ENV, clear=False):
            await host.stop()
        sends = _sends(adapter)
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0][1:], ("home-channel-id", RESTART_NOTICE_SHUTDOWN))
        kinds = [call[0] for call in adapter.calls]
        self.assertLess(kinds.index("send"), kinds.index("cancel_turns"))
        self.assertLess(kinds.index("cancel_turns"), kinds.index("disconnect"))

    async def test_failed_send_does_not_block_or_fail_the_stop(self):
        adapter = RecordingAdapter(send_error=RuntimeError("wire down"))
        host = _host(adapter)
        with patch.dict(os.environ, HOME_ENV, clear=False):
            await asyncio.wait_for(host.stop(), timeout=5)  # must return on its own
        self.assertIn("disconnect", [call[0] for call in adapter.calls])

    async def test_wedged_send_is_bounded(self):
        adapter = RecordingAdapter(wedge=True)
        host = _host(adapter)
        with patch.dict(os.environ, HOME_ENV, clear=False), \
                patch.object(notify_module, "LIFECYCLE_NOTICE_TIMEOUT_SECONDS", 0.05):
            await asyncio.wait_for(host.stop(), timeout=5)  # the bound fires, the stop proceeds
        self.assertIn("disconnect", [call[0] for call in adapter.calls])

    async def test_no_home_channel_configured_stays_silent(self):
        adapter = RecordingAdapter()
        host = _host(adapter)
        env = {key: value for key, value in os.environ.items()
               if key not in ("DISCORD_HOME_CHANNEL", "DISCORD_HOME_CHANNEL_THREAD_ID")}
        with patch.dict(os.environ, env, clear=True):
            await host.stop()
        self.assertEqual(_sends(adapter), [])
        self.assertIn("disconnect", [call[0] for call in adapter.calls])


class StartupNoticeTests(unittest.IsolatedAsyncioTestCase):
    async def test_notice_waits_for_ready_then_posts_once(self):
        adapter = RecordingAdapter()
        host = _host(adapter)
        with patch.dict(os.environ, HOME_ENV, clear=False):
            task = asyncio.create_task(announce_online_when_ready(host))
            await asyncio.sleep(0)  # one loop yield so the task reaches its READY wait
            self.assertFalse(task.done())  # not posted while Discord is not READY
            self.assertEqual(_sends(adapter), [])
            adapter._ready.set()
            await asyncio.wait_for(task, timeout=5)
        sends = _sends(adapter)
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0][1:], ("home-channel-id", RESTART_NOTICE_ONLINE))

    async def test_no_duplicate_across_repeat_and_simulated_restart(self):
        adapter = RecordingAdapter()
        adapter._ready.set()
        host = _host(adapter)
        with patch.dict(os.environ, HOME_ENV, clear=False):
            await announce_online_when_ready(host)
            await announce_online_when_ready(host)  # a duplicate spawn must not post twice
            self.assertEqual(len(_sends(adapter)), 1)
            # A restart is a new process: the next host owes exactly one notice of its own.
            second_adapter = RecordingAdapter()
            second_adapter._ready.set()
            await announce_online_when_ready(_host(second_adapter))
        self.assertEqual(len(_sends(second_adapter)), 1)

    async def test_failed_or_slow_ready_spends_the_notice_without_retry(self):
        adapter = RecordingAdapter()  # _ready never set within the bound
        host = _host(adapter)
        with patch.dict(os.environ, HOME_ENV, clear=False), \
                patch.object(gateway_module, "ONLINE_NOTICE_READY_TIMEOUT", 0.05):
            await asyncio.wait_for(announce_online_when_ready(host), timeout=5)
            self.assertEqual(_sends(adapter), [])
            adapter._ready.set()
            await announce_online_when_ready(host)  # a respawn: the claim is already spent
            self.assertEqual(_sends(adapter), [])

    async def test_no_discord_adapter_stays_silent(self):
        host = MercuryHost({})
        host._running = True
        with patch.dict(os.environ, HOME_ENV, clear=False):
            await asyncio.wait_for(announce_online_when_ready(host), timeout=5)
        self.assertTrue(host._mercury_online_noticed)  # the claim is still spent


class SpawnOrderTests(unittest.IsolatedAsyncioTestCase):
    async def test_online_notice_is_spawned_after_the_replay_path(self):
        host = MercuryHost({})
        host._running = True
        names: list[str] = []
        real_spawn = host._spawn_supervised

        def tracking_spawn(factory, name, **kwargs):
            names.append(name)
            return real_spawn(factory, name, **kwargs)

        host._spawn_supervised = tracking_spawn  # an instance attribute shadows the method

        async def fake_watch(runner):
            return None

        async def fake_replay(runner):
            return None

        with patch.object(gateway_module, "notifier_for",
                          lambda runner: SimpleNamespace(watch=fake_watch)), \
                patch.object(gateway_module, "_replay_queued_input", fake_replay), \
                patch.dict(os.environ, HOME_ENV, clear=False):
            gateway_module.spawn_mercury_notifier(host)
        self.assertEqual(names, ["mercury_notify_watcher", "mercury_queue_replay",
                                 "mercury_online_notice"])
        await asyncio.gather(*host._background_tasks, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()