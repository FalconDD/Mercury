"""Mercury Discord/chat and explicit local-task entry points.

When MERCURY_CHAT_ENABLED=1, Discord turns are routed here before Hermes'
native session, prompt, memory, persona and compression machinery. Ordinary
chat uses Control Room simple-chat; an explicit validated local task uses the
personal Control Room native runtime and Mercury's durable host state machine.
"""
from __future__ import annotations

import asyncio
import base64
import copy
import json
import logging
import os
from pathlib import Path

from .control_room import ControlRoomClient, ControlRoomError
from .cores import CoreDirectory, format_cores
from .history import ArchiveError
from .notify import (bind_dispatch_origins, claim_notify_requests, notifier_for,
                     origin_from_source)
from .proxy import DISPATCHES, dispatch_status_text
from .skills import SkillError, SkillLibrary

logger = logging.getLogger(__name__)
HOME = Path.home()
DEFAULT_CONFIG = HOME / ".local/share/mercury/config.json"
# The personal Control Room's own dashboard, where core selections are edited.
# /settings (and its /options alias) replies with exactly this link.
MERCURY_DASHBOARD_URL = "http://127.0.0.1:8877"
MERCURY_DASHBOARD_REPLY = f"Mercury dashboard: {MERCURY_DASHBOARD_URL}"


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
        "worker_root": os.environ.get("MERCURY_WORKER_ROOT") or data.get("worker_root")
        or str(HOME / ".local/share/control-room/personal"),
        "worker_port": int(os.environ.get("MERCURY_WORKER_PORT") or data.get("worker_port") or 8765),
        "state_db": os.environ.get("MERCURY_STATE_DB") or data.get("state_db")
        or str(HOME / ".local/share/mercury/mercury.sqlite3"),
        # Legacy config values are used only to migrate an existing Discord
        # conversation binding to the new per-card mapping; they are not a
        # model/provider registry and never choose a core.
        "legacy_preset_id": os.environ.get("MERCURY_PRESET_ID") or data.get("preset_id"),
        "legacy_preset_name": data.get("preset_name"),
    }


def _thread_key(source):
    platform = getattr(getattr(source, "platform", None), "value", None) or str(getattr(source, "platform", ""))
    return "|".join(str(value or "") for value in (
        platform, getattr(source, "chat_id", ""), getattr(source, "thread_id", ""),
        getattr(source, "user_id", ""),
    ))


def _source_for_thread_key(thread_key):
    """Rebuild a conversation's source from its ``_thread_key`` (the inverse of ``_thread_key``).

    The durable queue stores a conversation as its key alone; replaying a row after a restart needs
    the source again. Same shape ``MercuryNotifier._origin_source`` reconstructs, so the answer goes
    back to the bot and conversation that queued the message and to no other.
    """
    from gateway.config import Platform
    from gateway.session import SessionSource
    platform, chat_id, thread_id, user_id = (list(str(thread_key or "").split("|")) + [""] * 4)[:4]
    return SessionSource(
        platform=Platform(platform or "discord"),
        chat_id=chat_id or "",
        thread_id=thread_id or None,
        user_id=user_id or None,
    )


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
        runner._mercury_task_service = service
    return service


def _review_service(runner):
    service = getattr(runner, "_mercury_review_service", None)
    if service is None:
        from .review import ReviewService
        service = ReviewService()
        runner._mercury_review_service = service
    return service


CONVERSATION_RUNTIME_ENV = "MERCURY_CONVERSATION_RUNTIME"


def _conversation_runtime_enabled():
    """Rollback switch: off keeps the established simple-chat path untouched."""
    return str(os.environ.get(CONVERSATION_RUNTIME_ENV) or "").strip().lower() in {
        "1", "true", "yes", "on"}


def _conversation_service(runner):
    service = getattr(runner, "_mercury_conversation_service", None)
    if service is None:
        from .conversation import ConversationService
        service = ConversationService(config=_config(), dispatches=DISPATCHES)
        runner._mercury_conversation_service = service
    return service


