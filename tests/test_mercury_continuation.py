"""Mercury's side of Control Room's checkpoint continuation contract.

Control Room may run several inference turns for one IDE dispatch. Mercury follows that chain
through the turns' own ``terminal`` flag and ``continuation.sessionId`` — never through a stage
event and never through a state name — so the dispatch id survives the whole chain, only the last
turn's report is stored, the notice fires once at the chain's end, a chain that ended in a failed
continuation is a failure, and a cancellation reaches the turn that is still live. A Control Room
without the contract is read and driven exactly as before.

Run with scripts/run_tests.sh tests/test_mercury_continuation.py (or
``python3 -m unittest tests.test_mercury_continuation``).
"""
import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mercury import local_tasks, notify, proxy

QUESTION = "tell me when the worker is done"
THREAD_KEY = "discord|chan-1||u-1"
ORIGIN = {"platform": "discord", "chat_id": "chan-1", "thread_id": None, "user_id": "u-1",
          "scope_id": None, "profile": None}
CARD = {"id": "worker-card-1", "name": "Worker Core", "provider": "openai-compatible",
        "cli": "oh-my-pi", "model": "m"}


class _ChainHost:
    """A worker Control Room serving continuation chains and recording what Mercury asked.

    Only the endpoints Mercury may use exist; anything else is a test failure, so a test can prove
    which path a read or a cancel took.
    """

    def __init__(self, turns=None, start_response=None):
        self.turns = turns or {}
        self.start_response = start_response or {"sessionId": "t1", "turnId": "t1",
                                                "conversationId": "conv-1",
                                                "continuationOwner": "host"}
        self.reads = []
        self.starts = []
        self.cancels = []

    def turn(self, mind_id, conversation_id, turn_id, timeout=30):
        self.reads.append((conversation_id, turn_id))
        return self.turns.get((conversation_id, turn_id))

    def request(self, method, path, body=None, timeout=None):
        if path == "/api/workspaces":
            return {"workspaces": [{"id": proxy.WORKER_WORKSPACE, "name": "mercury"}]}
        if path == "/api/ide-runtimes":
            return {"runtimes": [{"id": "oh-my-pi", "name": "oh-my-pi", "available": True}]}
        if path.endswith("/native/start"):
            self.starts.append(body)
            return dict(self.start_response)
        if path.endswith("/cancel"):
            self.cancels.append(path)
            return {"status": "cancelled", "stopped": ["t2"],
                    "continuation": {"state": "failed", "owner": "host",
                                     "message": "Continuation cancelled."}}
        raise AssertionError(f"unexpected worker request {method} {path}")


def _chain(*turns):
    """Turn rows keyed by id, as Control Room's own conversation read reports them."""
    return {("conv-1", turn["id"]): turn for turn in turns}


class _RegistryCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.registry = proxy.Dispatches(Path(tmp.name) / "dispatch.sqlite3")
        registry = patch.object(proxy, "DISPATCHES", self.registry)
        registry.start()
        self.addCleanup(registry.stop)
        self.host = _ChainHost()
        worker = patch.object(proxy, "WORKER", self.host)
        worker.start()
        self.addCleanup(worker.stop)
        self.host_key = f"{proxy.WORKER_ROOT}:{proxy.WORKER_PORT}"

    def contract_host(self):
        """Record the worker Control Room as one that carries the continuation contract."""
        self.registry.set_host_capability(self.host_key, True)

    def dispatch(self, **fields):
        """A recorded IDE dispatch: one piece of work, whatever turns it takes."""
        dispatch_id = self.registry.create(surface="ide", message="task", conversation_id="conv-1",
                                          session_id="t1", core_id="core-1")
        if fields:
            self.registry.update(dispatch_id, **fields)
        return dispatch_id


