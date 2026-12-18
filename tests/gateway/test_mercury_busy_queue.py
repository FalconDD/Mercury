"""Follow-ups that arrive while a Mercury chat turn runs are queued, then run in arrival order.

Regression for the stranded-FIFO bug: while a Mercury turn held the session, the base adapter's
busy handler put the FIRST follow-up in its single pending slot and every later one in the
runner's FIFO overflow (``SessionState.conversation.queued_events``). The promotion of that
overflow back into the slot lived only on the native agent turn path, which the Mercury path
returns before, so the 2nd+ messages sat in the overflow forever — never drained, silently lost.
The same turn also told the user it was "Interrupting current task" when there was no agent to
interrupt and the message had simply been queued.

Second regression, same queue: the live gateway builds a session authority at startup
(``initialize_gateway_runtime``), and the adapter hands a busy follow-up to that shared runtime
(``session_ingress_burst.shared_runtime_owns_input``) instead of its own queue. A Mercury turn never enters the
authority's FIFO — its branch returns before the admission — so the authority ran the follow-up
concurrently with the running turn and the host's per-conversation single-flight refused it with
"A reply is already running in this conversation", before the first turn had even answered.
"""
import asyncio
import contextlib
import os
import sqlite3
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.session import SessionSource
from mercury.control_room import ControlRoomClient, ControlRoomError
from mercury.gateway import _chat_error_reply
from plugins.platforms.discord.adapter import DiscordAdapter


class _Store:
    def active_task(self, thread_key):
        return None

    def pending_request(self, text):
        return None

    def consume_request(self, *args):
        pass


class _TaskService:
    def __init__(self):
        self.store = _Store()

    async def recover(self, runner, source, thread_key):
        return None


class _ReviewService:
    def recover(self):
        return None

    def pending_request(self, text):
        return None

    def pending_notice(self):
        return None

    def status_text(self):
        return ""


def _write_shot(path):
    """Sync on purpose: an async test must not call ``open`` (blocking call in async function)."""
    with open(path, "wb") as handle:
        handle.write(b"\x89PNG\r\n\x1a\nnot-a-real-png")


