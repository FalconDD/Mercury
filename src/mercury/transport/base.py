"""The messenger adapter contract Mercury's integration core is written against.

Mercury's ported core fixes this seam by what it actually calls:

- ``await adapter.send(chat_id, content, reply_to=..., metadata=...)`` -> a
  :class:`SendResult` whose ``success``/``message_id``/``error`` the caller reads
  (``mercury/local_tasks.py``, ``mercury/notify.py``). ``metadata['notify']`` marks
  the turn's final reply, and ``metadata['allowed_mentions']`` restricts a notice's
  pings; both are passed straight through.
- ``await adapter.edit_message(chat_id, message_id, content)`` — optional, probed
  with ``hasattr`` by the activity rail; a surface without it is skipped silently.
- ``adapter.name`` — the platform label for logs.
- ``adapter.delivery_evidence(message_id)`` — whether the final reply owed to a
  given inbound message already reached the platform (the probe
  ``mercury.notify.delivery_evidence`` uses to reconcile an ambiguous send).
- ``adapter._event_session_key(event)`` — the conversation a busy follow-up
  belongs to (the queueing machinery keys its pending slots on it).

The base also runs the turn: :meth:`handle_message` is the platform callback's one
entry point — it delivers the message to Mercury's dispatcher
(``mercury.transport.inbound.InboundPump``), sends the answer back as the ledgered
final reply, and, while a turn holds a conversation, parks follow-ups (first in the
single pending slot, later ones in the host's overflow FIFO) with a durable queue row
and a truthful acknowledgement.

Hermes' own adapter base (``gateway/platforms/base.py``, ~4.6k lines) carries TTS,
streaming drafts, exec-approval cards, clarify and kanban media, none of which
Mercury's core uses. Mercury ships this small base instead: the messenger subset,
plus a delivery ledger wired into ``send``. Concrete adapters subclass it and
implement ``connect``/``disconnect``/``_send_impl``; ``send`` is concrete so the
ledger bracket can never be omitted by an adapter.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Optional

from ..platform import Platform
from .delivery import DeliveryLedger

logger = logging.getLogger(__name__)

# What a follow-up that arrived mid-turn is told. The durable queue row recorded
# before the wait is what makes this promise hold across a restart.
BUSY_ACK_TEXT = "Queued for the next turn. I'll respond once the current task finishes."


def chunk_message(content: str, limit: int) -> list[str]:
    """Split *content* into chunks of at most *limit* characters.

    A platform's hard content cap (Discord's 2,000 chars) is the adapter's to enforce;
    this is the shared splitter. It prefers to break on a newline, then a space, inside
    the window and consumes the boundary (it is not duplicated into the next chunk), so
    the reassembled chunks differ only by the whitespace that became a split point. A
    window with no boundary is cut at the cap, so a run of unbroken text always makes
    progress. Empty input yields no chunks (the caller sends nothing, not an empty message).
    """
    text = str(content or "")
    if not text:
        return []
    limit = max(1, int(limit))
    chunks: list[str] = []
    while len(text) > limit:
        window = text[:limit]
        cut = window.rfind("\n")
        if cut <= 0:
            cut = window.rfind(" ")
        if cut <= 0:  # no usable boundary: hard cut at the cap
            chunks.append(window)
            text = text[limit:]
            continue
        chunks.append(window[:cut])
        text = text[cut + 1:]
    if text:
        chunks.append(text)
    return chunks


@dataclass
class SendResult:
    """The outcome of one ``send``/``edit_message``.

    ``success`` is the only field the core branches on; ``message_id`` is the
    handle a later activity edit targets. ``retryable``/``retry_after`` carry a
    transient failure's retry hint (the adapter sets them; the delivery path may
    honour ``retry_after`` as the server's own requested delay).
    """
    success: bool
    message_id: Optional[str] = None
    error: Optional[str] = None
    raw_response: Any = None
    retryable: bool = False
    retry_after: Optional[float] = None
    error_kind: Optional[str] = None


class BaseAdapter(ABC):
    """One messenger transport.

    Subclasses implement :meth:`connect`, :meth:`disconnect` and :meth:`_send_impl`
    (the platform send). :meth:`send` is final-ish: it ledgers a ``notify`` final
    reply before the wire call and settles it from the result, so
    :meth:`delivery_evidence` can answer across a restart.
    """

    def __init__(self, platform: Platform, *, name: Optional[str] = None,
                 ledger: Optional[DeliveryLedger] = None) -> None:
        self.platform = platform
        self.name = name or str(platform)
        self._ledger = ledger
        # The one pending follow-up per conversation while a turn runs, keyed by
        # ``_event_session_key``; the host's busy queue fills its single slot here.
        self._pending_messages: dict[str, Any] = {}
        self._connected = False
        # The host the turn loop delivers through (``bind_runner``), and the live turn
        # per conversation key — the single-flight that makes a follow-up wait.
        self._runner: Any = None
        self._session_tasks: dict[str, asyncio.Task] = {}

    # -- lifecycle ----------------------------------------------------------
    @abstractmethod
    async def connect(self, *, is_reconnect: bool = False) -> bool:
        """Connect and start receiving; True on success.

        ``is_reconnect``: the reconnect watcher is re-establishing a dropped
        platform, so an adapter with a server-side update queue must preserve it.
        """

    @abstractmethod
    async def disconnect(self) -> None:
        """Disconnect from the platform."""

    @property
    def connected(self) -> bool:
        return self._connected

    # -- turn lifecycle -----------------------------------------------------
    def bind_runner(self, runner: Any) -> None:
        """Attach the host this adapter delivers through (``MercuryHost.register_adapter``).

        One host per adapter: it is what the turn loop hands inbound messages to, so an
        adapter without one can send but cannot answer.
        """
        self._runner = runner

    async def handle_message(self, event: Any) -> None:
        """Take one inbound message: run a turn now, or queue it behind the running one.

        The platform callback's only entry point. A message for a conversation with a
        live turn is parked (first follow-up in the single pending slot, later ones in
        the host's FIFO overflow), recorded durably and acknowledged; everything else
        starts a turn. Returns as soon as the turn has started or the follow-up is
        parked, so the platform's reader loop keeps draining.
        """
        if self._runner is None:
            logger.error("[%s] Dropping an inbound message: no host is bound to this adapter",
                         self.name)
            return
        session_key = self._event_session_key(event)
        if self._turn_is_running(session_key):
            await self._queue_behind_turn(event, session_key)
            return
        self._start_turn(event, session_key)

    def _turn_is_running(self, session_key: str) -> bool:
        task = self._session_tasks.get(session_key)
        return task is not None and not task.done()

    async def _queue_behind_turn(self, event: Any, session_key: str) -> None:
        """Park a busy follow-up, durably, then say so.

        The pending slot holds the next turn already; only further follow-ups go to the
        host's overflow FIFO, which the host promotes back into the slot as each turn
        ends (``_stage_next_queued_event``).
        """
        if session_key in self._pending_messages:
            self._runner._overflow_queue(session_key).append(event)
        else:
            self._pending_messages[session_key] = event
        self._record_durably(event)
        try:
            await self.send(str(event.source.chat_id), BUSY_ACK_TEXT,
                            reply_to=getattr(event, "message_id", None))
        except Exception:  # a failed ack must not drop the follow-up it acknowledges
            logger.exception("[%s] could not send the busy acknowledgement for %s",
                             self.name, getattr(event, "message_id", None))

    def _record_durably(self, event: Any) -> None:
        from ..gateway import persist_busy_input
        persist_busy_input(self._runner, event)

    def _start_turn(self, event: Any, session_key: str) -> None:
        task = asyncio.create_task(self._run_turn(event, session_key),
                                   name=f"{self.name}:turn:{session_key or 'default'}")
        self._session_tasks[session_key] = task

    async def _run_turn(self, event: Any, session_key: str) -> None:
        """Deliver the message to Mercury's one dispatcher, send its answer, free the slot.

        The conversation stays single-flight until the answer is on the wire, so the
        follow-up that waited behind this turn answers after it, never interleaved.
        """
        cancelled = False
        try:
            reply = await self._deliver(event)
            if reply:
                await self._send_reply(event, reply)
        except asyncio.CancelledError:
            # Shutdown: the accepted message is in the durable queue and is replayed there.
            cancelled = True
            raise
        finally:
            if self._session_tasks.get(session_key) is asyncio.current_task():
                self._session_tasks.pop(session_key, None)
            if not cancelled:
                # The next turn: the slot if one waited there, otherwise the overflow head —
                # the host stages that head into the slot only while the slot is free.
                self._runner._stage_next_queued_event(session_key, self)
                pending = self._pending_messages.pop(session_key, None)
                if pending is not None:
                    self._start_turn(pending, session_key)

    async def _deliver(self, event: Any) -> str:
        from ..gateway import _chat_error_reply
        from .inbound import InboundPump
        source = getattr(event, "source", None)
        if source is None:
            logger.error("[%s] inbound event carried no source; nothing to answer", self.name)
            return ""
        try:
            return await InboundPump(self._runner).deliver(event, source) or ""
        except asyncio.CancelledError:
            raise
        except Exception as error:  # never leave the operator without an answer
            logger.exception("[%s] the Mercury turn for %s raised", self.name,
                             getattr(event, "message_id", None))
            return _chat_error_reply(error)

    async def _send_reply(self, event: Any, reply: str) -> None:
        """Send one turn's answer as the ledgered final reply owed to the inbound message."""
        message_id = str(getattr(event, "message_id", "") or "")
        try:
            result = await self.send(str(event.source.chat_id), reply,
                                     reply_to=message_id or None,
                                     metadata={"notify": True, **({"thread_id": event.source.thread_id}
                                               if getattr(event.source, "thread_id", None) else {})})
        except Exception:
            logger.exception("[%s] could not send the reply for %s", self.name, message_id)
            return
        if not result.success:
            logger.error("[%s] the platform refused the reply for %s: %s", self.name, message_id,
                         result.error or "unknown")

    async def cancel_session_turns(self) -> None:
        """Cancel in-flight turns; a stop or disconnect must not leave one sending.

        Every accepted message is already in the durable queue, so a cancelled turn is
        replayed by the next boot rather than lost.
        """
        tasks = [task for task in self._session_tasks.values() if not task.done()]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._session_tasks.clear()

    # -- outbound -----------------------------------------------------------
    async def send(self, chat_id: str, content: str, reply_to: Optional[str] = None,
                   metadata: Optional[dict[str, Any]] = None) -> SendResult:
        """Send ``content`` to a chat; ledger a ``notify`` final reply on the way.

        A ``metadata={'notify': True}`` send is the turn's final reply, and
        ``reply_to`` is the inbound message it answers — the key the ledger uses to
        attest later that the reply went out. Any other send (a plain notice, an
        activity bubble) is not ledgered: only the owed final reply is.
        """
        obligation_id = None
        if self._ledger is not None and metadata and metadata.get("notify") and reply_to:
            try:
                obligation_id = self._ledger.record_attempt(str(chat_id), str(reply_to), content)
            except Exception:  # a store failure must never block the send itself
                logger.exception("[%s] could not record a delivery obligation", self.name)
        try:
            result = await self._send_impl(chat_id, content, reply_to=reply_to, metadata=metadata)
        except Exception:
            if obligation_id is not None:
                self._settle(obligation_id, delivered=False, message_id="", error="send raised")
            raise
        if obligation_id is not None:
            self._settle(obligation_id, delivered=bool(getattr(result, "success", False)),
                         message_id=str(getattr(result, "message_id", "") or ""),
                         error=str(getattr(result, "error", "") or ""))
        return result

    @abstractmethod
    async def _send_impl(self, chat_id: str, content: str, *, reply_to: Optional[str] = None,
                         metadata: Optional[dict[str, Any]] = None) -> SendResult:
        """The platform send; :meth:`send` wraps it with the ledger bracket."""

    async def edit_message(self, chat_id: str, message_id: str, content: str, *,
                           finalize: bool = False) -> SendResult:
        """Edit a sent message (optional). Default: unsupported, so callers send anew."""
        return SendResult(success=False, error="Not supported")

    async def delete_message(self, chat_id: str, message_id: str) -> bool:
        """Delete a sent message; False when the platform has no deletion API."""
        return False

    async def send_typing(self, chat_id: str, metadata: Optional[dict[str, Any]] = None) -> None:
        """Show a typing indicator; a no-op on surfaces that have none."""
        return None

    # -- delivery evidence --------------------------------------------------
    def delivery_evidence(self, message_id: str) -> bool:
        """Whether the final reply owed to inbound *message_id* is attested delivered.

        Backed by the adapter's delivery ledger. An adapter without one (``_ledger``
        is None) answers False — "no evidence" — so the caller re-sends rather than
        silently losing the reply.
        """
        if self._ledger is None or not message_id:
            return False
        try:
            return self._ledger.is_persistently_complete(str(message_id))
        except Exception:
            logger.exception("[%s] delivery-evidence lookup failed for %s", self.name, message_id)
            return False

    # -- session keying -----------------------------------------------------
    def _event_session_key(self, event: Any) -> str:
        """The conversation key the busy queue orders follow-ups by.

        ``platform|chat_id|thread_id|user_id`` — the same shape
        ``mercury.gateway._thread_key`` builds, so the queue and the dispatcher agree
        on one conversation. An event with no source yields the empty key.
        """
        source = getattr(event, "source", None)
        if source is None:
            return ""
        platform = getattr(source, "platform", None)
        platform = getattr(platform, "value", None) or str(platform or "")
        return "|".join(str(value or "") for value in (
            platform, getattr(source, "chat_id", ""), getattr(source, "thread_id", ""),
            getattr(source, "user_id", ""),
        ))

    def _settle(self, obligation_id: int, *, delivered: bool, message_id: str, error: str) -> None:
        try:
            self._ledger.settle(obligation_id, delivered=delivered, message_id=message_id,
                                error=error)
        except Exception:
            logger.exception("[%s] could not settle delivery obligation %s", self.name, obligation_id)