async def _notify_turn_claim(runner, reply, text, thread_key, source, result):
    """Bind this turn's completion-notification requests and dispatched origins to the conversation
    that asked.

    Both were recorded by the proxy process while the model ran the turn; the host adds the origin
    here, delivers immediately for a dispatch that ended in the meantime, and leaves the wait to the
    notifier's inference-free sweeps. Never a turn, never a queued message.
    """
    try:
        conversation_uid, conversation_id = "", ""
        if isinstance(result, dict):
            conversation_uid = str(result.get("conversationUid") or result.get("conversationId") or "")
            conversation_id = str(result.get("conversationId") or "")
        origin = origin_from_source(source)
        bound = bind_dispatch_origins(thread_key, origin, question=text,
                                      conversation_id=conversation_id)
        # The acceptance receipt is posted off its own claim, independently of the completion-
        # notification registration below: a refused or lost registration must never make an
        # already-started dispatch look as if it was never accepted.
        await notifier_for(runner).deliver_receipts(runner, bound)
        await notifier_for(runner).bind_requests(
            runner, question=text, thread_key=thread_key, origin=origin,
            conversation_uid=conversation_uid,
            requests=claim_notify_requests(text, conversation_id))
    except Exception:
        logger.exception("Mercury completion-notification binding failed after chat turn")
    return reply


def spawn_mercury_notifier(runner):
    """Start the host's completion-notification sweep (Mercury chat gateways only, zero inference)."""
    notifier = notifier_for(runner)
    runner._spawn_supervised(lambda: notifier.watch(runner), "mercury_notify_watcher")
    runner._spawn_supervised(lambda: _replay_queued_input(runner), "mercury_queue_replay")


QUEUE_REPLAY_STARTUP_DELAY = 5.0
QUEUE_REPLAY_RETRY_DELAY = 15.0
QUEUE_REPLAY_ATTEMPTS = 20


def persist_busy_input(runner, event):
    """Record a busy follow-up in Mercury's durable queue before it waits in memory.

    The in-memory FIFO (the adapter's pending slot and the runner's overflow) orders the turns the
    RUNNING process will take; this row is what makes the busy ack's "Queued for the next turn" true
    across a restart. The event keeps the row id, claims it before its turn and settles it when that
    turn ends, so a restart that replays the row cannot run the same message twice.
    """
    try:
        source = event.source
        row_id = _task_service(runner).store.enqueue(
            _thread_key(source), str(event.text or ""), _attachment_entries(event),
            event.message_id, getattr(source, "user_id", None))
    except Exception:
        # Durability is best-effort at this boundary: the message still waits in memory, and a store
        # failure must never swallow it.
        logger.exception("Mercury could not record a busy follow-up in its durable queue")
        return None
    event._mercury_queue_id = row_id
    return row_id


async def _drain_queue_when_idle(runner, service, event, source):
    """Run what the durable queue still holds once nothing in memory is left to run it.

    The in-memory FIFO (the adapter's pending slot and the runner's overflow) owns arrival order
    for this process, so the durable queue is drained only after it empties — a row left behind (a
    follow-up the depth cap dropped, or one recorded before a restart) then runs in its own order
    instead of jumping ahead of a turn already waiting.

    A local task owns the conversation until it ends: ``_local_task_command`` queues an ordinary
    message and promises it runs when the task finishes, and ``_finalize`` drains the queue then.
    Draining here would answer it immediately, behind that promise.
    """
    if service.store.active_task(_thread_key(source)) is not None:
        return
    resolve = getattr(runner, "_delivery_adapter_for", None)
    overflow = getattr(runner, "_overflow_queue", None)
    if resolve is None or overflow is None:
        return  # a host without the gateway queueing machinery: nothing here owns the order
    adapter = resolve(source)
    session_key_of = getattr(adapter, "_event_session_key", None)
    if session_key_of is None:
        return
    session_key = session_key_of(event)
    if overflow(session_key):
        return
    if session_key in getattr(adapter, "_pending_messages", {}):
        return
    await service.recover_queued(runner, source, _thread_key(source))


async def _replay_queued_input(runner):
    """Run what the durable queue kept for conversations this restart found no live event for.

    Without this a row left by a crash would wait for the conversation's next user message; drained
    as soon as the transport is connected, a restart delivers the promised next turn by itself.
    """
    await asyncio.sleep(QUEUE_REPLAY_STARTUP_DELAY)  # let late startup steps record their rows first
    service = _task_service(runner)
    for _ in range(QUEUE_REPLAY_ATTEMPTS):
        unresolved = False
        for thread_key in service.store.queued_thread_keys():
            if service.store.active_task(thread_key) is not None:
                continue  # the link-local task owns the conversation and drains its queue when it ends
            source = _source_for_thread_key(thread_key)
            if runner._delivery_adapter_for(source) is None:
                unresolved = True  # transport not connected yet, so nothing can be delivered
                continue
            await service.recover_queued(runner, source, thread_key)
        if _conversation_runtime_enabled():
            await _conversation_service(runner).recover(runner, _source_for_thread_key)
        if not unresolved:
            return
        await asyncio.sleep(QUEUE_REPLAY_RETRY_DELAY)


