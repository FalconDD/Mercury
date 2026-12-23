"""Ordinary Mercury chat on Control Room's native ``conversation`` profile.

The contracts here are the ones the conversation runtime must keep to be a
drop-in replacement for the simple-chat path: a start that names its profile,
core, mind and recall; a grant the host must still confirm; one delivery per
answer however often the chain is read; and clean command routing.
"""
import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mercury import identity, proxy
from mercury.control_room import ControlRoomError
from mercury.conversation import (
    APPROVAL_ACTIONS, DELIVERY_CLAIM_GRACE_SECONDS, DELIVERY_MAX_ATTEMPTS, DETAIL_INLINE_LIMIT,
    HOST_OWNER, PROFILE, YOLO_WARNING_ACTIONS, ConversationService, ConversationStore)
from mercury.gateway import (CONVERSATION_RUNTIME_ENV, _thread_key,
                             handle_mercury_inbound)
from mercury.local_tasks import LocalStore
from mercury.proxy import Dispatches
from mercury.yolo import CONFIRMATION_WINDOW, operator_key

RECALL = "a" * 32
DECISION = "d" * 32
APPROVAL = "r" * 32
APPROVAL_TWO = "s" * 32


class FakeCores:
    def resolve_selected(self, scope, *, key=None):
        assert scope == "conversation"
        return {"id": "core-conv", "name": "Conversation Core"}


class FakeHost:
    """The personal Control Room: records starts and serves turns and grants."""

    def __init__(self):
        self.mind = {"id": "mind-1"}
        self.requests = []
        self.memory_calls = []
        self.memories = []
        self.start_response = {"sessionId": "t1", "turnId": "t1", "conversationId": "conv-1"}
        self.grants = {}
        self.turns = {}
        self.turn_reads = []
        self.events = []
        self.event_status = "watching"
        self.event_reads = []
        self.decisions = []
        self.decide_error = None
        self.decide_hook = None

    def personal_ai(self):
        return self.mind

    def native_events(self, mind_id, session_id, after=0, timeout=30):
        """The live turn's event page: ``after`` is the exclusive cursor and ``status`` the host's
        own page status (``approval`` exactly while it holds a native approval)."""
        self.event_reads.append((session_id, int(after)))
        events = [dict(item) for item in self.events if int(item.get("cursor") or 0) > int(after)]
        cursor = max([int(after)] + [int(item.get("cursor") or 0) for item in self.events])
        return {"events": events, "cursor": cursor, "status": self.event_status}

    def native_decide(self, mind_id, session_id, request_id, decision, *, approval=None, timeout=30):
        self.decisions.append((session_id, request_id, decision, approval))
        if self.decide_hook is not None:
            self.decide_hook()  # a test can settle the request as the decision lands
        if self.decide_error is not None:
            raise self.decide_error
        return {"status": "answered"}

    def worker_memory(self, mind_id, query="", *, limit=6):
        self.memory_calls.append((mind_id, query, limit))
        return {"memories": [{"id": memory} for memory in self.memories]}

    def turn(self, mind_id, conversation_id, turn_id, timeout=30):
        self.turn_reads.append((conversation_id, turn_id))
        return self.turns.get(turn_id)

    def request(self, method, path, body=None, timeout=None):
        self.requests.append((method, path, body))
        if path.endswith("/start"):
            return dict(self.start_response)
        if path.endswith("/grant"):
            conversation_id = path.split("/native/")[1].split("/")[0]
            if method == "GET":
                grant = self.grants.get(conversation_id)
                return {"grant": grant} if grant else {}
            if method == "POST":
                grant = {"workspaceId": body["workspaceId"], "mode": body["mode"],
                         "expiresAt": "2026-12-19T00:00:00Z"}
                self.grants[conversation_id] = grant
                return {"grant": grant}
            if method == "DELETE":
                self.grants.pop(conversation_id, None)
                return {"status": "revoked"}
        if path.endswith("/steer"):
            return {"status": "running"}
        if path.endswith("/cancel"):
            return {"status": "cancelling"}
        if path.endswith("/answer"):
            return {"conversationId": "conv-1", "sessionId": "t2", "turnId": "t2"}
        raise AssertionError(f"unexpected personal request {method} {path}")

    def paths(self, suffix):
        return [path for _method, path, _body in self.requests if path.endswith(suffix)]

    def last(self, suffix):
        return [row for row in self.requests if row[1].endswith(suffix)][-1]

    def body(self, suffix):
        return self.last(suffix)[2]


class Adapter:
    """A recording outbound adapter: no conversation, no turn, just a send."""

    def __init__(self):
        self.sent = []

    async def send(self, chat_id, content, reply_to=None, metadata=None, **kwargs):
        self.sent.append((chat_id, content, reply_to))
        return SimpleNamespace(success=True, message_id="sent", error=None)


class CardAdapter(Adapter):
    """An adapter that renders Mercury's operator cards, recording every card and text send."""

    def __init__(self, *, card_success=True):
        super().__init__()
        self.cards = []
        self.card_success = card_success

    def supports_conversation_approval_buttons(self):
        return True

    async def send_conversation_approval(self, chat_id, *, thread_key, text, actions,
                                         request_id=None, session_id=None, kind=None,
                                         detail=None, metadata=None):
        self.cards.append({"chat_id": chat_id, "thread_key": thread_key, "text": text,
                           "actions": tuple(actions), "request_id": request_id,
                           "session_id": session_id, "kind": kind, "detail": detail,
                           "metadata": metadata})
        return SimpleNamespace(success=self.card_success, message_id="card", error=None)


class Runner:
    def __init__(self, adapter):
        self.adapter = adapter

    def _delivery_adapter_for(self, source):
        return self.adapter


