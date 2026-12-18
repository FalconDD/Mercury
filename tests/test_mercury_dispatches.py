"""Read-only dispatch registry tools, abbreviation resolution and pagination.

Run with scripts/run_tests.sh tests/test_mercury_dispatches.py (or
``python3 -m unittest tests.test_mercury_dispatches``).
"""
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mercury import proxy
from mercury.control_room import ControlRoomError
from mercury.gateway import handle_mercury_inbound, _thread_key
from mercury.local_tasks import MercuryTaskService


def _insert(db_path, dispatch_id, *, surface="ide", status="running", answer=None,
            message="task", session_id=None, created=None, core_id="core-1"):
    now = created if created is not None else time.time()
    with sqlite3.connect(db_path) as db:
        db.execute(
            "INSERT INTO dispatches(id,surface,status,worker_mind,conversation_id,session_id,"
            "message,answer,error,created,updated,core_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (dispatch_id, surface, status, "mind", None, session_id, message, answer, None,
             now, now, core_id),
        )


class DispatchRegistryTests(unittest.TestCase):
    """The registry is the operational source of truth; every read is registry-only."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.registry = proxy.Dispatches(Path(tmp.name) / "dispatch.sqlite3")
        patcher = patch.object(proxy, "DISPATCHES", self.registry)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.db_path = self.registry.path

    def test_list_dispatches_with_filters_and_limit(self):
        _insert(self.db_path, "a" * 32, surface="ide", status="running", message="first task", created=100.0)
        _insert(self.db_path, "b" * 32, surface="workbench", status="completed",
                message="second task", answer="done", created=200.0)
        _insert(self.db_path, "c" * 32, surface="workbench", status="failed",
                message="third task", created=300.0)

        listing = proxy.lantern_dispatches(limit=10)
        self.assertEqual(listing["count"], 3)
        # Newest first.
        self.assertEqual([d["id"] for d in listing["dispatches"]], ["c" * 32, "b" * 32, "a" * 32])
        newest = listing["dispatches"][0]
        self.assertEqual(newest["surface"], "workbench")
        self.assertEqual(newest["status"], "failed")
        self.assertFalse(newest["result_available"])
        self.assertIn("message", newest)
        self.assertIn("created", newest)
        self.assertIn("updated", newest)
        self.assertIn("core_id", newest)

        self.assertEqual(proxy.lantern_dispatches(limit=1)["count"], 1)
        completed = proxy.lantern_dispatches(state="completed")
        self.assertEqual([d["id"] for d in completed["dispatches"]], ["b" * 32])
        self.assertTrue(completed["dispatches"][0]["result_available"])
        self.assertEqual(proxy.lantern_dispatches(surface="ide")["dispatches"][0]["id"], "a" * 32)
        self.assertEqual(proxy.lantern_dispatches(state="completed", surface="ide")["count"], 0)
        # An oversized limit is clamped, not rejected.
        self.assertEqual(proxy.lantern_dispatches(limit=9999)["count"], 3)

    def test_unique_prefix_resolves_and_ambiguous_prefix_lists_candidates(self):
        _insert(self.db_path, "abc111" + "0" * 26, status="completed", answer="one")
        _insert(self.db_path, "abc222" + "0" * 26, status="completed", answer="two")
        _insert(self.db_path, "xyz333" + "0" * 26, status="running")

        resolved = proxy.lantern_status("xyz333", refresh=False)
        self.assertEqual(resolved["id"], "xyz333" + "0" * 26)
        self.assertIsNone(resolved.get("error"))

        ambiguous = proxy.lantern_status("abc", refresh=False)
        self.assertIn("error", ambiguous)
        self.assertIn("Ambiguous", ambiguous["error"])
        self.assertEqual({c["id"] for c in ambiguous["candidates"]},
                         {"abc111" + "0" * 26, "abc222" + "0" * 26})
        self.assertNotIn("id", ambiguous)  # never silently picks one of several matches

        # An exact full id still wins even when it is also a prefix of another.
        _insert(self.db_path, "abc", status="cancelled")
        self.assertEqual(proxy.lantern_status("abc", refresh=False)["id"], "abc")

        unknown = proxy.lantern_status("nope", refresh=False)
        self.assertIn("No dispatch matches", unknown["error"])
        self.assertNotIn("candidates", unknown)
        self.assertIn("No dispatch matches", proxy.lantern_result("nope")["error"])

    def test_status_reads_while_worker_is_busy_or_ide_occupied(self):
        dispatch_id = self.registry.create(surface="ide", message="delegated", session_id="session-1")
        with patch.object(proxy.WORKER, "request",
                          side_effect=ControlRoomError(409, "The IDE workspace is occupied by an active turn.")):
            result = proxy.lantern_status(dispatch_id)
            listing = proxy.lantern_dispatches()
            fetched = proxy.lantern_result(dispatch_id)
        # The stored record is returned; the live read failing is a note, not a failure.
        self.assertEqual(result["id"], dispatch_id)
        self.assertEqual(result["status"], "running")
        self.assertEqual(result["execution"], "running")
        self.assertIsNone(result.get("error"))
        self.assertIn("refresh_note", result)
        self.assertEqual(listing["count"], 1)
        self.assertEqual(fetched["total_length"], 0)

    def test_terminal_dispatch_reads_never_call_the_worker(self):
        dispatch_id = self.registry.create(surface="ide", message="done", session_id="session-2")
        self.registry.update(dispatch_id, status="completed", answer="finished")
        with patch.object(proxy.WORKER, "request",
                          side_effect=AssertionError("a read must not touch the worker")):
            status = proxy.lantern_status(dispatch_id)
            explicit = proxy.lantern_status(dispatch_id, refresh=False)
            result = proxy.lantern_result(dispatch_id)
        self.assertEqual(status["status"], "completed")
        self.assertEqual(status["execution"], "succeeded")
        self.assertNotIn("refresh_note", status)
        self.assertEqual(explicit["execution"], "succeeded")
        self.assertEqual(result["text"], "finished")

    def test_long_result_paginates_without_losing_content(self):
        answer = "".join(f"[{index:05d}:{'x' * 20}]\n" for index in range(900))
        self.assertGreater(len(answer), proxy.MAX_RESULT_PAGE * 2)
        dispatch_id = self.registry.create(surface="workbench", message="long")
        self.registry.update(dispatch_id, status="completed", answer=answer)

        pages, offset = [], 0
        while True:
            page = proxy.lantern_result(dispatch_id, offset=offset, length=proxy.MAX_RESULT_PAGE)
            self.assertEqual(page["total_length"], len(answer))
            self.assertLessEqual(page["length"], proxy.MAX_RESULT_PAGE)
            pages.append(page["text"])
            if not page["has_more"]:
                self.assertNotIn("next", page)
                break
            self.assertEqual(page["next"],
                             f"lantern_worker_result dispatch_id={dispatch_id} "
                             f"offset={page['offset'] + page['length']} length={proxy.MAX_RESULT_PAGE}")
            offset = page["offset"] + page["length"]
        self.assertGreaterEqual(len(pages), 3)
        self.assertEqual("".join(pages), answer)

        # An explicit page size is honoured and clamped to the hard limit.
        big = proxy.lantern_result(dispatch_id, offset=0, length=10 ** 6)
        self.assertEqual(big["length"], proxy.MAX_RESULT_PAGE_LIMIT)
        self.assertTrue(big["has_more"])
        past_end = proxy.lantern_result(dispatch_id, offset=len(answer) + 10)
        self.assertEqual(past_end["text"], "")
        self.assertFalse(past_end["has_more"])
        self.assertEqual(past_end["total_length"], len(answer))

        # The model-facing path stays bounded and parseable, and its pages also
        # concatenate to the whole result: no silent MAX_TOOL_RESULT truncation.
        raw_pages, offset = [], 0
        while True:
            raw = proxy._run_internal_tool("lantern_worker_result",
                                           {"dispatch_id": dispatch_id, "offset": offset})
            self.assertLess(len(raw), proxy.MAX_TOOL_RESULT)
            self.assertNotIn("[truncated]", raw)
            page = json.loads(raw)
            raw_pages.append(page["text"])
            if not page["has_more"]:
                break
            offset = page["offset"] + page["length"]
        self.assertEqual("".join(raw_pages), answer)

        # The inline status answer is bounded too, with a pointer to the rest.
        status = proxy.lantern_status(dispatch_id, refresh=False)
        self.assertEqual(len(status["answer"]), proxy.MAX_RESULT_PAGE)
        self.assertTrue(status["answer_truncated"])
        self.assertEqual(status["result_length"], len(answer))
        self.assertIn("lantern_worker_result", status["next"])

    def test_execution_success_is_distinct_from_assignment_outcome(self):
        failed_turn = self.registry.create(surface="workbench", message="commissioned work")
        self.registry.update(
            failed_turn, status="completed",
            answer='The precondition could not be met.\n\n{"outcome": "failed", "reason": "no evidence"}',
        )
        status = proxy.lantern_status(failed_turn)
        self.assertEqual(status["execution"], "succeeded")   # the worker turn ran and produced a result
        self.assertEqual(status["assignment"], "failed")     # its own report says the assignment failed
        self.assertEqual(status["outcome"], "failed")

        unreported = self.registry.create(surface="workbench", message="commissioned work")
        self.registry.update(unreported, status="completed", answer="Here is a plain report with no structured field.")
        status = proxy.lantern_status(unreported)
        self.assertEqual(status["execution"], "succeeded")
        self.assertEqual(status["assignment"], "unreported")  # success is never invented
        self.assertIsNone(status["outcome"])

        labelled = self.registry.create(surface="workbench", message="commissioned work")
        self.registry.update(labelled, status="completed", answer="Done.\n\nOutcome: verified and completed")
        self.assertEqual(proxy.lantern_status(labelled)["assignment"], "succeeded")

        transport_failure = self.registry.create(surface="workbench", message="commissioned work")
        self.registry.update(transport_failure, status="failed", error="the worker host refused the turn")
        status = proxy.lantern_status(transport_failure)
        self.assertEqual(status["execution"], "failed")
        self.assertEqual(status["assignment"], "unreported")
        self.assertEqual(status["error"], "the worker host refused the turn")

    def test_dispatch_status_text_is_compact_and_registry_only(self):
        _insert(self.db_path, "d" * 32, surface="ide", status="running", message="investigate lantern", created=100.0)
        with patch.object(proxy.WORKER, "request",
                          side_effect=AssertionError("status text must not touch the worker")):
            text = proxy.dispatch_status_text()
        self.assertIn("Delegated tasks", text)
        self.assertIn("d" * 32, text)
        self.assertIn("investigate lantern", text)
        self.assertIn("lantern_worker_result", text)
        self.assertEqual(len(text.splitlines()), 3)


class AuxiliaryGuardTests(unittest.TestCase):
    """A chat turn keeps Mercury's tools even when its card offers none of its own."""

    def _capture(self, payload):
        seen = {}

        def fake_upstream(body):
            seen.update(body)
            return {"choices": [{"message": {"content": "ok"}}]}

        with patch.object(proxy, "_upstream", side_effect=fake_upstream):
            proxy.run_chat(payload)
        return seen

    def test_tool_free_chat_turn_still_gets_mercury_tools(self):
        seen = self._capture({
            "model": "m",
            "messages": [{"role": "system", "content": "You are a card."},
                         {"role": "user", "content": "status?"}],
        })
        names = {tool["function"]["name"] for tool in seen["tools"]}
        self.assertIn("lantern_worker_status", names)
        self.assertIn("lantern_worker_result", names)
        self.assertIn("lantern_worker_dispatches", names)
        self.assertIn("Mercury conversational tools are available", seen["messages"][0]["content"])

    def test_auxiliary_completions_still_pass_through_untouched(self):
        summary = self._capture({
            "model": "m",
            "messages": [{"role": "system",
                          "content": "You maintain a running summary of a conversation to save context."},
                         {"role": "user", "content": "user: hi"}],
        })
        self.assertNotIn("tools", summary)
        self.assertNotIn("Mercury conversational tools", summary["messages"][0]["content"])

        writer = self._capture({
            "model": "m",
            "messages": [{"role": "system",
                          "content": "Extract durable memory claims supported by the supplied conversation."},
                         {"role": "user", "content": "{}"}],
        })
        self.assertNotIn("tools", writer)

        packing = self._capture({
            "model": "m", "max_tokens": 3000,
            "messages": [{"role": "system", "content": "Group related memory records for retrieval."},
                         {"role": "user", "content": "records"}],
        })
        self.assertNotIn("tools", packing)


