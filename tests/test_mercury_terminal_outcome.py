"""Why a chat turn produced no answer, at the one site that used to hide it.

Regression for the Vesta failure (2026-12-22): a turn whose host record said the
memory write failed was delivered as one generic sentence, so the operator
learned nothing about the cause. An ordinary turn is one Control Room simple-chat
request (``gateway.handle_mercury_event``), so each classification is asserted
through the adapter that site calls, and each assertion fails if the recorded
reason is dropped from the sentence.
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mercury import terminal_outcome as outcome
from mercury.control_room import ControlRoomError
from mercury.gateway import _chat_error_reply, handle_mercury_event

GENERIC = "I couldn't produce a reply this turn. Nothing was claimed as saved."


class ClassifierTests(unittest.TestCase):
    """One test per kind, each through the adapter a site uses."""

    def test_a_completed_turn_keeps_its_own_answer(self):
        complete = outcome.for_chat({"reply": "The answer."})
        self.assertEqual(complete, outcome.TurnOutcome(outcome.COMPLETE, "", "answer present"))

    def test_a_turn_that_settled_without_an_answer_says_so(self):
        missing = outcome.for_chat({"reply": ""})
        self.assertEqual(missing.kind, outcome.MISSING_ANSWER)
        self.assertIn("without any answer text", missing.text)
        self.assertNotEqual(missing.text, GENERIC)

    def test_a_failed_memory_write_is_named_and_no_memory_is_claimed(self):
        failed = outcome.for_chat({"reply": "", "memoryWarning": True})
        self.assertEqual(failed.kind, outcome.MEMORY_FAILED)
        self.assertIn("could not be recorded in memory", failed.text)
        self.assertIn("Nothing was saved", failed.text)
        self.assertNotEqual(failed.text, GENERIC)

    def test_a_memory_failure_after_an_answer_does_not_hide_the_answer(self):
        failed = outcome.for_chat({"reply": "The answer.", "memoryWarning": True})
        self.assertEqual(failed.kind, outcome.MEMORY_FAILED)
        self.assertIn("could not be recorded in memory", failed.text)
        self.assertNotIn("couldn't produce a reply", failed.text)

    def test_a_provider_or_host_timeout_is_not_a_refusal_or_an_outage(self):
        timed_out = outcome.for_error(ControlRoomError(504, "timed out"))
        self.assertEqual(timed_out.kind, outcome.TIMED_OUT)
        self.assertIn("did not answer this turn in time", timed_out.text)
        self.assertEqual(outcome.for_error(ControlRoomError(408, "timed out")).kind,
                         outcome.TIMED_OUT)

    def test_a_host_answer_that_could_not_be_recorded_is_its_own_reason(self):
        recording = outcome.for_error(ControlRoomError(502, "no conversation"))
        self.assertEqual(recording.kind, outcome.RECORDING_FAILED)
        self.assertIn("could not be recorded", recording.text)

    def test_an_unreachable_mycelium_is_not_a_timeout(self):
        unavailable = outcome.for_error(ControlRoomError(503, "connection refused"))
        self.assertEqual(unavailable.kind, outcome.UNAVAILABLE)
        self.assertIn("unavailable", unavailable.text)

    def test_a_rejected_request_is_not_an_outage(self):
        rejected = outcome.for_error(ControlRoomError(400, "Choose a saved core card to chat with."))
        self.assertEqual(rejected.kind, outcome.REJECTED)
        self.assertIn("can't run this chat turn", rejected.text)

    def test_the_kinds_have_distinct_sentences_and_never_claim_a_save(self):
        sentences = {}
        for kind, facts in {
            outcome.MISSING_ANSWER: {"answer": ""},
            outcome.MEMORY_FAILED: {"memory_failed": True},
            outcome.TIMED_OUT: {"status": 504, "message": "timed out"},
            outcome.RECORDING_FAILED: {"status": 502, "message": "no conversation"},
            outcome.PROVIDER_FAILED: {"status": 503, "message": "The completion provider request failed (HTTP 403)."},
            outcome.UNAVAILABLE: {"status": 503, "message": "connection refused"},
            outcome.REJECTED: {"status": 400, "message": "no such core"},
        }.items():
            classified = outcome.classify(**facts)
            self.assertEqual(classified.kind, kind, facts)
            self.assertNotEqual(classified.text, GENERIC, kind)
            if kind == outcome.REJECTED:
                # A rejected request never ran, so this text claims nothing about saving.
                self.assertNotIn("saved", classified.text.lower(), kind)
            else:
                self.assertIn("nothing was", classified.text.lower(), kind)
            sentences[kind] = classified.text
        self.assertEqual(len(set(sentences.values())), len(sentences), sentences)
        # Every kind in the vocabulary is exercised above, so a new ending cannot
        # arrive without a sentence the operator can act on.
        self.assertEqual(set(sentences) | {outcome.COMPLETE}, set(outcome.KINDS))

    def test_a_credential_in_a_host_error_is_redacted(self):
        error = ControlRoomError(503, "connect failed with Authorization: Bearer sk-live-abc123")
        classified = outcome.for_error(error)
        self.assertNotIn("sk-live-abc123", classified.text)
        self.assertNotIn("sk-live-abc123", classified.diagnostic())

    def test_the_diagnostic_names_the_kind_without_the_answer(self):
        finished = outcome.for_error(ControlRoomError(504, "timed out"))
        self.assertIn("kind=timed_out", finished.diagnostic())


class _Runner:
    """The gateway's runner with a task service that holds no pending request."""

    _mercury_task_service = SimpleNamespace(
        store=SimpleNamespace(pending_request=lambda text: None))


