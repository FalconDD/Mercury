"""Answering a durable decision pause on a Mercury dispatch: the user's words, the paused turn.

A durable pause is Control Room's own. A checkpoint turn stops, seals its question and records a
``pendingDecision``; the dispatch stays running with no result, and only the user's own answer
starts the one successor turn that continues the work. Mercury posts that answer verbatim — never
polished, summarised or invented — to the paused turn's own answer route, addressed by the
dispatch's original id and the host's decision id. No new dispatch, conversation or worker turn is
created, and nothing is ever answered on the user's behalf.

The outcomes are honest and distinct: ``answered`` started the one successor, ``duplicate`` returns
Control Room's already-started successor without starting a second, ``cancelled`` the pause was
withdrawn, ``unavailable`` the host holds no pending decision with that id, ``older_host`` the host
carries no answer route and ``refused`` an obstacle that stopped the request before the host saw it.

Run with scripts/run_tests.sh tests/test_mercury_decisions.py (or
``python3 -m unittest tests.test_mercury_decisions``).
"""
import asyncio
import json
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mercury import notify, proxy
from mercury.control_room import ControlRoomClient, ControlRoomError
from mercury.dispatch_events import LIFECYCLE_KINDS

GRANTED = [{"id": proxy.WORKER_WORKSPACE, "name": "mercury"}]
DECISION = "d1" + "0" * 30
OTHER_DECISION = "d2" + "0" * 30
QUESTION = "Shall I proceed with the migration and drop the shadow table?"
ANSWER = "Yes — proceed.\nKeep the shadow table until Friday."
CONVERSATION = "conv-1"
TURN = "turn-1"
# A question whose line break and surrounding spacing must survive verbatim in the mandatory
# notice: the host collapsed nothing on the way in and must not collapse it on the way out.
MULTILINE_QUESTION = ("Shall I proceed with the migration?\n  Keep the shadow table until Friday — "
                      "confirm.")
ORIGIN = {"platform": "discord", "chat_id": "chan-1", "thread_id": None, "scope_id": None,
          "user_id": "u-1", "profile": None}


def _handoff(turn_id, successor):
    """A turn that finished with a checkpoint handoff to a successor Control Room started."""
    return {"id": turn_id, "state": "complete", "answer": "Checkpoint handoff.", "terminal": False,
            "continuation": {"state": "started", "owner": "host", "sessionId": successor}}


def _running(turn_id):
    """A turn Control Room is running now: no successor, chain not terminal, no decision."""
    return {"id": turn_id, "state": "running", "terminal": False, "continuation": None}


def _paused(turn_id, decision_id, *, question=QUESTION, state="pending", successor=None,
            owner="host", conversation=CONVERSATION, message=None, at="2026-12-18T00:00:00+00:00"):
    """A turn stopped on a durable decision: Control Room's own paused-turn row."""
    return {"id": turn_id, "state": "running", "terminal": False,
            "continuation": {"state": "awaiting_decision", "owner": owner, "sessionId": None,
                             "message": None},
            "pendingDecision": {"id": decision_id, "turnId": turn_id, "conversationId": conversation,
                                "question": question, "state": state, "successorId": successor,
                                "message": message, "createdAt": at}}


def _resolved(turn_id, state, *, successor=None, message=None, terminal=False):
    """A turn whose decision Control Room has resolved outside Mercury (answered or cancelled).

    Control Room records the resolution on the PAUSED turn's own continuation: ``started`` naming
    the one successor it continued into, or ``failed`` carrying the cancellation reason. It is the
    paused turn Mercury answers by id, not the predecessor whose ``started`` continuation only
    points back at it.
    """
    return {"id": turn_id, "state": "complete", "answer": "Handoff.", "terminal": terminal,
            "continuation": {"state": state, "owner": "host", "sessionId": successor,
                             "message": message}}


