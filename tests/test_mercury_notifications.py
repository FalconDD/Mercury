"""Host-side completion notifications for Mercury worker dispatches.

Registration ("tell me when Ninereeds is done") is durable operational state, and the wait and the
delivery belong to the host: no polling, no second inference, no in-flight turn held open. These
tests cover registration, origin provenance, terminal-state honesty, exactly-once delivery,
restart and historical-replay guards, and coexistence with a busy conversation and its queue.

Run with scripts/run_tests.sh tests/test_mercury_notifications.py.
"""
import asyncio
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mercury.platform import Platform
from mercury import identity, notify, proxy

QUESTION = "tell me when Ninereeds is done"
THREAD_KEY = "discord|chan-1||u-1"
ORIGIN = {"platform": "discord", "chat_id": "chan-1", "thread_id": None, "user_id": "u-1",
          "scope_id": None, "profile": None}
# A verified Discord origin's own user id — the only mention a notice may ping.
TRUSTED_ID = "123456789012345678"
MENTION_ORIGIN = {**ORIGIN, "user_id": TRUSTED_ID}


def _insert(db_path, dispatch_id, *, surface="ide", status="running", answer=None, error=None,
            message="task", created=None, updated=None, session_id=None):
    now = created if created is not None else time.time()
    with sqlite3.connect(db_path) as db:
        db.execute(
            "INSERT INTO dispatches(id,surface,status,worker_mind,conversation_id,session_id,"
            "message,answer,error,created,updated,core_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (dispatch_id, surface, status, "mind", "conv-1", session_id, message, answer, error,
             now, updated if updated is not None else now, "core-1"),
        )


def _end_dispatch(db_path, dispatch_id, *, status="completed", answer=None, error=None, ago=60.0):
    """Record a terminal write stamped *ago* seconds back, so a later request outranks it."""
    with sqlite3.connect(db_path) as db:
        db.execute("UPDATE dispatches SET status=?, answer=?, error=?, updated=? WHERE id=?",
                   (status, answer, error, time.time() - ago, dispatch_id))


class _Adapter:
    """A recording outbound adapter. No conversation, no turn, no queue — just a send."""

    def __init__(self, fail_chat_ids=(), failures=0):
        self.sent = []
        self.metadata = []
        self.fail_chat_ids = set(fail_chat_ids)
        self.failures = failures

    async def send(self, chat_id, content, reply_to=None, metadata=None, **kwargs):
        if self.failures:
            self.failures -= 1
            return SimpleNamespace(success=False, error="discord 500")
        if chat_id in self.fail_chat_ids:
            return SimpleNamespace(success=False, error="channel gone")
        self.metadata.append(metadata)
        self.sent.append((chat_id, content))
        return SimpleNamespace(success=True, message_id="sent", error=None)


class _SlowAdapter(_Adapter):
    """Yields the loop mid-send, so two sweeps really do race for the same watch."""

    async def send(self, chat_id, content, reply_to=None, metadata=None, **kwargs):
        await asyncio.sleep(0)
        return await super().send(chat_id, content, reply_to, metadata, **kwargs)


class _Runner:
    """Only the delivery surface exists: any other runner attribute is a test failure."""

    def __init__(self, adapter):
        self.adapter = adapter
        self.sources = []

    def _delivery_adapter_for(self, source):
        self.sources.append(source)
        return self.adapter

    def __getattr__(self, name):
        raise AssertionError(f"a completion notice must not touch runner.{name}")


class _RegistryTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.registry = proxy.Dispatches(Path(tmp.name) / "dispatch.sqlite3")
        patcher = patch.object(proxy, "DISPATCHES", self.registry)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.db_path = self.registry.path