class ChainFollowingTests(_RegistryCase):
    """One dispatch, however many turns Control Room ran for it."""

    def test_the_whole_chain_is_followed_and_only_the_final_report_is_stored(self):
        self.contract_host()
        dispatch_id = self.dispatch()
        self.host.turns = _chain(
            {"id": "t1", "state": "complete", "answer": "Checkpoint handoff: the parser is half done.",
             "terminal": False,
             "continuation": {"state": "started", "owner": "host", "sessionId": "t2", "message": None}},
            {"id": "t2", "state": "complete", "answer": "Second checkpoint handoff, still mid-edit.",
             "terminal": False,
             "continuation": {"state": "started", "owner": "host", "sessionId": "t3", "message": None}},
            {"id": "t3", "state": "complete", "answer": "The parser is rewritten.\nOutcome: success",
             "terminal": True, "continuation": None},
        )

        status = proxy.lantern_status(dispatch_id)

        self.assertEqual(status["status"], "completed")
        self.assertEqual(status["answer"], "The parser is rewritten.\nOutcome: success")
        self.assertEqual(status["current_turn_id"], "t3")
        self.assertTrue(status["chain_terminal"])
        self.assertEqual(status["continuation"]["owner"], "host")
        # The chain is chased through Control Room's own links, turn by turn.
        self.assertEqual(self.host.reads, [("conv-1", "t1"), ("conv-1", "t2"), ("conv-1", "t3")])
        # One dispatch: successor turns are attributes of it, never dispatches of their own.
        self.assertEqual(proxy.lantern_dispatches()["count"], 1)
        stored = self.registry.get(dispatch_id)
        self.assertEqual(stored["session_id"], "t1")
        self.assertEqual(stored["answer"], "The parser is rewritten.\nOutcome: success")
        self.assertNotIn("handoff", stored["answer"].lower())

    def test_an_unresolved_chain_is_never_settled_on_an_intermediate_turn(self):
        self.contract_host()
        dispatch_id = self.dispatch()
        self.host.turns = _chain(
            {"id": "t1", "state": "complete", "answer": "First turn's checkpoint handoff.",
             "terminal": False,
             "continuation": {"state": "started", "owner": "host", "sessionId": "t2"}},
            {"id": "t2", "state": "running", "answer": "", "terminal": False, "continuation": None},
        )

        status = proxy.lantern_status(dispatch_id)

        self.assertEqual(status["status"], "running")
        self.assertFalse(status["chain_terminal"])
        self.assertNotIn("answer", status)
        self.assertEqual(status["current_turn_id"], "t2")
        self.assertIn("not resolved yet", status["refresh_note"])
        self.assertIsNone(self.registry.get(dispatch_id)["answer"])
        # The next read resumes at the turn it reached instead of re-reading the whole chain.
        again = proxy.lantern_status(dispatch_id)
        self.assertEqual(self.host.reads, [("conv-1", "t1"), ("conv-1", "t2"), ("conv-1", "t2")])
        self.assertEqual(again["status"], "running")

    def test_a_chain_that_cannot_be_read_to_its_end_is_not_settled(self):
        self.contract_host()
        dispatch_id = self.dispatch()
        self.host.turns = _chain(
            {"id": "t1", "state": "complete", "answer": "Handoff.", "terminal": False,
             "continuation": {"state": "started", "owner": "host", "sessionId": "t2"}},
        )

        status = proxy.lantern_status(dispatch_id)

        self.assertEqual(status["status"], "running")
        self.assertNotIn("answer", status)
        self.assertIn("could not be read to its end", status["refresh_note"])

    def test_a_settled_chain_is_read_from_the_turn_it_reached(self):
        self.contract_host()
        dispatch_id = self.dispatch()
        self.host.turns = _chain(
            {"id": "t1", "state": "complete", "answer": "Handoff.", "terminal": False,
             "continuation": {"state": "started", "owner": "host", "sessionId": "t2"}},
            {"id": "t2", "state": "complete", "answer": "Final.\nOutcome: success",
             "terminal": True, "continuation": None},
        )
        # The chain walk itself is what settles the dispatch, in one read per turn.
        proxy.lantern_status(dispatch_id)
        self.assertEqual(self.host.reads, [("conv-1", "t1"), ("conv-1", "t2")])

        # Later reads resume at the turn the chain reached instead of re-walking it.
        status = proxy.lantern_status(dispatch_id)
        self.assertEqual(self.host.reads[-1], ("conv-1", "t2"))
        self.assertEqual(len(self.host.reads), 3)
        self.assertEqual(status["status"], "completed")
        self.assertEqual(status["answer"], "Final.\nOutcome: success")


