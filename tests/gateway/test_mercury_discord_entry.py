"""Real DiscordAdapter entry reaches Mercury without Hermes' native turn path."""
import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.session import SessionSource
from plugins.platforms.discord.adapter import DiscordAdapter


class MercuryDiscordEntryTest(unittest.IsolatedAsyncioTestCase):
    async def test_discord_adapter_entry_reaches_mercury_and_bypasses_native_hooks(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "HERMES_HOME": tmp,
                "MERCURY_CHAT_ENABLED": "1",
                "MERCURY_PERSONAL_ROOT": os.path.join(tmp, "unused-personal-root"),
                "MERCURY_STATE_DB": os.path.join(tmp, "mercury.sqlite3"),
                "MERCURY_PRESET_ID": "test-preset",
            }
            with patch.dict(os.environ, env):
                runner = GatewayRunner(GatewayConfig(platforms={
                    Platform.DISCORD: PlatformConfig(enabled=True, typing_indicator=False),
                }))
                adapter = DiscordAdapter(PlatformConfig(enabled=True, typing_indicator=False))
                sent = []

                async def fake_send(chat_id, content, reply_to=None, metadata=None, **kwargs):
                    sent.append((chat_id, content, reply_to, metadata))
                    return SimpleNamespace(success=True, message_id="sent", error=None)

                adapter.send = fake_send

                async def no_typing(*args, **kwargs):
                    return None

                adapter.send_typing = no_typing
                runner.adapters = {Platform.DISCORD: adapter}
                runner._is_user_authorized = lambda source, **kwargs: True
                adapter.set_message_handler(runner._handle_message)

                source = SessionSource(platform=Platform.DISCORD, chat_type="dm",
                                       chat_id="mercury-entry-chat", user_id="mercury-entry-user")
                event = MessageEvent(text="mercury entry test", message_type=MessageType.TEXT,
                                     source=source, message_id="mercury-entry-message")
                calls = []

                def fail_native(label):
                    def fail(*args, **kwargs):
                        calls.append(label)
                        raise AssertionError(f"{label} must not run in Mercury chat mode")
                    return fail

                def fake_send_chat(self, thread_key, question, files=None):
                    calls.append(("mercury_chat", thread_key, question))
                    return {"reply": "mercury-entry-ok", "conversationId": "conv-test", "memoryWarning": False}

                with patch("gateway.run_turn_setup_guard.run_preagent_setup", fail_native("preagent_setup")), \
                     patch("gateway.run_inbound_hooks.hold_for_inflight_compression", fail_native("compression_hold")), \
                     patch("mercury.gateway.MercuryChat.send", new=fake_send_chat):
                    await adapter.handle_message(event)
                    deadline = asyncio.get_running_loop().time() + 10
                    while not sent and asyncio.get_running_loop().time() < deadline:
                        tasks = [t for t in list(getattr(adapter, "_session_tasks", {}).values()) if not t.done()]
                        if tasks:
                            await asyncio.gather(*tasks, return_exceptions=True)
                        if not sent:
                            await asyncio.sleep(0.05)

                self.assertTrue(sent, "Discord adapter did not deliver the Mercury reply")
                # The operator receives the model's answer alone; the host-recorded provenance
                # goes to Mercury's diagnostics journal instead (see mercury/provenance.py).
                self.assertEqual(sent[0][1].rstrip(), "mercury-entry-ok", f"Unexpected reply: {sent[0][1]!r}")
                self.assertEqual(sent[0][2], "mercury-entry-message")
                journal = Path(tmp) / "diagnostics" / "provenance.jsonl"
                self.assertTrue(journal.is_file(), "the turn's host provenance was not recorded")
                self.assertTrue(journal.read_text(encoding="utf-8").strip())
                self.assertTrue(any(isinstance(call, tuple) and call[0] == "mercury_chat" for call in calls))
                self.assertFalse(any(call in {"preagent_setup", "compression_hold"} for call in calls))


if __name__ == "__main__":
    unittest.main()
