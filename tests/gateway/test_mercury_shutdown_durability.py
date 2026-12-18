"""A graceful shutdown/restart must not lose, duplicate or misfile a Mercury message.

Mercury's inbound path holds a message in memory exactly like native traffic — the adapter's
``_pending_messages`` slot and the runner's FIFO overflow (``SessionState.conversation.queued_events``)
— but its durable copy lives in Mercury's own queue (``local_task_queue``), which the native spool
knows nothing about. Three defects follow:

* The shutdown flush spooled a Mercury follow-up that the queue already held
  (``persist_busy_input`` stamps ``_mercury_queue_id``), so the next boot answered it twice: once as
  a native transcript row that Mercury's inbound path never reads, and once through the queue.
* The native spool serialises ``text`` alone, so a spooled message lost its attachments while the
  queue keeps them (``files_json``) — the queue, not the spool, is Mercury's durable copy.
* The message that STARTS a turn left no local trace, so a host that died inside it could not tell an
  interrupted turn (reported, never re-run) from one that never started (replayed exactly once).

Part A drives the real shutdown entry points and the real boot pass against a real session store.
Part B drives the real Mercury queue end to end (a real ``LocalStore`` over ``MERCURY_STATE_DB``).
"""

import asyncio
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
from mercury.local_tasks import LocalStore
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


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / "hermes"
    root.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    return root


def _mercury_event(text: str):
    """A native-shaped event a Mercury follow-up leaves in memory: the queue row id ''persist_busy_input'' stamp."""
    event = _native_event(text)
    event._mercury_queue_id = 7
    return event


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

    async def test_a_durably_queued_follow_up_is_not_spooled_and_runs_once_across_a_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            shot = os.path.join(tmp, "shot.png")
            _write_shot(shot)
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
                    await adapter.handle_message(_event("third", "m-3"))
                    self.assertTrue(await _wait_for(lambda: len(_queue_rows(db)) == 3),
                                    _queue_rows(db))
                    rows = _queue_rows(db)
                    self.assertEqual([(row["text"], row["status"]) for row in rows],
                                     [("first", "started"), ("second", "queued"), ("third", "queued")])
                    self.assertEqual([f["name"] for f in json.loads(rows[1]["files_json"])],
                                     ["shot.png"])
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
                        await _replay_queued_input(runner)
                    # Each message runs exactly once, and the queued photo kept its attachment.
                    self.assertEqual([question for question, _ in calls],
                                     ["first", "second", "third"])
                    self.assertEqual([f["name"] for f in calls[1][1]], ["shot.png"])
                    self.assertEqual([f["mime"] for f in calls[1][1]], ["image/png"])
                    self.assertEqual(calls[2][1], [])
                    self.assertEqual([c for c in delivered if c.startswith("reply:second")],
                                     ["reply:second"])
                    self.assertEqual([c for c in delivered if c.startswith("reply:third")],
                                     ["reply:third"])
                    self.assertEqual([(row["status"], row["processed"]) for row in _queue_rows(db)],
                                     [("interrupted", 1), ("done", 1), ("done", 1)])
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


if __name__ == "__main__":
    unittest.main()