class ChainOutcomeTests(_RegistryCase):
    """The chain's ending decides the dispatch, whatever the turn before it did."""

    def test_a_failed_continuation_is_the_dispatch_outcome(self):
        self.contract_host()
        dispatch_id = self.dispatch()
        self.host.turns = _chain(
            {"id": "t1", "state": "complete", "answer": "Checkpoint handoff: continue from here.",
             "terminal": True,
             "continuation": {"state": "failed", "owner": "host",
                              "message": "The host restarted before the continuation started."}},
        )

        status = proxy.lantern_status(dispatch_id)

        self.assertEqual(status["status"], "failed")
        self.assertEqual(status["error"], "The host restarted before the continuation started.")
        self.assertEqual(status["continuation"]["state"], "failed")
        # The handoff of the turn that succeeded is not the report of the work.
        self.assertNotIn("answer", status)
        self.assertFalse(status["result_available"])
        self.assertEqual(self.registry.get(dispatch_id)["answer"], "")

    def test_a_cancelled_continuation_is_a_failure_not_a_success(self):
        self.contract_host()
        dispatch_id = self.dispatch()
        self.host.turns = _chain(
            {"id": "t1", "state": "complete", "answer": "Handoff.", "terminal": True,
             "continuation": {"state": "failed", "owner": "host",
                              "message": "Continuation cancelled."}},
        )

        status = proxy.lantern_status(dispatch_id)

        self.assertEqual(status["status"], "failed")
        self.assertEqual(status["error"], "Continuation cancelled.")

    def test_a_successor_stopped_by_a_cancel_is_reported_as_cancelled(self):
        self.contract_host()
        dispatch_id = self.dispatch()
        self.host.turns = _chain(
            {"id": "t1", "state": "complete", "answer": "Handoff.", "terminal": False,
             "continuation": {"state": "started", "owner": "host", "sessionId": "t2"}},
            {"id": "t2", "state": "canceled", "answer": "", "terminal": True,
             "continuation": {"state": "failed", "owner": "host",
                              "message": "Continuation cancelled."}},
        )

        status = proxy.lantern_status(dispatch_id)

        self.assertEqual(status["status"], "cancelled")
        self.assertEqual(status["error"], "Continuation cancelled.")


class _Adapter:
    """A recording outbound adapter: no conversation, no turn, just a send."""

    def __init__(self):
        self.sent = []

    async def send(self, chat_id, content, reply_to=None, metadata=None, **kwargs):
        self.sent.append((chat_id, content))
        return SimpleNamespace(success=True, message_id="sent", error=None)


class _Runner:
    def __init__(self, adapter):
        self.adapter = adapter
        self.sources = []

    def _delivery_adapter_for(self, source):
        self.sources.append(source)
        return self.adapter


def _origin(watch):
    """The originating conversation, rebuilt from the watch row without the gateway session model.

    The real translation (``notify._origin_source``) is the one thing here that reaches into the
    host's platform/session packages, and what these tests prove is *when* the notice fires and
    what it says — so it is patched out and the source fields asserted instead of re-tested.
    """
    return SimpleNamespace(platform=watch.get("platform"), chat_id=watch.get("chat_id"),
                           thread_id=watch.get("thread_id"), user_id=watch.get("user_id"))


