"""Mercury Discord/chat and explicit local-task entry points.

When MERCURY_CHAT_ENABLED=1, Discord turns are routed here before Hermes'
native session, prompt, memory, persona and compression machinery. Ordinary
chat uses Control Room simple-chat; an explicit validated local task uses the
personal Control Room native runtime and Mercury's durable host state machine.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
from pathlib import Path

from .control_room import ControlRoomClient, ControlRoomError, resolve_preset
from .proxy import DISPATCHES

logger = logging.getLogger(__name__)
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


def _parse_command(text):
    stripped = str(text or "").lstrip()
    if not stripped.startswith("/"):
        return None, ""
    head, _, rest = stripped[1:].partition(" ")
    return head.strip().lower(), rest.strip()


def _task_service(runner):
    service = getattr(runner, "_mercury_task_service", None)
    if service is None:
        from .local_tasks import MercuryTaskService
        service = MercuryTaskService()
        setattr(runner, "_mercury_task_service", service)
    return service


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


async def handle_mercury_inbound(runner, event, source, is_internal=False):
    """Early Mercury entry point: no native Hermes session/prompt/compression path."""
    if is_internal:
        return None
    thread_key = _thread_key(source)
    service = _task_service(runner)
    await service.recover(runner, source, thread_key)
    task = service.store.active_task(thread_key)
    text = str(event.text or "")
    command, args = _parse_command(text)

    if task is not None:
        if command == "status":
            return await service.status_text(runner, source, thread_key)
        if command == "steer":
            if not args:
                return "Usage: /steer <message>"
            return await service.steer(runner, source, thread_key, args)
        if command == "ripcord":
            return await service.ripcord(runner, source, thread_key)
        if command == "cancel":
            return await service.cancel(runner, source, thread_key)
        if command in ("approve", "deny"):
            return await service.decide(runner, source, thread_key, command)
        if command:
            return "That command isn't available in Mercury local-task mode. Use /status, /steer, /ripcord, or /cancel."
        if task.get("awaiting_user"):
            resumed = await service.resume_after_user(runner, source, thread_key, text)
            if resumed is not None:
                return resumed
        files = _attachment_entries(event)
        service.store.enqueue(thread_key, text, files, event.message_id, source.user_id)
        return "Queued for conversation when the local task finishes."

    if command:
        if command == "status":
            return "Chat mode — no active local task."
        if command == "steer":
            return "No active local task to steer."
        if command == "cancel":
            return "No active local task to cancel."
        if command == "ripcord":
            return "No active local task."
        if command in ("approve", "deny"):
            return "No active local task approval is pending."
        return "That command isn't available in Mercury chat. Available: /status, /cancel, /steer, /ripcord."
    return await handle_mercury_event(runner, event, source)


async def handle_mercury_event(runner, event, source):
    """Run one Discord chat turn, then honour a validated local-task request."""
    thread_key = _thread_key(source)
    text = str(event.text or "")
    try:
        chat = MercuryChat()
        files = _attachment_entries(event)
        result = await asyncio.to_thread(chat.send, thread_key, text, files)
        reply = str(result.get("reply") or "")
        if result.get("memoryWarning") and reply:
            reply += "\n\n*(Note: this exchange could not be saved to memory.)*"
        if not reply.strip():
            reply = "I couldn't produce a reply this turn. Nothing was claimed as saved."
    except ControlRoomError as error:
        reply = f"My personal Mycelium is unavailable right now, so I can't answer with memory-backed conversation. Nothing was saved. ({error})"
        return reply
    except (OSError, RuntimeError, ValueError) as error:
        reply = f"Mercury could not complete the chat turn. Nothing was claimed as saved. ({error})"
        return reply

    try:
        service = _task_service(runner)
        pending = service.store.pending_request(text)
        if pending is not None:
            conversation_id = result.get("conversationId") or DISPATCHES.conversation(thread_key)
            try:
                task = service.start_requested_task(runner, source, thread_key, pending, conversation_id)
            except (ControlRoomError, OSError, RuntimeError, ValueError) as error:
                service.store.consume_request(pending["id"], thread_key)
                reply += f"\n\n*(I couldn't start a local task: {error})*"
            else:
                reply += (
                    "\n\nSwitching to local agentic mode — objective: " + task["objective"] +
                    ".\nOrdinary messages are queued for conversation while it runs. "
                    "Use /status, /steer, /ripcord, or /cancel."
                )
    except Exception:
        logger.exception("Mercury local-task request handling failed after chat turn")
    return reply