class FakeCores:
    def resolve_selected(self, scope, *, key=None):
        if scope == "worker":
            return {"id": "worker-card-1", "name": "Worker Core", "provider": "openai-compatible",
                    "cli": "oh-my-pi", "model": "m"}
        if scope == "local":
            return {"id": "local-card-1", "name": "Local Core", "runtimeId": "r1", "cli": "r1",
                    "provider": "configured"}
        raise AssertionError(scope)


class FakeClient:
    def personal_ai(self):
        return {"id": "mind-1", "name": "Hermes"}

    def request(self, method, path, body=None, timeout=None):
        if "/events?after=" in path:
            return {"events": [], "cursor": 0, "status": "running"}
        raise AssertionError(path)


class StatusCommandTests(unittest.IsolatedAsyncioTestCase):
    """`/status` reports delegated dispatches without depending on a worker."""

    def make_runner(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        workspace = root / "workspace"
        workspace.mkdir()
        registry = proxy.Dispatches(root / "dispatch.sqlite3")
        patcher = patch.object(proxy, "DISPATCHES", registry)
        patcher.start()
        self.addCleanup(patcher.stop)
        config = {
            "state_db": str(root / "state.sqlite3"),
            "personal_root": str(root / "unused"),
            "personal_port": 8877,
            "local_workspace_path": str(workspace),
            "local_workspace_id": "w1",
        }
        service = MercuryTaskService(config, client=FakeClient(), cores=FakeCores())
        service.ensure_watcher = lambda *args, **kwargs: None

        class Adapter:
            def __init__(self):
                self.sent = []

            async def send(self, chat_id, content, reply_to=None, metadata=None, **kw):
                self.sent.append(content)

        class Runner:
            def __init__(self):
                self.adapter = Adapter()
                self._mercury_task_service = service

            def _delivery_adapter_for(self, source):
                return self.adapter

        return Runner(), service, registry

    def source(self):
        return SimpleNamespace(platform="discord", chat_id="c", thread_id=None,
                               user_id="u", message_id="m")

    def status_event(self):
        return SimpleNamespace(text="/status", media_urls=[], media_types=[],
                               media_filenames=[], message_id="t")

    async def test_chat_mode_status_includes_delegated_tasks(self):
        runner, _, registry = self.make_runner()
        dispatch_id = registry.create(surface="workbench", message="review the lantern line")
        registry.update(dispatch_id, status="completed", answer='{"outcome": "succeeded"}')
        with patch.object(proxy.WORKER, "request",
                          side_effect=AssertionError("/status must not touch a worker")):
            reply = await handle_mercury_inbound(runner, self.status_event(), self.source(), False)
        self.assertIn("Chat mode", reply)
        self.assertIn("Delegated tasks", reply)
        self.assertIn(dispatch_id, reply)
        self.assertIn("lantern_worker_result", reply)

    async def test_active_local_task_status_includes_delegated_tasks(self):
        runner, service, registry = self.make_runner()
        thread_key = _thread_key(self.source())
        task = service.store.create_task(
            thread_key=thread_key, objective="Read probe", agreed_scope="read only",
            completion_criteria="report token", originating_conversation_id="conv",
            authorization_reference="auth", workspace_id="w1", runtime_id="r1",
        )
        service.store.update(task["task_id"], state="LOCAL_TASK_ACTIVE",
                             session_id="session-1", task_conversation_id="conv-native-1")
        dispatch_id = registry.create(surface="ide", message="delegated while local task runs")
        reply = await handle_mercury_inbound(runner, self.status_event(), self.source(), False)
        self.assertIn("Read probe", reply)
        self.assertIn("Delegated tasks", reply)
        self.assertIn(dispatch_id, reply)


if __name__ == "__main__":
    unittest.main()