class ChainNoticeTests(_RegistryCase):
    """The notice waits for the whole chain; the chain's own ending is what it reports."""

    def setUp(self):
        super().setUp()
        self.adapter = _Adapter()
        self.runner = _Runner(self.adapter)
        self.notifier = notify.MercuryNotifier(interval=0.01, startup_delay=0)
        origin = patch.object(notify, "_origin_source", _origin)
        origin.start()
        self.addCleanup(origin.stop)

    async def _register(self, dispatch_id):
        proxy.lantern_worker_notify(dispatch_id, QUESTION)
        await self.notifier.bind_requests(self.runner, question=QUESTION, thread_key=THREAD_KEY,
                                          origin=ORIGIN, conversation_uid="uid-1")

    async def _sweeps(self, count=3):
        for _ in range(count):
            await self.notifier.reconcile(self.runner)

    def test_the_notice_waits_for_the_chain_and_reports_the_last_turn(self):
        self.contract_host()
        dispatch_id = self.dispatch()
        self.host.turns = _chain(
            {"id": "t1", "state": "complete", "answer": "Handoff.", "terminal": False,
             "continuation": {"state": "started", "owner": "host", "sessionId": "t2"}},
            {"id": "t2", "state": "running", "terminal": False, "continuation": None},
        )

        async def until_the_successor_ends():
            await self._register(dispatch_id)
            # Three sweeps — the head turn is complete the whole time.
            await self._sweeps()
            self.assertEqual(self.adapter.sent, [])
            self.assertEqual(len(self.registry.pending_watches()), 1)
            self.host.turns[("conv-1", "t2")] = {
                "id": "t2", "state": "complete", "answer": "Final report.\nOutcome: success",
                "terminal": True, "continuation": None}
            await self.notifier.reconcile(self.runner)

        asyncio.run(until_the_successor_ends())

        self.assertEqual(len(self.adapter.sent), 1)
        chat_id, text = self.adapter.sent[0]
        self.assertEqual(chat_id, "chan-1")
        source = self.runner.sources[0]
        self.assertEqual((source.platform, source.chat_id, source.user_id),
                         ("discord", "chan-1", "u-1"))
        self.assertIn("Worker dispatch completed", text)
        self.assertIn("Assignment: succeeded", text)
        self.assertEqual(self.registry.pending_watches(), [])
        self.assertEqual(self.registry.get(dispatch_id)["answer"], "Final report.\nOutcome: success")

    def test_the_notice_reports_a_failed_continuation_as_a_failure(self):
        self.contract_host()
        dispatch_id = self.dispatch()
        self.host.turns = _chain(
            {"id": "t1", "state": "complete", "answer": "Handoff.", "terminal": True,
             "continuation": {"state": "failed", "owner": "host",
                              "message": "The host restarted before the continuation started."}},
        )

        async def run():
            await self._register(dispatch_id)
            await self.notifier.reconcile(self.runner)

        asyncio.run(run())

        self.assertEqual(len(self.adapter.sent), 1)
        text = self.adapter.sent[0][1]
        self.assertIn("Worker dispatch failed", text)
        self.assertNotIn("The host restarted before the continuation started.", text)
        self.assertNotIn("succeeded", text)


class CancellationTests(_RegistryCase):
    """A cancel addresses the chain, not only the turn that already finished."""

    def test_the_cancel_reaches_the_turn_that_is_still_live(self):
        self.contract_host()
        dispatch_id = self.dispatch()
        self.host.turns = _chain(
            {"id": "t1", "state": "complete", "answer": "Handoff.", "terminal": False,
             "continuation": {"state": "started", "owner": "host", "sessionId": "t2"}},
            {"id": "t2", "state": "running", "terminal": False, "continuation": None},
        )

        result = proxy.lantern_cancel(dispatch_id)

        self.assertEqual(result["status"], "cancelling")
        self.assertEqual(result["turn_id"], "t2")
        self.assertEqual(self.host.cancels,
                         [f"/api/mycelia/{proxy.WORKER_MIND}/native/t2/cancel"])
        self.assertEqual(result["worker"]["stopped"], ["t2"])
        self.assertEqual(self.registry.get(dispatch_id)["status"], "cancelling")
        # Control Room's own account of the chain is kept as this dispatch's continuation.
        self.assertEqual(self.registry.get(dispatch_id)["continuation_message"],
                         "Continuation cancelled.")

    def test_a_chain_that_already_resolved_is_not_cancelled_again(self):
        self.contract_host()
        dispatch_id = self.dispatch(status="completed", answer="Done.\nOutcome: success",
                                    chain_terminal=1, continuation_state="failed",
                                    continuation_message="Continuation cancelled.")

        result = proxy.lantern_cancel(dispatch_id)

        self.assertEqual(result["status"], "completed")
        self.assertEqual(self.host.cancels, [])
        self.assertIn("already resolved", result["message"])


