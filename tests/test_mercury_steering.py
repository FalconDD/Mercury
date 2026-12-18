"""Steering an active Mercury dispatch: its original id, its live turn, and nothing new.

A steer is not a dispatch. The caller names the assignment it already started — the same id
Control Room keeps across a rollover — and Mercury follows Control Room's continuation chain to
the turn running now and posts there. No dispatch, conversation or worker turn is created, and no
obstacle is worked around: a finished chain, an unknown or ambiguous id, an unreachable host, a
chain that cannot be read to its end, a successor that is armed but not yet started, a workspace
Control Room no longer grants and a runtime without mid-turn steering are each refused with their
own reason. No other dispatch, turn, conversation or workspace is ever substituted.

Acceptance and delivery are separate facts. Control Room's steer route returns no delivery receipt
and exposes no live-input read, so an accepted steer is stored and reported as ``unconfirmed``
delivery and is never claimed to have landed in the live turn's input.

Run with scripts/run_tests.sh tests/test_mercury_steering.py (or
``python3 -m unittest tests.test_mercury_steering``).
"""
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from mercury import proxy
from mercury.control_room import ControlRoomError

GRANTED = [{"id": proxy.WORKER_WORKSPACE, "name": "mercury"}]
STEER = "Stop and run the linter before you continue."


def _insert(db_path, dispatch_id, *, surface="ide", status="running", session_id="t1",
            conversation_id="conv-1", workspace_id=None):
    """One dispatch row as the registry would have written it, under an id a test can choose."""
    now = time.time()
    with sqlite3.connect(db_path) as db:
        db.execute(
            "INSERT INTO dispatches(id,surface,status,worker_mind,conversation_id,session_id,"
            "message,created,updated,core_id,workspace_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (dispatch_id, surface, status, "mind", conversation_id, session_id, "task", now, now,
             "core-1", workspace_id))


def _handoff(turn_id, successor, *, state="started"):
    """A turn that finished with a checkpoint handoff to a successor Control Room started."""
    return {"id": turn_id, "state": "complete", "answer": "Checkpoint handoff.", "terminal": False,
            "continuation": {"state": state, "owner": "host", "sessionId": successor}}


def _running(turn_id):
    """The turn Control Room is running now: no successor, and the chain is not terminal."""
    return {"id": turn_id, "state": "running", "terminal": False, "continuation": None}


def _final(turn_id, *, state="complete", answer="Final.\nOutcome: success"):
    return {"id": turn_id, "state": state, "answer": answer, "terminal": True, "continuation": None}


class _SteerHost:
    """A worker Control Room serving a continuation chain, and recording every steer.

    ``turn`` answers Control Room's own turn rows; ``request`` serves the granted workspaces and
    the steer route and nothing else, so a test can prove which turn a steer reached and that no
    other route was touched. ``unreadable`` names turns whose read fails, ``unreachable`` fails
    every turn read, and ``workspace_failure`` fails the granted-workspace read.
    """

    def __init__(self, *, turns=None, workspaces=None, unreadable=(), unreachable=False,
                 workspace_failure=None, steer_response=None, steer_failure=None):
        self.turns = turns or {}
        self.workspaces = GRANTED if workspaces is None else workspaces
        self.unreadable = set(unreadable)
        self.unreachable = unreachable
        self.workspace_failure = workspace_failure
        self.steer_response = {"status": "accepted"} if steer_response is None else steer_response
        self.steer_failure = steer_failure
        self.reads = []
        self.steers = []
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
        if path.endswith("/steer"):
            self.steers.append((path, body))
            if self.steer_failure is not None:
                raise self.steer_failure
            return dict(self.steer_response)
        raise AssertionError(f"unexpected worker request {method} {path}")

    def steer_path(self, turn_id):
        return f"/api/mycelia/{proxy.WORKER_MIND}/native/{turn_id}/steer"


