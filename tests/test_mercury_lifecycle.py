"""Opt-in lifecycle-event subscriptions for Mercury worker dispatches.

A completion notice says only that a dispatch ended. A subscription names Control Room's closed
lifecycle kinds and makes the host read the dispatch's own continuation chain back, posting one
plain notice per recorded event — zero inference, off by default, and never a second model call.

Contract facts under test (dispatch 08e0883f): GET-only sequence read with an exclusive ``after``
cursor and an ISO ``since`` bound, a per-kind closed vocabulary, chain correlation through the
events' own turn ids, exactly-once delivery per event id, and a 404 that retires the subscription
without touching the completion watch.

Run with scripts/run_tests.sh tests/test_mercury_lifecycle.py.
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
from mercury.dispatch_events import LIFECYCLE_KINDS

QUESTION = "tell me when the worker is done"
THREAD_KEY = "discord|chan-1||u-1"
ORIGIN = {"platform": "discord", "chat_id": "chan-1", "thread_id": None, "user_id": "u-1",
          "scope_id": None, "profile": None}
CONVERSATION = "conv-1"
TURN = "turn-1"


def _iso(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat()


def _insert(db_path, dispatch_id, *, conversation_id=CONVERSATION, session_id=TURN,
            status="running", created=None, answer=None, error=None, surface="ide"):
    now = created if created is not None else time.time()
    with sqlite3.connect(db_path) as db:
        db.execute(
            "INSERT INTO dispatches(id,surface,status,worker_mind,conversation_id,session_id,"
            "message,answer,error,created,updated,core_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (dispatch_id, surface, status, "mind", conversation_id, session_id, "task", answer,
             error, now, now, "core-1"),
        )


def _event(event_id, kind, *, turn=TURN, pred=None, succ=None, state=None, detail=None,
           at=None, conversation=CONVERSATION):
    return {"id": event_id, "kind": kind, "state": state, "scope": "conversation",
            "conversationId": conversation, "turnId": turn, "predTurnId": pred,
            "succTurnId": succ, "at": _iso(at if at is not None else time.time()),
            "detail": detail or {}}


class _Host:
    """The worker host's one lifecycle route, filtered exactly as the contract says it is."""

    def __init__(self, events=(), fail_404=False):
        self.events = list(events)
        self.fail_404 = fail_404
        self.calls = []
        self.data_root = "worker-host"

    def lifecycle_events(self, mind_id, *, conversation=None, turn=None, after=None, since=None,
                         limit=None, order=None, timeout=30):
        self.calls.append({"mind_id": mind_id, "conversation": conversation, "after": after,
                           "since": since, "limit": limit, "order": order})
        if self.fail_404:
            raise proxy.ControlRoomError(404, "Control Room HTTP 404")
        rows = [dict(event) for event in self.events
                if event.get("conversationId") == conversation
                and int(event.get("id") or 0) > int(after or 0)
                and (since is None or str(event.get("at") or "") >= str(since))]
        rows.sort(key=lambda event: int(event["id"]), reverse=(order == "desc"))
        limit = int(limit or 100)
        page, more = rows[:limit], len(rows) > limit
        return {"scope": "conversation", "order": order or "asc", "count": len(page),
                "cursor": int(page[-1]["id"]) if page else int(after or 0),
                "more": more, "events": page}


class _Adapter:
    def __init__(self, failures=0):
        self.sent = []
        self.failures = failures

    async def send(self, chat_id, content, reply_to=None, metadata=None, **kwargs):
        if self.failures:
            self.failures -= 1
            return SimpleNamespace(success=False, error="discord 500")
        self.sent.append((chat_id, content))
        return SimpleNamespace(success=True, message_id="sent", error=None)


class _Runner:
    def __init__(self, adapter):
        self.adapter = adapter
        self.sources = []

    def _delivery_adapter_for(self, source):
        self.sources.append(source)
        return self.adapter

    def __getattr__(self, name):
        raise AssertionError(f"a lifecycle notice must not touch runner.{name}")


