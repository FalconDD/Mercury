"""A graceful shutdown/restart must not lose, duplicate or misfile a Mercury message.

Mercury's inbound path holds a message in memory exactly like native traffic — the adapter's
``_pending_messages`` slot and the runner's FIFO overflow (``SessionState.conversation.queued_events``)
— but its durable copy lives in Mercury's own queue (``local_task_queue``), which the native spool
knows nothing about. Five defects follow:

* The shutdown flush spooled a Mercury follow-up that the queue already held
  (``persist_busy_input`` stamps ``_mercury_queue_id``), so the next boot answered it twice: once as
  a native transcript row that Mercury's inbound path never reads, and once through the queue.
* The native spool serialises ``text`` alone, so a spooled message lost its attachments while the
  queue keeps them (``files_json``) — the queue, not the spool, is Mercury's durable copy.
* The message that STARTS a turn left no local trace, so a host that died inside it could not tell an
  interrupted turn (reported, never re-run) from one that never started (replayed exactly once).
* A task holding the conversation queues an ordinary message and promises it runs when the task
  ends; the post-turn idle drain answered it at once instead, behind the ack and alongside the task.
* A cancelled task left its decision/continuation state in the row a restart reads, so a pause that
  was over still looked pending.

Part A drives the real shutdown entry points and the real boot pass against a real session store.
Part B drives the real Mercury queue end to end (a real ``LocalStore`` over ``MERCURY_STATE_DB``);
Part C drives the real local-task service the same way.
"""

import asyncio
import base64
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest

from gateway.shutdown_flush import flush_overflow_to_file
from mercury.gateway import _replay_queued_input, _thread_key
from mercury.local_tasks import LocalStore, MercuryTaskService
from tests.gateway.test_mercury_busy_queue import (
    _event,
    _mercury_runner,
    _queue_rows,
    _wait_for,
    _write_shot,
)
from tests.gateway.test_shutdown_flush_store_key import (
    ADAPTER_KEY,
    STORE_KEY,
    _event as _native_event,
    _next_boot,
    _wire,
)
from tests.test_mercury_stage_c import FakeClient, FakeCores


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / "hermes"
    root.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    return root


def _mercury_event(text: str, queue_id: int = 7):
    """A native-shaped event a Mercury follow-up leaves in memory: the queue row id ''persist_busy_input'' stamp."""
    event = _native_event(text)
    event._mercury_queue_id = queue_id
    return event


def _write_text(path, text: str) -> None:
    """Sync on purpose: an async test must not call ``open`` (blocking call in async function)."""
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


def _read_bytes(path) -> bytes:
    """Sync on purpose: an async test must not call ``open`` (blocking call in async function)."""
    with open(path, "rb") as handle:
        return handle.read()


def _spool_files(root) -> list[str]:
    spool = Path(root) / "pending_messages"
    return sorted(path.name for path in spool.glob("*.json")) if spool.is_dir() else []


@pytest.mark.asyncio
async def test_a_durably_queued_message_is_not_spooled_by_the_shutdown_flush(home):
    """Mercury's queue already holds the message: the spool must neither write it nor replay it."""
    runner, adapter, _store = _wire(home, STORE_KEY)
    adapter._pending_messages[ADAPTER_KEY] = _mercury_event("adapter slot")
    runner._pending_messages[ADAPTER_KEY] = _mercury_event("runner slot")
    runner._session_state(ADAPTER_KEY).conversation.queued_events.append(_mercury_event("fifo tail"))

    await adapter.cancel_background_tasks()
    with patch("gateway.status.remove_pid_file"), patch("gateway.status.publish_runtime_status"):
        await runner.stop()

    assert _spool_files(home) == []
    assert _next_boot(home, STORE_KEY) == (0, [])


@pytest.mark.asyncio
async def test_a_native_message_is_still_spooled_and_replayed(home):
    """Only the Mercury marker is skipped: native traffic keeps every durable copy it had."""
    runner, adapter, _store = _wire(home, STORE_KEY)
    adapter._pending_messages[ADAPTER_KEY] = _native_event("adapter slot")
    runner._pending_messages[ADAPTER_KEY] = _native_event("runner slot")
    runner._session_state(ADAPTER_KEY).conversation.queued_events.append(_native_event("fifo tail"))

    await adapter.cancel_background_tasks()
    with patch("gateway.status.remove_pid_file"), patch("gateway.status.publish_runtime_status"):
        await runner.stop()

    assert len(_spool_files(home)) == 3
    recovered, rows = _next_boot(home, STORE_KEY)
    assert recovered == 3
    assert sorted(rows) == ["adapter slot", "fifo tail", "runner slot"]
    assert _spool_files(home) == []