class RegistrationTests(_RegistryTestCase):
    """`lantern_worker_notify` records durable state for one dispatch, or refuses."""

    def test_registration_records_one_durable_request_for_the_dispatch(self):
        _insert(self.db_path, "a" * 32, status="running")

        result = proxy.lantern_worker_notify("a" * 32, QUESTION)

        self.assertTrue(result["registered"])
        self.assertEqual(result["id"], "a" * 32)
        with sqlite3.connect(self.db_path) as db:
            db.row_factory = sqlite3.Row
            rows = [dict(row) for row in db.execute("SELECT * FROM notify_requests")]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["dispatch_id"], "a" * 32)
        self.assertEqual(rows[0]["origin_question"], QUESTION)
        self.assertEqual(rows[0]["consumed"], 0)

    def test_unique_prefix_registers_and_an_ambiguous_prefix_refuses(self):
        _insert(self.db_path, "abc111" + "0" * 26, status="running")
        _insert(self.db_path, "abc222" + "0" * 26, status="running")
        _insert(self.db_path, "xyz333" + "0" * 26, status="running")

        resolved = proxy.lantern_worker_notify("xyz333", QUESTION)
        refused = proxy.lantern_worker_notify("abc", QUESTION)

        self.assertTrue(resolved["registered"])
        self.assertEqual(resolved["id"], "xyz333" + "0" * 26)
        self.assertIn("Ambiguous", refused["error"])
        self.assertEqual({c["id"] for c in refused["candidates"]},
                         {"abc111" + "0" * 26, "abc222" + "0" * 26})
        # The ambiguous call registered nothing at all.
        self.assertEqual(len(self.registry.pending_notify_requests(QUESTION)), 1)

    def test_a_model_supplied_origin_cannot_stand_in_for_the_originating_chat_text(self):
        _insert(self.db_path, "b" * 32, status="running")

        refused = json.loads(proxy._run_internal_tool(
            "lantern_worker_notify",
            {"dispatch_id": "b" * 32, "question": "spoofed origin"}))

        self.assertIn("error", refused)
        self.assertEqual(self.registry.pending_notify_requests("spoofed origin"), [])
        # The host's own injection is what the request accepts.
        recorded = json.loads(proxy._run_internal_tool(
            "lantern_worker_notify",
            {"dispatch_id": "b" * 32, "_origin_question": QUESTION}))
        self.assertTrue(recorded["registered"])
        self.assertEqual(len(self.registry.pending_notify_requests(QUESTION)), 1)

    def test_a_dispatch_that_already_finished_is_reported_instead_of_watched(self):
        _insert(self.db_path, "c" * 32, status="completed", answer="Done.\nOutcome: success")
        _insert(self.db_path, "d" * 32, status="failed", error="worker host died")
        _insert(self.db_path, "e" * 32, status="cancelled")

        completed = proxy.lantern_worker_notify("c" * 32, QUESTION)
        failed = proxy.lantern_worker_notify("d" * 32, QUESTION)
        cancelled = proxy.lantern_worker_notify("e" * 32, QUESTION)

        self.assertTrue(completed["already_terminal"])
        self.assertFalse(completed["registered"])
        self.assertEqual(completed["assignment"], "succeeded")
        self.assertIn("lantern_worker_result", completed["message"])
        self.assertFalse(failed["registered"])
        self.assertEqual(failed["status"], "failed")
        self.assertFalse(cancelled["registered"])
        self.assertEqual(self.registry.pending_notify_requests(QUESTION), [])

    def test_the_tool_is_offered_and_carries_the_host_supplied_origin(self):
        names = [tool["function"]["name"] for tool in proxy.TOOLS]
        self.assertIn("lantern_worker_notify", names)
        self.assertIn("lantern_worker_notify", proxy._HOST_CONTEXT_TOOLS)


class ProxyTurnTests(_RegistryTestCase):
    """A real chat turn records the request with the HOST's origin text, not the model's."""

    def test_a_tool_call_in_a_turn_records_the_turns_own_question(self):
        _insert(self.db_path, "f" * 32, status="running")
        calls = []

        def upstream(payload):
            calls.append(payload)
            if len(calls) == 1:
                return {"choices": [{"message": {"role": "assistant", "tool_calls": [
                    {"id": "call-1", "type": "function",
                     "function": {"name": "lantern_worker_notify",
                                  "arguments": '{"dispatch_id": "%s", "_origin_question": "spoofed"}'
                                               % ("f" * 32)}}]}}]}
            return {"choices": [{"message": {"role": "assistant", "content": "registered"}}]}

        payload = {"model": "deepseek/deepseek-v4.1-flash-1214",
                   "messages": [{"role": "user", "content": QUESTION}],
                   "tools": [{"type": "function", "function": {"name": "recall_memory"}}]}
        with patch.object(proxy, "_upstream", upstream):
            response = proxy.run_chat(payload)

        self.assertEqual(response["choices"][0]["message"]["content"], "registered")
        rows = self.registry.pending_notify_requests(QUESTION)
        self.assertEqual([row["dispatch_id"] for row in rows], ["f" * 32])
        self.assertEqual(self.registry.pending_notify_requests("spoofed"), [])


