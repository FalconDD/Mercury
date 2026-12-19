"""Mercury proxy: Control Room's host-issued conversation and turn identity.

Run with scripts/run_tests.sh tests/test_mercury_proxy_identity.py.

Control Room signs each proxy request for a chat turn with the endpoint bearer it shares with
Mercury, naming the mycelium, conversation, turn and issue stamp. The proxy verifies that claim
against its own configured bearer, refuses anything else before it reads a byte of the body, and
runs an admitted turn scoped to the admitted (mycelium, conversation, turn). These tests drive the
real ``Handler``/``run_chat``/``Dispatches`` code over loopback HTTP and the real ledger directly.
"""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from mercury import identity, notify, proxy
from tests.test_mercury_proxy import (_ProxyStackTestCase, MODEL, _call, _final, _tool_calls)

BEARER = "test-endpoint-bearer-0123456789"
MYCELIUM = "mys-1"
OTHER_MYCELIUM = "mys-2"
CONVERSATION = "conv-a"
TURN = "turn-a"
PAYLOAD = {"model": MODEL,
           "messages": [{"role": "user", "content": "hello there"}],
           "tools": [{"type": "function", "function": {"name": "recall_memories"}}]}


def _identity_headers(mycelium=MYCELIUM, conversation=CONVERSATION, turn=TURN, issued=None,
                      key=BEARER):
    """A Control Room identity claim, correctly signed unless a test tampers with it."""
    issued = str(int(time.time()) if issued is None else int(issued))
    return {
        identity.MYCELIUM_HEADER: mycelium,
        identity.CONVERSATION_HEADER: conversation,
        identity.TURN_HEADER: turn,
        identity.ISSUED_HEADER: issued,
        identity.SIGNATURE_HEADER: identity.sign(key, mycelium, conversation, turn, issued),
    }


class _IdentityStackTestCase(_ProxyStackTestCase):
    """The proxy stack with a configured bearer and served mycelium, and a fresh ledger."""

    def setUp(self):
        super().setUp()
        for patcher in (
            patch.dict(os.environ, {"MERCURY_ENDPOINT_BEARER": BEARER,
                                    "MERCURY_MYCELIUM_ID": MYCELIUM}),
            patch.object(proxy, "IDENTITY_LEDGER", identity.AdmissionLedger()),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)


class IdentityVerificationTest(_IdentityStackTestCase):
    def test_a_verified_claim_is_admitted_and_the_turn_runs(self):
        self.provider.script = [_final("answered")]

        status, body = self.proxy_server.post("/v1/chat/completions", PAYLOAD,
                                              headers=_identity_headers())

        self.assertEqual(status, 200)
        self.assertEqual(body["choices"][0]["message"]["content"], "answered")
        self.assertEqual(len(self.provider.calls), 1)

    def test_a_request_with_no_claim_keeps_the_legacy_route(self):
        self.provider.script = [_final("legacy")]

        status, body = self.proxy_server.post("/v1/chat/completions", PAYLOAD)

        self.assertEqual(status, 200)
        self.assertEqual(body["choices"][0]["message"]["content"], "legacy")

    def test_a_bad_signature_is_refused_before_the_body_is_read(self):
        self.provider.script = [_final("never")]
        headers = _identity_headers()
        headers[identity.SIGNATURE_HEADER] = "a" * 64

        status, body = self.proxy_server.post("/v1/chat/completions", PAYLOAD, headers=headers)

        self.assertEqual(status, 401)
        self.assertEqual(body["error"]["type"], "mercury_proxy_error")
        self.assertEqual(self.provider.calls, [])

    def test_a_signature_from_the_wrong_key_is_refused(self):
        status, _ = self.proxy_server.post("/v1/chat/completions", PAYLOAD,
                                           headers=_identity_headers(key="another-bearer"))
        self.assertEqual(status, 401)
        self.assertEqual(self.provider.calls, [])

    def test_a_malformed_claim_is_refused(self):
        headers = _identity_headers()
        headers[identity.TURN_HEADER] = "turn a!"

        status, _ = self.proxy_server.post("/v1/chat/completions", PAYLOAD, headers=headers)

        self.assertEqual(status, 401)

    def test_an_incomplete_claim_is_refused(self):
        headers = _identity_headers()
        del headers[identity.SIGNATURE_HEADER]

        status, _ = self.proxy_server.post("/v1/chat/completions", PAYLOAD, headers=headers)

        self.assertEqual(status, 401)

    def test_a_claim_for_a_foreign_mycelium_is_refused(self):
        status, body = self.proxy_server.post(
            "/v1/chat/completions", PAYLOAD, headers=_identity_headers(mycelium=OTHER_MYCELIUM))

        self.assertEqual(status, 403)
        self.assertIn("does not serve", body["error"]["message"])
        self.assertEqual(self.provider.calls, [])

    def test_an_unconfigured_bearer_refuses_every_claim(self):
        with patch.object(identity, "configured_bearer", return_value=""):
            status, body = self.proxy_server.post("/v1/chat/completions", PAYLOAD,
                                                  headers=_identity_headers())

        self.assertEqual(status, 401)
        self.assertIn("bearer", body["error"]["message"])

    def test_a_non_post_path_still_answers_a_missing_route(self):
        status, _ = self.proxy_server.post("/nope", PAYLOAD, headers=_identity_headers())
        self.assertEqual(status, 404)