def source(chat_id="chan-1", user_id="u-1"):
    return SimpleNamespace(platform="discord", chat_id=chat_id, thread_id=None,
                           user_id=user_id, message_id="m-1")


def event(text, message_id="m-1"):
    return SimpleNamespace(text=text, media_urls=[], media_types=[], media_filenames=[],
                           message_id=message_id)


def conversation_service(config, host, cores=None):
    """A ConversationService over this test's own stores.

    Mercury's state lives per test: neither the turn store nor the per-card
    conversation map may reach a real Mercury home.
    """
    return ConversationService(
        config=config, client=host, cores=cores or FakeCores(),
        dispatches=proxy.Dispatches(Path(config["state_db"]).with_name("dispatches.sqlite3")))


def make_service(test, *, memories=(), start_response=None):
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    root = Path(tmp.name)
    config = {"state_db": str(root / "mercury.sqlite3"),
              "personal_root": str(root / "unused"), "personal_port": 8877}
    host = FakeHost()
    host.memories = list(memories)
    if start_response:
        host.start_response = dict(start_response)
    service = conversation_service(config, host)
    return service, host, config


class StartTurnTests(unittest.TestCase):
    def test_the_first_turn_names_its_profile_core_and_selected_recall(self):
        service, host, _ = make_service(self, memories=[RECALL, "b" * 32, "not-a-memory"])
        row = service.start_turn("thread", "hello", message_id="m-1")

        body = host.body("/native/start")
        self.assertEqual(body["profile"], PROFILE)
        self.assertEqual(body["presetId"], "core-conv")
        self.assertEqual(body["question"], "hello")
        self.assertTrue(body["rollover"])
        self.assertEqual(body["continuationOwner"], HOST_OWNER)
        self.assertIsNone(body["workspaceId"])
        self.assertNotIn("conversationId", body)
        self.assertEqual(body["recallIds"], [RECALL, "b" * 32])
        self.assertEqual(row["conversation_id"], "conv-1")
        self.assertEqual(row["session_id"], "t1")
        self.assertEqual(json.loads(row["recall_ids"]), [RECALL, "b" * 32])

    def test_a_later_turn_reuses_the_conversation_and_resends_the_same_recall(self):
        service, host, _ = make_service(self, memories=[RECALL])
        service.start_turn("thread", "first")
        service.start_turn("thread", "second")

        body = host.body("/native/start")
        self.assertEqual(body["conversationId"], "conv-1")
        self.assertEqual(body["recallIds"], [RECALL])
        self.assertEqual(len(host.memory_calls), 1)

    def test_a_grant_the_host_still_confirms_scopes_the_turn(self):
        service, host, _ = make_service(self)
        service.start_turn("thread", "first")
        service.store.update("thread", grant_workspace="ws-1", grant_mode="read")
        host.grants["conv-1"] = {"workspaceId": "ws-1", "mode": "read"}

        service.start_turn("thread", "second")

        self.assertEqual(host.body("/native/start")["workspaceId"], "ws-1")

    def test_a_revoked_grant_refuses_the_turn_without_a_null_workspace_fallback(self):
        service, host, _ = make_service(self)
        service.start_turn("thread", "first")
        service.store.update("thread", grant_workspace="ws-1", grant_mode="read")

        with self.assertRaises(ControlRoomError) as caught:
            service.start_turn("thread", "second")

        self.assertEqual(caught.exception.status, 403)
        self.assertIn("revoked", str(caught.exception))
        self.assertEqual(len(host.paths("/start")), 1)

    def test_a_grant_the_host_reports_under_another_workspace_is_refused(self):
        service, host, _ = make_service(self)
        service.start_turn("thread", "first")
        service.store.update("thread", grant_workspace="ws-1", grant_mode="read")
        host.grants["conv-1"] = {"workspaceId": "ws-other", "mode": "read"}

        with self.assertRaises(ControlRoomError) as caught:
            service.start_turn("thread", "second")

        self.assertEqual(caught.exception.status, 403)
        self.assertEqual(len(host.paths("/start")), 1)


class ChainDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_host_owned_chain_delivers_its_terminal_answer_once(self):
        service, host, _ = make_service(self)
        host.turns = {
            "t1": {"id": "t1", "terminal": False,
                   "continuation": {"state": "started", "owner": "host", "sessionId": "t2"}},
            "t2": {"id": "t2", "terminal": True, "answer": "Final answer."},
        }
        service.start_turn("thread", "question", message_id="m-1")
        adapter = Adapter()
        runner = Runner(adapter)

        self.assertTrue(await service.poll_once(runner, source(), "thread"))
        self.assertEqual(adapter.sent, [("chan-1", "Final answer.", "m-1")])
        self.assertTrue(await service.poll_once(runner, source(), "thread"))
        self.assertEqual(len(adapter.sent), 1)

        row = service.store.get("thread")
        self.assertEqual((row["state"], row["delivered"]), ("done", 1))
        self.assertEqual(row["session_id"], "t2")

    async def test_a_checkpoint_is_announced_once_and_waits_for_an_answer(self):
        service, host, _ = make_service(self)
        host.turns = {"t1": {"id": "t1", "terminal": False,
                             "pendingDecision": {"id": DECISION, "question": "Which way?"}}}
        service.start_turn("thread", "question", message_id="m-1")
        adapter = Adapter()
        runner = Runner(adapter)

        self.assertFalse(await service.poll_once(runner, source(), "thread"))
        self.assertFalse(await service.poll_once(runner, source(), "thread"))

        self.assertEqual(len(adapter.sent), 1)
        self.assertIn(DECISION, adapter.sent[0][1])
        self.assertIn("Which way?", adapter.sent[0][1])
        row = service.store.get("thread")
        self.assertEqual(row["state"], "awaiting_decision")
        self.assertEqual(row["decision_notified"], 1)

    async def test_an_answer_the_dead_process_never_delivered_is_resumed_once(self):
        service, host, config = make_service(self)
        host.turns = {"t1": {"id": "t1", "terminal": True, "answer": "Owed."}}
        service.start_turn("thread", "question")

        # No transport: the claim is restored so a later boot still delivers it.
        self.assertFalse(await service.poll_once(Runner(None), source(), "thread"))
        self.assertEqual(service.store.get("thread")["delivered"], 0)

        revived = conversation_service(config, host)
        self.assertEqual(revived.store.pending_thread_keys(), ["thread"])
        adapter = Adapter()
        self.assertTrue(await revived.poll_once(Runner(adapter), source(), "thread"))
        self.assertEqual([text for _c, text, _r in adapter.sent], ["Owed."])
        self.assertEqual(revived.store.pending_thread_keys(), [])

    async def test_recover_resumes_an_owed_answer_only_when_a_transport_exists(self):
        service, host, config = make_service(self)
        host.turns = {"t1": {"id": "t1", "terminal": True, "answer": "Owed."}}
        service.start_turn("thread", "question")
        await service.poll_once(Runner(None), source(), "thread")

        revived = conversation_service(config, host)
        ensured = []
        revived.ensure_watcher = lambda runner, src, key: ensured.append(key)
        await revived.recover(Runner(None), lambda key: source())
        self.assertEqual(ensured, [])
        await revived.recover(Runner(Adapter()), lambda key: source())
        self.assertEqual(ensured, ["thread"])

    async def test_a_second_message_behind_an_owed_answer_is_queued_then_started(self):
        service, host, _ = make_service(self)
        host.turns = {"t1": {"id": "t1", "terminal": True, "answer": "First."}}
        service.start_turn("thread", "first", message_id="m-1")
        service.ensure_watcher = lambda *args, **kwargs: None

        outcome = service.submit_turn("thread", "second", message_id="m-2")

        self.assertTrue(outcome["queued"])
        self.assertEqual(len(host.paths("/start")), 1)  # never overwrites the owed turn
        adapter = Adapter()
        runner = Runner(adapter)

        self.assertTrue(await service.poll_once(runner, source(), "thread"))
        self.assertEqual([text for _c, text, _r in adapter.sent], ["First."])

        host.start_response = {"sessionId": "t2", "turnId": "t2", "conversationId": "conv-1"}
        await service.drain_next(runner, source(), "thread")
        self.assertEqual(host.body("/native/start")["question"], "second")
        host.turns["t2"] = {"id": "t2", "terminal": True, "answer": "Second."}
        self.assertTrue(await service.poll_once(runner, source(), "thread"))
        self.assertEqual([text for _c, text, _r in adapter.sent], ["First.", "Second."])

    async def test_recovery_starts_a_queued_message_when_no_turn_is_owed(self):
        service, host, config = make_service(self)
        service.start_turn("thread", "first")
        service.store.update("thread", state="done", delivered=1)
        service.store.enqueue("thread", "second", message_id="m-2")

        revived = conversation_service(config, host)
        watched = []
        revived.ensure_watcher = lambda runner, src, key: watched.append(key)
        host.start_response = {"sessionId": "t9", "turnId": "t9", "conversationId": "conv-1"}

        await revived.recover(Runner(Adapter()), lambda key: source())

        self.assertEqual(host.body("/native/start")["question"], "second")
        self.assertEqual(watched, ["thread"])

    def test_a_settled_answer_can_never_be_claimed_twice(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = ConversationStore(Path(tmp.name) / "conversation.sqlite3")
        store.start("thread", conversation_id="conv-1", session_id="t1", turn_id="t1",
                    core_id="core-conv", question="q", recall_ids=[], message_id="m-1",
                    grant_workspace=None, grant_mode=None)

        self.assertTrue(store.claim_delivery("thread"))
        self.assertFalse(store.claim_delivery("thread"))


class NativeApprovalTests(unittest.IsolatedAsyncioTestCase):
    """Native approvals: surfaced the moment the host raises one, answered by their exact id."""

    def _raise(self, service, host, *, request_ids=(APPROVAL,), status="approval", events=None):
        """A live turn whose host event log holds native approvals."""
        host.events = list(events if events is not None else [
            {"type": "approval", "cursor": index + 1, "requestId": request_id,
             "kind": "shell", "detail": f"run {request_id}"}
            for index, request_id in enumerate(request_ids)])
        host.event_status = status
        host.turns = {"t1": {"id": "t1", "terminal": False}}
        service.start_turn("thread", "question", message_id="m-1")

    async def test_a_native_approval_is_surfaced_once_with_its_exact_request_id(self):
        service, host, _ = make_service(self)
        self._raise(service, host)
        adapter = Adapter()
        runner = Runner(adapter)

        self.assertFalse(await service.poll_once(runner, source(), "thread"))
        self.assertFalse(await service.poll_once(runner, source(), "thread"))

        self.assertEqual(len(adapter.sent), 1)
        chat_id, text, reply_to = adapter.sent[0]
        self.assertEqual(chat_id, "chan-1")
        self.assertEqual(reply_to, "m-1")
        self.assertIn(f"Approval request: {APPROVAL}", text)
        self.assertIn("shell", text)
        self.assertIn(f"run {APPROVAL}", text)  # the host's own detail, quoted verbatim
        self.assertIn("Use /approve or /deny.", text)
        row = service.store.get("thread")
        self.assertEqual(row["state"], "awaiting_approval")
        self.assertEqual([item["requestId"] for item in json.loads(row["pending_approvals"])],
                         [APPROVAL])

    async def test_approve_targets_the_pending_request_on_the_live_session(self):
        service, host, _ = make_service(self)
        self._raise(service, host)
        await service.poll_once(Runner(Adapter()), source(), "thread")

        result = service.command("approve", "", "thread")

        self.assertEqual(result, f"Approval request {APPROVAL} approved.")
        # The manual path names no approval source: the host applies its own "operator" default.
        self.assertEqual(host.decisions, [("t1", APPROVAL, "approve", None)])
        row = service.store.get("thread")
        self.assertEqual(row["state"], "watching")
        self.assertIsNone(row["pending_approvals"])

    async def test_deny_maps_to_a_decline_decision(self):
        service, host, _ = make_service(self)
        self._raise(service, host)
        await service.poll_once(Runner(Adapter()), source(), "thread")

        result = service.command("deny", "", "thread")

        self.assertEqual(result, f"Approval request {APPROVAL} denied.")
        self.assertEqual(host.decisions, [("t1", APPROVAL, "decline", None)])

    async def test_an_approval_with_nothing_pending_is_refused_without_a_host_call(self):
        service, host, _ = make_service(self)
        service.start_turn("thread", "question")

        self.assertEqual(service.command("approve", "", "thread"),
                         "No conversation approval is pending.")
        self.assertEqual(service.command("deny", "", "thread"),
                         "No conversation approval is pending.")
        self.assertEqual(host.decisions, [])

    async def test_several_pending_approvals_require_an_explicit_id(self):
        service, host, _ = make_service(self)
        self._raise(service, host, request_ids=(APPROVAL, APPROVAL_TWO))
        adapter = Adapter()
        await service.poll_once(Runner(adapter), source(), "thread")

        # Each announcement names the id, because the bare command would be ambiguous.
        self.assertEqual(len(adapter.sent), 2)
        for _chat, text, _reply in adapter.sent:
            self.assertIn("Use /approve ", text)
        refusal = service.command("approve", "", "thread")

        self.assertIn(APPROVAL, refusal)
        self.assertIn(APPROVAL_TWO, refusal)
        self.assertEqual(host.decisions, [])
        self.assertEqual(service.command("approve", APPROVAL_TWO, "thread"),
                         f"Approval request {APPROVAL_TWO} approved.")
        self.assertEqual(host.decisions, [("t1", APPROVAL_TWO, "approve", None)])

    async def test_a_refusal_for_a_settled_request_is_dropped_honestly(self):
        service, host, _ = make_service(self)
        self._raise(service, host)
        await service.poll_once(Runner(Adapter()), source(), "thread")
        # The host settles the request out from under us; a decision now is refused, and the
        # refusal is verified against the host's own (now empty) page before anything is dropped.
        host.events = []
        host.event_status = "watching"
        host.decide_error = ControlRoomError(400, "that request is no longer pending")

        result = service.command("approve", "", "thread")

        self.assertIn("no longer pending on the host", result)
        self.assertNotIn("approved", result)
        self.assertIsNone(service.store.get("thread")["pending_approvals"])

    async def test_a_refusal_for_a_still_pending_request_keeps_it(self):
        service, host, _ = make_service(self)
        self._raise(service, host)
        await service.poll_once(Runner(Adapter()), source(), "thread")
        host.decide_error = ControlRoomError(400, "the decision could not be read")

        result = service.command("approve", "", "thread")

        # A refusal never claims the request settled: the host still holds it, so it stays pending.
        self.assertIn("still pending on the host", result)
        self.assertIsNotNone(service.store.get("thread")["pending_approvals"])

    async def test_a_resolved_event_drops_the_request_without_re_announcing_it(self):
        service, host, _ = make_service(self)
        self._raise(service, host)
        adapter = Adapter()
        await service.poll_once(Runner(adapter), source(), "thread")
        host.events.append({"type": "approvalResolved", "cursor": 2, "requestId": APPROVAL})
        host.event_status = "watching"

        await service.poll_once(Runner(adapter), source(), "thread")

        self.assertEqual(len(adapter.sent), 1)  # nothing announced a second time
        row = service.store.get("thread")
        self.assertIsNone(row["pending_approvals"])
        self.assertEqual(row["state"], "watching")

    async def test_the_event_cursor_resets_when_the_live_session_changes(self):
        service, host, _ = make_service(self)
        self._raise(service, host, events=[{"type": "approval", "cursor": 7,
                                            "requestId": APPROVAL}])
        await service.poll_once(Runner(Adapter()), source(), "thread")
        self.assertEqual(host.event_reads, [("t1", 0)])
        self.assertEqual(service.store.get("thread")["event_cursor"], 7)

        # The host rolls the conversation onto a new session for the next turn.
        service.command("answer", f"{DECISION} yes please", "thread")
        self.assertEqual(service.store.get("thread")["session_id"], "t2")
        host.turns["t2"] = {"id": "t2", "terminal": False}
        host.events = []
        host.event_status = "watching"

        await service.poll_once(Runner(Adapter()), source(), "thread")

        # The new log is read from its start, never from the previous session's offset.
        self.assertEqual(host.event_reads[-1], ("t2", 0))


class CommandRoutingTests(unittest.TestCase):
    def test_steer_goes_to_the_recorded_host_session(self):
        service, host, _ = make_service(self)
        service.start_turn("thread", "question")

        result = service.command("steer", "be brief", "thread")

        self.assertIn("Steer sent", result)
        method, path, body = host.last("/steer")
        self.assertEqual((method, body), ("POST", {"message": "be brief"}))
        self.assertTrue(path.endswith("/t1/steer"))

    def test_cancel_ends_the_recorded_turn(self):
        service, host, _ = make_service(self)
        service.start_turn("thread", "question")

        result = service.command("cancel", "", "thread")

        self.assertEqual(result, "Conversation turn cancelled.")
        self.assertEqual(host.last("/cancel")[0], "POST")
        row = service.store.get("thread")
        self.assertEqual((row["state"], row["delivered"]), ("cancelled", 1))
        self.assertIn("No active conversation turn", service.command("steer", "x", "thread"))

    def test_answer_routes_the_decision_and_reopens_the_watch(self):
        service, host, _ = make_service(self)
        service.start_turn("thread", "question")

        result = service.command("answer", f"{DECISION} yes please", "thread")

        self.assertIn("Answer sent", result)
        method, path, body = host.last("/answer")
        self.assertEqual(body, {"decisionId": DECISION, "answer": "yes please"})
        self.assertEqual(method, "POST")
        self.assertTrue(path.endswith("/t1/answer"))
        row = service.store.get("thread")
        self.assertEqual((row["state"], row["delivered"]), ("watching", 0))
        self.assertEqual(row["session_id"], "t2")

    def test_answer_without_a_decision_id_is_refused_without_a_host_call(self):
        service, host, _ = make_service(self)
        service.start_turn("thread", "question")

        result = service.command("answer", "not-a-decision-id text", "thread")

        self.assertIn("Usage: /answer", result)
        self.assertEqual(host.paths("/answer"), [])

    def test_grant_records_then_off_revokes(self):
        service, host, _ = make_service(self)
        service.start_turn("thread", "question")

        granted = service.command("grant", "ws-1 write", "thread")

        self.assertIn("ws-1", granted)
        self.assertEqual(host.last("/grant")[0], "POST")
        self.assertEqual(host.body("/grant"), {"workspaceId": "ws-1", "mode": "write"})
        self.assertEqual(service.store.get("thread")["grant_workspace"], "ws-1")

        revoked = service.command("grant", "off", "thread")

        self.assertIn("revoked", revoked)
        self.assertEqual(host.last("/grant")[0], "DELETE")
        self.assertIsNone(service.store.get("thread")["grant_workspace"])


async def _noop(*args, **kwargs):
    return None


class RollbackFlagTests(unittest.IsolatedAsyncioTestCase):
    def make_runner(self, conversations=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        store = LocalStore(root / "tasks.sqlite3")
        task_service = SimpleNamespace(store=store, recover=_noop)

        class Runner:
            def __init__(self):
                self._mercury_task_service = task_service
                self._mercury_review_service = SimpleNamespace(
                    pending_request=lambda text: None, pending_notice=lambda: None,
                    recover=lambda: None)
                self._mercury_notifier = SimpleNamespace(bind_requests=_noop)
                self.adapter = Adapter()

            def _delivery_adapter_for(self, src):
                return self.adapter

        runner = Runner()
        if conversations is not None:
            runner._mercury_conversation_service = conversations
        # The host's dispatch registry is host state; the origin stamping it drives is
        # exercised by the notification tests, not here.
        patch("mercury.gateway.DISPATCHES", Dispatches(root / "dispatch.sqlite3")).start()
        self.addCleanup(patch.stopall)
        return runner

    async def test_with_the_flag_off_a_chat_message_takes_the_simple_chat_path(self):
        runner = self.make_runner()
        with patch.dict(os.environ, {CONVERSATION_RUNTIME_ENV: ""}):
            with patch("mercury.gateway.MercuryChat") as chat:
                chat.return_value.send.return_value = {"reply": "Simple reply."}
                chat.return_value.provenance_footer.return_value = ""
                reply = await handle_mercury_inbound(runner, event("hello"), source(), False)

        self.assertEqual(reply, "Simple reply.")
        chat.return_value.send.assert_called_once()

    async def test_with_the_flag_on_a_chat_message_starts_a_conversation_turn(self):
        service, host, _ = make_service(self)
        service.ensure_watcher = lambda *args, **kwargs: None
        runner = self.make_runner(conversations=service)
        with patch.dict(os.environ, {CONVERSATION_RUNTIME_ENV: "1"}):
            with patch("mercury.gateway.MercuryChat") as chat:
                reply = await handle_mercury_inbound(runner, event("hello"), source(), False)

        self.assertIsNone(reply)  # the watcher, not this turn, sends the reply
        chat.assert_not_called()
        self.assertEqual(len(host.paths("/start")), 1)
        self.assertEqual(host.body("/native/start")["profile"], PROFILE)

    async def test_with_the_flag_on_a_message_behind_an_owed_answer_is_queued(self):
        service, host, _ = make_service(self)
        service.ensure_watcher = lambda *args, **kwargs: None
        runner = self.make_runner(conversations=service)
        with patch.dict(os.environ, {CONVERSATION_RUNTIME_ENV: "1"}):
            first = await handle_mercury_inbound(runner, event("hello"), source(), False)
            second = await handle_mercury_inbound(runner, event("second"), source(), False)

        self.assertIsNone(first)
        self.assertEqual(second, "Queued for the current conversation turn.")
        self.assertEqual(len(host.paths("/start")), 1)
        self.assertEqual(service.store.queued_thread_keys(), [_thread_key(source())])
        self.assertIsNone(runner._mercury_task_service.store.queued_head(_thread_key(source())))

    async def test_with_the_flag_on_a_command_routes_to_the_conversation(self):
        service, host, _ = make_service(self)
        service.ensure_watcher = lambda *args, **kwargs: None
        runner = self.make_runner(conversations=service)
        with patch.dict(os.environ, {CONVERSATION_RUNTIME_ENV: "1"}):
            await handle_mercury_inbound(runner, event("hello"), source(), False)
            reply = await handle_mercury_inbound(runner, event("/steer be brief"), source(), False)

        self.assertIn("Steer sent", reply)
        self.assertTrue(host.last("/steer")[1].endswith("/t1/steer"))


class DurableIngressTests(unittest.IsolatedAsyncioTestCase):
    def make_runner(self, conversations):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        store = LocalStore(root / "tasks.sqlite3")
        task_service = SimpleNamespace(store=store, recover=_noop)

        class Runner:
            def __init__(self):
                self._mercury_task_service = task_service
                self._mercury_conversation_service = conversations
                self._mercury_review_service = SimpleNamespace(recover=lambda: None)
                self.adapter = Adapter()

            def _delivery_adapter_for(self, src):
                return self.adapter

        patch("mercury.gateway.DISPATCHES", Dispatches(root / "dispatch.sqlite3")).start()
        self.addCleanup(patch.stopall)
        return Runner(), store, root

    async def test_a_turn_the_host_died_inside_is_reported_not_replayed(self):
        service, _host, _ = make_service(self)

        def crash(*args, **kwargs):
            raise asyncio.CancelledError()

        service.start_turn = crash
        runner, _store, root = self.make_runner(service)
        src = source()
        thread_key = _thread_key(src)

        with patch.dict(os.environ, {CONVERSATION_RUNTIME_ENV: "1"}):
            with self.assertRaises(asyncio.CancelledError):
                await handle_mercury_inbound(runner, event("hello"), src, False)

        # The dying process left the row claimed-but-unsettled: it is visible to a restart...
        revived = LocalStore(root / "tasks.sqlite3")
        stale = revived.started_queued(thread_key)
        self.assertEqual(len(stale), 1)
        self.assertEqual(stale[0]["text"], "hello")
        # ...which reports it interrupted, and can never re-run it as fresh queued work.
        self.assertIsNone(revived.claim_queued(thread_key))
        self.assertIn(thread_key, revived.queued_thread_keys())


MYCELIUM = "mys-1"
IDENTITY_CONVERSATION = "conv-1"
IDENTITY_TURN = "turn-1"


class IdentityBoundTurnTests(unittest.IsolatedAsyncioTestCase):
    """A conversation turn binds the proxy's identity rows by its admitted conversation.

    The model's tool calls run in the proxy process, which stamps every notify request and dispatch
    origin it records with the admitted (mycelium, conversation, turn). The host side alone holds
    the thread key and the verified inbound origin, so the turn binds those rows here — by the
    admitted conversation id, never by the prompt text.
    """

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.registry = proxy.Dispatches(self.root / "dispatch.sqlite3")
        patcher = patch.object(proxy, "DISPATCHES", self.registry)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.admission = identity.Admission(
            MYCELIUM, IDENTITY_CONVERSATION, IDENTITY_TURN, str(int(time.time())), "0" * 64)

    def _dispatch(self, dispatch_id, *, status="running"):
        with sqlite3.connect(self.registry.path) as db:
            db.execute(
                "INSERT INTO dispatches(id,surface,status,worker_mind,conversation_id,session_id,"
                "message,answer,error,created,updated,core_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (dispatch_id, "ide", status, "mind", IDENTITY_CONVERSATION, None, "task", None,
                 None, time.time(), time.time(), "core-1"))

    def _service(self):
        service, _host, _config = make_service(self, start_response={
            "sessionId": "t1", "turnId": "t1", "conversationId": IDENTITY_CONVERSATION})
        return service

    @staticmethod
    def _runner(adapter):
        class Runner:
            def _delivery_adapter_for(self, src):
                return adapter
        return Runner()

    async def test_a_turn_binds_identity_notify_and_origin_rows_by_its_conversation(self):
        self._dispatch("d-ident")
        # The proxy stamped these rows with the admitted conversation while the model ran the turn.
        self.registry.record_notify_request("d-ident", "a question the model saw",
                                             admission=self.admission)
        self.registry.record_dispatch_origin("d-ident", "a question the model saw",
                                             admission=self.admission)
        service = self._service()
        # The operator's own words differ from the row's recorded question: only the conversation
        # id can bind it.
        service.start_turn("thread", "the operator's own words")

        await service.poll_once(self._runner(Adapter()), source(), "thread")

        # No identity row is left unclaimed for the conversation...
        self.assertEqual(self.registry.identity_notify_requests(IDENTITY_CONVERSATION), [])
        self.assertEqual(self.registry.identity_origin_requests(IDENTITY_CONVERSATION), [])
        # ...and both the notify watch and the decision target carry the verified inbound origin.
        watches = self.registry.pending_watches()
        self.assertEqual([w["dispatch_id"] for w in watches], ["d-ident"])
        self.assertEqual(watches[0]["chat_id"], "chan-1")
        targets = self.registry.pending_decision_targets()
        self.assertEqual([t["dispatch_id"] for t in targets], ["d-ident"])
        self.assertEqual(targets[0]["chat_id"], "chan-1")

    async def test_an_identity_row_of_another_conversation_is_never_bound(self):
        self._dispatch("d-other")
        other = identity.Admission(MYCELIUM, "conv-other", "turn-x", str(int(time.time())),
                                   "0" * 64)
        # Byte-identical prompt text, another conversation: the row is not this turn's to bind.
        self.registry.record_notify_request("d-other", "the operator's own words", admission=other)
        self.registry.record_dispatch_origin("d-other", "the operator's own words",
                                             admission=other)
        service = self._service()
        service.start_turn("thread", "the operator's own words")

        await service.poll_once(self._runner(Adapter()), source(), "thread")

        self.assertEqual([r["dispatch_id"] for r in
                          self.registry.identity_notify_requests("conv-other")], ["d-other"])
        self.assertEqual([r["dispatch_id"] for r in
                          self.registry.identity_origin_requests("conv-other")], ["d-other"])
        self.assertEqual(self.registry.pending_watches(), [])
        self.assertEqual(self.registry.pending_decision_targets(), [])

    async def test_binding_and_the_acceptance_receipt_fire_on_an_already_settled_row(self):
        # A turn that ended (or was already delivered) still owes the rows it recorded: the bind
        # is idempotent, so it happens before any short-circuit, and the acceptance receipt goes
        # off its own dispatch-keyed claim rather than the completion-notification watch.
        self._dispatch("d-settled")
        self.registry.record_notify_request("d-settled", "a question the model saw",
                                            admission=self.admission)
        self.registry.record_dispatch_origin("d-settled", "a question the model saw",
                                             admission=self.admission)
        service = self._service()
        service.start_turn("thread", "the operator's own words")
        service.store.update("thread", state="done", delivered=1)
        adapter = Adapter()

        await service.poll_once(self._runner(adapter), source(), "thread")

        self.assertEqual(self.registry.identity_notify_requests(IDENTITY_CONVERSATION), [])
        self.assertEqual(self.registry.identity_origin_requests(IDENTITY_CONVERSATION), [])
        self.assertEqual([w["dispatch_id"] for w in self.registry.pending_watches()], ["d-settled"])
        receipts = [text for _chat, text, _reply in adapter.sent if "was accepted and started" in text]
        self.assertEqual(len(receipts), 1)
        self.assertIn("d-settled", receipts[0])


class ConversationApprovalCardTests(unittest.IsolatedAsyncioTestCase):
    """The actionable card path: an adapter that renders Mercury's own buttons gets the card, and
    the plain-text ``/approve`` prompt is the fallback whenever the card cannot be sent."""

    def _raise(self, service, host, *, request_ids=(APPROVAL,), detail=None):
        host.events = [{"type": "approval", "cursor": index + 1, "requestId": request_id,
                        "kind": "shell", "autoApprovable": True,
                        "detail": detail if detail is not None else f"run {request_id}"}
                       for index, request_id in enumerate(request_ids)]
        host.event_status = "approval"
        host.turns = {"t1": {"id": "t1", "terminal": False}}
        service.start_turn("thread", "question", message_id="m-1")

    async def test_an_approval_sends_the_card_and_not_the_text_prompt(self):
        service, host, _ = make_service(self)
        self._raise(service, host)
        adapter = CardAdapter()

        await service.poll_once(Runner(adapter), source(), "thread")

        self.assertEqual(len(adapter.cards), 1)
        card = adapter.cards[0]
        self.assertEqual(card["chat_id"], "chan-1")
        self.assertEqual(card["thread_key"], "thread")
        self.assertEqual(card["actions"], APPROVAL_ACTIONS)
        self.assertEqual(card["request_id"], APPROVAL)
        self.assertEqual(card["session_id"], "t1")
        self.assertEqual(card["kind"], "shell")
        self.assertIn(f"Approval request: {APPROVAL}", card["text"])
        self.assertEqual(adapter.sent, [])  # never a duplicate text prompt

    async def test_a_card_that_cannot_be_sent_falls_back_to_the_text_prompt(self):
        service, host, _ = make_service(self)
        self._raise(service, host)
        adapter = CardAdapter(card_success=False)

        await service.poll_once(Runner(adapter), source(), "thread")

        self.assertEqual(len(adapter.cards), 1)
        self.assertEqual(len(adapter.sent), 1)
        self.assertIn("Use /approve or /deny.", adapter.sent[0][1])

    async def test_a_long_detail_is_posted_verbatim_before_the_card(self):
        service, host, _ = make_service(self)
        long_detail = "x" * (DETAIL_INLINE_LIMIT + 50)
        self._raise(service, host, detail=long_detail)
        adapter = CardAdapter()

        await service.poll_once(Runner(adapter), source(), "thread")

        self.assertEqual(len(adapter.sent), 1)
        self.assertIn(long_detail, adapter.sent[0][1])  # the full detail went out unedited
        self.assertEqual(len(adapter.cards), 1)
        self.assertNotIn(long_detail, adapter.cards[0]["text"])
        self.assertIn("(the full detail was posted above)", adapter.cards[0]["text"])
        self.assertEqual(adapter.cards[0]["detail"], long_detail)

    async def test_a_stale_toggle_reconfirms_with_the_warning_actions(self):
        service, host, _ = make_service(self)
        operator = operator_key("thread")
        service.yolo.enable(operator)
        confirmed = service.yolo.state(operator)["confirmed_at"]
        self._raise(service, host)
        adapter = CardAdapter()

        with patch("mercury.yolo.time.time", return_value=confirmed + CONFIRMATION_WINDOW + 1):
            await service.poll_once(Runner(adapter), source(), "thread")

        self.assertEqual(len(adapter.cards), 1)
        self.assertEqual(adapter.cards[0]["actions"], YOLO_WARNING_ACTIONS)
        self.assertIn("confirmation window has passed", adapter.cards[0]["text"])
        self.assertEqual(host.decisions, [])

    async def test_a_request_the_host_already_dropped_settles_silently(self):
        service, host, _ = make_service(self)
        service.yolo.enable(operator_key("thread"))
        self._raise(service, host)
        # The host consumes the request as the decision lands: the follow-up read shows it gone, so
        # the auto path's refusal is verified as settled rather than announced as a prompt.
        host.decide_hook = lambda: (setattr(host, "events", []),
                                    setattr(host, "event_status", "watching"))
        host.decide_error = ControlRoomError(400, "that request is no longer pending")
        adapter = CardAdapter()

        await service.poll_once(Runner(adapter), source(), "thread")

        self.assertEqual(adapter.cards, [])  # a gone request is not announced as a prompt
        self.assertEqual(adapter.sent, [])
        self.assertIsNone(service.store.get("thread")["pending_approvals"])


class ReceiptedAdapter(Adapter):
    """A recording adapter whose send can fail, raise, or attest an already-delivered reply.

    ``success=False`` is Discord's disconnection contract: a nonthrowing, retryable rejection that
    must never be recorded as a delivered answer.
    """

    def __init__(self, *, success=True, explode=False, evidence=None):
        super().__init__()
        self.success = success
        self.explode = explode
        self.evidence = evidence

    async def send(self, chat_id, content, reply_to=None, metadata=None, **kwargs):
        self.sent.append((chat_id, content, reply_to))
        if self.explode:
            raise RuntimeError("transport exploded")
        return SimpleNamespace(success=self.success, message_id="sent" if self.success else None,
                               error=None if self.success else "discord is disconnected")

    def delivery_evidence(self, message_id):
        return bool(self.evidence)


class AnswerDeliveryTests(unittest.IsolatedAsyncioTestCase):
    """A2: an answer is delivered only when the adapter confirms it, and redelivery never re-runs
    the turn. A rejected, raising or ambiguous send stays owed; a permanently failing one retires
    after a bounded number of attempts."""

    def _owed(self, answer="Owed."):
        service, host, _ = make_service(self)
        host.turns = {"t1": {"id": "t1", "terminal": True, "answer": answer}}
        service.start_turn("thread", "question", message_id="m-1")
        return service, host

    async def test_a_rejected_send_stays_owed_and_the_stored_answer_is_retried(self):
        service, host = self._owed()
        adapter = ReceiptedAdapter(success=False)

        self.assertFalse(await service.poll_once(Runner(adapter), source(), "thread"))
        row = service.store.get("thread")
        self.assertEqual((row["delivered"], row["delivery_status"]), (0, "pending"))
        self.assertEqual(row["delivery_attempts"], 1)
        self.assertTrue(row["delivery_error"])
        self.assertEqual([text for _c, text, _r in adapter.sent], ["Owed."])
        reads = len(host.turn_reads)

        # The backoff has not elapsed: no second attempt and no duplicate send.
        self.assertFalse(await service.poll_once(Runner(adapter), source(), "thread"))
        self.assertEqual(len(adapter.sent), 1)

        # The transport recovers: the STORED answer is re-sent, and the turn is never read again.
        adapter.success = True
        service.store.update("thread", delivery_next_at=0)
        self.assertTrue(await service.poll_once(Runner(adapter), source(), "thread"))
        self.assertEqual([text for _c, text, _r in adapter.sent], ["Owed.", "Owed."])
        self.assertEqual(len(host.turn_reads), reads)
        self.assertEqual(service.store.get("thread")["delivered"], 1)

    async def test_a_send_that_raises_stays_owed_with_its_error(self):
        service, _host = self._owed()
        adapter = ReceiptedAdapter(explode=True)

        self.assertFalse(await service.poll_once(Runner(adapter), source(), "thread"))

        row = service.store.get("thread")
        self.assertEqual((row["delivered"], row["delivery_status"]), (0, "pending"))
        self.assertIn("transport exploded", row["delivery_error"])

    async def test_a_claim_a_dead_process_left_is_reconciled_against_adapter_evidence(self):
        service, _host = self._owed()
        service.store.update("thread", state="done", answer="Owed.")
        self.assertTrue(service.store.claim_delivery("thread"))  # the claim a dying process took
        service.store.update("thread",
                             delivery_claim_at=time.time() - DELIVERY_CLAIM_GRACE_SECONDS - 1)

        # The adapter attests the reply went out: acknowledged, never sent twice.
        delivered = ReceiptedAdapter(evidence=True)
        self.assertTrue(await service.poll_once(Runner(delivered), source(), "thread"))
        self.assertEqual(delivered.sent, [])
        self.assertEqual(service.store.get("thread")["delivered"], 1)

        # With no such evidence the ambiguous claim is re-sent rather than silently dropped.
        service, _host = self._owed()
        service.store.update("thread", state="done", answer="Owed.")
        service.store.claim_delivery("thread")
        service.store.update("thread",
                             delivery_claim_at=time.time() - DELIVERY_CLAIM_GRACE_SECONDS - 1)
        unsure = ReceiptedAdapter(evidence=False)
        self.assertTrue(await service.poll_once(Runner(unsure), source(), "thread"))
        self.assertEqual([text for _c, text, _r in unsure.sent], ["Owed."])
        self.assertEqual(service.store.get("thread")["delivered"], 1)

    async def test_without_a_transport_no_delivery_attempt_is_made(self):
        service, _host = self._owed()

        self.assertFalse(await service.poll_once(Runner(None), source(), "thread"))

        row = service.store.get("thread")
        self.assertEqual((row["delivered"], row["delivery_attempts"]), (0, 0))
        self.assertEqual(row["delivery_status"], "pending")

    async def test_a_permanently_failing_send_retires_the_answer_after_the_bound(self):
        service, host = self._owed()
        adapter = ReceiptedAdapter(success=False)

        for _ in range(DELIVERY_MAX_ATTEMPTS):
            service.store.update("thread", delivery_next_at=0)
            await service.poll_once(Runner(adapter), source(), "thread")

        self.assertEqual(len(adapter.sent), DELIVERY_MAX_ATTEMPTS)
        self.assertEqual(service.store.get("thread")["delivery_status"], "failed")
        self.assertFalse(service.store.busy("thread"))

        reads = len(host.turn_reads)
        self.assertTrue(await service.poll_once(Runner(adapter), source(), "thread"))
        self.assertEqual(len(adapter.sent), DELIVERY_MAX_ATTEMPTS)
        self.assertEqual(len(host.turn_reads), reads)


if __name__ == "__main__":
    unittest.main()