@pytest.mark.asyncio
async def test_only_the_native_tail_is_spooled_when_mercury_owns_the_rest(home):
    """A Mercury-owned message must not be re-ingested by the native spool it is not part of.

    Native spool recovery writes a transcript row Mercury's inbound path never reads; a Mercury
    message the durable queue already owns must keep its queue row — still owed, not consumed — and
    only genuine native traffic may pass through the spool.
    """
    runner, adapter, _store = _wire(home, STORE_KEY)
    queue = LocalStore(Path(home) / "mercury.sqlite3")
    thread_key = _thread_key(_native_event("x").source)
    slot_id = queue.enqueue(thread_key, "mercury slot", [], "m-1", "u1")
    tail_id = queue.enqueue(thread_key, "mercury fifo", [], "m-2", "u1")

    adapter._pending_messages[ADAPTER_KEY] = _mercury_event("mercury slot", queue_id=slot_id)
    runner._pending_messages[ADAPTER_KEY] = _mercury_event("mercury fifo", queue_id=tail_id)
    runner._session_state(ADAPTER_KEY).conversation.queued_events.append(_native_event("native tail"))

    await adapter.cancel_background_tasks()
    with patch("gateway.status.remove_pid_file"), patch("gateway.status.publish_runtime_status"):
        await runner.stop()

    # Exactly one spool file — the native tail — and boot replays it into the session and nothing else.
    assert len(_spool_files(home)) == 1
    assert _next_boot(home, STORE_KEY) == (1, ["native tail"])
    # The Mercury messages are untouched: still queued, still owed, neither consumed nor duplicated.
    assert [(row["text"], row["status"], row["processed"])
            for row in _queue_rows(Path(home) / "mercury.sqlite3")] == [
        ("mercury slot", "queued", 0), ("mercury fifo", "queued", 0)]


def _fake_send(calls):
    """The patched ``MercuryChat.send``: records ``(question, files)``; the caller holds a turn open."""
    def send(self, thread_key, question, files=None):
        calls.append((question, list(files or [])))
        return {"reply": f"reply:{question}", "conversationId": "conv-1", "memoryWarning": False}
    return send