class _DecisionHost:
    """A worker Control Room serving a continuation chain and recording every answer.

    ``turn`` answers Control Room's own turn rows; ``request`` serves the granted workspaces and the
    answer route and nothing else, so a test can prove which turn an answer reached and that no
    other route was touched. ``unreadable`` names turns whose read fails, ``unreachable`` fails
    every turn read, and ``workspace_failure`` fails the granted-workspace read.
    """

    def __init__(self, *, turns=None, workspaces=None, unreadable=(), unreachable=False,
                 workspace_failure=None, answer_response=None, answer_failure=None):
        self.turns = turns or {}
        self.workspaces = GRANTED if workspaces is None else workspaces
        self.unreadable = set(unreadable)
        self.unreachable = unreachable
        self.workspace_failure = workspace_failure
        self.answer_response = ({"status": "started", "sessionId": "t3", "turnId": "t3",
                                 "conversationId": CONVERSATION, "decisionId": DECISION,
                                 "duplicate": False} if answer_response is None else answer_response)
        self.answer_failure = answer_failure
        self.reads = []
        self.answers = []
        self.paths = []

    def turn(self, mind_id, conversation_id, turn_id, timeout=30):
        self.reads.append((conversation_id, turn_id))
        if self.unreachable or turn_id in self.unreadable:
            raise ControlRoomError(503, "Control Room is unavailable: connection refused")
        return self.turns.get((conversation_id, turn_id))

    def request(self, method, path, body=None, timeout=None):
        self.paths.append((method, path))
        if path == "/api/workspaces":
            if self.workspace_failure is not None:
                raise self.workspace_failure
            return {"workspaces": self.workspaces}
        if path.endswith("/answer"):
            self.answers.append((path, body))
            if self.answer_failure is not None:
                raise self.answer_failure
            return dict(self.answer_response)
        raise AssertionError(f"unexpected worker request {method} {path}")

    def answer_path(self, turn_id):
        return f"/api/mycelia/{proxy.WORKER_MIND}/native/{turn_id}/answer"

    def starts(self):
        return [path for _, path in self.paths if path.endswith("/start")]


