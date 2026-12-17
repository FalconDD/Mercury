"""Mercury Discord/chat path.

When MERCURY_CHAT_ENABLED=1, Discord turns are routed here instead of the
native Hermes agent loop. Control Room's dedicated personal host owns the
fresh-turn request, continuation receipts and Mycelium capture; this module
only maps Discord threads to Control Room conversations and delivers replies.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path

from .control_room import ControlRoomClient, ControlRoomError, resolve_preset
from .proxy import DISPATCHES

HOME = Path.home()
DEFAULT_CONFIG = HOME / ".local/share/mercury/config.json"


def _config():
    data = {}
    try:
        data = json.loads(DEFAULT_CONFIG.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    return {
        "personal_root": os.environ.get("MERCURY_PERSONAL_ROOT") or data.get("personal_root")
        or str(HOME / ".local/share/mercury/mycelium"),
        "personal_port": int(os.environ.get("MERCURY_PERSONAL_PORT") or data.get("personal_port") or 8877),
        "preset_id": os.environ.get("MERCURY_PRESET_ID") or data.get("preset_id"),
        "preset_name": os.environ.get("MERCURY_PRESET_NAME") or data.get("preset_name") or "Mercury · DeepSeek",
    }


def _thread_key(source):
    platform = getattr(getattr(source, "platform", None), "value", None) or str(getattr(source, "platform", ""))
    return "|".join(str(value or "") for value in (
        platform, getattr(source, "chat_id", ""), getattr(source, "thread_id", ""),
        getattr(source, "user_id", ""),
    ))


def _attachment_entries(event):
    entries = []
    urls = list(getattr(event, "media_urls", []) or [])
    types = list(getattr(event, "media_types", []) or [])
    names = list(getattr(event, "media_filenames", []) or [])
    for index, raw_path in enumerate(urls):
        path = Path(raw_path)
        if not path.is_file():
            continue
        name = names[index] if index < len(names) and names[index] else path.name
        mime = types[index] if index < len(types) and types[index] else "application/octet-stream"
        try:
            data = path.read_bytes()
        except OSError:
            continue
        if len(data) > 3 * 1024 * 1024:
            continue
        encoded = base64.b64encode(data).decode("ascii")
        if mime.startswith("image/"):
            entries.append({"name": name, "mime": mime, "data": encoded})
        elif mime.startswith("text/") or path.suffix.lower() in {".txt", ".md", ".py", ".json", ".csv", ".rs", ".cs", ".js", ".ts", ".yaml", ".yml"}:
            try:
                entries.append({"name": name, "mime": mime, "text": data.decode("utf-8")})
            except UnicodeDecodeError:
                entries.append({"name": name, "mime": mime, "data": encoded})
        else:
            entries.append({"name": name, "mime": mime, "data": encoded})
    return entries


class MercuryChat:
    def __init__(self, config=None):
        self.config = config or _config()
        self.client = ControlRoomClient(self.config["personal_root"], port=self.config["personal_port"])

    def _preset(self):
        if self.config.get("preset_id"):
            return self.config["preset_id"]
        return resolve_preset(self.client, self.config.get("preset_name"))["id"]

    def send(self, thread_key, question, files=None):
        mind = self.client.personal_ai()
        if not mind:
            raise ControlRoomError(503, "The personal mind has not been created on the dedicated personal host.")
        preset_id = self._preset()
        conversation_id = DISPATCHES.conversation(thread_key)
        result = self.client.simple_chat(
            mind["id"], preset_id, question, conversation_id=conversation_id,
            files=files or None, remember=True,
        )
        returned = result.get("conversationId")
        if returned and returned != conversation_id:
            DISPATCHES.set_conversation(thread_key, returned)
        return result


async def handle_mercury_event(runner, event, source):
    """Run one Discord chat turn through the dedicated personal Control Room host."""
    try:
        chat = MercuryChat()
        files = _attachment_entries(event)
        result = await asyncio.to_thread(chat.send, _thread_key(source), str(event.text or ""), files)
        reply = str(result.get("reply") or "")
        if result.get("memoryWarning") and reply:
            reply += "\n\n*(Note: this exchange could not be saved to memory.)*"
        if not reply.strip():
            reply = "I couldn't produce a reply this turn. Nothing was claimed as saved."
    except ControlRoomError as error:
        reply = f"My personal Mycelium is unavailable right now, so I can't answer with memory-backed conversation. Nothing was saved. ({error})"
    except (OSError, RuntimeError, ValueError) as error:
        reply = f"Mercury could not complete the chat turn. Nothing was claimed as saved. ({error})"
    adapter = runner._delivery_adapter_for(source)
    if adapter is None:
        return None
    metadata = runner._event_thread_metadata(event, source)
    reply_to = runner._reply_anchor_for_event(event)
    await adapter.send(source.chat_id, reply, reply_to=reply_to, metadata=metadata)
    return {"final_response": reply, "messages": [], "tools": [], "api_calls": 0, "mercury": True}
