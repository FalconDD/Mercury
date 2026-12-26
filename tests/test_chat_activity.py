"""Conversational activity must arrive during the turn, even across processes."""
import asyncio
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch

from mercury import chat_activity, gateway, identity, proxy, terminal_outcome
from mercury.control_room import ControlRoomClient


@unittest.skipUnless(hasattr(socket, "AF_UNIX"), "local datagrams")
class ChatActivityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, XDG_RUNTIME_DIR=temp.name)
        env.start()
        self.addCleanup(env.stop)

    async def test_verified_tool_loop_shows_activity_before_the_answer(self):
        observed = threading.Event()
        displays = []

        async def publish(text, mid):
            displays.append((text, mid))
            observed.set()
            return "123"

        def complete(payload):
            if payload["messages"][-1]["role"] == "tool":
                self.assertTrue(observed.wait(3), "activity was delayed until the answer")
                return {"choices": [{"message": {"content": "done"}}]}
            calls = [{"id": str(i), "function": {"name": "skill_view",
                      "arguments": '{"name":"release","instructions":"private"}'}} for i in range(2)]
            return {"choices": [{"message": {"role": "assistant", "tool_calls": calls}}]}

        def request(method, path, body):
            admission = identity.Admission("mind", "conversation", body["requestId"], "1", "sig")
            return proxy.run_chat({"messages": [{"role": "user", "content": "check"}]}, admission)

        client = ControlRoomClient(self.root)
        with patch.object(client, "request", side_effect=request), \
             patch.object(proxy, "_upstream", side_effect=complete) as upstream, \
             patch.object(proxy, "skill_view", return_value={"result": "private"}), \
             patch.object(proxy, "STATE", proxy.ProxyState()):
            result = await chat_activity.run(lambda: client.simple_chat("mind", "core", "check"), publish)
        self.assertEqual(result["choices"][0]["message"]["content"], "done")
        self.assertEqual(upstream.call_count, 2)
        self.assertEqual(displays[-1][0], "📚 Reading skill release (x2)")
        self.assertEqual(sum(not mid for _, mid in displays), 1)
        self.assertEqual(list((self.root / "mercury-activity").iterdir()), [])

    async def test_simultaneous_turns_are_isolated_and_web_is_not_replayed(self):
        barrier = threading.Barrier(2)

        async def turn(label):
            messages = []

            async def publish(text, mid):
                messages.append(text)
                return "123"

            def send():
                barrier.wait(timeout=3)
                path = self.root / "mercury-activity" / chat_activity.request_id.get()
                with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender:
                    for event in [["recall_memories", "private"], ["web_search", label]]:
                        sender.sendto(json.dumps(event).encode(), str(path))
                return {"reply": "done", "webActivity": [{"kind": "search", "label": label}]}

            await chat_activity.run(send, publish)
            self.assertEqual(messages[-1], f"🧠 Recalling memory\n🔍 Searching the web for {label}")

        await asyncio.gather(turn("one"), turn("two"))

    async def test_missing_receiver_and_failed_turn_leave_no_state(self):
        chat_activity.tool_started(None, "skill_view", {"name": "unused"})
        chat_activity.tool_started(identity.Admission("m", "c", "absent", "1", "s"), "skills_list", {})

        def fail():
            raise RuntimeError("provider timeout")

        with self.assertRaisesRegex(RuntimeError, "provider timeout"):
            await chat_activity.run(fail, self.fail)
        self.assertIsNone(chat_activity.request_id.get())
        self.assertEqual(list((self.root / "mercury-activity").iterdir()), [])

    def test_conversation_timeouts(self):
        chat = gateway.MercuryChat(config={"personal_root": self.root, "personal_port": 1}, cores=object())
        self.assertEqual(chat.client.timeout, 600)
        with patch.object(proxy, "upstream_key", return_value="test"), \
             patch.object(proxy.urllib.request, "build_opener") as build:
            build.return_value.open.return_value.__enter__.return_value.read.return_value = b"{}"
            proxy._upstream({})
            self.assertEqual(build.return_value.open.call_args.kwargs["timeout"], 600)
        result = terminal_outcome.classify(status=503, message="The completion provider request timed out.")
        self.assertEqual(result.kind, terminal_outcome.TIMED_OUT)
        self.assertNotIn("unavailable", result.text)