class _LifecycleTestCase(unittest.IsolatedAsyncioTestCase):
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
        self.host = _Host()
        host_patcher = patch.object(proxy, "WORKER", self.host)
        host_patcher.start()
        self.addCleanup(host_patcher.stop)

        def status(dispatch_id, refresh=True):
            record = self.registry.get(dispatch_id)
            return proxy._status_payload(record) if record else {"error": "no dispatch record"}

        status_patcher = patch.object(proxy, "lantern_status", status)
        status_patcher.start()
        self.addCleanup(status_patcher.stop)
        self.notifier = notify.MercuryNotifier(interval=0.01, startup_delay=0)

    async def _register(self, dispatch_id, events=None, question=QUESTION):
        result = proxy.lantern_worker_notify(dispatch_id, question, events)
        await self.notifier.bind_requests(self.runner, question=question, thread_key=THREAD_KEY,
                                          origin=ORIGIN, conversation_uid="uid-1")
        return result

    def _sub_row(self, dispatch_id):
        with sqlite3.connect(self.db_path) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM dispatch_event_subscriptions WHERE dispatch_id=?",
                             (dispatch_id,)).fetchone()
        return dict(row) if row else None

    def _texts(self):
        return [text for _, text in self.adapter.sent]


class ValidationTests(_LifecycleTestCase):
    def test_the_closed_vocabulary_accepts_known_kinds_and_refuses_unknown_ones(self):
        kinds, refusal = proxy.validate_lifecycle_kinds(
            ["steer.failed", "checkpoint.accepted", "checkpoint.accepted"])
        self.assertIsNone(refusal)
        self.assertEqual(kinds, ["checkpoint.accepted", "steer.failed"])

        kinds, refusal = proxy.validate_lifecycle_kinds(["checkpoint.accepted", "bogus.kind"])
        self.assertEqual(kinds, [])
        self.assertIn("bogus.kind", refusal["error"])
        for allowed in LIFECYCLE_KINDS:
            self.assertIn(allowed, refusal["error"])

        self.assertEqual(proxy.validate_lifecycle_kinds(None), ([], None))

    def test_the_tool_schema_offers_exactly_the_closed_event_kinds(self):
        tool = next(tool for tool in proxy.TOOLS
                    if tool["function"]["name"] == "lantern_worker_notify")
        events = tool["function"]["parameters"]["properties"]["events"]
        self.assertEqual(events["items"]["enum"], list(LIFECYCLE_KINDS))


class RegistrationTests(_LifecycleTestCase):
    async def test_opted_in_kinds_are_recorded_in_closed_order(self):
        _insert(self.db_path, "a" * 32)

        result = proxy.lantern_worker_notify(
            "a" * 32, QUESTION, ["steer.failed", "checkpoint.accepted", "checkpoint.accepted"])

        self.assertTrue(result["registered"])
        self.assertEqual(result["events"], ["checkpoint.accepted", "steer.failed"])
        request = self.registry.pending_notify_requests(QUESTION)[0]
        self.assertEqual(json.loads(request["kinds"]),
                         ["checkpoint.accepted", "steer.failed"])

    async def test_an_unknown_kind_refuses_the_whole_registration(self):
        _insert(self.db_path, "b" * 32)

        result = await self._register("b" * 32, ["checkpoint.accepted", "not.a.kind"])

        self.assertIn("error", result)
        self.assertIn("not.a.kind", result["error"])
        self.assertEqual(self.registry.pending_notify_requests(QUESTION), [])
        self.assertIsNone(self._sub_row("b" * 32))

    async def test_a_subscription_without_a_conversation_or_turn_is_refused(self):
        _insert(self.db_path, "c" * 32, conversation_id=None, session_id=None)
        _insert(self.db_path, "d" * 32, conversation_id=CONVERSATION, session_id=None)

        no_conversation = await self._register("c" * 32, ["checkpoint.accepted"])
        no_turn = await self._register("d" * 32, ["checkpoint.accepted"])

        self.assertFalse(no_conversation["registered"])
        self.assertIn("conversation", no_conversation["error"])
        self.assertFalse(no_turn["registered"])
        self.assertIn("turn", no_turn["error"])
        self.assertEqual(self.registry.pending_notify_requests(QUESTION), [])
        self.assertIsNone(self._sub_row("c" * 32))
        self.assertIsNone(self._sub_row("d" * 32))

    async def test_binding_seeds_the_chain_and_a_since_bound_at_dispatch_creation(self):
        created = time.time() - 100
        _insert(self.db_path, "e" * 32, created=created)

        await self._register("e" * 32, ["checkpoint.accepted"])

        row = self._sub_row("e" * 32)
        self.assertEqual(row["conversation_id"], CONVERSATION)
        self.assertEqual(json.loads(row["chain_turns"]), [TURN])
        self.assertEqual(row["cursor"], 0)
        self.assertEqual(row["closed"], 0)
        self.assertAlmostEqual(notify.parse_timestamp(row["since"]), created - 5.0, delta=1.0)

    async def test_completion_only_is_the_default_and_creates_no_subscription(self):
        _insert(self.db_path, "f" * 32)

        result = await self._register("f" * 32)

        self.assertTrue(result["registered"])
        self.assertNotIn("events", result)
        self.assertIsNone(self._sub_row("f" * 32))
        self.assertEqual(len(self.registry.pending_watches()), 1)

    def test_the_internal_tool_forwards_the_events_argument(self):
        _insert(self.db_path, "0" * 32)

        result = json.loads(proxy._run_internal_tool(
            "lantern_worker_notify",
            {"dispatch_id": "0" * 32, "_origin_question": QUESTION,
             "events": ["checkpoint.accepted"]}))

        self.assertTrue(result["registered"])
        self.assertEqual(result["events"], ["checkpoint.accepted"])