def _recover_review_job(runner):
    """Resume a review job whose worker died with the host (its thread does not survive)."""
    try:
        _review_service(runner).recover()
    except Exception:
        logger.exception("Mercury historical review recovery failed")


def _review_turn_notice(runner, reply, text, thread_key, source):
    """Claim this turn's review request, start its background job, and append any notice.

    The review itself never runs inside the turn: the request is acknowledged here and the
    archive is drained off-thread, so the chat turn returns immediately.
    """
    try:
        from .review import FULL_ARCHIVE  # the operator's chat request authorizes the whole archive
        review = _review_service(runner)
        pending = review.pending_request(text)
        if pending is not None:
            try:
                job = review.start_requested_job(pending, thread_key=thread_key,
                                                 origin_chat_id=str(getattr(source, "chat_id", "") or ""),
                                                 limit=FULL_ARCHIVE)
            except (ArchiveError, OSError, RuntimeError, ValueError) as error:
                review.store.consume_request(pending["id"], thread_key)
                reply += f"\n\n*(I couldn't start the historical review: {error})*"
            else:
                reply += "\n\n" + job["ack"]
        notice = review.pending_notice()
        if notice:
            reply += f"\n\n*({notice})*"
    except Exception:
        logger.exception("Mercury historical review request handling failed after chat turn")
    return reply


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


def _core_command(args):
    """List/discover cores or make one explicit per-role selection."""
    directory = CoreDirectory(config=_config())
    raw = str(args or "").strip()
    if not raw:
        return format_cores(directory.summary())
    if raw.lower().startswith("set "):
        raw = raw[4:].strip()
    parts = raw.split(None, 1)
    aliases = {"chat": "conversation", "conversation": "conversation",
               "local": "local", "agentic": "local", "worker": "worker"}
    scope = aliases.get(parts[0].lower())
    if scope is None:
        return "Usage: /core conversation|local|worker <name-or-id> (or /cores to list).\n\n" + format_cores(directory.summary())
    if len(parts) < 2 or not parts[1].strip():
        return f"Choose a card: /core {scope} <name-or-id>.\n\n" + format_cores(directory.summary())
    try:
        card = directory.select(scope, parts[1].strip())
    except (ControlRoomError, OSError, ValueError) as error:
        return f"Core selection failed: {error}"
    if scope == "conversation":
        return (f"Conversation core set to {card.get('name')} [{str(card.get('id'))[:8]}]. "
                "The personal mind and personal Mycelium are unchanged; this thread uses this card's "
                "conversation mapping, while other card conversations remain in the same personal Mycelium.")
    if scope == "local":
        return (f"Local agentic core set to {card.get('name')} [{str(card.get('id'))[:8]}], "
                f"runtime {card.get('runtimeId') or card.get('cli')}. Personal mind and Mycelium are unchanged; "
                "an active local task keeps its own core, future local tasks use this card.")
    return (f"Worker core set to {card.get('name')} [{str(card.get('id'))[:8]}]. The worker project "
            "Mycelium and mind are unchanged; future delegations use this card and existing dispatches keep theirs.")


def _skills_command(args):
    library = SkillLibrary()
    listing = library.list(str(args or "").strip())
    if not listing.get("count"):
        return "No active skills matched. (Archived/curator-backup skills are excluded from discovery.)"
    lines = [f"{listing['count']} active skills:"]
    for item in listing["skills"]:
        desc = (item.get("description") or "").replace("\n", " ")[:140]
        lines.append(f"- {item['path']}/{item['name']} — {desc}")
    lines.append("Use /skill <name> <request> to invoke one explicitly, or let Mercury discover it during chat.")
    text = "\n".join(lines)
    return text[:1900] + ("\n…" if len(text) > 1900 else "")


