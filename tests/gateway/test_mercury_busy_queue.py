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
import json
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
from mercury.gateway import _chat_error_reply, _replay_queued_input, _thread_key
from mercury.local_tasks import LocalStore
from plugins.platforms.discord.adapter import DiscordAdapter


class _Store:
    """Mercury's durable queue with real claim semantics, kept in memory for the ordering tests."""

    def __init__(self):
        self._lock = threading.Lock()
        self._rows = {}
        self._next_id = 0

    def active_task(self, thread_key):
        return None

    def pending_request(self, text):
        return None

    def consume_request(self, *args):
        pass

    def enqueue(self, thread_key, text, files, message_id, user_id):
        with self._lock:
            self._next_id += 1
            self._rows[self._next_id] = {
                "id": self._next_id, "thread_key": thread_key, "text": text,
                "files_json": json.dumps(files or []), "message_id": message_id,
                "user_id": user_id, "status": "queued", "processed": 0, "error": None,
            }
            return self._next_id

    def queued_head(self, thread_key):
        with self._lock:
            queued = [row for row in self._rows.values()
                      if row["thread_key"] == thread_key and row["status"] == "queued"]
            return dict(min(queued, key=lambda row: row["id"])) if queued else None

    def claim_queued(self, thread_key, queue_id=None):
        with self._lock:
            row = self._rows.get(queue_id)
            if row is None or row["thread_key"] != thread_key or row["status"] != "queued":
                return None
            row["status"] = "started"
            return dict(row)

    def finish_queued(self, queue_id, error=None, status="done"):
        with self._lock:
            row = self._rows.get(queue_id)
            if row is not None and row["status"] == "started":
                row.update(status=status, processed=1, error=error)

    def started_queued(self, thread_key):
        with self._lock:
            return [dict(row) for row in self._rows.values()
                    if row["thread_key"] == thread_key and row["status"] == "started"]

    def queued_thread_keys(self):
        with self._lock:
            return sorted({row["thread_key"] for row in self._rows.values() if not row["processed"]})


class _TaskService:
    def __init__(self):
        self.store = _Store()

    async def recover(self, runner, source, thread_key):
        return None

    async def recover_queued(self, runner, source, thread_key):
        """The rows here mirror the in-memory FIFO, which runs every turn itself."""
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
def _mercury_runner(tmp, *, authority=False, real_state=False):
    """The real Discord entry path on a Mercury runner, yielding ``(adapter, delivered, runner)``.

    *authority* mirrors the live gateway, which builds a session authority at startup
    (``initialize_gateway_runtime``); a bare test runner has none. *real_state* leaves the durable
    task service alone, so ``MERCURY_STATE_DB`` holds a real ``LocalStore``: the queue and its
    claims are exercised, not simulated."""
    env = {
        "HERMES_HOME": tmp,
        "MERCURY_CHAT_ENABLED": "1",
        "MERCURY_PERSONAL_ROOT": os.path.join(tmp, "personal-root"),
        "MERCURY_PRESET_ID": "test-preset",
        "MERCURY_STATE_DB": os.path.join(tmp, "mercury.sqlite3"),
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
        if not real_state:
            runner._mercury_task_service = _TaskService()
        runner._mercury_review_service = _ReviewService()
        adapter.set_message_handler(runner._handle_message)
        adapter.set_busy_session_handler(runner._primary_busy_session_handler())
        yield adapter, delivered, runner


def _event(text, message_id, media=None, filename="shot.png", mime="image/png"):
    return MessageEvent(
        text=text, message_type=MessageType.PHOTO if media else MessageType.TEXT,
        source=SessionSource(platform=Platform.DISCORD, chat_type="dm",
                             chat_id="busy-queue-chat", user_id="busy-queue-user"),
        message_id=message_id,
        media_urls=[media] if media else [],
        media_types=[mime] if media else [],
        media_filenames=[filename] if media else [],
    )


class MercuryBusyQueueTest(unittest.IsolatedAsyncioTestCase):
    async def test_follow_ups_during_a_mercury_turn_run_in_arrival_order_once_each(self):
        with tempfile.TemporaryDirectory() as tmp:
            shot = os.path.join(tmp, "shot.png")
            _write_shot(shot)
            with _mercury_runner(tmp) as (adapter, delivered, _runner):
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

    async def test_a_queued_photo_burst_takes_one_turn_each_instead_of_merging(self):
        """A durably recorded follow-up must not merge into another queued turn.

        The album path merges a PHOTO burst into the slot's head. A Mercury follow-up now owns a
        durable row, so a merge would answer it from the slot while its row still waited to be
        replayed — the same message answered twice after a restart.
        """
        with tempfile.TemporaryDirectory() as tmp:
            one = os.path.join(tmp, "one.png")
            two = os.path.join(tmp, "two.png")
            _write_shot(one)
            _write_shot(two)
            with _mercury_runner(tmp) as (adapter, _delivered, _runner):
                seen = []
                release_first = threading.Event()

                def fake_send_chat(self, thread_key, question, files=None):
                    seen.append((question, [f["name"] for f in (files or [])]))
                    if question == "first":
                        release_first.wait(10)  # hold the first turn open while the burst arrives
                    return {"reply": f"reply:{question}", "conversationId": "conv-1", "memoryWarning": False}

                with patch("mercury.gateway.MercuryChat.send", new=fake_send_chat):
                    await adapter.handle_message(_event("first", "m-1"))
                    self.assertTrue(await _wait_for(lambda: seen and seen[0][0] == "first"), seen)
                    await adapter.handle_message(_event("second", "m-2", media=one, filename="one.png"))
                    await adapter.handle_message(_event("third", "m-3", media=two, filename="two.png"))
                    release_first.set()
                    self.assertTrue(await _wait_for(lambda: len(seen) == 3),
                                    f"a photo in the burst was merged away or never run: {seen}")
                    tasks = [t for t in list(getattr(adapter, "_session_tasks", {}).values())
                             if not t.done()]
                    if tasks:
                        await asyncio.gather(*tasks, return_exceptions=True)

                self.assertEqual([question for question, _ in seen], ["first", "second", "third"])
                # Each photo kept its own turn and its own attachment.
                self.assertEqual([names for _, names in seen], [[], ["one.png"], ["two.png"]])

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
            with _mercury_runner(tmp, authority=True) as (adapter, delivered, _runner):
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


def _queue_rows(db_path):
    """The durable queue as the database holds it — the only thing a restarted host can read."""
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute("SELECT * FROM local_task_queue ORDER BY id")]


