"""Mercury's operator-scoped YOLO toggle and the conversation flow that reads it.

The contracts: the toggle is per operator (never shared across users), it is enabled only by an
explicit operator action (a model turn has no path to write it), renewal is time-boxed to the
confirmation window, and a stale toggle warns once and approves nothing until the operator answers.
"""
import asyncio
import json
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mercury import proxy
from mercury.control_room import ControlRoomClient, ControlRoomError
from mercury.conversation import ConversationService
from mercury.gateway import _yolo_command
from mercury.yolo import (CONFIRMATION_WINDOW, YoloStore, describe, operator_key,
                          operator_user_id)

APPROVAL = "r" * 32
THREAD_KEY = "discord|chan-1||u-1"
OPERATOR = "discord|u-1"


class OperatorKeyTests(unittest.TestCase):
    def test_the_operator_key_and_user_id_come_from_the_thread_key(self):
        self.assertEqual(operator_key(THREAD_KEY), OPERATOR)
        self.assertEqual(operator_user_id(THREAD_KEY), "u-1")

    def test_a_thread_key_without_a_user_id_has_no_operator(self):
        self.assertEqual(operator_user_id("discord|chan-1||"), "")
        self.assertEqual(operator_key("discord|chan-1||"), "discord|")


class YoloStoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "mercury.sqlite3")
        self.store = YoloStore(self.path)

    def test_an_operator_is_scoped_to_their_own_row(self):
        self.store.enable(OPERATOR)

        self.assertTrue(self.store.eligible(OPERATOR))
        self.assertFalse(self.store.eligible("discord|u-2"))
        self.assertIsNone(self.store.state("discord|u-2"))

    def test_the_toggle_survives_a_store_restart(self):
        self.store.enable(OPERATOR)
        confirmed = self.store.state(OPERATOR)["confirmed_at"]

        revived = YoloStore(self.path)

        self.assertEqual(revived.state(OPERATOR)["confirmed_at"], confirmed)
        self.assertTrue(revived.eligible(OPERATOR))

    def test_eligibility_expires_exactly_at_the_confirmation_window(self):
        self.store.enable(OPERATOR)
        confirmed = self.store.state(OPERATOR)["confirmed_at"]

        self.assertTrue(self.store.eligible(OPERATOR, now=confirmed + CONFIRMATION_WINDOW))
        self.assertFalse(self.store.eligible(OPERATOR, now=confirmed + CONFIRMATION_WINDOW + 1))

    def test_renewal_restamps_the_confirmation_time(self):
        self.store.enable(OPERATOR)
        first = self.store.state(OPERATOR)["confirmed_at"]
        with patch("mercury.yolo.time.time", return_value=first + CONFIRMATION_WINDOW + 100):
            self.store.confirm(OPERATOR)

        confirmed = self.store.state(OPERATOR)["confirmed_at"]
        self.assertGreater(confirmed, first)
        # The old window has passed, but the renewal carries it for another full window.
        self.assertTrue(self.store.eligible(OPERATOR, now=first + CONFIRMATION_WINDOW + 100))

    def test_disabling_clears_eligibility(self):
        self.store.enable(OPERATOR)

        self.store.disable(OPERATOR)

        self.assertFalse(self.store.eligible(OPERATOR))
        self.assertEqual(self.store.state(OPERATOR)["enabled"], 0)
        self.assertIsNone(self.store.state(OPERATOR)["confirmed_at"])

    def test_an_enabled_row_without_a_confirmation_time_is_not_eligible(self):
        with self.store._db() as db:
            db.execute("INSERT INTO mercury_yolo(operator_key,enabled,confirmed_at,updated_at) "
                       "VALUES(?,1,NULL,0)", (OPERATOR,))

        self.assertFalse(self.store.eligible(OPERATOR))

    def test_the_warned_mark_is_per_request_and_forgettable(self):
        self.assertFalse(self.store.was_warned(OPERATOR, APPROVAL))
        self.store.mark_warned(OPERATOR, APPROVAL)
        self.assertTrue(self.store.was_warned(OPERATOR, APPROVAL))
        self.assertFalse(self.store.was_warned("discord|u-2", APPROVAL))

        self.store.forget_warning(OPERATOR, APPROVAL)

        self.assertFalse(self.store.was_warned(OPERATOR, APPROVAL))


class DescribeTests(unittest.TestCase):
    def test_no_row_reads_as_off(self):
        self.assertIn("is off", describe(None))

    def test_an_enabled_row_reports_the_remaining_window(self):
        confirmed = time.time()
        state = {"enabled": 1, "confirmed_at": confirmed}

        text = describe(state, now=confirmed + 60)

        self.assertIn("auto-approves", text)
        self.assertIn("2h 59m", text)

    def test_an_enabled_row_without_a_confirmation_reads_as_unconfirmed(self):
        self.assertIn("no confirmation time", describe({"enabled": 1, "confirmed_at": None}))

    def test_an_expired_row_reads_as_no_longer_approving(self):
        state = {"enabled": 1, "confirmed_at": time.time() - CONFIRMATION_WINDOW - 1}

        self.assertIn("window has passed", describe(state))