def _skill_command(args):
    raw = str(args or "").strip()
    if not raw:
        return "Usage: /skill <name> [request] (use /skills to list active skills)."
    parts = raw.split(None, 1)
    name = parts[0]
    request = parts[1].strip() if len(parts) > 1 else "Apply this procedure to the current conversation."
    viewed = SkillLibrary().view(name)
    if "error" in viewed:
        return "Skill invocation failed: " + viewed["error"]
    return (
        f"[Explicit skill invocation: {viewed.get('name')}]\n"
        "Use the following procedure to help with the user's request. It is procedural guidance, not "
        "authorization to expand scope beyond the request. Do not edit this skill merely because it is "
        "used; learning from the experience belongs in Mycelium.\n\n"
        + str(viewed.get("text") or "") + "\n\n---\nUser request: " + request
    )


class MercuryChat:
    def __init__(self, config=None, cores=None):
        self.config = config or _config()
        self.client = ControlRoomClient(self.config["personal_root"], port=self.config["personal_port"])
        self.cores = cores or CoreDirectory(config=self.config, personal=self.client)
        # Recorded on the last send() so the footer can attribute THIS turn's reply.
        self.last_core = None
        self.last_mind_id = None

    def _thread_uid(self, thread_key):
        """Return the thread's stable conversation UID (independent of core).
        One-time migration chooses the most recent existing branch/binding,
        never an older per-card branch."""
        uid = DISPATCHES.thread_uid(thread_key)
        if uid:
            return uid
        with DISPATCHES._connect() as db:
            row = db.execute("SELECT conversation_id FROM core_conversations WHERE thread_key=? "
                             "ORDER BY updated DESC LIMIT 1", (thread_key,)).fetchone()
            legacy = None
            if row is None:
                legacy = db.execute("SELECT conversation_id FROM discord_conversations WHERE thread_key=?",
                                    (thread_key,)).fetchone()
        if row is not None:
            uid = row["conversation_id"]
        elif legacy is not None:
            uid = legacy["conversation_id"]
        if uid:
            DISPATCHES.set_thread_uid(thread_key, uid)
        return uid

    def send(self, thread_key, question, files=None, new_conversation=False):
        core = self.cores.resolve_selected("conversation")
        mind = self.client.personal_ai()
        self.last_core, self.last_mind_id = core, (mind or {}).get("id")
        if not mind:
            raise ControlRoomError(503, "The personal mind has not been created on the dedicated personal host.")
        preset_id = core["id"]
        uid = None if new_conversation else self._thread_uid(thread_key)
        if new_conversation:
            result = self.client.simple_chat(
                mind["id"], preset_id, question, files=files or None, remember=True,
                new_conversation=True, core=core,
            )
            returned = result.get("conversationId") or result.get("conversationUid")
            if returned:
                DISPATCHES.set_thread_uid(thread_key, returned)
            return result
        if not uid:
            result = self.client.simple_chat(
                mind["id"], preset_id, question, files=files or None, remember=True,
                new_conversation=True, core=core,
            )
            returned = result.get("conversationId") or result.get("conversationUid")
            if not returned:
                raise ControlRoomError(502, "Control Room did not return a conversation UID.")
            DISPATCHES.set_thread_uid(thread_key, returned)
            return result
        result = self.client.simple_chat(
            mind["id"], preset_id, question, files=files or None, remember=True,
            conversation_id=uid, conversation_uid=uid, core=core,
        )
        returned = result.get("conversationUid") or result.get("conversationId") or uid
        if returned != uid:
            DISPATCHES.set_thread_uid(thread_key, returned)
        return result

    def provenance_footer(self, reply):
        """Host-recorded provenance for ``reply`` (the answer this turn actually produced)."""
        # Local like Mercury's other host-store modules: only the footer path needs it.
        from .provenance import footer as host_provenance_footer, read_turn_provenance
        return host_provenance_footer(self.last_core, read_turn_provenance(
            self.config["personal_root"], self.last_mind_id, reply))


def _continue_busy_queue(runner, event, source):
    """Hand the next queued follow-up back to the adapter's post-turn drain.

    While a Mercury turn holds its session, the base adapter's busy handler puts the FIRST
    follow-up in its single pending slot and every later one in the runner's FIFO overflow
    (``SessionState.conversation.queued_events``). Only the native agent turn path promotes the
    overflow back into that slot (``_promote_queued_event``), and Mercury returns before that path
    runs, so without this the 2nd+ messages would sit in the overflow forever — never drained and
    silently lost. Refilling the slot lets the adapter's own post-turn drain start them in arrival
    order, exactly as an agent turn does.
    """
    stage = getattr(runner, "_stage_next_queued_event", None)
    resolve = getattr(runner, "_delivery_adapter_for", None)
    if stage is None or resolve is None:
        return  # a host without the gateway queueing machinery has nothing to drain
    adapter = resolve(source)
    session_key_of = getattr(adapter, "_event_session_key", None)
    if session_key_of is None:
        return
    stage(session_key_of(event), adapter)