class IdentityLedgerTest(_IdentityStackTestCase):
    """The window, replay and rollover decisions the live-turn ledger makes, on the real code."""

    def _verify(self, headers, now):
        return proxy.verify_identity_request(headers, now=now)

    def test_a_stale_first_turn_is_refused(self):
        now = time.time()
        headers = _identity_headers(issued=now - identity.PAST_WINDOW - 10)
        with self.assertRaises(identity.IdentityRejection) as caught:
            self._verify(headers, now)
        self.assertEqual(caught.exception.status, 401)

    def test_a_future_stamp_is_refused(self):
        now = time.time()
        headers = _identity_headers(issued=now + identity.FUTURE_SKEW + 10)
        with self.assertRaises(identity.IdentityRejection) as caught:
            self._verify(headers, now)
        self.assertEqual(caught.exception.status, 401)

    def test_an_admitted_turn_stays_live_past_its_original_window(self):
        now = time.time()
        headers = _identity_headers(issued=now)

        self.assertEqual(self._verify(headers, now).turn, TURN)
        # The live turn is identified by the ledger, not by its stamp: a long turn keeps working.
        self.assertEqual(self._verify(headers, now + identity.PAST_WINDOW * 2).turn, TURN)

    def test_a_retired_turn_replay_is_refused(self):
        now = time.time()
        self._verify(_identity_headers(issued=now), now)
        self._verify(_identity_headers(turn="turn-b", issued=now), now)

        with self.assertRaises(identity.IdentityRejection) as caught:
            self._verify(_identity_headers(issued=now), now)

        self.assertEqual(caught.exception.status, 403)

    def test_a_successor_turn_is_admitted_fresh(self):
        now = time.time()
        self._verify(_identity_headers(issued=now), now)
        successor = _identity_headers(turn="turn-b", issued=now)

        self.assertEqual(self._verify(successor, now).turn, "turn-b")
        self.assertEqual(self._verify(successor, now + identity.PAST_WINDOW * 2).turn, "turn-b")

    def test_a_turn_id_bound_to_another_conversation_is_refused(self):
        now = time.time()
        self._verify(_identity_headers(conversation="conv-a", turn="turn-1", issued=now), now)

        with self.assertRaises(identity.IdentityRejection) as caught:
            self._verify(_identity_headers(conversation="conv-b", turn="turn-1", issued=now), now)

        self.assertEqual(caught.exception.status, 403)


class AdmissionStateScopeTest(_IdentityStackTestCase):
    """Identical prompts in two conversations never share a resumed turn or a receipt."""

    # One Mercury-internal call and one Control Room passthrough call. The proxy executes the
    # internal one, returns the passthrough one, and stores the turn: an identical retry replays
    # the stored answer instead of running the side-effecting batch a second time.
    MIXED = _tool_calls(_call("skills_list", {}, "i-1"),
                        _call("recall_memories", {"query": "x"}, "p-1"))

    def _payload(self):
        return {"model": MODEL,
                "messages": [{"role": "user", "content": "the same prompt"}],
                "tools": [{"type": "function", "function": {"name": "recall_memories"}}]}

    def _follow_up(self):
        """What Control Room sends back after the mixed batch: the passthrough call and result.

        It carries a different system preamble from the request that produced the batch, like
        Control Room's own follow-up, so it takes the receipt path instead of being the
        byte-identical retry the proxy replays.
        """
        return {"model": MODEL,
                "messages": [
                    {"role": "system", "content": "Control Room's follow-up preamble"},
                    {"role": "user", "content": "the same prompt"},
                    {"role": "assistant", "content": None,
                     "tool_calls": [_call("recall_memories", {"query": "x"}, "p-1")]},
                    {"role": "tool", "tool_call_id": "p-1", "content": "host recall result"}],
                "tools": [{"type": "function", "function": {"name": "recall_memories"}}]}

    def test_a_retry_of_an_admitted_turn_does_not_re_run_the_side_effect(self):
        self.provider.script = [self.MIXED]
        headers = _identity_headers()

        with patch.object(proxy, "_run_internal_tool", return_value="[]") as internal:
            first = self.proxy_server.post("/v1/chat/completions", self._payload(),
                                           headers=headers)
            retry = self.proxy_server.post("/v1/chat/completions", self._payload(),
                                           headers=headers)

        self.assertEqual(first, retry)
        self.assertEqual(internal.call_count, 1)
        self.assertEqual(len(self.provider.calls), 1)

    def test_an_identical_prompt_in_another_conversation_is_not_replayed(self):
        self.provider.script = [self.MIXED, self.MIXED]
        a = _identity_headers(conversation="conv-a", turn="turn-a")
        b = _identity_headers(conversation="conv-b", turn="turn-b")

        with patch.object(proxy, "_run_internal_tool", return_value="[]"):
            self.proxy_server.post("/v1/chat/completions", self._payload(), headers=a)
            self.proxy_server.post("/v1/chat/completions", self._payload(), headers=b)

        self.assertEqual(len(self.provider.calls), 2)

    def test_receipts_are_scoped_to_the_admitted_turn(self):
        self.provider.script = [self.MIXED, _final("a"), _final("b")]
        a = _identity_headers(conversation="conv-a", turn="turn-a")
        b = _identity_headers(conversation="conv-b", turn="turn-b")

        with patch.object(proxy, "_run_internal_tool", return_value="[]"):
            self.proxy_server.post("/v1/chat/completions", self._payload(), headers=a)
            self.proxy_server.post("/v1/chat/completions", self._follow_up(), headers=a)
            self.proxy_server.post("/v1/chat/completions", self._follow_up(), headers=b)

        same = self.provider.calls[1]["messages"][0]["content"]
        other = self.provider.calls[2]["messages"][0]["content"]
        self.assertIn("Mercury tool results from earlier calls", same)
        self.assertNotIn("Mercury tool results from earlier calls", other)


