"""Mercury proxy: Control Room's host-issued conversation and turn identity.

Run with scripts/run_tests.sh tests/test_mercury_proxy_identity.py.

Control Room signs each proxy request for a chat turn with the endpoint bearer it shares with
Mercury, naming the mycelium, conversation, turn and issue stamp. The proxy verifies that claim
against its own configured bearer, refuses anything else before it reads a byte of the body, and
runs an admitted turn scoped to the admitted (mycelium, conversation, turn). These tests drive the
real ``Handler``/``run_chat``/``Dispatches`` code over loopback HTTP and the real ledger directly.
"""
import asyncio
import hmac
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mercury import core_routes, identity, notify, proxy
from tests.test_mercury_proxy import (ScriptedProvider, _ProxyStackTestCase, MODEL, _call, _final,
                                      _tool_calls)

BEARER = "test-endpoint-bearer-0123456789"
MYCELIUM = "mys-1"
OTHER_MYCELIUM = "mys-2"
CONVERSATION = "conv-a"
TURN = "turn-a"
PAYLOAD = {"model": MODEL,
           "messages": [{"role": "user", "content": "hello there"}],
           "tools": [{"type": "function", "function": {"name": "recall_memories"}}]}


# The fingerprint of the trusted upstream a routed turn resolves to; the proxy posts a routed
# turn only to the endpoint whose base URL hashes here. Here it is the fingerprint of
# https://api.deepseek.com/v1, the same vector Control Room's own suite asserts.
DESTINATION = core_routes.fingerprint("https://api.deepseek.com/v1")


def _identity_headers(mycelium=MYCELIUM, conversation=CONVERSATION, turn=TURN, issued=None,
                      key=BEARER, registry="", endpoint="", destination=""):
    """A version 3 Control Room identity claim, correctly signed unless a test tampers with it.

    *registry*, *endpoint* and *destination* are all empty for a personal card (the default
    upstream); *registry* and *endpoint* are non-empty and *destination* is the fingerprint of
    the upstream they resolve to for a routed turn.
    """
    issued = str(int(time.time()) if issued is None else int(issued))
    return {
        identity.MYCELIUM_HEADER: mycelium,
        identity.CONVERSATION_HEADER: conversation,
        identity.TURN_HEADER: turn,
        identity.ISSUED_HEADER: issued,
        identity.REGISTRY_HEADER: registry,
        identity.ENDPOINT_HEADER: endpoint,
        identity.DESTINATION_HEADER: destination,
        identity.SIGNATURE_HEADER: identity.sign(key, mycelium, conversation, turn, issued,
                                                 registry, endpoint, destination),
    }