class LegacyHostTests(_RegistryCase):
    """A Control Room without the continuation fields is read and driven exactly as before."""

    def test_a_start_never_asks_for_what_an_old_host_cannot_honour(self):
        self.dispatch()
        self.host.turns = _chain({"id": "t1", "state": "complete", "answer": "Done."})
        self.assertIs(proxy.continuation_capability(), False)

        with patch.object(proxy, "SURFACES", proxy.Surfaces(self.host)), \
             patch.object(proxy, "_resolve_worker_card", lambda core=None: CARD):
            started = proxy.lantern_start("Fix the parser", surface="ide",
                                          requires=["repository_edit"])

        self.assertEqual(self.host.starts[-1]["question"], self.registry.get(
            started["dispatch_id"])["message"])
        self.assertNotIn("rollover", self.host.starts[-1])
        self.assertNotIn("continuationOwner", self.host.starts[-1])

    def test_an_old_hosts_turn_is_read_one_turn_at_a_time(self):
        dispatch_id = self.dispatch()
        self.host.turns = _chain({"id": "t1", "state": "complete",
                                  "answer": "Done.\nOutcome: success"})

        status = proxy.lantern_status(dispatch_id)

        self.assertEqual(status["status"], "completed")
        self.assertEqual(status["answer"], "Done.\nOutcome: success")
        self.assertIsNone(status["continuation"])
        self.assertTrue(status["chain_terminal"])
        self.assertEqual(self.host.reads, [("conv-1", "t1")])

    def test_a_terminal_old_host_dispatch_cancels_nothing(self):
        dispatch_id = self.dispatch(status="completed", answer="Done.")
        self.host.turns = _chain({"id": "t1", "state": "complete", "answer": "Done."})

        result = proxy.lantern_cancel(dispatch_id)

        self.assertEqual(result["status"], "completed")
        self.assertEqual(self.host.cancels, [])

    def test_a_host_speaks_for_itself_from_its_own_start_response(self):
        # No evidence yet: the first dispatch is not told what the host may not know.
        self.assertIsNone(proxy.continuation_capability())
        with patch.object(proxy, "SURFACES", proxy.Surfaces(self.host)), \
             patch.object(proxy, "_resolve_worker_card", lambda core=None: CARD):
            proxy.lantern_start("First task", surface="ide", requires=["repository_edit"])
            self.assertNotIn("rollover", self.host.starts[-1])
            # A host that reports the owner in its response is one that carries the contract, so
            # the next dispatch asks for host-owned adaptive rollover.
            self.assertIs(proxy.continuation_capability(), True)
            proxy.lantern_start("Second task", surface="ide", requires=["repository_edit"])
        self.assertTrue(self.host.starts[-1]["rollover"])
        self.assertEqual(self.host.starts[-1]["continuationOwner"], proxy.HOST_OWNER)


class _PersonalHost:
    """The personal Control Room: records the starts Mercury asked it for."""

    def __init__(self, rollover_response=None, start_response=None, turn=None):
        self.rollover_response = rollover_response
        self.start_response = start_response or {"sessionId": "s-2", "turnId": "t2"}
        self.turn_response = turn
        self.requests = []
        self.turns = []

    def personal_ai(self, timeout=None):
        return {"id": "mind"}

    def request(self, method, path, body=None, timeout=None):
        self.requests.append((method, path, body))
        if path.endswith("/rollover"):
            return self.rollover_response
        if path.endswith("/start"):
            return self.start_response
        raise AssertionError(f"unexpected personal request {method} {path}")

    def turn(self, mind_id, conversation_id, turn_id, timeout=30):
        self.turns.append((conversation_id, turn_id))
        return self.turn_response

    def body(self, suffix):
        return [body for _, path, body in self.requests if path.endswith(suffix)][-1]


