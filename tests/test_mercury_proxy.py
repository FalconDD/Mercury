"""Mercury tool proxy: upstream model catalogue passthrough and multimodal input.

Run with scripts/run_tests.sh tests/test_mercury_proxy.py.
"""
import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from mercury import proxy

CATALOG = {"object": "list", "data": [
    {"id": "deepseek/deepseek-v4.1-flash-1214", "name": "DeepSeek V4.1 Flash",
     "architecture": {"input_modalities": ["text", "image"], "modality": "text+image->text"}},
    {"id": "text/only", "architecture": {"input_modalities": ["text"]}},
]}

IMAGE_MESSAGE = [
    {"role": "system", "content": "sys"},
    {"role": "user", "content": [
        {"type": "text", "text": "what is this?"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
    ]},
]


class UpstreamServer:
    """A local stand-in for the upstream OpenAI-compatible endpoint."""

    def __init__(self, payload, status=200):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                outer.requests.append((self.path, self.headers.get("Authorization")))
                body = json.dumps(outer.payload).encode()
                self.send_response(outer.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                pass

        self.payload = payload
        self.status = status
        self.requests = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.server.server_port}/v1"

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)


class ProxyServer:
    """The proxy's own HTTP handler, bound to a loopback port for one test."""

    def __init__(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), proxy.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def get(self, path):
        url = f"http://127.0.0.1:{self.server.server_port}{path}"
        try:
            with urllib.request.urlopen(url, timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.loads(error.read().decode("utf-8"))

    def post(self, path, payload):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.server.server_port}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.loads(error.read().decode("utf-8"))

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)


class CatalogueRouteTest(unittest.TestCase):
    def setUp(self):
        self.upstream = UpstreamServer(CATALOG)
        self.addCleanup(self.upstream.close)
        self.proxy_server = ProxyServer()
        self.addCleanup(self.proxy_server.close)
        for patcher in (patch.object(proxy, "UPSTREAM_BASE", self.upstream.base_url),
                        patch.object(proxy, "upstream_key", return_value="")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_models_forwards_upstream_rows_with_architecture_metadata(self):
        status, body = self.proxy_server.get("/v1/models")
        self.assertEqual(status, 200)
        self.assertEqual(body, CATALOG)
        self.assertEqual(body["data"][0]["architecture"]["input_modalities"], ["text", "image"])
        self.assertEqual(self.upstream.requests, [("/v1/models", None)])

    def test_models_sends_the_configured_bearer_key(self):
        with patch.object(proxy, "upstream_key", return_value="sk-upstream"):
            status, _ = self.proxy_server.get("/models")
        self.assertEqual(status, 200)
        self.assertEqual(self.upstream.requests[-1][1], "Bearer sk-upstream")

    def test_upstream_failure_is_reported_as_bad_gateway(self):
        failing = UpstreamServer({"error": "boom"}, status=500)
        self.addCleanup(failing.close)
        with patch.object(proxy, "UPSTREAM_BASE", failing.base_url):
            status, body = self.proxy_server.get("/v1/models")
        self.assertEqual(status, 502)
        self.assertEqual(body["error"]["type"], "mercury_proxy_error")


class ForwardingTest(unittest.TestCase):
    def test_image_parts_and_model_pass_through_unchanged(self):
        captured = {}

        def fake(payload):
            captured.update(payload)
            return {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}

        with patch.object(proxy, "_upstream", fake):
            response = proxy.run_chat({"model": "deepseek/deepseek-v4.1-flash-1214", "messages": IMAGE_MESSAGE})

        self.assertEqual(response["choices"][0]["message"]["content"], "ok")
        self.assertEqual(captured["model"], "deepseek/deepseek-v4.1-flash-1214")
        self.assertEqual(captured["messages"][1]["content"][1]["image_url"]["url"],
                         "data:image/png;base64,AAAA")
        self.assertFalse(captured["stream"])

    def test_tool_loop_keeps_the_original_image_part(self):
        calls = []

        def fake(payload):
            calls.append(payload)
            if len(calls) == 1:
                return {"choices": [{"message": {"role": "assistant", "tool_calls": [
                    {"id": "call-1", "type": "function",
                     "function": {"name": "skills_list", "arguments": "{}"}}]}}]}
            return {"choices": [{"message": {"role": "assistant", "content": "done"}}]}

        payload = {"model": "deepseek/deepseek-v4.1-flash-1214", "messages": IMAGE_MESSAGE,
                   "tools": [{"type": "function", "function": {"name": "custom"}}]}
        with patch.object(proxy, "_upstream", fake), \
             patch.object(proxy, "_run_internal_tool", return_value="[]"):
            response = proxy.run_chat(payload)

        self.assertEqual(response["choices"][0]["message"]["content"], "done")
        self.assertEqual(calls[1]["model"], "deepseek/deepseek-v4.1-flash-1214")
        self.assertEqual(calls[1]["messages"][1]["content"][1]["type"], "image_url")


class ToolLoopLimitTest(unittest.TestCase):
    """The 02:27 JST failure: a turn the model cannot finish with one answer.

    Pre-fix Mercury exposed no review tool, so a chat asking for a historical
    review left the model calling the tools it did have, forever, until the
    proxy's own loop budget ran out. The turn then failed (Control Room reports
    it as "The model did not provide a final answer after tool use") instead of
    returning, and no review work was ever enqueued.
    """

    def _chat_that_only_calls_tools(self):
        def upstream(payload):
            return {"choices": [{"message": {"role": "assistant", "tool_calls": [
                {"id": "call-1", "type": "function",
                 "function": {"name": "skills_list", "arguments": "{}"}}]}}]}
        return upstream

    def _request(self):
        # A real Control Room card-chat turn supplies tools (e.g. its recall tool),
        # which is exactly what keeps the proxy from passing the call straight through.
        return {"model": "deepseek/deepseek-v4.1-flash-1214",
                "messages": [{"role": "user", "content": "review your inherited history now"}],
                "tools": [{"type": "function", "function": {"name": "recall_memory"}}]}

    def test_a_model_that_never_answers_exhausts_the_tool_loop(self):
        calls = []

        def upstream(payload):
            calls.append(payload)
            return self._chat_that_only_calls_tools()(payload)

        with patch.object(proxy, "_upstream", upstream), \
             patch.object(proxy, "_run_internal_tool", return_value="[]"):
            with self.assertRaises(RuntimeError) as caught:
                proxy.run_chat(self._request())

        self.assertIn("tool loop exceeded its limit", str(caught.exception))
        self.assertEqual(len(calls), proxy.MAX_LOOP)

    def test_the_exhausted_loop_reaches_control_room_as_bad_gateway(self):
        server = ProxyServer()
        self.addCleanup(server.close)
        with patch.object(proxy, "_upstream", self._chat_that_only_calls_tools()), \
             patch.object(proxy, "_run_internal_tool", return_value="[]"):
            status, body = server.post("/v1/chat/completions", self._request())

        self.assertEqual(status, 502)
        self.assertEqual(body["error"]["type"], "mercury_proxy_error")
        self.assertIn("tool loop exceeded its limit", body["error"]["message"])


if __name__ == "__main__":
    unittest.main()