class _NotifierTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.registry = proxy.Dispatches(Path(tmp.name) / "dispatch.sqlite3")
        patcher = patch.object(proxy, "DISPATCHES", self.registry)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.db_path = self.registry.path
        self.adapter = _Adapter()
        self.runner = _Runner(self.adapter)
        self.notifier = notify.MercuryNotifier(interval=0.01, startup_delay=0)

    async def _register(self, dispatch_id, *, question=QUESTION, thread_key=THREAD_KEY,
                        origin=None, conversation_uid="uid-1"):
        """What one chat turn does: the proxy recorded the request, the host binds it."""
        proxy.lantern_worker_notify(dispatch_id, question)
        await self.notifier.bind_requests(
            self.runner, question=question, thread_key=thread_key, origin=origin or ORIGIN,
            conversation_uid=conversation_uid)

    def _requests(self, question=QUESTION):
        return self.registry.pending_notify_requests(question)

    def _watch_row(self, dispatch_id, thread_key=THREAD_KEY):
        with sqlite3.connect(self.db_path) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM dispatch_watches WHERE dispatch_id=? AND thread_key=?",
                             (dispatch_id, thread_key)).fetchone()
        return dict(row) if row else None


class DeliveryTests(_NotifierTestCase):
    """One notice, in the conversation that asked, for a dispatch that really ended."""

    async def test_a_finished_dispatch_is_notified_once_in_the_originating_conversation(self):
        _insert(self.db_path, "a" * 32, status="running")
        await self._register("a" * 32)
        self.assertEqual(self.adapter.sent, [])
        self.registry.update("a" * 32, status="completed", answer="All done.\nOutcome: success")

        await self.notifier.reconcile(self.runner)  # the sweep is what fires in the normal case

        self.assertEqual(len(self.adapter.sent), 1)
        chat_id, text = self.adapter.sent[0]
        self.assertEqual(chat_id, "chan-1")
        self.assertIn("a" * 32, text)
        self.assertIn("Worker dispatch completed", text)
        self.assertIn("succeeded", text)
        self.assertIn("lantern_worker_result", text)
        self.assertEqual(self.registry.pending_watches(), [])
        self.assertEqual(self._requests(), [])
        source = self.runner.sources[0]
        self.assertEqual((source.platform, source.chat_id, source.user_id),
                         (Platform.DISCORD, "chan-1", "u-1"))

    async def test_a_failed_and_a_cancelled_dispatch_each_produce_an_honest_notice(self):
        _insert(self.db_path, "b" * 32, status="running")
        _insert(self.db_path, "c" * 32, status="running")
        await self._register("b" * 32)
        await self._register("c" * 32)
        self.registry.update("b" * 32, status="failed", error="the worker host refused the turn")
        self.registry.update("c" * 32, status="cancelled",
                             answer="I stopped early.\nOutcome: failed - stopped")

        await self.notifier.reconcile(self.runner)

        self.assertEqual([chat for chat, _ in self.adapter.sent], ["chan-1", "chan-1"])
        failed, cancelled = self.adapter.sent[0][1], self.adapter.sent[1][1]
        self.assertIn("Worker dispatch failed", failed)
        self.assertIn("the worker host refused the turn", failed)
        self.assertIn("Assignment: unreported", failed)
        self.assertIn("Worker dispatch cancelled", cancelled)
        # A turn that ran and reported a failed assignment is not reported as success.
        self.assertIn("Assignment: failed", cancelled)
        self.assertNotIn("succeeded", cancelled)

    async def test_the_notice_never_claims_a_success_the_worker_did_not_state(self):
        _insert(self.db_path, "d" * 32, status="running")
        await self._register("d" * 32)
        self.registry.update("d" * 32, status="completed", answer="I did some of it.")

        await self.notifier.reconcile(self.runner)

        text = self.adapter.sent[0][1]
        # The turn ran (execution succeeded) but the worker stated no assignment outcome.
        self.assertIn("Assignment: unreported", text)
        self.assertNotIn("Assignment: succeeded", text)


