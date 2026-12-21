"""Why a turn produced no answer, at both sites that used to hide it.

Regression for the Vesta failure (2026-12-22): a terminal conversation turn whose
host record said the inference failed (and whose memory write failed) was
delivered as one generic sentence, so the operator learned nothing about the
cause. Each classification is asserted through the adapter a real site calls, and
each assertion fails if the recorded reason is dropped from the sentence.
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mercury import proxy
from mercury import terminal_outcome as outcome
from mercury.control_room import ControlRoomError
from mercury.conversation import ConversationService
from mercury.gateway import _chat_error_reply, handle_mercury_event

GENERIC = "I couldn't produce a reply this turn. Nothing was claimed as saved."


def turn(**facts):
    """One Control Room turn row as the conversation route returns it."""
    row = {"id": "t1", "state": "complete", "answer": "", "terminal": True}
    row.update(facts)
    return row


class ClassifierTests(unittest.TestCase):
    """One test per kind, each through the adapter a site uses."""

    def test_a_completed_turn_keeps_its_own_answer(self):
        self.assertEqual(outcome.for_turn(turn(answer="The answer.")),
                         outcome.TurnOutcome(outcome.COMPLETE, "", "answer present"))
        self.assertEqual(outcome.for_chat({"reply": "The answer."}).kind, outcome.COMPLETE)
        self.assertEqual(outcome.for_chat({"reply": "The answer."}).text, "")

    def test_a_turn_that_settled_without_an_answer_says_so(self):
        missing = outcome.for_turn(turn())
        self.assertEqual(missing.kind, outcome.MISSING_ANSWER)
        self.assertIn("without any answer text", missing.text)
        self.assertNotEqual(missing.text, GENERIC)

    def test_a_failed_inference_is_named_as_the_reason(self):
        failed = outcome.for_turn(turn(state="failed"))
        self.assertEqual(failed.kind, outcome.INFERENCE_FAILED)
        self.assertIn("inference ended in error", failed.text)
        self.assertNotEqual(failed.text, GENERIC)

    def test_a_failed_memory_write_is_named_and_no_memory_is_claimed(self):
        failed = outcome.for_turn(turn(memoryProcessing={"state": "failed", "error": "boom"}))
        self.assertEqual(failed.kind, outcome.MEMORY_FAILED)
        self.assertIn("could not be recorded in memory", failed.text)
        self.assertIn("Nothing was saved", failed.text)
        self.assertNotEqual(failed.text, GENERIC)

    def test_a_memory_failure_after_an_answer_does_not_hide_the_answer(self):
        failed = outcome.for_turn(turn(answer="The answer.",
                                       memoryProcessing={"state": "blocked"}))
        self.assertEqual(failed.kind, outcome.MEMORY_FAILED)
        self.assertIn("could not be recorded in memory", failed.text)

    def test_a_delegated_task_that_owes_the_answer_is_named_as_accepted(self):
        accepted = outcome.for_turn(turn(core="delegation", provenance={"status": "running"}))
        self.assertEqual(accepted.kind, outcome.TASK_ACCEPTED)
        self.assertIn("delegated task", accepted.text)
        self.assertNotEqual(accepted.text, GENERIC)

    def test_a_settled_delegation_without_an_answer_is_the_missing_answer_not_accepted(self):
        settled = outcome.for_turn(turn(core="delegation", provenance={"status": "completed"}))
        self.assertEqual(settled.kind, outcome.MISSING_ANSWER)

    def test_a_cancelled_turn_is_named_as_cancelled(self):
        cancelled = outcome.for_turn(turn(state="canceled"))
        self.assertEqual(cancelled.kind, outcome.CANCELLED)
        self.assertIn("cancelled", cancelled.text)

    def test_an_interrupted_turn_names_the_interruption(self):
        interrupted = outcome.for_turn(turn(state="interrupted"))
        self.assertEqual(interrupted.kind, outcome.CANCELLED)
        self.assertIn("interrupted", interrupted.text)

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
            outcome.MISSING_ANSWER: {"state": "complete"},
            outcome.INFERENCE_FAILED: {"state": "failed"},
            outcome.MEMORY_FAILED: {"memory_failed": True},
            outcome.TASK_ACCEPTED: {"accepted": True},
            outcome.CANCELLED: {"state": "canceled"},
            outcome.TIMED_OUT: {"status": 504, "message": "timed out"},
            outcome.RECORDING_FAILED: {"status": 502, "message": "no conversation"},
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
        finished = outcome.for_turn(turn(state="failed", answer=""))
        self.assertIn("kind=inference_failed", finished.diagnostic())


class _Runner:
    """The gateway's runner with a task service that holds no pending request."""

    _mercury_task_service = SimpleNamespace(
        store=SimpleNamespace(pending_request=lambda text: None))