class LocalTaskOwnershipTests(_RegistryCase):
    """A Mercury-managed local task drives its own continuation, and says so."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = {"personal_root": "/tmp/personal", "personal_port": 8877,
                       "worker_root": "/tmp/worker", "worker_port": 8765,
                       "local_workspace_id": "mercury-local",
                       "local_workspace_path": "/tmp/mercury-local-workspace",
                       "state_db": str(Path(tmp.name) / "local.sqlite3")}
        self.client = _PersonalHost()
        self.service = local_tasks.MercuryTaskService(config=self.config, client=self.client,
                                                      cores=SimpleNamespace())
        self.task = self.service.store.create_task(
            thread_key=THREAD_KEY, objective="objective", agreed_scope="scope",
            completion_criteria="criteria", originating_conversation_id="chan-1",
            authorization_reference="reference", workspace_id="mercury-local",
            runtime_id="oh-my-pi", core_id="core-1")
        self.runner = SimpleNamespace(_delivery_adapter_for=lambda source: None)
        self.source = SimpleNamespace(chat_id="chan-1")

    def test_a_known_contract_host_is_told_mercury_owns_the_continuation(self):
        self.registry.set_host_capability(self.service._host_key(), True)

        body = self.service._native_start_body(self.task, "question")

        self.assertTrue(body["rollover"])
        self.assertEqual(body["continuationOwner"], "caller")

    def test_an_unknown_host_is_never_sent_an_owner_field(self):
        body = self.service._native_start_body(self.task, "question")

        self.assertTrue(body["rollover"])
        self.assertNotIn("continuationOwner", body)
        self.assertIsNone(self.service._host_continuation())

    def test_the_ripcord_resume_declares_the_owner_before_it_asks(self):
        self.service.store.update(self.task["task_id"], state="LOCAL_TASK_ACTIVE",
                                  checkpoint_turn_id="t1", checkpoint_state="checkpoint",
                                  task_conversation_id="conv-1")
        self.client.rollover_response = {"ready": True, "continuationOwner": "host",
                                        "continuation": {"state": "waiting", "owner": "host"}}
        task = self.service.store.get_task(self.task["task_id"])

        resumed = asyncio.run(self.service._maybe_rollover(self.runner, self.source, task))

        self.assertTrue(resumed)
        # The rollover request itself carries no ownership; it is not a start.
        self.assertNotIn("continuationOwner", self.client.body("/rollover"))
        resume = self.client.body("/start")
        self.assertEqual(resume["resumeFrom"], "t1")
        self.assertTrue(resume["rollover"])
        self.assertEqual(resume["continuationOwner"], "caller")

    def test_an_old_host_is_not_told_about_ownership_it_does_not_have(self):
        self.service.store.update(self.task["task_id"], state="LOCAL_TASK_ACTIVE",
                                  checkpoint_turn_id="t1", checkpoint_state="checkpoint",
                                  task_conversation_id="conv-1", turn_id="t1")
        self.client.rollover_response = {"ready": True}
        task = self.service.store.get_task(self.task["task_id"])

        resumed = asyncio.run(self.service._maybe_rollover(self.runner, self.source, task))

        self.assertTrue(resumed)
        resume = self.client.body("/start")
        self.assertNotIn("continuationOwner", resume)
        self.assertEqual(resume["resumeFrom"], "t1")
        # The one recorded turn was asked for, answered without the contract, and left no verdict.
        self.assertEqual(self.client.turns, [("conv-1", "t1")])
        self.assertIsNone(self.service._host_continuation())


if __name__ == "__main__":
    unittest.main()