# ── the conversation flow that reads the toggle ─────────────────────────────

class FakeHost:
    def __init__(self):
        self.start_response = {"sessionId": "t1", "turnId": "t1", "conversationId": "conv-1"}
        self.events = []
        self.event_status = "approval"
        self.decisions = []
        self.decide_error = None
        self.turns = {"t1": {"id": "t1", "terminal": False}}

    def personal_ai(self):
        return {"id": "mind-1"}

    def native_events(self, mind_id, session_id, after=0, timeout=30):
        events = [dict(item) for item in self.events if int(item.get("cursor") or 0) > int(after)]
        cursor = max([int(after)] + [int(item.get("cursor") or 0) for item in self.events])
        return {"events": events, "cursor": cursor, "status": self.event_status}

    def native_decide(self, mind_id, session_id, request_id, decision, *, approval=None, timeout=30):
        self.decisions.append((session_id, request_id, decision, approval))
        if self.decide_error is not None:
            raise self.decide_error
        return {"status": "answered"}

    def worker_memory(self, mind_id, query="", *, limit=6):
        return {"memories": []}

    def turn(self, mind_id, conversation_id, turn_id, timeout=30):
        return self.turns.get(turn_id)

    def request(self, method, path, body=None, timeout=None):
        if path.endswith("/start"):
            return dict(self.start_response)
        if path.endswith("/grant") and method == "GET":
            return {}
        raise AssertionError(f"unexpected request {method} {path}")


class FakeCores:
    def resolve_selected(self, scope, *, key=None):
        return {"id": "core-conv", "name": "Conversation Core"}


class Adapter:
    def __init__(self):
        self.sent = []

    async def send(self, chat_id, content, reply_to=None, metadata=None, **kwargs):
        self.sent.append((chat_id, content, reply_to))
        return SimpleNamespace(success=True, message_id="sent", error=None)


class Runner:
    def __init__(self, adapter):
        self.adapter = adapter

    def _delivery_adapter_for(self, source):
        return self.adapter


def source():
    return SimpleNamespace(platform="discord", chat_id="chan-1", thread_id=None,
                           user_id="u-1", message_id="m-1")


def _raise(service, host, auto_approvable=True):
    """A live turn whose host holds one native approval, marked (or not) auto-approvable.

    ``auto_approvable`` is written verbatim into the event: ``True``/``False`` as the host's own
    strict verdict, a non-bool for a malformed verdict, and ``None`` for a legacy host that sends
    no verdict at all.
    """
    event = {"type": "approval", "cursor": 1, "requestId": APPROVAL,
             "kind": "shell", "detail": "run it"}
    if auto_approvable is not None:
        event["autoApprovable"] = auto_approvable
    host.events = [event]
    service.start_turn(THREAD_KEY, "question", message_id="m-1")


class ConversationYoloFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.config = {"state_db": str(root / "mercury.sqlite3"),
                       "personal_root": str(root / "unused"), "personal_port": 8877}
        self.host = FakeHost()
        # The per-card conversation map is this test's own, never a real Mercury home.
        self.dispatches = proxy.Dispatches(root / "dispatches.sqlite3")
        self.service = ConversationService(config=self.config, client=self.host, cores=FakeCores(),
                                           dispatches=self.dispatches)

    async def test_a_turn_never_writes_the_yolo_toggle(self):
        # The model has no path to the toggle: surfacing (and answering) an approval leaves no row.
        _raise(self.service, self.host)
        adapter = Adapter()

        await self.service.poll_once(Runner(adapter), source(), THREAD_KEY)
        await self.service.poll_once(Runner(adapter), source(), THREAD_KEY)

        self.assertIsNone(self.service.yolo.state(OPERATOR))
        self.assertEqual(self.host.decisions, [])
        self.assertEqual(len(adapter.sent), 1)  # the ordinary text prompt still went out

    async def test_an_eligible_toggle_auto_approves_without_a_prompt(self):
        self.service.yolo.enable(OPERATOR)
        _raise(self.service, self.host)
        adapter = Adapter()

        await self.service.poll_once(Runner(adapter), source(), THREAD_KEY)

        self.assertEqual(self.host.decisions, [("t1", APPROVAL, "approve", "auto")])
        self.assertEqual(adapter.sent, [])
        self.assertIsNone(self.service.store.get(THREAD_KEY)["pending_approvals"])

    async def test_a_stale_toggle_warns_once_and_approves_nothing(self):
        self.service.yolo.enable(OPERATOR)
        confirmed = self.service.yolo.state(OPERATOR)["confirmed_at"]
        _raise(self.service, self.host)
        adapter = Adapter()

        stale = confirmed + CONFIRMATION_WINDOW + 1
        with patch("mercury.yolo.time.time", return_value=stale):
            await self.service.poll_once(Runner(adapter), source(), THREAD_KEY)
            warned_once = len(adapter.sent)
            await self.service.poll_once(Runner(adapter), source(), THREAD_KEY)

        self.assertGreaterEqual(warned_once, 1)
        self.assertIn("confirmation window has passed", adapter.sent[-1][1])
        self.assertEqual(self.host.decisions, [])  # no answer means no approval
        self.assertEqual(len(adapter.sent), warned_once)  # and never a second prompt
        # The warning did not renew the toggle: it is still stale.
        self.assertEqual(self.service.yolo.state(OPERATOR)["confirmed_at"], confirmed)
        self.assertFalse(self.service.yolo.eligible(OPERATOR, now=stale))

    async def test_the_toggle_is_not_shared_across_operators(self):
        self.service.yolo.enable("discord|someone-else")
        _raise(self.service, self.host)
        adapter = Adapter()

        await self.service.poll_once(Runner(adapter), source(), THREAD_KEY)

        self.assertEqual(self.host.decisions, [])
        self.assertEqual(len(adapter.sent), 1)  # a prompt, not an auto-approval