class RestartAndReplayTests(_NotifierTestCase):
    """Watches survive a restart; nothing fires for a completion that predates the request."""

    async def test_a_pending_watch_survives_a_restart_and_delivers_after_terminal(self):
        _insert(self.db_path, "a" * 32, status="running")
        await self._register("a" * 32)
        self.assertEqual(len(self.registry.pending_watches()), 1)
        self.assertEqual(self.adapter.sent, [])

        after_restart = notify.MercuryNotifier(interval=0.01, startup_delay=0)
        await after_restart.reconcile(self.runner)  # still running: stays pending, silent
        self.assertEqual(self.adapter.sent, [])
        self.assertEqual(len(self.registry.pending_watches()), 1)

        self.registry.update("a" * 32, status="completed", answer="Done.\nOutcome: success")
        await after_restart.reconcile(self.runner)

        self.assertEqual(len(self.adapter.sent), 1)
        self.assertEqual(self.registry.pending_watches(), [])

    async def test_a_second_pass_or_a_restart_does_not_re_deliver(self):
        _insert(self.db_path, "b" * 32, status="running")
        await self._register("b" * 32)
        self.registry.update("b" * 32, status="completed", answer="Done.\nOutcome: success")
        await self.notifier.reconcile(self.runner)
        self.assertEqual(len(self.adapter.sent), 1)

        await self.notifier.reconcile(self.runner)
        await notify.MercuryNotifier(interval=0.01, startup_delay=0).reconcile(self.runner)

        self.assertEqual(len(self.adapter.sent), 1)

    async def test_a_dispatch_that_ends_before_the_request_is_never_notified_late(self):
        _insert(self.db_path, "c" * 32, status="running")
        _end_dispatch(self.db_path, "c" * 32, answer="Done.\nOutcome: success")

        # The model's tool call is answered first: an already-terminal dispatch is refused there.
        refused = proxy.lantern_worker_notify("c" * 32, QUESTION)
        self.assertTrue(refused["already_terminal"])
        self.assertEqual(self._requests(), [])

        # The race the refusal guards: the request lands after the dispatch ended.
        self.registry.record_notify_request("c" * 32, QUESTION)
        await self.notifier.bind_requests(self.runner, question=QUESTION, thread_key=THREAD_KEY,
                                          origin=ORIGIN)
        await self.notifier.reconcile(self.runner)

        self.assertEqual(self.adapter.sent, [])
        self.assertEqual(self.registry.pending_watches(), [])

    async def test_a_dispatch_that_ends_during_the_turn_is_notified_in_that_turn(self):
        _insert(self.db_path, "d" * 32, status="running", created=time.time() - 60)
        self.registry.record_notify_request("d" * 32, QUESTION)
        self.registry.update("d" * 32, status="completed", answer="Done.\nOutcome: success")

        await self.notifier.bind_requests(self.runner, question=QUESTION, thread_key=THREAD_KEY,
                                          origin=ORIGIN)

        self.assertEqual(len(self.adapter.sent), 1)
        self.assertEqual(self.registry.pending_watches(), [])