class MercuryQueuedInputSurvivesRestartTest(unittest.IsolatedAsyncioTestCase):
    """The busy ack says "Queued for the next turn"; that promise has to survive a restart.

    The in-memory FIFO (the adapter's pending slot and the runner's overflow) only orders the turns
    the RUNNING process takes. A follow-up used to exist there alone, so a restart dropped it while
    the user had been told it was queued. It is now recorded in Mercury's own durable queue before
    it waits, claimed before its turn and settled after it, and replayed once by a restarted host.
    """

    def _thread(self):
        return _thread_key(_event("first", "m-1").source)

    async def test_a_busy_follow_up_survives_a_restart_and_runs_once_with_its_attachment(self):
        with tempfile.TemporaryDirectory() as tmp:
            shot = os.path.join(tmp, "shot.png")
            _write_shot(shot)
            db = os.path.join(tmp, "mercury.sqlite3")
            release_first = threading.Event()
            calls = []

            def fake_send(self, thread_key, question, files=None):
                calls.append((thread_key, question, list(files or [])))
                if question == "first":
                    release_first.wait(10)  # the turn still runs when the follow-up arrives
                return {"reply": f"reply:{question}", "conversationId": "conv-1",
                        "memoryWarning": False}

            with patch("mercury.gateway.MercuryChat.send", new=fake_send):
                with _mercury_runner(tmp, real_state=True) as (adapter, delivered_first, _runner):
                    await adapter.handle_message(_event("first", "m-1"))
                    self.assertTrue(await _wait_for(lambda: [q for _, q, _ in calls] == ["first"]),
                                    calls)
                    await adapter.handle_message(_event("second", "m-2", media=shot))
                    self.assertTrue(any("Queued for the next turn" in c for c in delivered_first),
                                    delivered_first)
                    rows = _queue_rows(db)
                    self.assertEqual([row["text"] for row in rows], ["first", "second"])
                    self.assertEqual([row["status"] for row in rows], ["started", "queued"])
                    self.assertEqual(rows[1]["thread_key"], self._thread())
                    self.assertEqual(rows[1]["message_id"], "m-2")
                    self.assertEqual(rows[1]["user_id"], "busy-queue-user")
                    self.assertEqual([f["name"] for f in json.loads(rows[1]["files_json"])],
                                     ["shot.png"])
                    # The host dies here: the row is on disk, the in-memory FIFO dies with it.
                    abandoned = adapter

                with _mercury_runner(tmp, real_state=True) as (adapter, delivered_second, runner):
                    with patch("mercury.gateway.QUEUE_REPLAY_STARTUP_DELAY", 0), \
                            patch("mercury.gateway.QUEUE_REPLAY_RETRY_DELAY", 0):
                        await _replay_queued_input(runner)
                        self.assertTrue(any(c.startswith("reply:second") for c in delivered_second),
                                        delivered_second)
                        await _replay_queued_input(runner)  # a second pass finds nothing to run
                    # The turn the dead host started is reported, never re-run; the follow-up runs.
                    self.assertEqual([(row["status"], row["processed"])
                                      for row in _queue_rows(db)],
                                     [("interrupted", 1), ("done", 1)])
                self.assertEqual([q for _, q, _ in calls], ["first", "second"])
                self.assertEqual(calls[1][0], self._thread())
                self.assertEqual([f["name"] for f in calls[1][2]], ["shot.png"])

                # The abandoned process's own event must not answer the same message again.
                release_first.set()
                pending = [t for t in list(getattr(abandoned, "_session_tasks", {}).values())
                           if not t.done()]
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
            self.assertEqual([q for _, q, _ in calls], ["first", "second"])
            self.assertEqual([c.splitlines()[0] for c in delivered_first if c.startswith("reply:")],
                             ["reply:first"])

    async def test_a_message_the_host_died_inside_is_reported_and_never_run_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "mercury.sqlite3")
            dead = LocalStore(db)  # the process that claimed the row, then died before settling it
            row_id = dead.enqueue(self._thread(), "half-actioned", [], "m-9", "u1")
            self.assertEqual(dead.claim_queued(self._thread(), row_id)["status"], "started")
            calls = []

            def fake_send(self, thread_key, question, files=None):
                calls.append(question)
                return {"reply": f"reply:{question}", "conversationId": "conv-1",
                        "memoryWarning": False}

            with patch("mercury.gateway.MercuryChat.send", new=fake_send):
                with _mercury_runner(tmp, real_state=True) as (_adapter, delivered, runner):
                    with patch("mercury.gateway.QUEUE_REPLAY_STARTUP_DELAY", 0), \
                            patch("mercury.gateway.QUEUE_REPLAY_RETRY_DELAY", 0):
                        await _replay_queued_input(runner)
                        await _replay_queued_input(runner)
            # Never re-run: the host may have partly actioned it, and the user is told so.
            self.assertEqual(calls, [])
            self.assertTrue(any("may have been partly actioned" in c for c in delivered), delivered)
            self.assertEqual([(row["status"], row["processed"]) for row in _queue_rows(db)],
                             [("interrupted", 1)])

    async def test_a_follow_up_the_memory_queue_drops_at_its_cap_is_still_delivered(self):
        with tempfile.TemporaryDirectory() as tmp:
            shot = os.path.join(tmp, "shot.png")
            _write_shot(shot)
            db = os.path.join(tmp, "mercury.sqlite3")
            release_first = threading.Event()
            seen = []

            def fake_send(self, thread_key, question, files=None):
                seen.append(question)
                if question == "first":
                    release_first.wait(10)
                return {"reply": f"reply:{question}", "conversationId": "conv-1",
                        "memoryWarning": False}

            with patch("mercury.gateway.MercuryChat.send", new=fake_send):
                with _mercury_runner(tmp, real_state=True) as (adapter, delivered, runner):
                    runner._BUSY_QUEUE_MAX_PENDING = 1
                    await adapter.handle_message(_event("first", "m-1"))
                    self.assertTrue(await _wait_for(lambda: seen == ["first"]), seen)
                    await adapter.handle_message(_event("second", "m-2", media=shot))
                    # Over the cap: dropped from memory, but recorded durably, so it is still owed.
                    await adapter.handle_message(_event("third", "m-3"))
                    release_first.set()
                    self.assertTrue(await _wait_for(lambda: seen == ["first", "second", "third"],
                                                    15), seen)
                    self.assertTrue(await _wait_for(lambda: any(c.startswith("reply:third")
                                                                for c in delivered)), delivered)
                    tasks = [t for t in list(getattr(adapter, "_session_tasks", {}).values())
                             if not t.done()]
                    if tasks:
                        await asyncio.gather(*tasks, return_exceptions=True)
            rows = _queue_rows(db)
            self.assertEqual([row["text"] for row in rows], ["first", "second", "third"])
            self.assertEqual([row["message_id"] for row in rows], ["m-1", "m-2", "m-3"])
            self.assertEqual([row["processed"] for row in rows], [1, 1, 1])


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