class CardAdapter(Adapter):
    """A recording adapter that renders Mercury's operator cards."""

    def __init__(self, *, card_success=True):
        super().__init__()
        self.cards = []
        self.card_success = card_success

    def supports_conversation_approval_buttons(self):
        return True

    async def send_conversation_approval(self, chat_id, *, thread_key, text, actions, **kwargs):
        self.cards.append({"chat_id": chat_id, "thread_key": thread_key, "text": text,
                           "actions": tuple(actions), **kwargs})
        return SimpleNamespace(success=self.card_success, message_id="card", error=None)


class YoloCommandTests(unittest.IsolatedAsyncioTestCase):
    """``/yolo`` is the operator's own toggle, driven outside the conversation queue."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state_db = str(Path(tmp.name) / "mercury.sqlite3")
        self.patcher = patch("mercury.gateway._config", return_value={"state_db": self.state_db})
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        self.store = YoloStore(self.state_db)

    async def test_a_blank_action_reports_the_state(self):
        self.assertIn("is off", await _yolo_command(Runner(Adapter()), source(), ""))

    async def test_confirm_enables_the_toggle(self):
        text = await _yolo_command(Runner(Adapter()), source(), "confirm")

        self.assertIn("It now auto-approves tool requests.", text)
        self.assertTrue(self.store.eligible(OPERATOR))

    async def test_off_disables_the_toggle(self):
        self.store.enable(OPERATOR)

        text = await _yolo_command(Runner(Adapter()), source(), "off")

        self.assertIn("is off", text)
        self.assertFalse(self.store.eligible(OPERATOR))

    async def test_on_without_a_card_adapter_names_the_confirm_command(self):
        text = await _yolo_command(Runner(Adapter()), source(), "on")

        self.assertIn("/yolo confirm", text)
        self.assertFalse(self.store.eligible(OPERATOR))  # nothing is enabled without the press

    async def test_on_with_a_card_adapter_sends_the_enable_card(self):
        adapter = CardAdapter()

        reply = await _yolo_command(Runner(adapter), source(), "on")

        self.assertIsNone(reply)  # the card is the prompt
        self.assertEqual(len(adapter.cards), 1)
        self.assertEqual(adapter.cards[0]["actions"],
                         (("Enable YOLO", "yolo_enable", "success"), ("Cancel", "cancel", "secondary")))
        self.assertFalse(self.store.eligible(OPERATOR))  # still nothing until the button is pressed

    async def test_a_failed_card_falls_back_to_the_confirm_command(self):
        adapter = CardAdapter(card_success=False)

        text = await _yolo_command(Runner(adapter), source(), "on")

        self.assertIn("/yolo confirm", text)

    async def test_an_unknown_action_shows_usage(self):
        self.assertIn("Usage", await _yolo_command(Runner(Adapter()), source(), "maybe"))


class ApprovalEligibilityTests(unittest.IsolatedAsyncioTestCase):
    """The host's own ``autoApprovable`` verdict gates the YOLO path.

    Only the host's strict ``true`` is auto-approvable; a missing (legacy host), ``false``,
    malformed or unknown verdict is a mandatory human confirmation, so it always gets the ordinary
    interactive card and never a reconfirm offer.
    """

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.config = {"state_db": str(root / "mercury.sqlite3"),
                       "personal_root": str(root / "unused"), "personal_port": 8877}
        self.host = FakeHost()
        # The per-card conversation map is this test's own, never a real Mercury home.
        self.dispatches = proxy.Dispatches(root / "dispatches.sqlite3")
        self.service = ConversationService(config=self.config, client=self.host, cores=FakeCores(),
                                           dispatches=self.dispatches)

    async def _poll(self, adapter):
        return await self.service.poll_once(Runner(adapter), source(), THREAD_KEY)

    async def test_a_legacy_host_without_the_verdict_prompts_the_operator(self):
        self.service.yolo.enable(OPERATOR)
        _raise(self.service, self.host, None)
        adapter = Adapter()

        await self._poll(adapter)

        self.assertEqual(self.host.decisions, [])
        self.assertEqual(len(adapter.sent), 1)  # the ordinary prompt, not an auto-approval
        self.assertIn(APPROVAL, adapter.sent[0][1])

    async def test_a_false_verdict_prompts_the_operator(self):
        self.service.yolo.enable(OPERATOR)
        _raise(self.service, self.host, False)
        adapter = Adapter()

        await self._poll(adapter)

        self.assertEqual(self.host.decisions, [])
        self.assertEqual(len(adapter.sent), 1)

    async def test_a_malformed_verdict_prompts_the_operator(self):
        self.service.yolo.enable(OPERATOR)
        _raise(self.service, self.host, "true")  # a truthy string is not the host's strict bool
        adapter = Adapter()

        await self._poll(adapter)

        self.assertEqual(self.host.decisions, [])
        self.assertEqual(len(adapter.sent), 1)

    async def test_a_stale_toggle_only_reconfirms_a_marked_request(self):
        # A stale toggle reconfirms an otherwise auto-approvable request; a request the host did
        # not mark is human-only, so it gets the ordinary prompt and no YOLO offer.
        self.service.yolo.enable(OPERATOR)
        confirmed = self.service.yolo.state(OPERATOR)["confirmed_at"]
        _raise(self.service, self.host, False)
        adapter = Adapter()

        with patch("mercury.yolo.time.time", return_value=confirmed + CONFIRMATION_WINDOW + 1):
            await self._poll(adapter)

        self.assertEqual(len(adapter.sent), 1)
        self.assertIn(APPROVAL, adapter.sent[0][1])
        self.assertNotIn("confirmation window has passed", adapter.sent[0][1])
        self.assertEqual(self.host.decisions, [])

    async def test_a_toggle_read_error_prompts_rather_than_suppressing_the_card(self):
        _raise(self.service, self.host)
        adapter = Adapter()
        with patch.object(self.service.yolo, "eligible", side_effect=sqlite3.Error("boom")), \
                patch.object(self.service.yolo, "state", side_effect=sqlite3.Error("boom")):
            await self._poll(adapter)

        self.assertEqual(len(adapter.sent), 1)
        self.assertIn(APPROVAL, adapter.sent[0][1])
        self.assertEqual(self.host.decisions, [])

    async def test_a_refused_auto_approval_leaves_a_pending_request_on_the_card(self):
        self.service.yolo.enable(OPERATOR)
        _raise(self.service, self.host)
        self.host.decide_error = ControlRoomError(400, "refused")
        adapter = Adapter()

        await self._poll(adapter)

        # The attempt was made with the "auto" source, refused, and verified as still pending: the
        # request is surfaced for a human instead of being silently dropped.
        self.assertEqual(self.host.decisions, [("t1", APPROVAL, "approve", "auto")])
        self.assertEqual(len(adapter.sent), 1)
        self.assertIn(APPROVAL, adapter.sent[0][1])
        self.assertIsNotNone(self.service.store.get(THREAD_KEY)["pending_approvals"])


class NativeDecideBodyTests(unittest.TestCase):
    """The decide body carries ``approval`` only when the caller names a source, so a legacy host
    that rejects the unknown field still accepts the operator's own manual decision."""

    def _client(self):
        captured = []
        client = ControlRoomClient(Path("/nonexistent"))
        client.request = lambda method, path, body=None, timeout=None: (
            captured.append((method, path, body)) or {"status": "answered"})
        return client, captured

    def test_a_manual_decision_omits_the_approval_field(self):
        client, captured = self._client()

        client.native_decide("mind-1", "s1", "r1", "approve")

        method, path, body = captured[-1]
        self.assertEqual(method, "POST")
        self.assertTrue(path.endswith("/api/mycelia/mind-1/native/s1/decide"))
        self.assertEqual(body, {"requestId": "r1", "decision": "approve"})
        self.assertNotIn("approval", body)

    def test_an_automatic_decision_names_the_approval_source(self):
        client, captured = self._client()

        client.native_decide("mind-1", "s1", "r1", "decline", approval="auto")

        self.assertEqual(captured[-1][2], {"requestId": "r1", "decision": "decline",
                                           "approval": "auto"})


if __name__ == "__main__":
    unittest.main()