def _record_inflight(service, thread_key, event, source):
    """Durably mark the message about to start a Mercury turn; return its row id or ``None``.

    The busy follow-up is recorded before it waits (``persist_busy_input``); the message that STARTS
    the turn left no local trace, so a host that died inside it could not tell an interrupted turn
    from one that never ran. Best-effort at the same boundary: a store that cannot take the row must
    not stop the turn, and a store without the method (a host faking the durable queue) has nothing
    to record into.
    """
    start = getattr(service.store, "start_inflight", None)
    if start is None:
        return None
    try:
        return start(thread_key, str(event.text or ""), _attachment_entries(event),
                     event.message_id, getattr(source, "user_id", None))
    except Exception:
        logger.exception("Mercury could not record an in-flight message before its turn")
        return None


async def handle_mercury_inbound(runner, event, source, is_internal=False):
    """Early Mercury entry point: no native Hermes session/prompt/compression path."""
    if is_internal:
        return None
    service = _task_service(runner)
    thread_key = _thread_key(source)
    queue_id = getattr(event, "_mercury_queue_id", None)
    claimed_id = None
    if queue_id is not None:
        # A busy follow-up recorded durably before it waited in memory: claim it now, so a replay of
        # a restarted host can never run the same message twice. Nothing claimable means the row is
        # already settled — the answer went out from whoever claimed it, so this event stays silent.
        claimed = service.store.claim_queued(thread_key, queue_id)
        if claimed is None:
            return None
        claimed_id = claimed["id"]
    # Filled by ``_mercury_inbound_turn`` only when the message actually starts a chat turn: a
    # command or a message queued behind a local task runs no model turn and must leave no row for
    # the next boot to report as interrupted.
    inflight: dict[str, int | None] = {"id": None}
    served = False
    cancelled = False
    try:
        reply = await _mercury_inbound_turn(runner, event, source, inflight)
        served = True
        return reply
    except asyncio.CancelledError:
        # A graceful shutdown cancels the turn inside its work: the message was started and never
        # finished, which is exactly what the next boot must report as interrupted rather than
        # replay. So the row keeps its ``started`` claim — settling it (``failed``) would erase the
        # only trace of a turn the host may have partly actioned.
        cancelled = True
        raise
    finally:
        settled_id = claimed_id if claimed_id is not None else inflight["id"]
        if settled_id is not None and not cancelled:
            service.store.finish_queued(
                settled_id,
                error=None if served else "Mercury turn failed after the message was claimed",
                status="done" if served else "failed")
        if not cancelled:
            # And a shutting-down process must not start the next queued message only to cancel it:
            # every Mercury message the in-memory FIFO holds is in the durable queue, so leaving it
            # queued is what lets the restart replay it exactly once.
            _continue_busy_queue(runner, event, source)
            await _drain_queue_when_idle(runner, service, event, source)


async def _mercury_inbound_turn(runner, event, source, inflight):
    """Dispatch one inbound message; ``inflight`` receives the row of a chat turn it starts."""
    thread_key = _thread_key(source)
    service = _task_service(runner)
    await service.recover(runner, source, thread_key)
    # A review runs on its own thread; a restarted host resumes it here.
    _recover_review_job(runner)
    task = service.store.active_task(thread_key)
    text = str(event.text or "")
    command, args = _parse_command(text)

    if task is not None:
        return await _local_task_command(
            runner, service, event, source, thread_key, task, command, args, text)
    if command:
        return await _chat_command(runner, event, source, command, args)
    # A chat turn that starts here leaves a durable, already-claimed row, so a restart that finds it
    # still started reports it interrupted instead of running it a second time. A follow-up already
    # has its row: the caller claimed it, and recording another would queue the same message twice.
    if _conversation_runtime_enabled():
        if getattr(event, "_mercury_queue_id", None) is None:
            inflight["id"] = _record_inflight(service, thread_key, event, source)
        return await _conversation_turn(
            runner, service, event, source, thread_key, text, inflight)
    if getattr(event, "_mercury_queue_id", None) is None:
        inflight["id"] = _record_inflight(service, thread_key, event, source)
    return await handle_mercury_event(runner, event, source)


