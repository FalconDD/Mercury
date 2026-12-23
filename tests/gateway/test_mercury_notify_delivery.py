"""A completion notice reaches its conversation while that conversation is busy.

The notice is a host-authored outbound send: never user input, never a turn, never a Control Room
simple-chat request. This is the live-shape regression — a Mercury turn holds the session, follow-up
messages wait in the adapter's pending slot and its FIFO overflow (the queue commit 83e2c8fbaa
repaired), and the notice must still reach the conversation that asked, in arrival order, without
consuming the slot, reordering a queued message or colliding with the host's single-flight refusal.
"""
import asyncio
import contextlib
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.session import SessionSource
from mercury import notify, proxy
from mercury.gateway import spawn_mercury_notifier
from mercury.local_tasks import LocalStore
from plugins.platforms.discord.adapter import DiscordAdapter

CHAT_ID = "notify-chat"
USER_ID = "notify-user"
DISPATCH_ID = "n" * 32
FIRST = "tell me when Ninereeds is done"


class _TaskService:
    """Mercury's task service with its real durable store behind it.

    A busy follow-up is recorded in ``local_task_queue`` before it waits (and claimed before its
    turn), so a stub store would have to re-implement real claim semantics.
    """

    def __init__(self, state_db):
        self.store = LocalStore(state_db)

    async def recover(self, runner, source, thread_key):
        return None

    async def recover_queued(self, runner, source, thread_key):
        """The in-memory FIFO runs every turn itself here, so the rows are already settled."""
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


async def _wait_for(predicate, timeout=10.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return predicate()


def _insert_dispatch(db_path, dispatch_id, status="running"):
    now = time.time()
    with sqlite3.connect(db_path) as db:
        db.execute(
            "INSERT INTO dispatches(id,surface,status,worker_mind,conversation_id,session_id,"
            "message,answer,error,created,updated,core_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (dispatch_id, "ide", status, "mind", "conv-1", None, "task", None, None, now, now,
             "core-1"))


@contextlib.contextmanager
def _mercury_runner(tmp):
    """The real Discord entry path on a Mercury runner, yielding ``(runner, adapter, delivered)``.

    The operational registry is redirected to a temp file: the notice path reads the same
    ``DISPATCHES`` the dispatcher writes, and a test must never touch a real state DB.
    """
    registry = proxy.Dispatches(Path(tmp) / "dispatch.sqlite3")
    _insert_dispatch(registry.path, DISPATCH_ID)
    env = {
        "HERMES_HOME": tmp,
        "MERCURY_CHAT_ENABLED": "1",
        "MERCURY_PERSONAL_ROOT": os.path.join(tmp, "personal-root"),
        "MERCURY_STATE_DB": os.path.join(tmp, "mercury.sqlite3"),
        "MERCURY_PRESET_ID": "test-preset",
    }
    with patch.dict(os.environ, env), \
         patch.object(proxy, "DISPATCHES", registry), \
         patch("mercury.gateway.DISPATCHES", registry):
        runner = GatewayRunner(GatewayConfig(platforms={
            Platform.DISCORD: PlatformConfig(enabled=True, typing_indicator=False),
        }))
        adapter = DiscordAdapter(PlatformConfig(enabled=True, typing_indicator=False))
        delivered = []

        async def fake_send(chat_id, content, reply_to=None, metadata=None, **kwargs):
            delivered.append((chat_id, content))
            return SimpleNamespace(success=True, message_id="sent", error=None)

        async def no_typing(*args, **kwargs):
            return None

        adapter.send = fake_send
        adapter.send_typing = no_typing
        runner.adapters = {Platform.DISCORD: adapter}
        runner._is_user_authorized = lambda source, **kwargs: True
        runner._mercury_task_service = _TaskService(Path(tmp) / "mercury-state.sqlite3")
        runner._mercury_review_service = _ReviewService()
        adapter.set_message_handler(runner._handle_message)
        adapter.set_busy_session_handler(runner._primary_busy_session_handler())
        yield runner, adapter, delivered, registry


def _event(text, message_id):
    return MessageEvent(
        text=text, message_type=MessageType.TEXT,
        source=SessionSource(platform=Platform.DISCORD, chat_type="dm",
                             chat_id=CHAT_ID, user_id=USER_ID),
        message_id=message_id,
    )