class MercuryInflightDurabilityTest(unittest.IsolatedAsyncioTestCase):
    """A restarted host must tell a turn it died inside from one that never started."""

    async def test_an_interrupted_turn_is_reported_and_never_replayed(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "mercury.sqlite3")
            release_first = threading.Event()
            calls = []

            def fake_send(self, thread_key, question, files=None):
                calls.append((question, list(files or [])))
                if question == "first":
                    release_first.wait(10)  # the host dies inside this turn
                return {"reply": f"reply:{question}", "conversationId": "conv-1",
                        "memoryWarning": False}

            with patch("mercury.gateway.MercuryChat.send", new=fake_send):
                with _mercury_runner(tmp, real_state=True) as (adapter, _delivered, _runner):
                    await adapter.handle_message(_event("first", "m-1"))
                    self.assertTrue(await _wait_for(lambda: calls == [("first", [])]), calls)
                    # The turn that STARTED left a durable row before it ran, already claimed.
                    self.assertEqual([(row["text"], row["status"]) for row in _queue_rows(db)],
                                     [("first", "started")])
                    abandoned = adapter

                with _mercury_runner(tmp, real_state=True) as (_adapter, delivered, runner):
                    with patch("mercury.gateway.QUEUE_REPLAY_STARTUP_DELAY", 0), \
                            patch("mercury.gateway.QUEUE_REPLAY_RETRY_DELAY", 0):
                        await _replay_queued_input(runner)
                        await _replay_queued_input(runner)
                    # Never re-run: the host may have partly actioned it, and the user is told so once.
                    self.assertEqual([question for question, _ in calls], ["first"])
                    notices = [c for c in delivered if "may have been partly actioned" in c]
                    self.assertEqual(len(notices), 1, delivered)
                    self.assertEqual([(row["status"], row["processed"]) for row in _queue_rows(db)],
                                     [("interrupted", 1)])
                # The abandoned turn finishes only now; its settlement must not overwrite the report.
                release_first.set()
                pending = [t for t in list(getattr(abandoned, "_session_tasks", {}).values())
                           if not t.done()]
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)

    async def test_three_queued_follow_ups_survive_a_restart_with_their_attachments(self):
        with tempfile.TemporaryDirectory() as tmp:
            shot = os.path.join(tmp, "shot.png")
            _write_shot(shot)
            notes = os.path.join(tmp, "notes.txt")
            _write_text(notes, "probe-42")
            db = os.path.join(tmp, "mercury.sqlite3")
            release_first = threading.Event()
            calls = []

            def fake_send(self, thread_key, question, files=None):
                calls.append((question, list(files or [])))
                if question == "first":
                    release_first.wait(10)  # the turn still runs when the follow-ups arrive
                return {"reply": f"reply:{question}", "conversationId": "conv-1",
                        "memoryWarning": False}

            with patch("mercury.gateway.MercuryChat.send", new=fake_send):
                with _mercury_runner(tmp, real_state=True) as (adapter, _delivered, runner):
                    await adapter.handle_message(_event("first", "m-1"))
                    self.assertTrue(await _wait_for(lambda: calls == [("first", [])]), calls)
                    await adapter.handle_message(_event("second", "m-2", media=shot))
                    await adapter.handle_message(_event("third", "m-3", media=notes,
                                                       filename="notes.txt", mime="text/plain"))
                    await adapter.handle_message(_event("fourth", "m-4"))
                    self.assertTrue(await _wait_for(lambda: len(_queue_rows(db)) == 4),
                                    _queue_rows(db))
                    rows = _queue_rows(db)
                    self.assertEqual([(row["text"], row["status"]) for row in rows],
                                     [("first", "started"), ("second", "queued"),
                                      ("third", "queued"), ("fourth", "queued")])
                    # The durable copy is the queue's, not the spool's: both attachments are in
                    # its rows — a photo as bytes, a text file as its decoded text.
                    self.assertEqual([f["name"] for f in json.loads(rows[1]["files_json"])],
                                     ["shot.png"])
                    self.assertEqual([f["text"] for f in json.loads(rows[2]["files_json"])],
                                     ["probe-42"])
                    # Shutdown flushes the slot and the FIFO tail, both already in the queue.
                    await adapter.cancel_background_tasks()
                    sessions = runner.__dict__.get("_sessions") or {}
                    flush_overflow_to_file(
                        {key: list(state.conversation.queued_events)
                         for key, state in sessions.items() if state.conversation.queued_events},
                        reason="shutdown")
                    self.assertEqual(_spool_files(tmp), [])
                    abandoned = adapter

                with _mercury_runner(tmp, real_state=True) as (_adapter, delivered, runner):
                    with patch("mercury.gateway.QUEUE_REPLAY_STARTUP_DELAY", 0), \
                            patch("mercury.gateway.QUEUE_REPLAY_RETRY_DELAY", 0):
                        await _replay_queued_input(runner)
                        after_first_pass = list(calls)
                        await _replay_queued_input(runner)
                    # Each message runs exactly once, and the queued attachments travelled with
                    # their own turn, unmerged and un-reassigned.
                    self.assertEqual([question for question, _ in after_first_pass],
                                     ["first", "second", "third", "fourth"])
                    self.assertEqual(calls, after_first_pass)  # a second pass finds nothing new
                    self.assertEqual(base64.b64decode(calls[1][1][0]["data"]), _read_bytes(shot))
                    self.assertEqual(calls[1][1][0]["name"], "shot.png")
                    self.assertEqual(calls[1][1][0]["mime"], "image/png")
                    self.assertEqual(calls[2][1], [{"name": "notes.txt", "mime": "text/plain",
                                                    "text": "probe-42"}])
                    self.assertEqual(calls[3][1], [])
                    for name in ("second", "third", "fourth"):
                        self.assertEqual([c for c in delivered if c.startswith("reply:" + name)],
                                         ["reply:" + name])
                    self.assertEqual([(row["status"], row["processed"]) for row in _queue_rows(db)],
                                     [("interrupted", 1), ("done", 1), ("done", 1), ("done", 1)])
                release_first.set()
                pending = [t for t in list(getattr(abandoned, "_session_tasks", {}).values())
                           if not t.done()]
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)

    async def test_a_message_that_never_started_replays_exactly_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "mercury.sqlite3")
            calls = []
            thread_key = _thread_key(_event("owed", "m-7").source)
            LocalStore(db).enqueue(thread_key, "owed", [], "m-7", "busy-queue-user")  # never started

            with patch("mercury.gateway.MercuryChat.send", new=_fake_send(calls)):
                with _mercury_runner(tmp, real_state=True) as (_adapter, delivered, runner):
                    with patch("mercury.gateway.QUEUE_REPLAY_STARTUP_DELAY", 0), \
                            patch("mercury.gateway.QUEUE_REPLAY_RETRY_DELAY", 0):
                        await _replay_queued_input(runner)
                        await _replay_queued_input(runner)
            self.assertEqual([question for question, _ in calls], ["owed"])
            self.assertEqual([c for c in delivered if c.startswith("reply:owed")], ["reply:owed"])
            self.assertEqual([(row["status"], row["processed"]) for row in _queue_rows(db)],
                             [("done", 1)])

    async def test_a_restart_distinguishes_an_interrupted_turn_from_a_queued_one(self):
        """One boot pass must report the turn the host died inside AND run the message that never
        started: the two rows differ only by the claim, and reading them as one class loses one."""
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "mercury.sqlite3")
            thread_key = _thread_key(_event("owed", "m-7").source)
            store = LocalStore(db)
            interrupted = store.start_inflight(thread_key, "half-actioned", [], "m-8",
                                               "busy-queue-user")
            queued = store.enqueue(thread_key, "owed", [], "m-7", "busy-queue-user")
            self.assertEqual((interrupted, queued), (1, 2))
            calls = []

            with patch("mercury.gateway.MercuryChat.send", new=_fake_send(calls)):
                with _mercury_runner(tmp, real_state=True) as (_adapter, delivered, runner):
                    with patch("mercury.gateway.QUEUE_REPLAY_STARTUP_DELAY", 0), \
                            patch("mercury.gateway.QUEUE_REPLAY_RETRY_DELAY", 0):
                        await _replay_queued_input(runner)
                        await _replay_queued_input(runner)
            # The queued one runs exactly once; the one the host died inside is reported, never run.
            self.assertEqual([question for question, _ in calls], ["owed"])
            notices = [c for c in delivered if "may have been partly actioned" in c]
            self.assertEqual(len(notices), 1, delivered)
            self.assertEqual([c for c in delivered if c.startswith("reply:owed")], ["reply:owed"])
            self.assertEqual([(row["status"], row["processed"]) for row in _queue_rows(db)],
                             [("interrupted", 1), ("done", 1)])