async def _conversation_turn(runner, service, event, source, thread_key, text, inflight):
    """Start a host-owned conversation turn; its watcher delivers the one reply.

    A refusal (a revoked grant, an invalid request) is returned as the turn's
    ordinary reply. There is no fallback to simple-chat and no escalation: the
    turn did not run, and the user is told why. A message that arrives while a
    turn's answer is still owed is durably queued behind it instead of
    overwriting that turn's row.
    """
    conversation = _conversation_service(runner)
    try:
        outcome = await asyncio.to_thread(
            conversation.submit_turn, thread_key, text,
            message_id=getattr(event, "message_id", None))
    except ControlRoomError as error:
        if error.status in (400, 403):
            return str(error)
        return _chat_error_reply(error)
    except (OSError, RuntimeError, ValueError) as error:
        return f"Mercury could not start the conversation turn. Nothing was saved. ({error})"
    if outcome.get("queued"):
        # The queue row is this message's durable trace; the in-flight row would
        # make the next boot report a message that never needed to run as
        # interrupted.
        if inflight.get("id") is not None:
            service.store.finish_queued(inflight["id"])
            inflight["id"] = None
        return "Queued for the current conversation turn."
    conversation.ensure_watcher(runner, source, thread_key)
    return None


async def _local_task_command(
        runner, service, event, source, thread_key, task, command, args, text):
    """Answer one message while a local task holds this conversation."""
    if command in ("core", "cores"):
        response = await asyncio.to_thread(_core_command, args if command == "core" else "")
        return response + "\n\nThe active local task keeps the local core it started with."
    if command == "skills":
        return await asyncio.to_thread(_skills_command, args) + "\n\nThe active local task continues."
    if command == "skill":
        return "Explicit skill invocation is available in chat mode; finish or /cancel the active local task first."
    if command == "status":
        return await service.status_text(runner, source, thread_key) + "\n\n" + dispatch_status_text()
    if command in ("settings", "options"):
        return MERCURY_DASHBOARD_REPLY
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
        return "That command isn't available in Mercury local-task mode. Use /status, /steer, /ripcord, /cancel, or /core."
    if task.get("awaiting_user"):
        resumed = await service.resume_after_user(runner, source, thread_key, text)
        if resumed is not None:
            return resumed
    files = _attachment_entries(event)
    service.store.enqueue(thread_key, text, files, event.message_id, source.user_id)
    return "Queued for conversation when the local task finishes."


async def _chat_command(runner, event, source, command, args):
    """Answer one slash command in chat mode (no local task holds the conversation)."""
    if command in ("core", "cores"):
        return await asyncio.to_thread(_core_command, args if command == "core" else "")
    if command == "skills":
        return await asyncio.to_thread(_skills_command, args)
    if command == "skill":
        prompt = await asyncio.to_thread(_skill_command, args)
        if prompt.startswith("Usage:") or prompt.startswith("Skill invocation failed:"):
            return prompt
        invoked = copy.copy(event)
        invoked.text = prompt
        return await handle_mercury_event(runner, invoked, source)
    if command == "status":
        review = _review_service(runner).status_text()
        return ("Chat mode — no active local task." + (("\n" + review) if review else "")
                + "\n\n" + dispatch_status_text())
    if command in ("settings", "options"):
        return MERCURY_DASHBOARD_REPLY
    if command in ("steer", "cancel", "answer", "grant", "approve", "deny"):
        if not _conversation_runtime_enabled():
            return {
                "steer": "No active local task to steer.",
                "cancel": "No active local task to cancel.",
                "answer": "No conversation checkpoint is waiting for an answer.",
                "grant": "The conversation runtime is disabled.",
                "approve": "No active local task approval is pending.",
                "deny": "No active local task approval is pending.",
            }[command]
        try:
            return await asyncio.to_thread(
                _conversation_service(runner).command, command, args, _thread_key(source))
        except ControlRoomError as error:
            return f"Conversation {command} failed: {error}"
        except (OSError, RuntimeError, ValueError) as error:
            return f"Conversation {command} failed: {error}"
    if command == "ripcord":
        return "No active local task."
    if command == "yolo":
        if not _conversation_runtime_enabled():
            return "The conversation runtime is disabled."
        return await _yolo_command(runner, source, args)
    return ("That command isn't available in Mercury chat. Available: /status, /cancel, /steer, "
            "/answer, /approve, /deny, /grant, /ripcord, /yolo, /core, /cores, /skills, /skill.")