class GatewayEmptyReplyTests(unittest.IsolatedAsyncioTestCase):
    """The card simple-chat turn: an empty body is classified by its own recorded cause."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        patcher = patch.dict(os.environ, {
            "MERCURY_STATE_DB": str(root / "mercury.sqlite3"),
            "MERCURY_PERSONAL_ROOT": str(root / "mycelium"),
            "MERCURY_WORKER_ROOT": str(root / "worker"),
            "MERCURY_LOCAL_WORKSPACE_PATH": str(root / "workspace")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _source(self):
        return SimpleNamespace(platform="discord", chat_id="chan", thread_id=None,
                               user_id="u", message_id="m")

    def _event(self):
        return SimpleNamespace(text="hi", media_urls=[], media_types=[],
                               media_filenames=[], message_id="m")

    async def _reply(self, result):
        body = dict(result)

        class Chat:
            """A chat adapter whose host answer is canned, so the empty-reply branch runs."""

            def send(self, thread_key, text, files=None, new_conversation=False):
                return dict(body)

            def record_provenance(self, reply):
                pass

        with patch("mercury.gateway.MercuryChat", Chat):
            return await handle_mercury_event(_Runner(), self._event(), self._source())

    async def test_an_empty_reply_with_a_memory_warning_names_the_memory_write(self):
        reply = await self._reply({"reply": "", "memoryWarning": True})
        self.assertIn("could not be recorded in memory", reply)
        self.assertIn("Nothing was saved", reply)
        self.assertNotEqual(reply, GENERIC)

    async def test_an_empty_reply_without_a_memory_warning_names_the_missing_answer(self):
        reply = await self._reply({"reply": ""})
        self.assertIn("without any answer text", reply)
        self.assertNotEqual(reply, GENERIC)

    async def test_an_answered_turn_is_delivered_unchanged(self):
        reply = await self._reply({"reply": "Host answer.", "memoryWarning": True})
        self.assertTrue(reply.startswith("Host answer."), reply)
        self.assertNotIn("couldn't produce a reply", reply)
        # A routine memory warning is logged, never appended to the answer.
        self.assertNotIn("could not be saved to memory", reply)
        self.assertEqual(reply, "Host answer.")

    def test_provider_http_failure_is_not_a_mind_outage(self):
        reply = _chat_error_reply(ControlRoomError(
            503, "The completion provider request failed (HTTP 403)."))
        self.assertIn("HTTP 403", reply)
        self.assertIn("provider", reply)
        self.assertNotIn("Mycelium", reply)

    def test_a_failed_chat_turn_keeps_its_own_reason(self):
        self.assertIn("did not answer this turn in time",
                      _chat_error_reply(ControlRoomError(504, "timed out")))
        self.assertIn("unavailable", _chat_error_reply(ControlRoomError(503, "boom")))
        self.assertIn("could not be recorded", _chat_error_reply(ControlRoomError(502, "boom")))
        self.assertIn("can't run this chat turn", _chat_error_reply(ControlRoomError(400, "boom")))


if __name__ == "__main__":
    unittest.main()
