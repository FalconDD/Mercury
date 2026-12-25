"""Mercury's historical review runs as a durable, resumable background job.

An ordinary chat turn only requests the review (``mercury/proxy.py``'s
``request_history_review`` tool); the host acknowledges it immediately and drains
``ReviewStore``'s pending units on its own thread. Run with
scripts/run_tests.sh tests/test_mercury_review.py.
"""
import asyncio
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mercury.platform import Platform
from mercury.transport.events import MessageEvent, MessageType
from mercury.source import SessionSource
from mercury.gateway import handle_mercury_event
from mercury.history import ArchiveError, ArchiveReader, ReviewStore
from mercury.review import FULL_ARCHIVE, ReviewService
from tests.test_mercury_history import FakeChat, make_archive
from tests.waiting import wait_until


class BlockingChat:
    """A capture that stays in flight, so a returned caller proves it did not wait."""

    def __init__(self, gate):
        self._gate = gate
        self.entered = threading.Event()
        self.calls = []

    def send(self, thread_key, question, files=None, **kwargs):
        self.calls.append((thread_key, question))
        self.entered.set()
        if not self._gate.wait(timeout=10):
            raise RuntimeError("the review capture was never released")
        return {"reply": "I reviewed that inherited experience and kept its durable lesson.",
                "conversationId": "conv-" + str(len(self.calls)), "memoryWarning": False}


class CrashingChat:
    """A capture path that dies with BaseException on its Nth call.

    ``KeyboardInterrupt`` is not an ``Exception``, so it escapes ``review_batch``
    and ``_run_job`` and kills the worker thread, leaving the job row mid-flight
    exactly as a killed host process does.
    """

    def __init__(self, crash_on):
        self.crash_on = crash_on
        self.calls = []

    def send(self, thread_key, question, files=None, **kwargs):
        self.calls.append((thread_key, question))
        if len(self.calls) == self.crash_on:
            raise KeyboardInterrupt("worker died mid-capture (simulated process death)")
        return {"reply": "I reviewed that inherited experience and kept its durable lesson.",
                "conversationId": "review-conv-" + str(len(self.calls)), "memoryWarning": False}


def _service(tmp, chat, archive_root):
    config = {"state_db": str(Path(tmp) / "state.sqlite3")}
    store = ReviewStore(config["state_db"])
    service = ReviewService(config, store=store, chat=chat,
                            reader_factory=lambda explicit=None: ArchiveReader(str(archive_root)))
    return service, store


class ReviewServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "hermes-pre-cutover-test"
        self.root.mkdir()
        make_archive(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_request_is_acknowledged_and_review_runs_in_background(self):
        gate = threading.Event()
        chat = BlockingChat(gate)
        service, store = _service(self.tmp.name, chat, self.root)
        service.record_request("Please review your inherited history now.")
        request = service.pending_request("Please review your inherited history now.")
        self.assertIsNotNone(request)

        job = service.start_requested_job(request, thread_key="discord|1||u", origin_chat_id="1",
                                          limit=FULL_ARCHIVE)

        self.assertIn("background job", job["ack"])
        # The request is claimed: a later turn cannot start it twice.
        self.assertIsNone(service.pending_request("Please review your inherited history now."))
        # start_requested_job returned while the first capture is still in flight.
        self.assertTrue(chat.entered.wait(timeout=10), "the review worker never started")
        self.assertEqual(store.job(job["job_id"])["status"], "running")

        gate.set()
        wait_until(lambda: (store.job(job["job_id"]) or {}).get("status") == "completed",
                   what="review job completed")
        status = store.status()
        self.assertEqual(status["status_counts"].get("reviewed"), status["total"])
        self.assertTrue(all(call[0].startswith("mercury-review|") for call in chat.calls))
        self.assertEqual(store.job(job["job_id"])["failed"], 0)

    def test_status_and_one_shot_completion_notice(self):
        service, store = _service(self.tmp.name, FakeChat(), self.root)
        service.record_request("Please review your inherited history now.")
        request = service.pending_request("Please review your inherited history now.")
        job = service.start_requested_job(request, limit=FULL_ARCHIVE)
        wait_until(lambda: (store.job(job["job_id"]) or {}).get("status") == "completed",
                   what="review job completed")

        self.assertIn("completed", service.status_text())
        self.assertIn(job["job_id"][:8], service.status_text())
        notice = service.pending_notice()
        self.assertIn("completed", notice)
        # The notice is delivered once, not every turn.
        self.assertEqual(service.pending_notice(), "")

    def test_missing_archive_is_reported_and_leaves_no_job(self):
        service, store = _service(self.tmp.name, FakeChat(), Path(self.tmp.name) / "absent")
        service.record_request("Please review your inherited history now.")
        request = service.pending_request("Please review your inherited history now.")
        with self.assertRaises(ArchiveError):
            service.start_requested_job(request, limit=FULL_ARCHIVE)
        self.assertIsNone(store.active_job())

    def test_recover_resumes_a_job_whose_worker_died(self):
        service, store = _service(self.tmp.name, FakeChat(), self.root)
        service.record_request("Please review your inherited history now.")
        request = service.pending_request("Please review your inherited history now.")
        # A queued job whose host died has no live worker in this process.
        job_id = store.open_job(run_id=store.ensure_run(ArchiveReader(str(self.root))),
                                origin_question=request["origin_question"], thread_key="discord|1||u",
                                limit_total=FULL_ARCHIVE)
        store.update_job(job_id, status="running")

        service.recover()

        wait_until(lambda: (store.job(job_id) or {}).get("status") == "completed",
                   what="resumed review job completed")
        status = store.status()
        self.assertEqual(status["status_counts"].get("reviewed"), status["total"])

    def test_recover_leaves_a_live_worker_alone(self):
        gate = threading.Event()
        chat = BlockingChat(gate)
        service, store = _service(self.tmp.name, chat, self.root)
        service.record_request("Please review your inherited history now.")
        request = service.pending_request("Please review your inherited history now.")
        job = service.start_requested_job(request, limit=FULL_ARCHIVE)
        self.assertTrue(chat.entered.wait(timeout=10), "the review worker never started")

        service.recover()  # no second worker: only one capture is in flight

        self.assertEqual(len(chat.calls), 1)
        gate.set()
        wait_until(lambda: (store.job(job["job_id"]) or {}).get("status") == "completed",
                   what="review job completed")

    # -- the job's authorized budget is what bounds it, not the archive end ------
    def test_a_bounded_job_reviews_only_its_authorized_units(self):
        service, store = _service(self.tmp.name, FakeChat(), self.root)
        service.record_request("Please review your inherited history now.")
        request = service.pending_request("Please review your inherited history now.")

        job = service.start_requested_job(request, limit=2)
        wait_until(lambda: (store.job(job["job_id"]) or {}).get("status") == "completed",
                   what="bounded review job completed")

        row = store.job(job["job_id"])
        self.assertEqual(row["limit_total"], 2)
        self.assertEqual(row["processed"], 2)
        status = store.status()
        self.assertEqual(status["status_counts"].get("reviewed"), 2)
        # The archive is larger than the authorization: the rest is left pending.
        self.assertEqual(status["status_counts"].get("pending"), status["total"] - 2)
        self.assertGreater(status["status_counts"].get("pending"), 0)

    def test_a_job_with_no_authorized_limit_is_refused(self):
        service, store = _service(self.tmp.name, FakeChat(), self.root)
        service.record_request("Please review your inherited history now.")
        request = service.pending_request("Please review your inherited history now.")

        with self.assertRaises(ValueError):
            service.start_requested_job(request, limit=None)

        self.assertIsNone(store.latest_job())  # no job was opened
        # The request stays pending, so a later turn can still authorize a review.
        self.assertIsNotNone(service.pending_request("Please review your inherited history now."))

    def test_recovery_spends_only_the_jobs_remaining_budget(self):
        chat = CrashingChat(crash_on=3)
        service, store = _service(self.tmp.name, chat, self.root)
        service.record_request("Please review your inherited history now.")
        request = service.pending_request("Please review your inherited history now.")

        with patch.object(threading, "excepthook", lambda args: None):  # the crash is the point
            job = service.start_requested_job(request, limit=5)
            wait_until(lambda: not service._threads, what="the crashed worker thread to die")

        row = store.job(job["job_id"])
        self.assertEqual(row["status"], "running")   # killed mid-flight, never finished
        self.assertEqual(row["processed"], 2)        # two captures landed before the death
        self.assertEqual(row["limit_total"], 5)
        self.assertIn("2/5 units of its authorized budget", service.status_text())

        # A fresh host process recovers the row and may spend only what is left.
        resumed_chat = FakeChat()
        resumed, _ = _service(self.tmp.name, resumed_chat, self.root)
        resumed.recover()
        wait_until(lambda: (store.job(job["job_id"]) or {}).get("status") == "completed",
                   what="resumed review job completed")

        self.assertEqual(len(resumed_chat.calls), 3)  # 5 - 2, not the rest of the archive
        row = store.job(job["job_id"])
        self.assertEqual(row["processed"], 5)
        self.assertEqual(row["limit_total"], 5)
        status = store.status()
        self.assertEqual(status["status_counts"].get("reviewed"), 5)
        # The authorization stopped the job, not the end of the archive.
        self.assertLess(status["status_counts"].get("reviewed"), status["total"])

    def test_recovery_refuses_a_job_with_no_recorded_authorization(self):
        chat = FakeChat()
        service, store = _service(self.tmp.name, chat, self.root)
        job_id = store.open_job(run_id=store.ensure_run(ArchiveReader(str(self.root))),
                                origin_question="Please review your inherited history now.")
        store.update_job(job_id, status="running")

        service.recover()

        self.assertEqual(chat.calls, [])  # nothing was reviewed
        row = store.job(job_id)
        self.assertEqual(row["status"], "failed")
        self.assertIn("no authorized review limit", row["last_error"])
        self.assertIsNone(store.active_job())
        notice = service.pending_notice()
        self.assertIn("no authorized review limit", notice)
        self.assertEqual(service.pending_notice(), "")  # reported once, not every turn

    def test_recovery_of_a_job_with_a_spent_budget_reviews_nothing(self):
        chat = FakeChat()
        service, store = _service(self.tmp.name, chat, self.root)
        job_id = store.open_job(run_id=store.ensure_run(ArchiveReader(str(self.root))),
                                origin_question="Please review your inherited history now.",
                                limit_total=2)
        store.update_job(job_id, status="running", processed=2)

        service.recover()

        self.assertEqual(chat.calls, [])
        row = store.job(job_id)
        self.assertEqual(row["status"], "completed")
        self.assertIn("0 units left", row["last_message"])

    def test_recovery_honours_a_recorded_whole_archive_authorization(self):
        chat = FakeChat()
        service, store = _service(self.tmp.name, chat, self.root)
        job_id = store.open_job(run_id=store.ensure_run(ArchiveReader(str(self.root))),
                                origin_question="Please review your inherited history now.",
                                limit_total=FULL_ARCHIVE)
        store.update_job(job_id, status="running")

        service.recover()

        wait_until(lambda: (store.job(job_id) or {}).get("status") == "completed",
                   what="whole-archive review job completed")
        status = store.status()
        self.assertGreater(status["total"], 0)
        self.assertEqual(status["status_counts"].get("reviewed"), status["total"])


class OrdinaryChatRequestTests(unittest.IsolatedAsyncioTestCase):
    async def test_chat_request_returns_acknowledgement_and_stays_responsive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "hermes-pre-cutover-test"
            root.mkdir()
            make_archive(root)
            gate = threading.Event()
            chat = BlockingChat(gate)
            service, store = _service(tmp, chat, root)
            service.record_request("Please review your inherited history.")

            runner = SimpleNamespace(_mercury_review_service=service)
            source = SessionSource(platform=Platform.DISCORD, chat_type="dm",
                                   chat_id="chat-1", user_id="user-1")
            event = MessageEvent(text="Please review your inherited history.",
                                 message_type=MessageType.TEXT, source=source, message_id="m-1")

            def conversation_reply(self, thread_key, question, files=None):
                return {"reply": "Understood — the host runs that as a background job.",
                        "conversationId": "conv-1", "memoryWarning": False}

            with patch.dict(os.environ, {"MERCURY_STATE_DB": str(Path(tmp) / "state.sqlite3")}), \
                 patch("mercury.gateway.MercuryChat.send", new=conversation_reply):
                reply = await asyncio.wait_for(handle_mercury_event(runner, event, source), timeout=10)

            # The chat turn is answered and acknowledged without running the review.
            self.assertIn("Understood", reply)
            self.assertIn("background job", reply)
            self.assertTrue(chat.entered.wait(timeout=10), "the review worker never started")
            job_id = store.latest_job()["job_id"]
            self.assertEqual(store.job(job_id)["status"], "running")

            gate.set()
            wait_until(lambda: (store.job(job_id) or {}).get("status") == "completed",
                       what="review job completed")
            self.assertEqual(store.status()["status_counts"].get("reviewed"),
                             store.status()["total"])


if __name__ == "__main__":
    unittest.main()