def _version_one_headers(mycelium=MYCELIUM, conversation=CONVERSATION, turn=TURN, issued=None,
                         key=BEARER):
    """A version 1 claim as an un-upgraded Control Room sends it: five headers, no route fields."""
    issued = str(int(time.time()) if issued is None else int(issued))
    canonical = f"control-room-identity:1:{mycelium}:{conversation}:{turn}:{issued}"
    signature = hmac.new(key.encode("ascii"), canonical.encode("ascii"), "sha256").hexdigest()
    return {
        identity.MYCELIUM_HEADER: mycelium,
        identity.CONVERSATION_HEADER: conversation,
        identity.TURN_HEADER: turn,
        identity.ISSUED_HEADER: issued,
        identity.SIGNATURE_HEADER: signature,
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


class RouteClaimVerificationTest(_IdentityStackTestCase):
    """The core registry/endpoint fields are signed, validated as a pair, and version-gated."""

    def test_a_version_one_claim_is_refused_naming_the_required_version(self):
        status, body = self.proxy_server.post("/v1/chat/completions", PAYLOAD,
                                              headers=_version_one_headers())

        self.assertEqual(status, 401)
        self.assertIn("version 3", body["error"]["message"])
        self.assertEqual(self.provider.calls, [])

    def test_a_version_two_claim_is_refused_naming_the_required_version(self):
        # An un-upgraded Control Room sends the route fields but no destination fingerprint.
        headers = _identity_headers(registry="main", endpoint="a" * 32)
        del headers[identity.DESTINATION_HEADER]

        status, body = self.proxy_server.post("/v1/chat/completions", PAYLOAD, headers=headers)

        self.assertEqual(status, 401)
        self.assertIn("version 3", body["error"]["message"])
        self.assertEqual(self.provider.calls, [])

    def test_a_route_without_a_destination_fingerprint_is_refused(self):
        status, _ = self.proxy_server.post(
            "/v1/chat/completions", PAYLOAD,
            headers=_identity_headers(registry="main", endpoint="a" * 32))

        self.assertEqual(status, 401)
        self.assertEqual(self.provider.calls, [])

    def test_the_signature_covers_the_destination_fingerprint(self):
        headers = _identity_headers(registry="main", endpoint="a" * 32, destination=DESTINATION)
        headers[identity.DESTINATION_HEADER] = "f" * 64

        status, _ = self.proxy_server.post("/v1/chat/completions", PAYLOAD, headers=headers)

        self.assertEqual(status, 401)
        self.assertEqual(self.provider.calls, [])

    def test_only_one_of_the_two_route_fields_is_refused(self):
        status, _ = self.proxy_server.post(
            "/v1/chat/completions", PAYLOAD,
            headers=_identity_headers(registry="main", endpoint=""))

        self.assertEqual(status, 401)
        self.assertEqual(self.provider.calls, [])

    def test_the_signature_covers_the_registry_and_endpoint_fields(self):
        headers = _identity_headers(registry="main", endpoint="a" * 32, destination=DESTINATION)
        headers[identity.ENDPOINT_HEADER] = "b" * 32

        status, _ = self.proxy_server.post("/v1/chat/completions", PAYLOAD, headers=headers)

        self.assertEqual(status, 401)
        self.assertEqual(self.provider.calls, [])

    def test_a_route_field_outside_the_grammar_is_refused(self):
        status, _ = self.proxy_server.post(
            "/v1/chat/completions", PAYLOAD,
            headers=_identity_headers(registry="main", endpoint="not a route!"))

        self.assertEqual(status, 401)
        self.assertEqual(self.provider.calls, [])

    def test_the_route_property_is_none_for_a_personal_card(self):
        admission = identity.verify(_identity_headers(), key=BEARER)
        self.assertIsNone(admission.route)

    def test_the_route_property_names_the_registry_and_endpoint(self):
        admission = identity.verify(
            _identity_headers(registry="main", endpoint="a" * 32, destination=DESTINATION),
            key=BEARER)
        self.assertEqual(admission.route, ("main", "a" * 32))
        self.assertEqual(admission.destination, DESTINATION)

    def test_the_wire_vector_matches_control_room(self):
        """The exact canonical string and signature Control Room signs for identity v3.

        Control Room asserts this same vector in
        ``personal/tests/test_conversation_identity.py``, so a drift on either side
        fails its own suite instead of surfacing as a 401 on a live turn.
        """
        mycelium, conversation = "a" * 32, "b" * 32
        endpoint = "4da6b7c3c9d84b1e8b0a2c5d7e9f1a3b"
        self.assertEqual(
            identity.canonical(mycelium, conversation, "turn-1", "1700000000", "main", endpoint,
                               DESTINATION),
            "control-room-identity:3:"
            f"{mycelium}:{conversation}:turn-1:1700000000:main:{endpoint}:{DESTINATION}")
        self.assertEqual(
            identity.sign("synthetic-endpoint-bearer", mycelium, conversation, "turn-1",
                          "1700000000", "main", endpoint, DESTINATION),
            "d60bee58ab17bfeb9652672041fb21577257dc0d31b735bf414d99e57a28bdfd")


class CoreRouteExecutionTest(_IdentityStackTestCase):
    """A verified route resolves from its registry's store and posts only there."""

    REGISTRY = "main"
    FIRST = "a" * 32
    SECOND = "b" * 32

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.first = ScriptedProvider()
        self.addCleanup(self.first.close)
        self.second = ScriptedProvider()
        self.addCleanup(self.second.close)

    def _set_roots(self, roots):
        patcher = patch.dict(os.environ,
                             {"MERCURY_CORE_ROUTE_REGISTRIES": json.dumps(roots)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _write_store(self, providers):
        root = self.root / self.REGISTRY
        root.mkdir(parents=True, exist_ok=True)
        (root / "openai-compatible.json").write_text(
            json.dumps({"version": 2, "providers": providers}), encoding="utf-8")
        self._set_roots({self.REGISTRY: str(root)})
        return root

    def _provider(self, base_url, key, name):
        return {"name": name, "base_url": base_url, "api_key": key, "models": [MODEL]}

    def _destination(self, provider):
        """The fingerprint Control Room signs for the upstream this provider serves."""
        return core_routes.fingerprint(provider.base_url)

    def test_two_providers_with_the_same_model_id_route_to_their_own_upstream(self):
        self._write_store({
            self.FIRST: self._provider(self.first.base_url, "key-first", "First"),
            self.SECOND: self._provider(self.second.base_url, "key-second", "Second"),
        })
        self.first.script = [_final("from the first")]
        self.second.script = [_final("from the second")]

        status, body = self.proxy_server.post(
            "/v1/chat/completions", PAYLOAD,
            headers=_identity_headers(conversation="conv-a", turn="turn-a",
                                      registry=self.REGISTRY, endpoint=self.FIRST,
                                      destination=self._destination(self.first)))
        self.assertEqual(status, 200)
        self.assertEqual(body["choices"][0]["message"]["content"], "from the first")

        status, body = self.proxy_server.post(
            "/v1/chat/completions", PAYLOAD,
            headers=_identity_headers(conversation="conv-b", turn="turn-b",
                                      registry=self.REGISTRY, endpoint=self.SECOND,
                                      destination=self._destination(self.second)))
        self.assertEqual(status, 200)
        self.assertEqual(body["choices"][0]["message"]["content"], "from the second")

        # Each turn reached its own upstream with its own key; the default upstream was untouched.
        self.assertEqual([h["authorization"] for h in self.first.headers], ["Bearer key-first"])
        self.assertEqual([h["authorization"] for h in self.second.headers], ["Bearer key-second"])
        self.assertEqual(self.provider.calls, [])

    def test_an_unresolvable_route_is_an_explicit_error_that_falls_back_nowhere(self):
        self._write_store({
            "bad-url": self._provider("ftp://example.com/v1", "k", "Bad"),
            "no-key": self._provider(self.first.base_url, "", "NoKey"),
            "loopback": self._provider(f"http://127.0.0.1:{proxy.PROXY_PORT}/v1", "k", "Loop"),
        })

        cases = [("unknown-registry", "ghost", self.FIRST),
                 ("unknown-endpoint", self.REGISTRY, "c" * 32),
                 ("missing-key", self.REGISTRY, "no-key"),
                 ("bad-url", self.REGISTRY, "bad-url"),
                 ("loopback", self.REGISTRY, "loopback")]
        for label, registry, endpoint in cases:
            with self.subTest(label):
                status, body = self.proxy_server.post(
                    "/v1/chat/completions", PAYLOAD,
                    headers=_identity_headers(conversation=f"conv-{label}", turn=f"turn-{label}",
                                              registry=registry, endpoint=endpoint,
                                              destination=DESTINATION))
                self.assertEqual(status, 502)
                self.assertEqual(body["error"]["type"], "mercury_proxy_error")

        self.assertEqual(self.first.calls, [])
        self.assertEqual(self.second.calls, [])
        self.assertEqual(self.provider.calls, [])

    def test_a_claim_with_no_route_keeps_the_default_upstream(self):
        self._write_store({self.FIRST: self._provider(self.first.base_url, "key-first", "First")})
        self.provider.script = [_final("default answer")]

        status, body = self.proxy_server.post("/v1/chat/completions", PAYLOAD,
                                              headers=_identity_headers())

        self.assertEqual(status, 200)
        self.assertEqual(body["choices"][0]["message"]["content"], "default answer")
        self.assertEqual(self.provider.headers[0]["authorization"], "Bearer sk-test")
        self.assertEqual(self.first.calls, [])

    def test_a_routed_core_route_error_never_uses_the_default_upstream(self):
        admission = identity.Admission(MYCELIUM, CONVERSATION, TURN, str(int(time.time())),
                                       "0" * 64, registry="ghost", endpoint=self.FIRST)

        with self.assertRaises(core_routes.CoreRouteError):
            proxy._upstream(PAYLOAD, admission)

    def test_a_turn_whose_upstream_no_longer_matches_the_signed_destination_is_refused(self):
        # The registry store now resolves this endpoint to the first provider, but the host
        # signed a different destination: the proxy refuses before any upstream request.
        self._write_store({self.FIRST: self._provider(self.first.base_url, "key-first", "First")})
        self.first.script = [_final("never")]
        elsewhere = core_routes.fingerprint("https://elsewhere.invalid/v1")

        status, body = self.proxy_server.post(
            "/v1/chat/completions", PAYLOAD,
            headers=_identity_headers(registry=self.REGISTRY, endpoint=self.FIRST,
                                      destination=elsewhere))

        self.assertEqual(status, 502)
        self.assertEqual(body["error"]["type"], "mercury_proxy_error")
        self.assertEqual(self.first.calls, [])
        self.assertEqual(self.provider.calls, [])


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

    def test_switch_requires_fresh_turn_and_preserves_endpoint_pins(self):
        now = time.time()

        def admit(turn, endpoint, destination):
            return self._verify(_identity_headers(turn=turn, issued=now, registry="main",
                                                  endpoint=endpoint * 32, destination=destination), now)

        admit("turn-a", "a", DESTINATION)
        with self.assertRaises(identity.IdentityRejection):
            admit("turn-a", "b", "f" * 64)
        admit("turn-b", "b", "f" * 64)
        with self.assertRaises(identity.IdentityRejection):
            admit("turn-c", "a", "f" * 64)
        admit("turn-c", "a", DESTINATION)

    def test_a_rollover_that_changes_the_destination_is_refused(self):
        now = time.time()
        routed = dict(registry="main", endpoint="a" * 32)
        self._verify(_identity_headers(turn="turn-a", issued=now, destination=DESTINATION, **routed),
                     now)

        with self.assertRaises(identity.IdentityRejection) as caught:
            self._verify(_identity_headers(turn="turn-b", issued=now, destination="f" * 64,
                                           **routed), now)

        self.assertEqual(caught.exception.status, 403)

    def test_a_rollover_that_keeps_the_destination_is_admitted(self):
        now = time.time()
        routed = dict(registry="main", endpoint="a" * 32)
        self._verify(_identity_headers(turn="turn-a", issued=now, destination=DESTINATION, **routed),
                     now)

        successor = _identity_headers(turn="turn-b", issued=now, destination=DESTINATION, **routed)
        self.assertEqual(self._verify(successor, now).turn, "turn-b")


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

    def test_an_identity_row_with_no_origin_text_is_recorded_claimed_and_receipted(self):
        # The native conversation runtime sends the user turn as content parts, so the proxy has
        # no originating text to stamp; the verified identity alone must record both rows and the
        # bound row must owe the admitted conversation its acceptance receipt.
        dispatch_id = self.registry.create(surface="ide", message="audit", session_id=TURN,
                                           conversation_id=CONVERSATION, core_id="worker-core")
        admitted = self._admission(CONVERSATION, TURN)
        ident = self.registry.record_notify_request(dispatch_id, "", admission=admitted)
        self.registry.record_dispatch_origin(dispatch_id, "", admission=admitted)

        self.assertEqual([r["id"] for r in notify.claim_notify_requests("", CONVERSATION)], [ident])
        self.assertEqual(
            [r["dispatch_id"] for r in notify.claim_origin_requests("", CONVERSATION)],
            [dispatch_id])
        # The text-keyed legacy reads never see an identity row, empty text or not.
        self.assertEqual(self.registry.pending_notify_requests(""), [])
        self.assertEqual(self.registry.pending_origin_requests(""), [])

        bound = notify.bind_dispatch_origins(
            "thread-1", {"platform": "discord", "chat_id": "chan-1", "user_id": "123"},
            question="", conversation_id=CONVERSATION)
        self.assertEqual(bound, [dispatch_id])
        self.assertEqual(self.registry.receipt_targets(), [])

    def test_the_legacy_route_still_needs_the_originating_text(self):
        with self.assertRaises(ValueError):
            self.registry.record_notify_request("d-legacy", "")
        self.registry.record_dispatch_origin("d-legacy", "")

        self.assertEqual(self.registry.pending_notify_requests(""), [])
        self.assertEqual(self.registry.pending_origin_requests(""), [])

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


class _RecordingAdapter:
    """A recording outbound adapter: no conversation, no turn, just a send."""

    def __init__(self):
        self.sent = []

    async def send(self, chat_id, content, reply_to=None, metadata=None, **kwargs):
        self.sent.append((chat_id, content))
        return SimpleNamespace(success=True, message_id="sent", error=None)


class _DeliveryRunner:
    def __init__(self, adapter):
        self.adapter = adapter

    def _delivery_adapter_for(self, source):
        return self.adapter


class ConversationTurnBindingTest(_IdentityStackTestCase):
    """One registry, both real halves: the proxy stamps admitted rows, the chat turn binds them.

    The model's tool calls run in the proxy process, which records each notify request and
    dispatch origin under the request's verified identity; the host chat turn alone holds the
    thread key and the verified inbound origin, so it binds those rows by the admitted
    conversation. Nothing here patches Mercury's own binding code: the turn calls the same
    ``notify`` entry points ``gateway.handle_mercury_event`` does.
    """

    QUESTION = "tell me when the audit is done"
    ORIGIN = {"platform": "discord", "chat_id": "chan-1", "thread_id": None, "scope_id": None,
              "user_id": "u-1", "profile": None}

    async def _bind_turn(self, adapter, conversation_id=CONVERSATION):
        """Bind the admitted rows exactly as the host chat turn does, off the same live API."""
        notifier = notify.MercuryNotifier(interval=0.01, startup_delay=0)
        runner = _DeliveryRunner(adapter)
        bound = notify.bind_dispatch_origins("thread", self.ORIGIN, question=self.QUESTION,
                                             conversation_id=conversation_id)
        await notifier.deliver_receipts(runner, bound)
        await notifier.bind_requests(
            runner, question=self.QUESTION, thread_key="thread", origin=self.ORIGIN,
            conversation_uid=conversation_id,
            requests=notify.claim_notify_requests(self.QUESTION, conversation_id))
        return bound

    def _admitted_turn(self, content=None):
        """One signed HTTP turn whose model starts a dispatch and asks to be notified of it."""
        seed = self.registry.create(surface="ide", message="seed", conversation_id=CONVERSATION,
                                    session_id=TURN, core_id="worker-core")
        self.provider.script = [
            _tool_calls(_call("lantern_worker_start",
                              {"message": "audit the proxy", "surface": "ide",
                               "requires": ["research"]}, "w-1"),
                        _call("lantern_worker_notify", {"dispatch_id": seed}, "n-1")),
            _final("Noted."),
        ]
        status, _body = self.proxy_server.post(
            "/v1/chat/completions",
            {"model": MODEL,
             "messages": [{"role": "user",
                           "content": self.QUESTION if content is None else content}]},
            headers=_identity_headers())
        self.assertEqual(status, 200)
        return seed

    def test_the_turn_binds_the_admitted_notify_and_origin_rows_by_its_conversation(self):
        seed = self._admitted_turn()

        # The proxy stamped both rows with the verified identity, not the legacy NULL columns.
        notify_rows = self.registry.identity_notify_requests(CONVERSATION)
        self.assertEqual([r["dispatch_id"] for r in notify_rows], [seed])
        self.assertEqual((notify_rows[0]["mycelium"], notify_rows[0]["conversation_id"],
                          notify_rows[0]["turn_id"]), (MYCELIUM, CONVERSATION, TURN))
        origin_rows = self.registry.identity_origin_requests(CONVERSATION)
        self.assertEqual(len(origin_rows), 1)
        started = origin_rows[0]["dispatch_id"]
        # A legacy prompt-text read of the same words sees neither row.
        self.assertEqual(self.registry.pending_notify_requests(self.QUESTION), [])
        self.assertEqual(self.registry.pending_origin_requests(self.QUESTION), [])

        # The host chat turn owns the admitted conversation; it binds the rows by it.
        asyncio.run(self._bind_turn(_RecordingAdapter()))

        self.assertEqual(self.registry.identity_notify_requests(CONVERSATION), [])
        self.assertEqual(self.registry.identity_origin_requests(CONVERSATION), [])
        watches = {w["dispatch_id"]: w for w in self.registry.pending_watches()}
        self.assertIn(seed, watches)
        self.assertEqual(watches[seed]["chat_id"], "chan-1")
        targets = {t["dispatch_id"]: t for t in self.registry.pending_decision_targets()}
        self.assertEqual(set(targets), {started})
        self.assertEqual(targets[started]["chat_id"], "chan-1")

    def test_a_part_shaped_user_turn_binds_without_posting_a_discord_receipt(self):
        # The native conversation runtime sends the user turn as an array of content parts, so the
        # proxy sees no origin text at all; the verified identity alone must stamp both rows, the
        # host turn must bind them by its admitted conversation, and the receipt stays internal.
        seed = self._admitted_turn([{"type": "text", "text": self.QUESTION}])

        notify_rows = self.registry.identity_notify_requests(CONVERSATION)
        self.assertEqual([r["dispatch_id"] for r in notify_rows], [seed])
        self.assertEqual(notify_rows[0]["origin_question"], "")
        origin_rows = self.registry.identity_origin_requests(CONVERSATION)
        self.assertEqual(len(origin_rows), 1)
        started = origin_rows[0]["dispatch_id"]

        adapter = _RecordingAdapter()
        asyncio.run(self._bind_turn(adapter))

        self.assertEqual(self.registry.identity_notify_requests(CONVERSATION), [])
        self.assertEqual(self.registry.identity_origin_requests(CONVERSATION), [])
        self.assertEqual([w["dispatch_id"] for w in self.registry.pending_watches()], [seed])
        self.assertEqual([t["dispatch_id"] for t in self.registry.pending_decision_targets()],
                         [started])
        receipts = [text for _chat, text in adapter.sent if "was accepted and started" in text]
        self.assertEqual(receipts, [])


if __name__ == "__main__":
    unittest.main()