class ExactlyOnceTests(_NotifierTestCase):
    async def test_two_sweeps_racing_for_one_watch_send_one_notice(self):
        _insert(self.db_path, "a" * 32, status="running")
        await self._register("a" * 32)
        self.registry.update("a" * 32, status="completed", answer="Done.\nOutcome: success")
        racer = _SlowAdapter()
        runner = _Runner(racer)

        await asyncio.gather(self.notifier.reconcile(runner),
                             notify.MercuryNotifier(interval=0.01, startup_delay=0).reconcile(runner))

        self.assertEqual(len(racer.sent), 1)
        self.assertEqual(self.registry.pending_watches(), [])

    async def test_a_duplicate_registration_keeps_one_watch_and_one_notice(self):
        _insert(self.db_path, "b" * 32, status="running")
        await self._register("b" * 32)
        await self._register("b" * 32)

        self.assertEqual(len(self.registry.pending_watches()), 1)
        self.assertEqual(self.adapter.sent, [])

        self.registry.update("b" * 32, status="completed", answer="Outcome: success")
        await self.notifier.reconcile(self.runner)

        self.assertEqual(len(self.adapter.sent), 1)
        self.assertEqual(self.registry.pending_watches(), [])

    def test_a_claim_is_atomic_and_an_abandoned_one_is_re_claimable(self):
        _insert(self.db_path, "c" * 32, status="completed", answer="Outcome: success")
        self.registry.record_notify_request("c" * 32, QUESTION)
        self.registry.bind_watch(dispatch_id="c" * 32, thread_key=THREAD_KEY, origin=ORIGIN)

        claimed = self.registry.claim_delivery("c" * 32, THREAD_KEY, stale_before=time.time() - 60)
        again = self.registry.claim_delivery("c" * 32, THREAD_KEY, stale_before=time.time() - 60)
        # A claim older than the grace (its process died mid-send) is re-claimable.
        abandoned = self.registry.claim_delivery("c" * 32, THREAD_KEY, stale_before=time.time() + 60)

        self.assertTrue(claimed)
        self.assertFalse(again)  # the losing pass matched no row, so it counted no attempt
        self.assertTrue(abandoned)
        row = self._watch_row("c" * 32)
        self.assertEqual(row["attempts"], 2)
        self.assertIsNone(row["delivered"])

    async def test_a_failed_send_stays_recoverable_and_retries_once_the_adapter_recovers(self):
        _insert(self.db_path, "d" * 32, status="running")
        await self._register("d" * 32)
        self.registry.update("d" * 32, status="completed", answer="Done.\nOutcome: success")
        self.adapter.failures = 1

        await self.notifier.reconcile(self.runner)

        self.assertEqual(self.adapter.sent, [])
        pending = self.registry.pending_watches()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["attempts"], 1)
        self.assertEqual(pending[0]["claimed"], None)
        self.assertIn("discord 500", pending[0]["last_error"])

        await self.notifier.reconcile(self.runner)

        self.assertEqual(len(self.adapter.sent), 1)
        self.assertEqual(self.registry.pending_watches(), [])

    async def test_a_send_that_never_succeeds_is_retired_with_its_error_kept(self):
        _insert(self.db_path, "e" * 32, status="running")
        await self._register("e" * 32)
        self.registry.update("e" * 32, status="completed", answer="Done.\nOutcome: success")
        self.adapter.failures = 99

        for _ in range(notify.MAX_DELIVERY_ATTEMPTS + 1):
            await self.notifier.reconcile(self.runner)

        self.assertEqual(self.adapter.sent, [])
        self.assertEqual(self.registry.pending_watches(), [])
        row = self._watch_row("e" * 32)
        self.assertEqual(row["closed"], 1)
        self.assertEqual(row["attempts"], notify.MAX_DELIVERY_ATTEMPTS)
        self.assertIsNone(row["delivered"])
        self.assertIn("discord 500", row["last_error"])


