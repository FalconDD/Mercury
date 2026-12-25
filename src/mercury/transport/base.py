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

Hermes' own adapter base (``gateway/platforms/base.py``, ~4.6k lines) carries TTS,
streaming drafts, exec-approval cards, clarify and kanban media, none of which
Mercury's core uses. Mercury ships this small base instead: the messenger subset,
plus a delivery ledger wired into ``send``. Concrete adapters subclass it and
implement ``connect``/``disconnect``/``_send_impl``; ``send`` is concrete so the
ledger bracket can never be omitted by an adapter.
"""
from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Optional

from ..platform import Platform
from .delivery import DeliveryLedger

logger = logging.getLogger(__name__)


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