async def _wait_for(predicate, timeout=10.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return predicate()


@contextlib.contextmanager
def _mercury_runner(tmp, *, authority=False):
    """The real Discord entry path on a Mercury runner, yielding ``(adapter, delivered)``.

    *authority* mirrors the live gateway, which builds a session authority at startup
    (``initialize_gateway_runtime``); a bare test runner has none."""
    env = {
        "HERMES_HOME": tmp,
        "MERCURY_CHAT_ENABLED": "1",
        "MERCURY_PERSONAL_ROOT": os.path.join(tmp, "personal-root"),
        "MERCURY_PRESET_ID": "test-preset",
    }
    with patch.dict(os.environ, env):
        runner = GatewayRunner(GatewayConfig(platforms={
            Platform.DISCORD: PlatformConfig(enabled=True, typing_indicator=False),
        }))
        if authority:
            runner.session_authority = SimpleNamespace(profile_id="test-profile", epoch=1)
        adapter = DiscordAdapter(PlatformConfig(enabled=True, typing_indicator=False))
        delivered = []

        async def fake_send(chat_id, content, reply_to=None, metadata=None, **kwargs):
            delivered.append(content)
            return SimpleNamespace(success=True, message_id="sent", error=None)

        async def no_typing(*args, **kwargs):
            return None

        adapter.send = fake_send
        adapter.send_typing = no_typing
        runner.adapters = {Platform.DISCORD: adapter}
        runner._is_user_authorized = lambda source, **kwargs: True
        runner._mercury_task_service = _TaskService()
        runner._mercury_review_service = _ReviewService()
        adapter.set_message_handler(runner._handle_message)
        adapter.set_busy_session_handler(runner._primary_busy_session_handler())
        yield adapter, delivered


def _event(text, message_id, media=None):
    return MessageEvent(
        text=text, message_type=MessageType.TEXT,
        source=SessionSource(platform=Platform.DISCORD, chat_type="dm",
                             chat_id="busy-queue-chat", user_id="busy-queue-user"),
        message_id=message_id,
        media_urls=[media] if media else [],
        media_types=["image/png"] if media else [],
        media_filenames=["shot.png"] if media else [],
    )


class MercuryBusyQueueTest(unittest.IsolatedAsyncioTestCase):
    async def test_follow_ups_during_a_mercury_turn_run_in_arrival_order_once_each(self):
        with tempfile.TemporaryDirectory() as tmp:
            shot = os.path.join(tmp, "shot.png")
            _write_shot(shot)
            with _mercury_runner(tmp) as (adapter, delivered):
                seen = []
                release_first = threading.Event()

                def fake_send_chat(self, thread_key, question, files=None):
                    seen.append((thread_key, question, files))
                    if question == "first":
                        release_first.wait(10)  # hold the first turn open while the follow-ups arrive
                    return {"reply": f"reply:{question}", "conversationId": "conv-1", "memoryWarning": False}

                with patch("mercury.gateway.MercuryChat.send", new=fake_send_chat):
                    await adapter.handle_message(_event("first", "m-1"))
                    self.assertTrue(await _wait_for(lambda: [q for _, q, _ in seen] == ["first"]),
                                    f"first Mercury turn never started: {seen}")
                    await adapter.handle_message(_event("second", "m-2", media=shot))
                    await adapter.handle_message(_event("third", "m-3"))
                    release_first.set()
                    self.assertTrue(await _wait_for(lambda: len(seen) == 3),
                                    f"a queued follow-up was never run: {seen}")
                    self.assertTrue(await _wait_for(lambda: len(delivered) >= 3),
                                    f"replies were not delivered: {delivered}")
                    tasks = [t for t in list(getattr(adapter, "_session_tasks", {}).values()) if not t.done()]
                    if tasks:
                        await asyncio.gather(*tasks, return_exceptions=True)

                # Arrival order, each exactly once: no loss, no duplicate processing.
                self.assertEqual([q for _, q, _ in seen], ["first", "second", "third"])
                # Every turn carried the same conversation thread key (the UID carrier).
                self.assertEqual(len({key for key, _, _ in seen}), 1)
                # The attachment travelled with its own queued turn, unmerged and un-reassigned.
                self.assertEqual([f["name"] for f in (seen[1][2] or [])], ["shot.png"])
                self.assertEqual((seen[1][2] or [{}])[0]["mime"], "image/png")
                self.assertEqual(seen[2][2] or [], [])  # the media turn did not leak into the next one
                # Each turn's own reply reached the user, in order.
                self.assertEqual([c.splitlines()[0] for c in delivered if c.startswith("reply:")],
                                 ["reply:first", "reply:second", "reply:third"])
                # The busy ack tells the truth: the follow-up was queued, nothing was interrupted.
                acks = [c for c in delivered if not c.startswith("reply:")]
                self.assertTrue(acks, f"no busy ack delivered: {delivered}")
                self.assertTrue(any("Queued for the next turn" in ack for ack in acks), acks)
                self.assertFalse(any("Interrupting" in ack for ack in acks), acks)

    async def test_a_follow_up_is_queued_when_a_session_authority_owns_the_runtime(self):
        """The live gateway has a session authority; a Mercury follow-up must still be queued.

        The authority cannot order a Mercury turn — the Mercury branch returns before its
        admission — so handing it a busy follow-up runs that follow-up concurrently with the
        running turn, and the host's per-conversation single-flight refuses it ("A reply is
        already running in this conversation") before the first turn has answered.
        """
        with tempfile.TemporaryDirectory() as tmp:
            shot = os.path.join(tmp, "shot.png")
            _write_shot(shot)
            with _mercury_runner(tmp, authority=True) as (adapter, delivered):
                seen = []
                lock = threading.Lock()
                state = {"inflight": 0, "max_inflight": 0}
                release_first = threading.Event()

                def fake_send_chat(self, thread_key, question, files=None):
                    with lock:
                        seen.append((thread_key, question, files))
                        state["inflight"] += 1
                        state["max_inflight"] = max(state["max_inflight"], state["inflight"])
                    try:
                        if question == "first":
                            release_first.wait(10)  # hold the turn open while the follow-ups arrive
                        return {"reply": f"reply:{question}", "conversationId": "conv-1",
                                "memoryWarning": False}
                    finally:
                        with lock:
                            state["inflight"] -= 1

                with patch("mercury.gateway.MercuryChat.send", new=fake_send_chat):
                    await adapter.handle_message(_event("first", "m-1"))
                    self.assertTrue(await _wait_for(lambda: [q for _, q, _ in seen] == ["first"]),
                                    f"first Mercury turn never started: {seen}")
                    await adapter.handle_message(_event("second", "m-2", media=shot))
                    await adapter.handle_message(_event("third", "m-3"))
                    release_first.set()
                    self.assertTrue(await _wait_for(lambda: len(seen) == 3),
                                    f"a queued follow-up was never run: {seen}")
                    self.assertTrue(await _wait_for(lambda: len(delivered) >= 3),
                                    f"replies were not delivered: {delivered}")
                    tasks = [t for t in list(getattr(adapter, "_session_tasks", {}).values()) if not t.done()]
                    if tasks:
                        await asyncio.gather(*tasks, return_exceptions=True)

                # The defect: the follow-up ran while the turn still held its conversation.
                self.assertEqual(state["max_inflight"], 1,
                                 f"a busy follow-up ran concurrently with the running turn: {seen}")
                self.assertEqual([q for _, q, _ in seen], ["first", "second", "third"])
                self.assertEqual(len({key for key, _, _ in seen}), 1)
                self.assertEqual([f["name"] for f in (seen[1][2] or [])], ["shot.png"])
                self.assertEqual(seen[2][2] or [], [])
                self.assertEqual([c.splitlines()[0] for c in delivered if c.startswith("reply:")],
                                 ["reply:first", "reply:second", "reply:third"])
                self.assertFalse(any("already running" in c for c in delivered), delivered)
                acks = [c for c in delivered if not c.startswith("reply:")]
                self.assertTrue(any("Queued for the next turn" in ack for ack in acks), acks)


class MercuryChatErrorTextTest(unittest.TestCase):
    """A provider/host timeout and an unreachable host must not read the same to the user."""

    def test_timeout_and_unreachable_host_are_told_apart(self):
        timeout = _chat_error_reply(ControlRoomError(504, "Control Room timed out: timed out"))
        unavailable = _chat_error_reply(ControlRoomError(503, "Control Room is unavailable: refused"))
        self.assertIn("did not answer this turn in time", timeout)
        self.assertIn("unavailable", unavailable)
        self.assertNotEqual(timeout, unavailable)


class ControlRoomTimeoutTest(unittest.TestCase):
    """A host that accepts the call and never answers is a timeout, not an unreachable host.

    ``TimeoutError`` is an ``OSError``, so the timeout branch is only reachable while it stays
    ordered before the availability branch; a swap would silently report every provider timeout
    as "unavailable".
    """

    def test_a_slow_response_maps_to_a_timeout_status(self):
        # The stand-in hangs on an Event the test releases at teardown, never on the clock.
        release = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                release.wait(10)  # hold the response past the client's 1s read timeout
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *args):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            port = server.server_address[1]
            db = sqlite3.connect(os.path.join(tmp, "browser-pairing.sqlite3"))
            db.execute(f"PRAGMA application_id = {0x43525031}")
            db.execute("CREATE TABLE pairing (id INTEGER PRIMARY KEY, key BLOB, port INTEGER)")
            db.execute("INSERT INTO pairing VALUES (1, ?, ?)", (os.urandom(32), port))
            db.commit()
            db.close()
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                with self.assertRaises(ControlRoomError) as caught:
                    ControlRoomClient(tmp, port=port, timeout=1).request("GET", "/api/personal-ai")
                self.assertEqual(caught.exception.status, 504)
            finally:
                release.set()
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