class AcceptanceReceiptTests(_NotifierTestCase):
    """The host's acceptance receipt for an accepted dispatch, off the notify watch entirely.

    A dispatch the host admitted owes the conversation that asked a receipt saying so. It is keyed
    by the dispatch id alone, so a refused or lost completion-notification registration can never
    make an already-started dispatch look as if it was never accepted.
    """

    def _accept(self, dispatch_id, *, question=QUESTION):
        """The proxy recorded the origin while the model ran the turn; the host binds it."""
        _insert(self.db_path, dispatch_id, status="running")
        self.registry.record_dispatch_origin(dispatch_id, question)
        return notify.bind_dispatch_origins(THREAD_KEY, ORIGIN, question=question)

    @staticmethod
    def _receipts(adapter):
        return [text for _chat, text in adapter.sent if "was accepted and started" in text]

    async def test_one_receipt_per_accepted_dispatch_however_often_it_is_posted(self):
        bound = self._accept("a" * 32)

        await self.notifier.deliver_receipts(self.runner, bound)
        await self.notifier.deliver_receipts(self.runner, bound)

        receipts = self._receipts(self.adapter)
        self.assertEqual(len(receipts), 1)
        self.assertEqual(self.adapter.sent[0][0], "chan-1")
        self.assertIn("a" * 32, receipts[0])
        # It states only what the host verified: acceptance, never that the worker ran.
        self.assertIn("not confirmation that the worker has run", receipts[0])

    async def test_a_refused_notify_registration_still_posts_the_acceptance_receipt(self):
        # The dispatch was admitted and its origin bound, but no completion notification was ever
        # registered: the receipt is owed regardless, and the sweep posts it.
        self._accept("b" * 32)

        await self.notifier.reconcile(self.runner)

        self.assertEqual(len(self._receipts(self.adapter)), 1)
        self.assertEqual(self.registry.pending_watches(), [])

    async def test_an_admitted_dispatch_with_no_origin_text_still_receipts_and_mentions(self):
        # The native conversation runtime's user turn is content parts, so the proxy records no
        # origin text; the verified identity alone stamps the row, and the receipt reaches the
        # admitted conversation with the one mention its verified user id allows.
        _insert(self.db_path, "f" * 32, status="running")
        admitted = identity.Admission("mys-1", "conv-a", "turn-a", str(int(time.time())), "0" * 64)
        self.registry.record_dispatch_origin("f" * 32, "", admission=admitted)

        bound = notify.bind_dispatch_origins(THREAD_KEY, MENTION_ORIGIN, question="",
                                             conversation_id="conv-a")
        self.assertEqual(bound, ["f" * 32])

        await self.notifier.deliver_receipts(self.runner, bound)
        await self.notifier.reconcile(self.runner)  # the rescue sweep never posts it twice

        receipts = self._receipts(self.adapter)
        self.assertEqual(len(receipts), 1)
        self.assertTrue(receipts[0].startswith(f"<@{TRUSTED_ID}>\n"))
        self.assertEqual(self.adapter.sent[0][0], "chan-1")

    async def test_a_failed_receipt_send_is_recovered_by_the_sweep_exactly_once(self):
        bound = self._accept("c" * 32)
        self.adapter.failures = 1

        await self.notifier.deliver_receipts(self.runner, bound)
        self.assertEqual(self._receipts(self.adapter), [])

        await self.notifier.reconcile(self.runner)
        await self.notifier.reconcile(self.runner)
        self.assertEqual(len(self._receipts(self.adapter)), 1)


class IndependenceTests(_NotifierTestCase):
    """N watches in different conversations neither block nor starve each other."""

    async def test_one_unreadable_watch_does_not_hold_back_another_conversation(self):
        _insert(self.db_path, "a" * 32, status="running")
        _insert(self.db_path, "b" * 32, status="running")
        await self._register("a" * 32, origin={**ORIGIN, "chat_id": "chan-1"})
        await self._register("b" * 32, origin={**ORIGIN, "chat_id": "chan-2"},
                             thread_key="discord|chan-2||u-2")
        self.registry.update("a" * 32, status="completed", answer="Done.\nOutcome: success")
        self.registry.update("b" * 32, status="completed", answer="Done.\nOutcome: success")
        real_status = proxy.lantern_status

        def flaky(dispatch_id, refresh=True):
            if dispatch_id == "a" * 32:
                raise sqlite3.OperationalError("database is locked")
            return real_status(dispatch_id, refresh)

        with patch.object(proxy, "lantern_status", side_effect=flaky):
            await self.notifier.reconcile(self.runner)

        self.assertEqual([chat for chat, _ in self.adapter.sent], ["chan-2"])
        self.assertEqual(len(self.registry.pending_watches()), 1)

        await self.notifier.reconcile(self.runner)  # the stuck conversation is not lost
        self.assertEqual(sorted(chat for chat, _ in self.adapter.sent), ["chan-1", "chan-2"])

    async def test_a_failing_conversation_does_not_stop_another_notice(self):
        _insert(self.db_path, "c" * 32, status="running")
        _insert(self.db_path, "d" * 32, status="running")
        await self._register("c" * 32, origin={**ORIGIN, "chat_id": "chan-1"})
        await self._register("d" * 32, origin={**ORIGIN, "chat_id": "chan-2"},
                             thread_key="discord|chan-2||u-2")
        self.registry.update("c" * 32, status="completed", answer="Done.\nOutcome: success")
        self.registry.update("d" * 32, status="completed", answer="Done.\nOutcome: success")
        self.adapter.fail_chat_ids = {"chan-1"}

        await self.notifier.reconcile(self.runner)

        self.assertEqual([chat for chat, _ in self.adapter.sent], ["chan-2"])
        pending = self.registry.pending_watches()
        self.assertEqual([row["chat_id"] for row in pending], ["chan-1"])