class IdentityConfidentialityTest(_IdentityStackTestCase):
    def test_identity_and_bearer_never_reach_the_upstream_model(self):
        self.provider.script = [_final("answered")]

        status, body = self.proxy_server.post("/v1/chat/completions", PAYLOAD,
                                              headers=_identity_headers())

        self.assertEqual(status, 200)
        sent = self.provider.headers[0]
        for name in identity.IDENTITY_HEADERS:
            self.assertNotIn(name.lower(), sent)
        for value in sent.values():
            self.assertNotIn(MYCELIUM, value)
            self.assertNotIn(BEARER, value)
        # The upstream carries the upstream key, never the endpoint bearer Control Room shares.
        self.assertEqual(sent["authorization"], "Bearer sk-test")
        for artifact in (self.provider.calls[0], body):
            raw = json.dumps(artifact)
            self.assertNotIn(MYCELIUM, raw)
            self.assertNotIn(BEARER, raw)


class RecipientRoutingTest(unittest.TestCase):
    """Identity rows are claimed by their admitted conversation, never by matching prompt text."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.registry = proxy.Dispatches(Path(tmp.name) / "dispatch.sqlite3")
        patcher = patch.object(proxy, "DISPATCHES", self.registry)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def _admission(conversation, turn):
        return identity.Admission(MYCELIUM, conversation, turn, str(int(time.time())), "0" * 64)

    def test_an_identity_notify_row_is_claimed_by_conversation_not_prompt_text(self):
        admitted = self._admission(CONVERSATION, TURN)
        ident = self.registry.record_notify_request("d-ident", "the same words", admission=admitted)
        legacy = self.registry.record_notify_request("d-legacy", "the same words")

        # The admitted conversation claims its row by id alone, under a different prompt.
        self.assertEqual(
            [r["id"] for r in notify.claim_notify_requests("a different question", CONVERSATION)],
            [ident])
        # The legacy row is claimed only by its byte-identical prompt text.
        self.assertEqual(
            [r["id"] for r in notify.claim_notify_requests("the same words", "")], [legacy])

    def test_rows_of_any_turn_stay_claimable_after_rollover(self):
        first = self._admission(CONVERSATION, "turn-a")
        successor = self._admission(CONVERSATION, "turn-b")
        self.registry.record_notify_request("d-first", "q", admission=first)
        self.registry.record_notify_request("d-successor", "q", admission=successor)

        self.assertEqual(
            [r["dispatch_id"] for r in self.registry.identity_notify_requests(CONVERSATION)],
            ["d-first", "d-successor"])
        self.assertEqual(self.registry.identity_notify_requests("conv-other"), [])

    def test_an_identity_dispatch_origin_is_bound_by_conversation(self):
        admitted = self._admission(CONVERSATION, TURN)
        self.registry.record_dispatch_origin("d-ident", "the prompt", admission=admitted)
        self.registry.record_dispatch_origin("d-legacy", "the prompt")

        self.assertEqual(
            [r["dispatch_id"] for r in notify.claim_origin_requests("x", CONVERSATION)],
            ["d-ident"])
        notify.bind_dispatch_origins("thread-1", {"platform": "discord", "chat_id": "chan"},
                                     question="unrelated text", conversation_id=CONVERSATION)

        # Bound (consumed) by its conversation; the legacy row is still the prompt-text one.
        self.assertEqual(notify.claim_origin_requests("x", CONVERSATION), [])
        self.assertEqual(
            [r["dispatch_id"] for r in notify.claim_origin_requests("the prompt", "")],
            ["d-legacy"])


if __name__ == "__main__":
    unittest.main()