def _task_config(root):
    """A ``MercuryTaskService`` config whose durable store is the database the test seeded."""
    return {
        "state_db": os.path.join(str(root), "mercury.sqlite3"),
        "personal_root": str(root),
        "personal_port": 8877,
        "local_workspace_path": str(root),
        "local_workspace_id": "w1",
    }


def _paused_service(config, *, client):
    """A local-task service whose watcher never starts: the test drives every transition itself."""
    service = MercuryTaskService(config, client=client, cores=FakeCores())
    service.ensure_watcher = lambda *args, **kwargs: None
    return service


class MercuryLocalTaskDurabilityTest(unittest.IsolatedAsyncioTestCase):
    """A local task's pause, and the messages waiting behind it, must survive the host that held
    them: the row a restart reads is the only memory of either."""

    def _seed_paused_task(self, service):
        source = _event("seed", "m-1").source
        thread_key = _thread_key(source)
        task = service.store.create_task(
            thread_key=thread_key, objective="Read probe", agreed_scope="read only",
            completion_criteria="report the token", originating_conversation_id="conv",
            authorization_reference="auth", workspace_id="w1", runtime_id="r1")
        service.store.update(
            task["task_id"], state="LOCAL_TASK_ACTIVE", session_id="session-1",
            task_conversation_id="conv-native-1", approval_request_id="req-1",
            approval_kind="tool", approval_detail="rm -rf /tmp/probe", approval_notified=1)
        return source, thread_key, task["task_id"]

    async def test_an_approval_pause_survives_a_restart_and_cancels_cleanly(self):
        """A restart reads the same pending decision, and a cancellation leaves no stale state in
        the row: a pause that is over must not still look pending to the next boot."""
        with tempfile.TemporaryDirectory() as tmp:
            client = FakeClient()
            service = _paused_service(_task_config(tmp), client=client)
            source, thread_key, task_id = self._seed_paused_task(service)

            # A fresh service over the same database — the host restarted — still sees the pause.
            restarted = _paused_service(_task_config(tmp), client=client)
            active = restarted.store.active_task(thread_key)
            self.assertEqual(active["task_id"], task_id)
            self.assertEqual(active["approval_request_id"], "req-1")

            with _mercury_runner(tmp, real_state=True) as (adapter, delivered, runner):
                runner._mercury_task_service = restarted
                await adapter.handle_message(_event("/cancel", "m-2"))
                self.assertTrue(await _wait_for(lambda: any(
                    c.startswith("Cancelling the active local task") for c in delivered)), delivered)
                # The runtime reports the cancellation; the next poll finalizes the task.
                client.events = {"events": [], "cursor": 0, "status": "cancelled"}
                await restarted.refresh(runner, source, restarted.store.get_task(task_id))
                self.assertTrue(await _wait_for(lambda: any(
                    c.startswith("Local task cancelled.") for c in delivered)), delivered)
                # No lingering drain task may outlive the test and race the temporary directory.
                await adapter.cancel_background_tasks()

            row = restarted.store.get_task(task_id)
            self.assertEqual(row["state"], "CHAT")
            self.assertEqual(row["final_status"], "cancelled")
            self.assertEqual(row["cancel_requested"], 1)
            self.assertIsNone(row["approval_request_id"])
            self.assertIsNone(row["approval_detail"])
            self.assertIsNone(row["approval_kind"])
            self.assertIsNone(row["checkpoint_turn_id"])
            self.assertIsNone(row["checkpoint_state"])
            self.assertEqual(row["approval_notified"], 0)
            self.assertEqual(row["awaiting_user"], 0)

    async def test_a_message_queued_behind_an_approval_pause_is_not_answered_at_once(self):
        """The ack promises the message runs when the task finishes; the post-turn idle drain must
        not answer it at once, behind that promise and alongside the task still holding the chat."""
        with tempfile.TemporaryDirectory() as tmp:
            service = _paused_service(_task_config(tmp), client=FakeClient())
            source, thread_key, task_id = self._seed_paused_task(service)
            calls = []

            with patch("mercury.gateway.MercuryChat.send", new=_fake_send(calls)):
                with _mercury_runner(tmp, real_state=True) as (adapter, delivered, runner):
                    runner._mercury_task_service = service
                    await adapter.handle_message(_event("an ordinary message", "m-2"))
                    self.assertTrue(await _wait_for(lambda: any(
                        "Queued for conversation when the local task finishes." in c
                        for c in delivered)), delivered)
                    self.assertEqual(calls, [])  # not answered now, and not alongside the task
                    queued_notices = [c for c in delivered
                                      if "Queued for conversation when the local task finishes." in c]
                    self.assertEqual(len(queued_notices), 1, delivered)
                    self.assertEqual([c for c in delivered if c.startswith("reply:")], [])
                    self.assertEqual(service.store.queue_count(thread_key), 1)

                    # The task ends; its own finalizer drains what the promise owed.
                    service.store.update(task_id, state="FINALIZING_LOCAL_TASK",
                                         final_status="cancelled")
                    await service._finalize(runner, source, task_id)
                    self.assertEqual([question for question, _ in calls], ["an ordinary message"])
                    self.assertEqual([c for c in delivered if c.startswith("reply:an ordinary message")],
                                     ["reply:an ordinary message"])
                    # The inbound task that queued the message settles on its own; wait for it so
                    # the runner is torn down with nothing still holding the store open. Leaving it
                    # running would let its shutdown hand-off spawn a drain task after the buckets
                    # are cleared, and that task recreates the store while the directory is removed.
                    pending = [t for t in getattr(adapter, "_session_tasks", {}).values()
                               if not t.done()]
                    if pending:
                        await asyncio.wait_for(
                            asyncio.gather(*pending, return_exceptions=True), timeout=5.0)
                    await adapter.cancel_background_tasks()
            self.assertEqual([(row["text"], row["status"], row["processed"])
                              for row in _queue_rows(os.path.join(tmp, "mercury.sqlite3"))],
                             [("an ordinary message", "done", 1)])


if __name__ == "__main__":
    unittest.main()