class _SteeringCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.registry = proxy.Dispatches(Path(tmp.name) / "dispatch.sqlite3")
        self.host = _SteerHost()
        # ``SURFACES`` is a module-global built from the real ``WORKER``, so it is replaced as
        # well: the granted-workspace check must read the same host the steer posts to.
        for target, value in (("DISPATCHES", self.registry), ("WORKER", self.host),
                              ("SURFACES", proxy.Surfaces(self.host))):
            patcher = patch.object(proxy, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def dispatch(self, **fields):
        """A recorded IDE dispatch: one piece of work, whatever turns it takes."""
        dispatch_id = self.registry.create(surface="ide", message="task", conversation_id="conv-1",
                                          session_id="t1", core_id="core-1")
        if fields:
            self.registry.update(dispatch_id, **fields)
        return dispatch_id

    def chain(self, *turns):
        """The turns Control Room reports for the dispatch's conversation, keyed by id."""
        self.host.turns = {("conv-1", turn["id"]): turn for turn in turns}

    def started(self):
        """Every start request the host was sent — a steer must never send one."""
        return [path for _, path in self.host.paths if path.endswith("/start")]

    def assert_refused(self, result, *, needle):
        """A steer that never reached the host: refused, nothing attempted, nothing created."""
        self.assertEqual(result["steer_state"], "refused")
        self.assertEqual(result["delivery"], "not_attempted")
        self.assertFalse(result["delivery_confirmed"])
        self.assertTrue(result["refused"])
        self.assertIn(needle, result["message"])
        self.assertEqual(self.host.steers, [])
        self.assertEqual(self.started(), [])
        self.assertEqual(proxy.lantern_dispatches()["count"], 1)


class AcceptedSteerTests(_SteeringCase):
    """An accepted steer reaches the turn running now, and creates no dispatch, turn or message."""

    def test_a_steer_follows_the_chain_to_the_turn_running_now(self):
        dispatch_id = self.dispatch()
        self.chain(_handoff("t1", "t2"), _handoff("t2", "t3"), _running("t3"))

        result = proxy.lantern_steer(dispatch_id, STEER)

        self.assertEqual((result["steer_state"], result["delivery"]), ("accepted", "unconfirmed"))
        self.assertFalse(result["delivery_confirmed"])
        self.assertFalse(result["refused"])
        self.assertEqual(result["turn_id"], "t3")
        # Posted to the live turn's own steer route, with the steering text and nothing else.
        self.assertEqual(self.host.steers, [(self.host.steer_path("t3"), {"message": STEER})])
        # Control Room's own links were followed, turn by turn, to the turn running now.
        self.assertEqual(self.host.reads,
                         [("conv-1", "t1"), ("conv-1", "t2"), ("conv-1", "t3")])
        # One dispatch, one conversation, one turn: the steer created nothing.
        self.assertEqual(self.started(), [])
        self.assertEqual(proxy.lantern_dispatches()["count"], 1)
        stored = self.registry.get(dispatch_id)
        self.assertEqual(stored["session_id"], "t1")
        self.assertEqual(stored["current_turn_id"], "t3")
        self.assertEqual((stored["steer_state"], stored["steer_delivery"], stored["steer_turn_id"]),
                         ("accepted", "unconfirmed", "t3"))

    def test_an_accepted_steer_is_never_reported_as_delivered(self):
        dispatch_id = self.dispatch()
        self.chain(_running("t1"))
        self.host.steer_response = {"accepted": True}

        result = proxy.lantern_steer(dispatch_id, STEER)

        self.assertEqual(result["delivery"], "unconfirmed")
        self.assertFalse(result["delivery_confirmed"])
        self.assertEqual(result["delivery_note"], proxy.STEER_DELIVERY_NOTE)
        self.assertEqual(result["host"], {"accepted": True})
        # The status of the dispatch keeps the two facts apart and claims no delivery either.
        steer = proxy.lantern_status(dispatch_id, refresh=False)["steer"]
        self.assertEqual((steer["state"], steer["delivery"], steer["delivery_confirmed"]),
                         ("accepted", "unconfirmed", False))
        self.assertEqual(steer["turn_id"], "t1")
        self.assertIsNone(steer["reason"])
        self.assertTrue(steer["at_jst"])
        # A dispatch that was never steered reports no steering at all.
        never = self.dispatch()
        self.assertIsNone(proxy.lantern_status(never, refresh=False)["steer"])

    def test_a_legacy_host_is_steered_at_the_one_turn_mercury_is_following(self):
        dispatch_id = self.dispatch()
        self.chain({"id": "t1", "state": "running"})  # no continuation fields at all

        result = proxy.lantern_steer(dispatch_id, STEER)

        self.assertEqual((result["steer_state"], result["delivery"]), ("accepted", "unconfirmed"))
        self.assertEqual(result["turn_id"], "t1")
        self.assertEqual(self.host.steers, [(self.host.steer_path("t1"), {"message": STEER})])

    def test_the_tool_reaches_the_live_turn_from_an_id_prefix(self):
        dispatch_id = self.dispatch()
        self.chain(_handoff("t1", "t2"), _running("t2"))

        result = json.loads(proxy._run_internal_tool(
            "lantern_worker_steer", {"dispatch_id": dispatch_id[:8], "message": STEER}))

        self.assertEqual(result["id"], dispatch_id)
        self.assertEqual(result["steer_state"], "accepted")
        self.assertEqual(result["turn_id"], "t2")
        self.assertEqual(self.host.steers, [(self.host.steer_path("t2"), {"message": STEER})])


class RefusedSteerTests(_SteeringCase):
    """Every obstacle is refused with its own reason, and nothing is ever redirected."""

    def test_a_finished_chain_is_refused(self):
        dispatch_id = self.dispatch()
        self.chain(_final("t1"))

        result = proxy.lantern_steer(dispatch_id, STEER)

        self.assert_refused(result, needle="no live turn")
        stored = self.registry.get(dispatch_id)
        self.assertEqual((stored["steer_state"], stored["steer_delivery"]),
                         ("refused", "not_attempted"))
        self.assertIsNone(stored["steer_turn_id"])

    def test_a_turn_that_finished_with_no_running_successor_is_refused(self):
        dispatch_id = self.dispatch()
        self.chain({"id": "t1", "state": "complete", "answer": "Handoff.", "terminal": False,
                    "continuation": None})

        result = proxy.lantern_steer(dispatch_id, STEER)

        self.assert_refused(result, needle="no live turn")
        self.assertIn("finished in state 'complete'", result["message"])

    def test_a_successor_that_is_armed_but_not_started_is_refused(self):
        dispatch_id = self.dispatch()
        self.chain({"id": "t1", "state": "complete", "answer": "Checkpoint handoff.",
                    "terminal": True, "continuation": {"state": "pending", "owner": "host"}})

        result = proxy.lantern_steer(dispatch_id, STEER)

        self.assert_refused(result, needle="has not started")

    def test_a_dispatch_whose_whole_chain_resolved_is_refused_without_contact(self):
        dispatch_id = self.dispatch(status="completed", chain_terminal=1,
                                    answer="Done.\nOutcome: success")

        result = proxy.lantern_steer(dispatch_id, STEER)

        self.assert_refused(result, needle="already completed")
        self.assertEqual(self.host.reads, [])

    def test_a_dispatch_with_no_recorded_turn_is_refused(self):
        dispatch_id = self.registry.create(surface="ide", message="task", core_id="core-1")

        result = proxy.lantern_steer(dispatch_id, STEER)

        self.assert_refused(result, needle="no Control Room conversation or turn")
        self.assertEqual(self.host.reads, [])

    def test_a_turn_the_host_has_no_record_of_is_refused(self):
        dispatch_id = self.dispatch()
        self.chain()  # Control Room has not recorded a turn for the conversation yet

        result = proxy.lantern_steer(dispatch_id, STEER)

        self.assert_refused(result, needle="has no record of turn t1")

    def test_an_unknown_id_is_refused_without_contacting_the_host(self):
        result = proxy.lantern_steer("nope", STEER)

        self.assertIn("No dispatch matches", result["error"])
        self.assertEqual(result["steer_state"], "refused")
        self.assertEqual(result["delivery"], "not_attempted")
        self.assertTrue(result["refused"])
        self.assertEqual(self.host.reads, [])
        self.assertEqual(self.host.paths, [])

    def test_an_ambiguous_id_is_refused_without_choosing_a_dispatch(self):
        _insert(self.registry.path, "abc111" + "0" * 26)
        _insert(self.registry.path, "abc222" + "0" * 26)

        result = proxy.lantern_steer("abc", STEER)

        self.assertIn("Ambiguous", result["error"])
        self.assertEqual({row["id"] for row in result["candidates"]},
                         {"abc111" + "0" * 26, "abc222" + "0" * 26})
        self.assertNotIn("id", result)
        self.assertEqual(self.host.paths, [])

    def test_an_unreachable_host_is_refused(self):
        dispatch_id = self.dispatch()
        self.host.unreachable = True

        result = proxy.lantern_steer(dispatch_id, STEER)

        self.assert_refused(result, needle="could not be reached")
        self.assertEqual(self.host.reads, [("conv-1", "t1")])

    def test_a_chain_that_cannot_be_read_to_its_end_is_refused(self):
        dispatch_id = self.dispatch()
        self.chain(_handoff("t1", "t2"))
        self.host.unreadable = {"t2"}

        result = proxy.lantern_steer(dispatch_id, STEER)

        self.assert_refused(result, needle="could not be read to its end")
        self.assertEqual(self.host.reads, [("conv-1", "t1"), ("conv-1", "t2")])

    def test_a_workspace_control_room_no_longer_grants_is_refused(self):
        dispatch_id = self.dispatch(workspace_id="ws-gone", workspace_name="gone")
        self.chain(_running("t1"))

        result = proxy.lantern_steer(dispatch_id, STEER)

        self.assert_refused(result, needle="no longer grants")
        self.assertIn("no other workspace was substituted", result["message"])

    def test_an_unreadable_granted_workspace_list_refuses_rather_than_guessing(self):
        dispatch_id = self.dispatch()
        self.chain(_running("t1"))
        self.host.workspace_failure = ControlRoomError(503, "Control Room is unavailable: refused")

        result = proxy.lantern_steer(dispatch_id, STEER)

        self.assert_refused(result, needle="could not be read to authorise this steer")

    def test_the_workbench_card_route_has_no_turn_to_steer(self):
        dispatch_id = self.registry.create(surface="workbench", message="review",
                                          conversation_id="conv-1", core_id="core-1")

        result = proxy.lantern_steer(dispatch_id, STEER)

        self.assert_refused(result, needle="Workbench card route")
        self.assertEqual(self.host.reads, [])

    def test_an_empty_message_is_refused(self):
        dispatch_id = self.dispatch()

        result = proxy.lantern_steer(dispatch_id, "   ")

        self.assert_refused(result, needle="Enter the steering message")
        self.assertEqual(self.host.reads, [])

    def test_a_runtime_without_mid_turn_steering_is_unsupported_and_queues_nothing(self):
        dispatch_id = self.dispatch()
        self.chain(_running("t1"))
        self.host.steer_failure = ControlRoomError(
            400, "This runtime does not support mid-turn steering")

        result = proxy.lantern_steer(dispatch_id, STEER)

        # Not a refusal of a steering request by a live turn: the runtime offers no such input.
        self.assertEqual(result["steer_state"], "unsupported")
        self.assertEqual(result["delivery"], "not_attempted")
        self.assertFalse(result["delivery_confirmed"])
        self.assertEqual(result["turn_id"], "t1")
        self.assertIn("does not offer mid-turn steering", result["message"])
        self.assertIn("Nothing was queued", result["message"])
        self.assertEqual(self.host.steers, [(self.host.steer_path("t1"), {"message": STEER})])
        # Nothing was queued as a substitute turn, and no dispatch was created.
        self.assertEqual(self.started(), [])
        self.assertEqual(proxy.lantern_dispatches()["count"], 1)
        stored = self.registry.get(dispatch_id)
        self.assertEqual((stored["steer_state"], stored["steer_delivery"]),
                         ("unsupported", "not_attempted"))

    def test_a_steer_the_live_turn_refuses_is_reported_as_refused(self):
        dispatch_id = self.dispatch()
        self.chain(_running("t1"))
        self.host.steer_failure = ControlRoomError(409, "The turn already finished.")

        result = proxy.lantern_steer(dispatch_id, STEER)

        self.assertEqual(result["steer_state"], "refused")
        self.assertEqual(result["delivery"], "not_attempted")
        self.assertIn("Control Room refused the steer", result["message"])
        self.assertIn("nothing was redirected", result["message"])
        self.assertEqual(proxy.lantern_dispatches()["count"], 1)


if __name__ == "__main__":
    unittest.main()