class SweepTests(_LifecycleTestCase):
    async def test_subscribed_events_are_delivered_once_in_sequence_order(self):
        _insert(self.db_path, "a" * 32, created=time.time() - 100)
        await self._register("a" * 32, ["checkpoint.accepted", "checkpoint.decision_requested"])
        self.host.events = [
            _event(3, "checkpoint.decision_requested"),
            _event(1, "checkpoint.accepted"),
            _event(2, "steer.accepted", detail={"pending": True}),
        ]

        await self.notifier.reconcile(self.runner)

        self.assertEqual(len(self.adapter.sent), 2)
        self.assertIn("checkpoint accepted", self._texts()[0])
        self.assertIn("requested a decision", self._texts()[1])
        self.assertEqual(self._sub_row("a" * 32)["cursor"], 3)
        call = self.host.calls[0]
        self.assertEqual((call["conversation"], call["after"], call["order"]),
                         (CONVERSATION, 0, "asc"))
        # The unsubscribed steer event was consumed without a notice.
        self.assertNotIn("steer", "\n".join(self._texts()))

    async def test_an_event_for_another_turn_in_the_same_conversation_is_excluded(self):
        _insert(self.db_path, "b" * 32, created=time.time() - 100)
        await self._register("b" * 32, ["checkpoint.accepted"])
        self.host.events = [
            _event(1, "checkpoint.accepted", turn="other-turn"),
            _event(2, "checkpoint.accepted"),
        ]

        await self.notifier.reconcile(self.runner)

        self.assertEqual(len(self.adapter.sent), 1)
        self.assertIn("b" * 32, self._texts()[0])
        self.assertEqual(self._sub_row("b" * 32)["cursor"], 2)

    async def test_registration_backfills_events_between_creation_and_the_request(self):
        created = time.time() - 100
        _insert(self.db_path, "c" * 32, created=created)
        self.host.events = [_event(1, "checkpoint.accepted", at=created + 10)]

        await self._register("c" * 32, ["checkpoint.accepted"])
        await self.notifier.reconcile(self.runner)

        self.assertEqual(len(self.adapter.sent), 1)
        self.assertLessEqual(str(self.host.calls[0]["since"]),
                             str(self.host.events[0]["at"]))

    async def test_an_event_older_than_the_since_bound_is_not_delivered(self):
        created = time.time() - 100
        _insert(self.db_path, "d" * 32, created=created)
        self.host.events = [_event(1, "checkpoint.accepted", at=created - 60)]

        await self._register("d" * 32, ["checkpoint.accepted"])
        await self.notifier.reconcile(self.runner)

        self.assertEqual(self.adapter.sent, [])
        self.assertEqual(self._sub_row("d" * 32)["cursor"], 0)

    async def test_a_replayed_event_id_is_not_delivered_twice(self):
        _insert(self.db_path, "e" * 32, created=time.time() - 100)
        await self._register("e" * 32, ["checkpoint.accepted"])
        self.host.events = [_event(1, "checkpoint.accepted")]
        await self.notifier.reconcile(self.runner)
        self.assertEqual(len(self.adapter.sent), 1)

        # A rewound cursor (a re-fetch or a crash before the cursor write) re-reads event 1.
        self.registry.advance_event_cursor("e" * 32, THREAD_KEY, 0)
        await self.notifier.reconcile(self.runner)

        self.assertEqual(len(self.adapter.sent), 1)

    async def test_a_restart_resumes_from_the_persisted_cursor(self):
        _insert(self.db_path, "f" * 32, created=time.time() - 100)
        await self._register("f" * 32, ["checkpoint.accepted"])
        self.host.events = [_event(1, "checkpoint.accepted")]
        await self.notifier.reconcile(self.runner)
        self.assertEqual(len(self.adapter.sent), 1)

        after_restart = notify.MercuryNotifier(interval=0.01, startup_delay=0)
        await after_restart.reconcile(self.runner)
        self.assertEqual(len(self.adapter.sent), 1)

        self.host.events.append(_event(2, "checkpoint.accepted"))
        await after_restart.reconcile(self.runner)

        self.assertEqual(len(self.adapter.sent), 2)
        self.assertEqual(self.host.calls[-1]["after"], 1)

    async def test_a_continuation_successor_joins_the_chain(self):
        _insert(self.db_path, "1" * 32, created=time.time() - 100)
        await self._register("1" * 32, ["continuation.started", "checkpoint.accepted"])
        self.host.events = [
            _event(1, "continuation.started", turn=TURN, succ="turn-2",
                   detail={"owner": "checkpoint"}),
            # turn-2 is not in the seeded chain; only the successor link above put it there.
            _event(2, "checkpoint.accepted", turn="turn-2", pred=TURN),
        ]

        await self.notifier.reconcile(self.runner)

        self.assertEqual(len(self.adapter.sent), 2)
        self.assertIn("owner: checkpoint", self._texts()[0])
        self.assertEqual(json.loads(self._sub_row("1" * 32)["chain_turns"]),
                         [TURN, "turn-2"])