class _DecisionCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.registry = proxy.Dispatches(Path(tmp.name) / "dispatch.sqlite3")
        self.host = _DecisionHost()
        # ``SURFACES`` is a module-global built from the real ``WORKER``, so it is replaced as well:
        # the granted-workspace check must read the same host the answer posts to.
        for target, value in (("DISPATCHES", self.registry), ("WORKER", self.host),
                              ("SURFACES", proxy.Surfaces(self.host))):
            patcher = patch.object(proxy, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def dispatch(self, **fields):
        """A recorded IDE dispatch: one piece of work, whatever turns it takes."""
        dispatch_id = self.registry.create(surface="ide", message="task", conversation_id=CONVERSATION,
                                          session_id="t1", core_id="core-1")
        if fields:
            self.registry.update(dispatch_id, **fields)
        return dispatch_id

    def chain(self, *turns):
        self.host.turns = {(CONVERSATION, turn["id"]): turn for turn in turns}

    def remember_pause(self, dispatch_id, decision_id=DECISION, turn_id="t2"):
        """Settle the pause into the registry as the notice/status path does, then hand back."""
        self.registry.update(dispatch_id, decision_state="pending", decision_id=decision_id,
                             decision_question=QUESTION, decision_turn_id=turn_id,
                             decision_at=time.time())

    def assert_refused(self, result, *, outcome, needle):
        self.assertEqual(result["outcome"], outcome)
        self.assertTrue(result["refused"])
        self.assertIn(needle, result["message"])
        self.assertEqual(self.host.answers, [])
        self.assertEqual(self.host.starts(), [])
        self.assertEqual(proxy.lantern_dispatches()["count"], 1)


class AwaitingDecisionTests(_DecisionCase):
    """A paused dispatch reports the hold and the question, and survives a restart."""

    def test_a_pause_is_nonterminal_and_reports_the_hosts_own_question(self):
        dispatch_id = self.dispatch()
        self.chain(_handoff("t1", "t2"), _paused("t2", DECISION))

        result = proxy.lantern_status(dispatch_id)

        self.assertEqual(result["status"], "running")
        self.assertFalse(result["terminal"])
        self.assertTrue(result["awaiting_decision"])
        self.assertEqual(result["current_turn_id"], "t2")
        decision = result["pending_decision"]
        self.assertEqual((decision["id"], decision["state"], decision["question"]),
                         (DECISION, "pending", QUESTION))
        self.assertEqual(decision["turn_id"], "t2")
        self.assertIsNone(decision["successor_id"])
        self.assertIn("durable decision", result["refresh_note"])
        self.assertIn(QUESTION[:40], result["refresh_note"])

    def test_a_restart_still_shows_the_pause_and_its_question(self):
        dispatch_id = self.dispatch()
        self.chain(_handoff("t1", "t2"), _paused("t2", DECISION))
        proxy.lantern_status(dispatch_id)

        after_restart = proxy.Dispatches(self.registry.path)
        record = after_restart.get(dispatch_id)
        self.assertEqual((record["decision_id"], record["decision_state"], record["decision_turn_id"]),
                         (DECISION, "pending", "t2"))
        self.assertEqual(record["decision_question"], QUESTION)

    def test_a_dispatch_that_never_paused_reports_no_decision(self):
        dispatch_id = self.dispatch()
        self.chain(_running("t1"))

        result = proxy.lantern_status(dispatch_id)

        self.assertFalse(result["awaiting_decision"])
        self.assertIsNone(result["pending_decision"])


class AnsweredDecisionTests(_DecisionCase):
    """An answer reaches the paused turn, starts one successor, and is sent verbatim."""

    def test_an_answer_reaches_the_paused_turn_and_starts_one_successor(self):
        dispatch_id = self.dispatch()
        self.chain(_handoff("t1", "t2"), _paused("t2", DECISION))

        result = proxy.lantern_answer_decision(dispatch_id, DECISION, ANSWER, memory_grant="grant-1")

        self.assertEqual((result["outcome"], result["refused"]), ("answered", False))
        self.assertEqual(result["turn_id"], "t2")
        self.assertEqual(result["successor_id"], "t3")
        self.assertFalse(result["host"]["duplicate"])
        # Posted to the paused turn's own answer route, with the decision id and the answer exactly,
        # plus the forwarded memory grant — nothing else.
        self.assertEqual(self.host.answers,
                         [(self.host.answer_path("t2"),
                           {"decisionId": DECISION, "answer": ANSWER, "memoryGrant": "grant-1"})])
        self.assertEqual(self.host.starts(), [])
        self.assertEqual(proxy.lantern_dispatches()["count"], 1)
        stored = self.registry.get(dispatch_id)
        self.assertEqual((stored["session_id"], stored["current_turn_id"]), ("t1", "t3"))
        self.assertEqual((stored["decision_state"], stored["decision_successor_id"],
                          stored["decision_turn_id"]), ("answered", "t3", "t2"))
        # The stored status now reports the pause resolved, not live.
        self.assertFalse(proxy.lantern_status(dispatch_id, refresh=False)["awaiting_decision"])

    def test_the_answer_is_preserved_verbatim_including_whitespace_and_unicode(self):
        dispatch_id = self.dispatch()
        self.chain(_paused("t1", DECISION))
        answer = "  Ja — so:\n\tkeep the tables.  \n"

        proxy.lantern_answer_decision(dispatch_id, DECISION, answer)

        self.assertEqual(self.host.answers[0][1]["answer"], answer)

    def test_the_tool_reaches_the_paused_turn_from_an_id_prefix(self):
        dispatch_id = self.dispatch()
        self.chain(_paused("t1", DECISION))

        result = json.loads(proxy._run_internal_tool(
            "lantern_worker_answer_decision",
            {"dispatch_id": dispatch_id[:8], "decision_id": DECISION, "answer": ANSWER}))

        self.assertEqual(result["id"], dispatch_id)
        self.assertEqual(result["outcome"], "answered")
        self.assertEqual(self.host.answers[0][0], self.host.answer_path("t1"))
        self.assertNotIn("memoryGrant", self.host.answers[0][1])

    def test_a_duplicate_answer_is_idempotent(self):
        dispatch_id = self.dispatch()
        self.chain(_paused("t1", DECISION, state="starting"))
        self.host.answer_response = {"status": "started", "sessionId": "t3", "turnId": "t3",
                                     "conversationId": CONVERSATION, "decisionId": DECISION,
                                     "duplicate": True}

        result = proxy.lantern_answer_decision(dispatch_id, DECISION, ANSWER)

        self.assertEqual(result["outcome"], "duplicate")
        self.assertTrue(result["refused"])
        self.assertEqual(result["successor_id"], "t3")
        self.assertIn("already had decision", result["message"])
        # Exactly one POST: no second successor was started.
        self.assertEqual(len(self.host.answers), 1)
        self.assertEqual(self.host.starts(), [])
        self.assertEqual(self.registry.get(dispatch_id)["current_turn_id"], "t3")


class GuardedAnswerTests(_DecisionCase):
    """No path answers a decision without the user's own text, and none is substituted."""

    def test_an_empty_answer_is_refused_and_nothing_is_sent(self):
        dispatch_id = self.dispatch()
        self.chain(_paused("t1", DECISION))

        for blank in ("", "   \n\t ", None, 0):
            result = proxy.lantern_answer_decision(dispatch_id, DECISION, blank)
            self.assert_refused(result, outcome="refused", needle="Enter the answer")

        self.assertEqual(self.host.reads, [])

    def test_a_dispatch_with_no_pending_decision_is_never_answered(self):
        dispatch_id = self.dispatch()
        self.chain(_running("t1"))

        result = proxy.lantern_answer_decision(dispatch_id, DECISION, ANSWER)

        self.assert_refused(result, outcome="unavailable", needle="holds no pending decision")

    def test_a_different_pending_decision_is_never_answered_in_its_place(self):
        dispatch_id = self.dispatch()
        self.chain(_paused("t1", OTHER_DECISION))

        result = proxy.lantern_answer_decision(dispatch_id, DECISION, ANSWER)

        self.assert_refused(result, outcome="unavailable", needle="different pending decision")

    def test_a_decision_already_cancelled_in_control_room_is_reported_as_cancelled(self):
        dispatch_id = self.dispatch()
        self.remember_pause(dispatch_id, turn_id="t2")
        # The paused turn t2 is what Control Room resolved; its predecessor t1 keeps its own
        # ``started`` continuation pointing at t2, which must not be mistaken for the resolution.
        self.chain(_handoff("t1", "t2"),
                   _resolved("t2", "failed", message="withdrawn by the user", terminal=True))

        result = proxy.lantern_answer_decision(dispatch_id, DECISION, ANSWER)

        self.assert_refused(result, outcome="cancelled", needle="cancelled")

    def test_a_decision_already_answered_in_control_room_reports_the_successor(self):
        dispatch_id = self.dispatch()
        self.remember_pause(dispatch_id, turn_id="t2")
        self.chain(_handoff("t1", "t2"), _handoff("t2", "t3"), _running("t3"))

        result = proxy.lantern_answer_decision(dispatch_id, DECISION, ANSWER)

        self.assert_refused(result, outcome="answered", needle="already answered")
        self.assertEqual(result["successor_id"], "t3")

    def test_the_workbench_card_route_has_no_decision_to_answer(self):
        dispatch_id = self.registry.create(surface="workbench", message="review",
                                          conversation_id=CONVERSATION, core_id="core-1")

        result = proxy.lantern_answer_decision(dispatch_id, DECISION, ANSWER)

        self.assert_refused(result, outcome="refused", needle="Workbench card route")
        self.assertEqual(self.host.reads, [])

    def test_an_unknown_id_is_refused_without_contacting_the_host(self):
        result = proxy.lantern_answer_decision("nope", DECISION, ANSWER)

        self.assertIn("No dispatch matches", result["error"])
        self.assertEqual((result["outcome"], result["refused"], result["decision_id"]),
                         ("refused", True, DECISION))
        self.assertEqual(self.host.reads, [])
        self.assertEqual(self.host.paths, [])


class RefusedAnswerTests(_DecisionCase):
    """Every obstacle is refused with its own outcome, and nothing is redirected."""

    def test_a_turn_the_host_has_no_record_of_is_refused(self):
        dispatch_id = self.dispatch()
        self.chain()

        result = proxy.lantern_answer_decision(dispatch_id, DECISION, ANSWER)

        self.assert_refused(result, outcome="refused", needle="has no record of turn t1")

    def test_an_unreachable_host_is_refused(self):
        dispatch_id = self.dispatch()
        self.host.unreachable = True

        result = proxy.lantern_answer_decision(dispatch_id, DECISION, ANSWER)

        self.assert_refused(result, outcome="refused", needle="could not be reached")
        self.assertEqual(self.host.reads, [(CONVERSATION, "t1")])

    def test_a_chain_that_cannot_be_read_to_its_end_is_refused(self):
        dispatch_id = self.dispatch()
        self.chain(_handoff("t1", "t2"), _paused("t2", DECISION))
        self.host.unreadable = {"t2"}

        result = proxy.lantern_answer_decision(dispatch_id, DECISION, ANSWER)

        self.assert_refused(result, outcome="refused", needle="could not be read to its end")

    def test_a_dispatch_with_no_recorded_turn_is_refused(self):
        dispatch_id = self.registry.create(surface="ide", message="task", core_id="core-1")

        result = proxy.lantern_answer_decision(dispatch_id, DECISION, ANSWER)

        self.assert_refused(result, outcome="refused", needle="no Control Room conversation or turn")
        self.assertEqual(self.host.reads, [])

    def test_a_host_without_the_decision_contract_is_reported_as_an_older_host(self):
        dispatch_id = self.dispatch()
        self.chain({"id": "t1", "state": "running"})  # no continuation or terminal field at all

        result = proxy.lantern_answer_decision(dispatch_id, DECISION, ANSWER)

        self.assert_refused(result, outcome="older_host", needle="no durable-decision continuation")

    def test_a_missing_answer_route_is_reported_as_an_older_host(self):
        dispatch_id = self.dispatch()
        self.chain(_paused("t1", DECISION))
        self.host.answer_failure = ControlRoomError(404, "Control Room HTTP 404")

        result = proxy.lantern_answer_decision(dispatch_id, DECISION, ANSWER)

        # Unlike every other refusal, this one is discovered only after the one POST, so assert it
        # by hand rather than through ``assert_refused`` (which asserts no answer was posted).
        self.assertEqual((result["outcome"], result["refused"]), ("older_host", True))
        self.assertIn("no answer route", result["message"])
        self.assertEqual(len(self.host.answers), 1)
        self.assertEqual(self.host.starts(), [])
        self.assertEqual(proxy.lantern_dispatches()["count"], 1)

    def test_a_host_refusal_is_reported_verbatim(self):
        dispatch_id = self.dispatch()
        self.chain(_paused("t1", DECISION))
        self.host.answer_failure = ControlRoomError(400, "This decision is no longer pending.")

        result = proxy.lantern_answer_decision(dispatch_id, DECISION, ANSWER)

        self.assertEqual(result["outcome"], "refused")
        self.assertIn("Control Room refused the answer", result["message"])
        self.assertIn("no longer pending", result["message"])
        self.assertEqual(proxy.lantern_dispatches()["count"], 1)

    def test_a_workspace_control_room_no_longer_grants_is_refused(self):
        dispatch_id = self.dispatch(workspace_id="ws-gone", workspace_name="gone")
        self.chain(_paused("t1", DECISION))

        result = proxy.lantern_answer_decision(dispatch_id, DECISION, ANSWER)

        self.assert_refused(result, outcome="refused", needle="no longer grants")
        self.assertIn("no other workspace was substituted", result["message"])

    def test_an_unreadable_granted_workspace_list_refuses_rather_than_guessing(self):
        dispatch_id = self.dispatch()
        self.chain(_paused("t1", DECISION))
        self.host.workspace_failure = ControlRoomError(503, "Control Room is unavailable: refused")

        result = proxy.lantern_answer_decision(dispatch_id, DECISION, ANSWER)

        self.assert_refused(result, outcome="refused",
                            needle="could not be read to authorise this answer")


class SchemaTests(unittest.TestCase):
    def test_the_answer_tool_names_its_required_and_optional_fields(self):
        tool = next(tool for tool in proxy.TOOLS
                    if tool["function"]["name"] == "lantern_worker_answer_decision")
        parameters = tool["function"]["parameters"]
        self.assertEqual(parameters["required"], ["dispatch_id", "decision_id", "answer"])
        self.assertEqual(set(parameters["properties"]),
                         {"dispatch_id", "decision_id", "answer", "memory_grant"})
        self.assertFalse(tool["function"]["parameters"]["additionalProperties"])

    def test_the_decision_kinds_are_in_the_closed_lifecycle_vocabulary(self):
        for kind in ("checkpoint.decision_requested", "decision.answered", "decision.cancelled"):
            self.assertIn(kind, LIFECYCLE_KINDS)


def _iso(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat()


def _event(event_id, kind, *, turn=TURN, succ=None, state=None, detail=None, at=None,
           conversation=CONVERSATION):
    return {"id": event_id, "kind": kind, "state": state, "scope": "conversation",
            "conversationId": conversation, "turnId": turn, "predTurnId": None, "succTurnId": succ,
            "at": _iso(at if at is not None else time.time()), "detail": detail or {}}


class _SubHost:
    """The worker host's one lifecycle route, filtered exactly as the contract says it is."""

    def __init__(self, events=()):
        self.events = list(events)
        self.calls = []
        self.data_root = "worker-host"

    def lifecycle_events(self, mind_id, *, conversation=None, turn=None, after=None, since=None,
                         limit=None, order=None, timeout=30):
        self.calls.append({"mind_id": mind_id, "conversation": conversation, "after": after})
        rows = [dict(event) for event in self.events
                if event.get("conversationId") == conversation
                and int(event.get("id") or 0) > int(after or 0)]
        rows.sort(key=lambda event: int(event["id"]))
        limit = int(limit or 100)
        page, more = rows[:limit], len(rows) > limit
        return {"scope": "conversation", "order": order or "asc", "count": len(page),
                "cursor": int(page[-1]["id"]) if page else int(after or 0),
                "more": more, "events": page}


class _SubAdapter:
    def __init__(self):
        self.sent = []

    async def send(self, chat_id, content, reply_to=None, metadata=None, **kwargs):
        self.sent.append((chat_id, content))
        return SimpleNamespace(success=True, message_id="sent", error=None)


class _SubRunner:
    def __init__(self, adapter):
        self.adapter = adapter

    def _delivery_adapter_for(self, source):
        return self.adapter

    def __getattr__(self, name):
        raise AssertionError(f"a lifecycle notice must not touch runner.{name}")


class SubscriptionNoticeTests(unittest.IsolatedAsyncioTestCase):
    """A decision pause and its resolution arrive through the existing opt-in subscription."""

    async def test_the_subscribed_decision_notices_name_the_question_and_the_answer_tool(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        registry = proxy.Dispatches(Path(tmp.name) / "dispatch.sqlite3")
        patcher = patch.object(proxy, "DISPATCHES", registry)
        patcher.start()
        self.addCleanup(patcher.stop)
        dispatch_id = registry.create(surface="ide", message="task", conversation_id=CONVERSATION,
                                      session_id=TURN, core_id="core-1")
        host = _SubHost()
        host_patcher = patch.object(proxy, "WORKER", host)
        host_patcher.start()
        self.addCleanup(host_patcher.stop)

        def status(value, refresh=True):
            record = registry.get(value)
            return proxy._status_payload(record) if record else {"error": "no dispatch record"}

        status_patcher = patch.object(proxy, "lantern_status", status)
        status_patcher.start()
        self.addCleanup(status_patcher.stop)
        adapter, runner = _SubAdapter(), None
        runner = _SubRunner(adapter)
        notifier = notify.MercuryNotifier(interval=0.01, startup_delay=0)

        result = proxy.lantern_worker_notify(
            dispatch_id, "tell me when it is done",
            ["checkpoint.decision_requested", "decision.answered"])
        await notifier.bind_requests(runner, question="tell me when it is done",
                                     thread_key="discord|chan-1||u-1",
                                     origin={"platform": "discord", "chat_id": "chan-1",
                                             "thread_id": None, "user_id": "u-1", "scope_id": None,
                                             "profile": None}, conversation_uid="uid-1")
        self.assertEqual(result["events"], ["checkpoint.decision_requested", "decision.answered"])
        host.events = [
            _event(1, "checkpoint.decision_requested", turn=TURN,
                   detail={"decisionId": DECISION, "question": QUESTION}),
            _event(2, "decision.answered", turn=TURN, succ="turn-2",
                   detail={"decisionId": DECISION}),
        ]

        await notifier.reconcile(runner)

        texts = [text for _, text in adapter.sent]
        self.assertEqual(len(texts), 2)
        self.assertIn("requested a decision", texts[0])
        self.assertIn(DECISION, texts[0])
        self.assertIn(QUESTION[:40], texts[0])
        self.assertIn("lantern_worker_answer_decision", texts[0])
        self.assertIn("decision answered", texts[1])
        self.assertIn("successor turn: turn-2", texts[1])


class MandatoryDecisionNoticeTests(unittest.IsolatedAsyncioTestCase):
    """A paused dispatch reaches the chat that dispatched it, whether or not it subscribed.

    The destination is the origin the gateway bound from the verified inbound source; the durable
    claim is keyed by the decision's own identity, so the mandatory sweep, the opt-in event path, a
    second pass and a process restart post at most one notice between them. A resolved pause is
    never announced.
    """

    def _bind_registry(self, path):
        registry = proxy.Dispatches(path)
        dispatches = patch.object(proxy, "DISPATCHES", registry)
        dispatches.start()
        self.addCleanup(dispatches.stop)

        def status(value, refresh=True):
            record = registry.get(value)
            return proxy._status_payload(record) if record else {"error": "no dispatch record"}

        status_reader = patch.object(proxy, "lantern_status", status)
        status_reader.start()
        self.addCleanup(status_reader.stop)
        return registry

    def _dispatch(self, registry, *, workspace_name="mercury"):
        return registry.create(surface="ide", message="task", conversation_id=CONVERSATION,
                               session_id=TURN, core_id="core-1", workspace_id="ws-1",
                               workspace_name=workspace_name)

    def _pause(self, registry, dispatch_id, *, question=MULTILINE_QUESTION, decision_id=DECISION,
               state="pending", origin=ORIGIN, thread_key="discord|chan-1||u-1",
               requested="tell me about the migration"):
        """What the proxy and the gateway together write: the origin, then Control Room's pause."""
        registry.record_dispatch_origin(dispatch_id, requested)
        registry.bind_dispatch_origin(dispatch_id, thread_key, origin)
        registry.update(dispatch_id, decision_state=state, decision_id=decision_id,
                        decision_question=question, decision_turn_id="t2")

    def assert_actionable(self, text, dispatch_id, decision_id, question):
        self.assertIn("requested a decision", text)
        self.assertIn("surface ide", text)
        self.assertIn("workspace mercury", text)
        self.assertIn(decision_id, text)
        # Verbatim: the question's own line break and spacing, not a summary of it.
        self.assertIn(question, text)
        self.assertIn(f"lantern_worker_answer_decision dispatch_id={dispatch_id} "
                      f"decision_id={decision_id} answer=", text)

    @staticmethod
    def _notices(adapter):
        """The decision announcements among the sends.

        An accepted dispatch also owes its conversation one acceptance receipt, swept after the
        decision notices; this class is about the notices, so the receipt is counted apart.
        """
        return [(chat_id, text) for chat_id, text in adapter.sent if "requested a decision" in text]

    async def test_a_paused_dispatch_is_announced_with_no_subscription_at_all(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = self._bind_registry(Path(tmp) / "dispatch.sqlite3")
            dispatch_id = self._dispatch(registry)
            self._pause(registry, dispatch_id)
            adapter = _SubAdapter()
            notifier = notify.MercuryNotifier(interval=0.01, startup_delay=0)

            await notifier.reconcile(_SubRunner(adapter))

            notices = self._notices(adapter)
            self.assertEqual(len(notices), 1)
            chat_id, text = notices[0]
            self.assertEqual(chat_id, "chan-1")
            self.assert_actionable(text, dispatch_id, DECISION, MULTILINE_QUESTION)
            # The dispatch was admitted, so the same sweep owes its one acceptance receipt too.
            self.assertEqual(len(adapter.sent), 2)

            # A second sweep re-reads the same live pause but the decision's claim is spent, and
            # the receipt is announced, so neither is posted twice.
            await notifier.reconcile(_SubRunner(adapter))
            self.assertEqual(self._notices(adapter), notices)
            self.assertEqual(len(adapter.sent), 2)

    async def test_a_completion_only_subscription_still_gets_the_decision_notice(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = self._bind_registry(Path(tmp) / "dispatch.sqlite3")
            dispatch_id = self._dispatch(registry)
            asked = "tell me when the decision lands"
            proxy.lantern_worker_notify(dispatch_id, asked, [])
            adapter = _SubAdapter()
            notifier = notify.MercuryNotifier(interval=0.01, startup_delay=0)
            await notifier.bind_requests(_SubRunner(adapter), question=asked,
                                         thread_key="discord|chan-1||u-1", origin=ORIGIN,
                                         conversation_uid="uid-1")
            self._pause(registry, dispatch_id, requested=asked)

            await notifier.reconcile(_SubRunner(adapter))

            notices = self._notices(adapter)
            self.assertEqual(len(notices), 1)
            self.assertEqual(notices[0][0], "chan-1")
            self.assert_actionable(notices[0][1], dispatch_id, DECISION, MULTILINE_QUESTION)

    async def test_a_restarted_process_still_announces_once_and_never_twice(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dispatch.sqlite3"
            registry = self._bind_registry(path)
            dispatch_id = self._dispatch(registry)
            self._pause(registry, dispatch_id)
            adapter = _SubAdapter()
            await notify.MercuryNotifier(interval=0.01, startup_delay=0).reconcile(
                _SubRunner(adapter))
            self.assertEqual(len(self._notices(adapter)), 1)

            # A new host process opens the same durable state and sweeps the same live pause.
            restarted = self._bind_registry(path)
            self.assertEqual(restarted.get(dispatch_id)["decision_id"], DECISION)
            await notify.MercuryNotifier(interval=0.01, startup_delay=0).reconcile(
                _SubRunner(adapter))

            self.assertEqual(len(self._notices(adapter)), 1)

    async def test_the_mandatory_and_subscribed_paths_share_one_notice(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = self._bind_registry(Path(tmp) / "dispatch.sqlite3")
            dispatch_id = self._dispatch(registry)
            self._pause(registry, dispatch_id)
            host = _SubHost([_event(1, "checkpoint.decision_requested", turn=TURN,
                                    detail={"decisionId": DECISION,
                                            "question": MULTILINE_QUESTION})])
            worker = patch.object(proxy, "WORKER", host)
            worker.start()
            self.addCleanup(worker.stop)
            asked = "tell me when the decision lands"
            proxy.lantern_worker_notify(dispatch_id, asked, ["checkpoint.decision_requested"])
            adapter = _SubAdapter()
            notifier = notify.MercuryNotifier(interval=0.01, startup_delay=0)
            await notifier.bind_requests(_SubRunner(adapter), question=asked,
                                         thread_key="discord|chan-1||u-1", origin=ORIGIN)

            # One sweep runs the mandatory sweep first and then reads the same pause off the
            # subscription; the decision's own claim lets exactly one of them send.
            await notifier.reconcile(_SubRunner(adapter))
            notices = self._notices(adapter)
            self.assertEqual(len(notices), 1)
            self.assert_actionable(notices[0][1], dispatch_id, DECISION, MULTILINE_QUESTION)

            await notifier.reconcile(_SubRunner(adapter))
            self.assertEqual(self._notices(adapter), notices)

    async def test_each_pause_reaches_only_the_chat_that_dispatched_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = self._bind_registry(Path(tmp) / "dispatch.sqlite3")
            first = self._dispatch(registry)
            second = self._dispatch(registry)
            other_origin = dict(ORIGIN, chat_id="chan-2", user_id="u-2")
            self._pause(registry, first)
            self._pause(registry, second, decision_id=OTHER_DECISION,
                        question="Shall I touch the second workspace?", origin=other_origin,
                        thread_key="discord|chan-2||u-2", requested="tell me about the second")
            adapter = _SubAdapter()

            await notify.MercuryNotifier(interval=0.01, startup_delay=0).reconcile(
                _SubRunner(adapter))

            notices = self._notices(adapter)
            self.assertEqual(len(notices), 2)
            by_chat = dict(notices)
            self.assertEqual(set(by_chat), {"chan-1", "chan-2"})
            self.assert_actionable(by_chat["chan-1"], first, DECISION, MULTILINE_QUESTION)
            self.assert_actionable(by_chat["chan-2"], second, OTHER_DECISION,
                                   "Shall I touch the second workspace?")

    async def test_a_resolved_pause_is_never_announced(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = self._bind_registry(Path(tmp) / "dispatch.sqlite3")
            adapter = _SubAdapter()
            notifier = notify.MercuryNotifier(interval=0.01, startup_delay=0)
            for state in ("answered", "cancelled"):
                with self.subTest(state=state):
                    dispatch_id = self._dispatch(registry)
                    self._pause(registry, dispatch_id, state=state)
                    await notifier.reconcile(_SubRunner(adapter))
            # A resolved pause is never announced; each dispatch was still accepted, so its one
            # acceptance receipt stands regardless of how the pause ended.
            self.assertEqual(self._notices(adapter), [])
            self.assertEqual(len(adapter.sent), 2)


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