class GatewayEmptyReplyTests(unittest.IsolatedAsyncioTestCase):
    """Site A: the card simple-chat turn."""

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

            def provenance_footer(self, reply):
                return ""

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
        self.assertIn("could not be saved to memory", reply)

    def test_a_failed_chat_turn_keeps_its_own_reason(self):
        self.assertIn("did not answer this turn in time",
                      _chat_error_reply(ControlRoomError(504, "timed out")))
        self.assertIn("unavailable", _chat_error_reply(ControlRoomError(503, "boom")))
        self.assertIn("could not be recorded", _chat_error_reply(ControlRoomError(502, "boom")))
        self.assertIn("can't run this chat turn", _chat_error_reply(ControlRoomError(400, "boom")))


class _Host:
    """A personal Control Room that serves one conversation's turn rows."""

    def __init__(self):
        self.mind = {"id": "mind-1"}
        self.turns = {}

    def personal_ai(self):
        return self.mind

    def worker_memory(self, mind_id, query="", *, limit=6):
        return {"memories": []}

    def turn(self, mind_id, conversation_id, turn_id, timeout=30):
        return self.turns.get(turn_id)

    def native_events(self, mind_id, session_id, after=0, timeout=30):
        return {"events": [], "cursor": int(after), "status": "watching"}

    def request(self, method, path, body=None, timeout=None):
        if path.endswith("/start"):
            return {"sessionId": "t1", "turnId": "t1", "conversationId": "conv-1"}
        raise AssertionError(f"unexpected personal request {method} {path}")


class _Cores:
    def resolve_selected(self, scope, *, key=None):
        return {"id": "core-1", "name": "Conversation Core"}


class _Adapter:
    """A recording outbound adapter: no conversation, no turn, just a send."""

    def __init__(self):
        self.sent = []

    async def send(self, chat_id, content, reply_to=None, metadata=None, **kwargs):
        self.sent.append((chat_id, content, reply_to))
        return SimpleNamespace(success=True, message_id="sent", error=None)


class _Sender:
    def __init__(self, adapter):
        self.adapter = adapter

    def _delivery_adapter_for(self, source):
        return self.adapter


class ConversationTerminalAnswerTests(unittest.IsolatedAsyncioTestCase):
    """Site B: the host-owned native conversation turn."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        patcher = patch.dict(os.environ, {"MERCURY_STATE_DB": str(self.root / "mercury.sqlite3")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.host = _Host()
        self.service = ConversationService(
            config={"state_db": str(self.root / "mercury.sqlite3"),
                    "personal_root": str(self.root / "unused"), "personal_port": 8877},
            client=self.host, cores=_Cores(),
            dispatches=proxy.Dispatches(self.root / "dispatches.sqlite3"))

    async def _deliver(self, **facts):
        self.host.turns = {"t1": dict(turn(**facts))}
        self.service.start_turn("thread", "question", message_id="m-1")
        adapter = _Adapter()
        self.assertTrue(await self.service.poll_once(
            _Sender(adapter), SimpleNamespace(platform="discord", chat_id="chan", thread_id=None,
                                              user_id="u", message_id="m-1"), "thread"))
        self.assertEqual(len(adapter.sent), 1)
        return adapter.sent[0][1]

    async def test_a_failed_inference_is_delivered_with_its_reason(self):
        answer = await self._deliver(state="failed")
        self.assertIn("inference ended in error", answer)
        self.assertNotEqual(answer, GENERIC)

    async def test_a_failed_memory_write_is_delivered_with_its_reason(self):
        answer = await self._deliver(memoryProcessing={"state": "failed", "error": "boom"})
        self.assertIn("could not be recorded in memory", answer)
        self.assertIn("Nothing was saved", answer)

    async def test_a_cancelled_turn_is_delivered_as_cancelled(self):
        answer = await self._deliver(state="canceled")
        self.assertIn("cancelled", answer)

    async def test_a_turn_with_no_answer_and_no_failure_is_delivered_as_missing(self):
        answer = await self._deliver()
        self.assertIn("without any answer text", answer)
        self.assertNotEqual(answer, GENERIC)

    async def test_a_delegated_task_is_delivered_as_accepted(self):
        answer = await self._deliver(core="delegation", provenance={"status": "started"})
        self.assertIn("delegated task", answer)

    async def test_a_non_empty_answer_is_delivered_unchanged(self):
        answer = await self._deliver(answer="The host answer.")
        self.assertEqual(answer, "The host answer.")

    def test_both_sites_share_one_vocabulary(self):
        # One classifier: the same cause reads the same at either entry point.
        self.assertEqual(outcome.for_chat({"reply": "", "memoryWarning": True}).text,
                         outcome.for_turn(turn(memoryProcessing={"state": "failed"})).text)


if __name__ == "__main__":
    unittest.main()