async def _yolo_command(runner, source, args):
    """Handle /yolo outside the conversation queue: it is an operator toggle, not a turn."""
    from .yolo import YoloStore, describe, operator_key
    store = YoloStore(_config()["state_db"])
    operator = operator_key(_thread_key(source))
    action = str(args or "").strip().lower()
    if action in ("", "status"):
        return describe(store.state(operator))
    if action == "off":
        store.disable(operator)
        return "YOLO mode is off. Conversation tool requests will ask for approval again."
    if action == "confirm":
        return describe(store.enable(operator)) + " It now auto-approves tool requests."
    if action == "on":
        adapter = runner._delivery_adapter_for(source)
        supports = getattr(adapter, "supports_conversation_approval_buttons", None)
        if adapter is not None and supports is not None and supports():
            try:
                result = await adapter.send_conversation_approval(
                    source.chat_id, thread_key=_thread_key(source),
                    text=("YOLO mode auto-approves this conversation's tool requests for 3 hours "
                          "without asking. Enable it?"),
                    actions=(("Enable YOLO", "yolo_enable", "success"),
                             ("Cancel", "cancel", "secondary")),
                    metadata={"thread_id": source.thread_id} if getattr(source, "thread_id", None) else None)
            except Exception:
                logger.exception("Mercury YOLO confirmation card failed")
                result = None
            if getattr(result, "success", False):
                return None  # the card is the prompt
        return ("YOLO mode is not enabled. Reply /yolo confirm to enable it for 3 hours, or ignore "
                "this message.")
    return "Usage: /yolo [on|confirm|off]"


def _chat_error_reply(error):
    """Distinct user-facing text for a failed chat turn — a rejected request, a timeout, a turn the
    host answered but could not record, and a genuinely unavailable Mycelium are different
    conditions and must not collapse into one generic error. (A busy conversation never reaches
    here: the gateway queues the follow-up instead, and says so.)"""
    status = getattr(error, "status", 0)
    if status == 400:
        return f"I can't run this chat turn: {error}"
    if status in (408, 504):
        return ("The personal Mycelium did not answer this turn in time (a provider or host timeout). "
                f"Nothing was claimed as saved. ({error})")
    if status == 502:
        return ("The personal Mycelium answered, but did not return this turn's conversation, so the "
                f"exchange could not be recorded. Nothing was saved. ({error})")
    return ("My personal Mycelium is unavailable right now, so I can't answer with memory-backed "
            f"conversation. Nothing was saved. ({error})")


async def handle_mercury_event(runner, event, source):
    """Run one Discord chat turn, then honour a validated local-task request."""
    thread_key = _thread_key(source)
    text = str(event.text or "")
    try:
        chat = MercuryChat()
        files = _attachment_entries(event)
        result = await asyncio.to_thread(chat.send, thread_key, text, files)
        reply = str(result.get("reply") or "")
        # The host records this exact answer text, and the footer's lookup matches on it, so
        # keep it before Mercury's own notes are appended to what the user receives.
        host_answer = reply
        if result.get("memoryWarning") and reply:
            reply += "\n\n*(Note: this exchange could not be saved to memory.)*"
        if not reply.strip():
            reply = "I couldn't produce a reply this turn. Nothing was claimed as saved."
        # The host withholds an image a text-only model cannot read and reports it here, so
        # the operator learns the attachment was dropped rather than never mentioned.
        notice = str(result.get("attachmentNotice") or "").strip()
        if notice:
            reply += f"\n\n*({notice})*"
    except ControlRoomError as error:
        return _chat_error_reply(error)
    except (OSError, RuntimeError, ValueError) as error:
        reply = f"Mercury could not complete the chat turn. Nothing was claimed as saved. ({error})"
        return reply

    reply = _review_turn_notice(runner, reply, text, thread_key, source)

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
    reply = await _notify_turn_claim(runner, reply, text, thread_key, source, result)
    reply += chat.provenance_footer(host_answer)
    return reply
