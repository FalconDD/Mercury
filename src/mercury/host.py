"""The runner object Mercury's integration core is written against.

The donor passed the Hermes gateway runner into ``mercury.gateway``; that object
carries the whole gateway (sessions, profiles, Relay, native agent turns). Mercury
needs a fraction of it, and this module is that fraction — the host that owns the
adapters, the durable task/review/notifier services the core reaches lazily, the
supervised background tasks, and the per-conversation overflow queue the busy path
promotes from.

Every attribute the ported core reads off ``runner`` is here:

- ``_delivery_adapter_for(source)`` — the adapter that answers a conversation
  (``mercury/local_tasks.py``, ``mercury/notify.py``); fail-closed when that
  platform has no connected adapter.
- ``_spawn_supervised(coro_factory, name)`` — the notifier sweep and the queue
  replay (``mercury/gateway.py``); a crash is logged and respawned on a capped
  backoff rather than dropped.
- ``_overflow_queue(session_key)`` / ``_stage_next_queued_event(session_key, adapter)``
  — the FIFO the busy path parks 2nd+ follow-ups in and promotes back into the
  adapter's single pending slot (``mercury/gateway.py``).
- ``_running`` — the flag the notifier sweep loops on.
- ``_mercury_task_service`` / ``_mercury_review_service`` / ``_mercury_notifier`` —
  the lazy singletons ``mercury.gateway`` memoises on first use.

Mercury is one process per install with no profiles and no Relay, so
``_delivery_adapter_for`` is a plain platform lookup: the unique adapter registered
for the source's platform, and only while it is connected.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable, Optional

from .platform import Platform
from .transport.base import BaseAdapter

logger = logging.getLogger(__name__)

# Supervision: a supervised task that dies abnormally is respawned, but a tight
# crash-loop is bounded (a healthy run before the crash resets the count) so a
# permanently broken task cannot spin the CPU forever.
_MAX_SUPERVISED_RESTARTS = 5
_SUPERVISED_HEALTHY_SECONDS = 30.0
_SUPERVISED_BACKOFF_SECONDS = 1.0


class MercuryHost:
    """Owns Mercury's adapters, services and background tasks; the core's ``runner``."""

    def __init__(self, config: Optional[dict[str, Any]] = None) -> None:
        self.config = dict(config or {})
        self._adapters: dict[str, BaseAdapter] = {}
        self._overflow: dict[str, list[Any]] = {}
        self._background_tasks: set[asyncio.Task] = set()
        self._running = False
        # The core memoises these on first use (``_task_service`` etc.); pre-seeding is
        # not needed, but an explicit slot keeps the contract visible.
        self._mercury_task_service = None
        self._mercury_review_service = None
        self._mercury_notifier = None

    # -- adapters -----------------------------------------------------------
    def register_adapter(self, adapter: BaseAdapter) -> None:
        """Adopt one connected adapter as the answer for its platform, bound back to this host."""
        self._adapters[str(adapter.platform)] = adapter
        adapter.bind_runner(self)

    async def remove_adapter(self, platform: Platform | str) -> None:
        """Retire one transport without shutting down shared Mercury services."""
        adapter = self._adapters.pop(str(platform), None)
        if adapter:
            await adapter.disconnect()
            await adapter.cancel_session_turns()
            # Durable rows survive. Never hand the old reader's in-memory
            # events to a replacement account with a new access policy.
            for key in tuple(self._overflow):
                if key.startswith(f"{platform}|"):
                    self._overflow.pop(key)

    def adapters(self) -> tuple[BaseAdapter, ...]:
        return tuple(self._adapters.values())

    def _delivery_adapter_for(self, source: Any) -> Optional[BaseAdapter]:
        """The adapter that answers *source*, or None.

        Fail-closed: a platform with no adapter, or one that is not connected right
        now, delivers nothing (the caller keeps the reply owed) rather than borrowing
        another platform's bot.
        """
        if source is None:
            return None
        platform = getattr(source, "platform", None)
        key = getattr(platform, "value", None) or str(platform or "")
        adapter = self._adapters.get(key)
        if adapter is None or not adapter.connected:
            return None
        permits = getattr(adapter, "permits_source", None)
        if permits and not permits(source):
            return None
        return adapter

    def adapter_for_platform(self, platform: Platform | str) -> Optional[BaseAdapter]:
        return self._adapters.get(str(platform))

    # -- supervision --------------------------------------------------------
    def _spawn_supervised(self, coro_factory: Callable[[], Awaitable[Any]], name: str, *,
                          on_give_up: Optional[Callable[[str], None]] = None,
                          _attempt: int = 0) -> asyncio.Task:
        """Launch a long-lived background task; log and respawn abnormal deaths.

        A bare ``create_task`` drops its exception. Here the task is tracked, its
        crash is logged, and it is respawned with capped backoff — up to
        ``_MAX_SUPERVISED_RESTARTS`` rapid failures (a healthy run resets the
        count). A clean return (a deliberate stop, or a finite task finishing) is
        never respawned.
        """
        started = time.monotonic()
        task = asyncio.create_task(coro_factory(), name=name)
        self._background_tasks.add(task)

        def _done(finished: asyncio.Task) -> None:
            self._background_tasks.discard(finished)
            if finished.cancelled():
                return
            exc = finished.exception()
            if exc is None:
                return  # deliberate shutdown or a self-completing task
            logger.error("Mercury supervised task %s died: %r", name, exc, exc_info=exc)
            if not self._running:
                return
            healthy = time.monotonic() - started >= _SUPERVISED_HEALTHY_SECONDS
            attempt = 0 if healthy else _attempt
            if attempt >= _MAX_SUPERVISED_RESTARTS:
                logger.error("Mercury supervised task %s died %d times in rapid succession; "
                             "giving up restarts", name, attempt)
                if on_give_up is not None:
                    try:
                        on_give_up(name)
                    except Exception:  # a tracker must never kill the spawn
                        logger.debug("on_give_up callback for %s raised", name, exc_info=True)
                return

            async def _respawn() -> None:
                await asyncio.sleep(_SUPERVISED_BACKOFF_SECONDS * (attempt + 1))
                if self._running:
                    self._spawn_supervised(coro_factory, name, on_give_up=on_give_up,
                                           _attempt=attempt + 1)

            respawn = asyncio.create_task(_respawn(), name=f"{name}:respawn")
            self._background_tasks.add(respawn)

        task.add_done_callback(_done)
        return task

    async def stop(self) -> None:
        """Stop the host: announce the restart, cancel supervised tasks, disconnect every adapter."""
        from .notify import RESTART_NOTICE_SHUTDOWN, send_lifecycle_notice
        # The restart notice rides the notify sink while every adapter is still connected; it is
        # bounded and best-effort — a failed or wedged send only logs, and the stop proceeds to
        # cancelling turns and closing connections in the existing order.
        await send_lifecycle_notice(self, RESTART_NOTICE_SHUTDOWN)
        self._running = False
        for task in list(self._background_tasks):
            task.cancel()
        self._background_tasks.clear()
        for adapter in self._adapters.values():
            try:
                await adapter.cancel_session_turns()
                await adapter.disconnect()
            except Exception:
                logger.exception("Mercury adapter %s failed to disconnect", adapter.name)

    # -- busy-queue overflow ------------------------------------------------
    def _overflow_queue(self, session_key: str) -> list[Any]:
        """The conversation's FIFO overflow list (2nd+ follow-ups while a turn runs)."""
        return self._overflow.setdefault(session_key, [])

    def _stage_next_queued_event(self, session_key: str, adapter: BaseAdapter) -> bool:
        """Move the overflow head into the adapter's single pending slot; True when staged.

        Nothing is staged while the slot is occupied — that event is the next turn
        already. This is the promotion Mercury's chat path asks for because it
        returns before the native agent turn would have promoted the overflow itself.
        """
        slot = getattr(adapter, "_pending_messages", None)
        if slot is None or session_key in slot:
            return False
        overflow = self._overflow.get(session_key)
        if not overflow:
            return False
        slot[session_key] = overflow.pop(0)
        return True