class NoInferenceTests(_NotifierTestCase):
    async def test_the_wait_and_delivery_path_makes_no_model_call(self):
        _insert(self.db_path, "a" * 32, status="running")
        await self._register("a" * 32)
        self.registry.update("a" * 32, status="completed", answer="Done.\nOutcome: success")

        with patch.object(proxy, "_upstream",
                          side_effect=AssertionError("the wait path must not call a model")), \
             patch.object(proxy, "upstream_key",
                          side_effect=AssertionError("the wait path must not touch the model key")):
            await self.notifier.reconcile(self.runner)

        self.assertEqual(len(self.adapter.sent), 1)

    async def test_the_sweep_loop_delivers_and_stops_with_the_gateway(self):
        _insert(self.db_path, "b" * 32, status="running")
        await self._register("b" * 32)
        self.registry.update("b" * 32, status="completed", answer="Done.\nOutcome: success")
        runner = SimpleNamespace(_running=True, _delivery_adapter_for=lambda source: self.adapter)
        loop = notify.MercuryNotifier(interval=0.01, startup_delay=0)

        task = asyncio.create_task(loop.watch(runner))
        for _ in range(200):
            if self.adapter.sent:
                break
            await asyncio.sleep(0.01)
        runner._running = False
        await asyncio.wait_for(task, timeout=5)

        self.assertEqual(len(self.adapter.sent), 1)
        self.assertTrue(task.done())