class MercuryNoticeCoexistenceTest(unittest.IsolatedAsyncioTestCase):
    async def _drain(self, adapter):
        tasks = [t for t in list(getattr(adapter, "_session_tasks", {}).values()) if not t.done()]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def test_a_notice_reaches_a_busy_conversation_and_leaves_its_queue_in_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            with _mercury_runner(tmp) as (runner, adapter, delivered, registry):
                seen = []
                gates = {FIRST: threading.Event(), "second": threading.Event()}

                def fake_send_chat(self, thread_key, question, files=None):
                    seen.append(question)
                    if question == FIRST:
                        # What the proxy process does while the model runs the turn.
                        proxy.lantern_worker_notify(DISPATCH_ID, question)
                    gate = gates.get(question)
                    if gate is not None:
                        gate.wait(10)
                    return {"reply": f"reply:{question}", "conversationId": "conv-1",
                            "memoryWarning": False}

                with patch("mercury.gateway.MercuryChat.send", new=fake_send_chat):
                    await adapter.handle_message(_event(FIRST, "m-1"))
                    self.assertTrue(await _wait_for(lambda: seen == [FIRST]),
                                    f"the Mercury turn never started: {seen}")
                    # Two follow-ups arrive while the turn holds the conversation: the first in the
                    # adapter's pending slot, the second in the runner's FIFO overflow.
                    await adapter.handle_message(_event("second", "m-2"))
                    await adapter.handle_message(_event("third", "m-3"))
                    gates[FIRST].set()  # the turn ends and binds the request to this conversation
                    self.assertTrue(await _wait_for(lambda: seen == [FIRST, "second"]),
                                    f"the queued follow-up never ran: {seen}")
                    self.assertEqual([w["dispatch_id"] for w in registry.pending_watches()],
                                     [DISPATCH_ID])

                    registry.update(DISPATCH_ID, status="completed",
                                    answer="Done.\nOutcome: success")
                    notifier = notify.MercuryNotifier(interval=0.01, startup_delay=0)
                    await notifier.reconcile(runner)

                    # The notice went out while the second turn still held the conversation.
                    notices = [content for _, content in delivered
                               if "Worker dispatch completed" in content]
                    self.assertEqual(len(notices), 1, delivered)
                    self.assertIn(DISPATCH_ID, notices[0])
                    self.assertEqual({chat for chat, _ in delivered}, {CHAT_ID})

                    gates["second"].set()
                    self.assertTrue(await _wait_for(lambda: seen == [FIRST, "second", "third"]),
                                    f"the queued messages did not survive the notice: {seen}")
                    await self._drain(adapter)

                # Arrival order, each user message exactly once: the notice took no turn and no slot.
                self.assertEqual(seen, [FIRST, "second", "third"])
                self.assertEqual([content.splitlines()[0] for _, content in delivered
                                  if content.startswith("reply:")],
                                 ["reply:" + FIRST, "reply:second", "reply:third"])
                texts = "\n".join(content for _, content in delivered)
                self.assertNotIn("A reply is already running", texts)
                self.assertNotIn("Interrupting", texts)
                # The origin — and so the notice's destination — came from the verified inbound
                # source, and the watch is closed after its one delivery.
                with sqlite3.connect(registry.path) as db:
                    db.row_factory = sqlite3.Row
                    row = dict(db.execute("SELECT * FROM dispatch_watches WHERE dispatch_id=?",
                                          (DISPATCH_ID,)).fetchone())
                self.assertEqual((row["platform"], row["chat_id"], row["user_id"]),
                                 ("discord", CHAT_ID, USER_ID))
                self.assertEqual(row["conversation_uid"], "conv-1")
                self.assertIsNotNone(row["delivered"])
                self.assertEqual(registry.pending_watches(), [])


class MercuryNotifierWiringTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_host_starts_the_sweep_on_the_runner(self):
        with tempfile.TemporaryDirectory() as tmp:
            with _mercury_runner(tmp) as (runner, _adapter, _delivered, _registry):
                started = []

                async def fake_watch(self, runner_arg):
                    started.append(runner_arg)

                with patch.object(notify.MercuryNotifier, "watch", fake_watch):
                    spawn_mercury_notifier(runner)
                    self.assertTrue(await _wait_for(lambda: started == [runner]),
                                    "the Mercury completion-notification sweep was not started")
                # Nothing pending, no dispatch, no conversation: the sweep is inert on its own.
                self.assertEqual(_delivered, [])