class SteerWordingTests(_LifecycleTestCase):
    async def test_steer_events_report_their_state_and_a_real_correlation(self):
        _insert(self.db_path, "a" * 32, created=time.time() - 100)
        recorded = time.time() - 30
        self.registry.update("a" * 32, steer_state="accepted", steer_delivery="unconfirmed",
                             steer_turn_id=TURN, steer_at=recorded)
        await self._register("a" * 32, ["steer.accepted", "steer.delivered", "steer.failed"])
        self.host.events = [
            _event(1, "steer.accepted", turn=TURN, state="accepted",
                   detail={"pending": True}, at=recorded),
            _event(2, "steer.delivered", turn=TURN, state="injected", at=recorded + 1),
            _event(3, "steer.failed", turn=TURN, state="rejected", at=recorded + 2),
        ]

        await self.notifier.reconcile(self.runner)

        texts = self._texts()
        self.assertEqual(len(texts), 3)
        self.assertIn("steer accepted", texts[0])
        self.assertIn("pending: True", texts[0])
        self.assertIn("delivered (state: injected)", texts[1])
        self.assertIn("failed (state: rejected)", texts[2])
        for text in texts:
            self.assertIn("correlates with the steer Mercury recorded", text)
            self.assertNotIn("your steer was delivered", text.lower())

    async def test_a_steer_event_that_does_not_line_up_is_never_claimed_as_yours(self):
        _insert(self.db_path, "b" * 32, created=time.time() - 100)
        self.registry.update("b" * 32, steer_state="accepted", steer_turn_id="turn-9",
                             steer_at=time.time() - 3000)
        await self._register("b" * 32, ["steer.delivered"])
        self.host.events = [_event(1, "steer.delivered", turn=TURN, state="injected")]

        await self.notifier.reconcile(self.runner)

        text = self._texts()[0]
        self.assertIn("cannot be correlated", text)
        self.assertIn("not claimed as your steer", text)


class UnsupportedHostTests(_LifecycleTestCase):
    async def test_a_404_posts_one_notice_closes_the_subscription_and_keeps_the_watch(self):
        _insert(self.db_path, "a" * 32, created=time.time() - 100)
        self.host.fail_404 = True

        await self._register("a" * 32, ["checkpoint.accepted"])
        await self.notifier.reconcile(self.runner)

        self.assertEqual(len(self.adapter.sent), 1)
        self.assertIn("unavailable", self._texts()[0])
        self.assertIn("completion notification", self._texts()[0])
        self.assertEqual(self.registry.pending_event_subscriptions(), [])
        self.assertEqual(len(self.registry.pending_watches()), 1)
        self.assertFalse(self.registry.host_lifecycle_capability("worker-host")[0])

        await self.notifier.reconcile(self.runner)
        self.assertEqual(len(self.adapter.sent), 1)

    async def test_a_failed_send_releases_the_claim_and_retries_the_event(self):
        _insert(self.db_path, "b" * 32, created=time.time() - 100)
        await self._register("b" * 32, ["checkpoint.accepted"])
        self.host.events = [_event(1, "checkpoint.accepted")]
        self.adapter.failures = 1

        await self.notifier.reconcile(self.runner)

        self.assertEqual(self.adapter.sent, [])
        self.assertEqual(self._sub_row("b" * 32)["cursor"], 0)
        self.assertEqual(self._sub_row("b" * 32)["attempts"], 1)

        await self.notifier.reconcile(self.runner)

        self.assertEqual(len(self.adapter.sent), 1)
        self.assertEqual(self._sub_row("b" * 32)["cursor"], 1)