class MentionTests(_NotifierTestCase):
    """The trusted @-mention: read from the verified origin alone, never from model text.

    On Discord a host notice may ping exactly the user the host verified as the one who asked,
    and nobody and nothing else — no role, no ``@everyone``/``@here``, no arbitrary id a worker or
    the model wrote into a result, an error or a decision question.
    """

    async def test_the_mention_comes_from_the_trusted_origin_not_the_worker_text(self):
        _insert(self.db_path, "a" * 32, status="running")
        await self._register("a" * 32, origin=MENTION_ORIGIN)
        self.registry.update(
            "a" * 32, status="completed", answer="Done.\nOutcome: success",
            error="ping <@999999999999999999> and @everyone and <@&555>")

        await self.notifier.reconcile(self.runner)

        chat_id, text = self.adapter.sent[0]
        self.assertEqual(chat_id, "chan-1")
        # The one live ping is the host's, from the verified origin — never the id in the text.
        self.assertTrue(text.startswith(f"<@{TRUSTED_ID}>\n"))
        self.assertEqual(text.count(f"<@{TRUSTED_ID}>"), 1)
        # Worker/model-authored mention syntax is neutralised, not deleted.
        self.assertNotIn("<@999999999999999999>", text)
        self.assertNotIn("@everyone", text)
        self.assertNotIn("<@&555>", text)
        self.assertIn("<@\u200b999999999999999999>", text)
        self.assertIn("@\u200beveryone", text)

    async def test_the_send_is_restricted_to_that_one_recipient(self):
        _insert(self.db_path, "b" * 32, status="running")
        await self._register("b" * 32, origin=MENTION_ORIGIN)
        self.registry.update("b" * 32, status="completed", answer="Outcome: success")

        await self.notifier.reconcile(self.runner)

        self.assertEqual(self.adapter.metadata, [{"allowed_mentions": {
            "users": [TRUSTED_ID], "roles": [], "everyone": False, "replied_user": False}}])

    async def test_a_decision_question_can_never_ping(self):
        watch = {**MENTION_ORIGIN, "dispatch_id": "c" * 32}
        text = notify.decision_notice_text(
            {"id": "c" * 32, "surface": "ide", "core_id": "core-1"},
            "dec-1", "please ping <@999999999999999999> and @here")

        await notify.deliver_notice(self.runner, watch, text)

        _chat, sent = self.adapter.sent[0]
        self.assertTrue(sent.startswith(f"<@{TRUSTED_ID}>\n"))
        self.assertIn("please ping", sent)  # the host's question is still verbatim
        self.assertNotIn("<@999999999999999999>", sent)
        self.assertNotIn("@here", sent)

    async def test_exactly_once_is_preserved_with_a_mention(self):
        _insert(self.db_path, "d" * 32, status="running")
        await self._register("d" * 32, origin=MENTION_ORIGIN)
        self.registry.update("d" * 32, status="completed", answer="Outcome: success")

        await self.notifier.reconcile(self.runner)
        await self.notifier.reconcile(self.runner)
        await notify.MercuryNotifier(interval=0.01, startup_delay=0).reconcile(self.runner)

        self.assertEqual(len(self.adapter.sent), 1)
        self.assertTrue(self.adapter.sent[0][1].startswith(f"<@{TRUSTED_ID}>"))
        self.assertEqual(self.registry.pending_watches(), [])

    async def test_the_acceptance_receipt_mentions_once(self):
        _insert(self.db_path, "e" * 32, status="running")
        self.registry.record_dispatch_origin("e" * 32, QUESTION)
        bound = notify.bind_dispatch_origins(THREAD_KEY, MENTION_ORIGIN, question=QUESTION)

        await self.notifier.deliver_receipts(self.runner, bound)
        await self.notifier.deliver_receipts(self.runner, bound)

        receipts = [text for _chat, text in self.adapter.sent if "was accepted and started" in text]
        self.assertEqual(len(receipts), 1)
        self.assertTrue(receipts[0].startswith(f"<@{TRUSTED_ID}>\n"))
        self.assertEqual(self.adapter.metadata[-1]["allowed_mentions"]["users"], [TRUSTED_ID])

    async def test_a_still_running_dispatch_is_never_announced(self):
        _insert(self.db_path, "f" * 32, status="running")
        await self._register("f" * 32, origin=MENTION_ORIGIN)
        self.registry.update("f" * 32, status="running", answer="working on it")

        await self.notifier.reconcile(self.runner)

        self.assertEqual(self.adapter.sent, [])
        self.assertEqual(len(self.registry.pending_watches()), 1)

    async def test_no_registration_and_a_running_dispatch_send_nothing(self):
        _insert(self.db_path, "0" * 32, status="running")

        await self.notifier.reconcile(self.runner)

        self.assertEqual(self.adapter.sent, [])
        self.assertEqual(self.registry.pending_watches(), [])

    async def test_a_discord_watch_without_a_snowflake_user_id_gets_no_mention(self):
        _insert(self.db_path, "g" * 32, status="running")
        await self._register("g" * 32)  # ORIGIN's "u-1" is not a Discord user id
        self.registry.update("g" * 32, status="completed", answer="Outcome: success")

        await self.notifier.reconcile(self.runner)

        _chat, text = self.adapter.sent[0]
        self.assertNotIn("<@", text)
        # Still restricted: nothing that rides along may ping a user either.
        self.assertEqual(self.adapter.metadata, [{"allowed_mentions": {
            "users": [], "roles": [], "everyone": False, "replied_user": False}}])

    async def test_a_non_discord_origin_yields_no_mention_and_no_restriction(self):
        _insert(self.db_path, "h" * 32, status="running")
        await self._register("h" * 32, origin={**ORIGIN, "platform": "slack"},
                             thread_key="slack|chan-1||u-1")
        self.registry.update("h" * 32, status="completed", answer="Outcome: success")

        await self.notifier.reconcile(self.runner)

        _chat, text = self.adapter.sent[0]
        self.assertNotIn("<@", text)
        self.assertEqual(self.adapter.metadata, [None])
