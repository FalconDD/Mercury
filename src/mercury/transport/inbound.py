"""The one place a platform event enters Mercury's dispatcher.

An adapter's receive callback turns a raw platform payload into a
``(MessageEvent, SessionSource)`` and calls :meth:`InboundPump.deliver`; the pump
hands that pair to ``mercury.gateway.handle_mercury_inbound`` and nothing else. All
routing — busy-queueing, slash commands, local tasks, chat turns — lives behind that
one entry point, so an adapter never decides a Mercury behaviour and a new adapter
cannot take a second, divergent path.

The pump is deliberately thin: it holds the runner and awaits the dispatcher. The
gateway owns the conversation lifecycle, the durable queue and the delivery of the
reply.
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


class InboundPump:
    """Delivers inbound platform events to Mercury's single dispatcher."""

    def __init__(self, runner: Any) -> None:
        self.runner = runner

    async def deliver(self, event: Any, source: Any) -> Any:
        """Dispatch one inbound message; returns the dispatcher's reply text (or None).

        ``event.internal`` (a host-produced synthetic event) is passed through so the
        dispatcher skips user authorization exactly as it does on the donor path.
        """
        from ..gateway import handle_mercury_inbound
        return await handle_mercury_inbound(
            self.runner, event, source, bool(getattr(event, "internal", False)))

    async def deliver_event(self, event: Any) -> Any:
        """Dispatch an event that carries its own ``source`` (the common adapter shape)."""
        source = getattr(event, "source", None)
        if source is None:
            raise ValueError("inbound event carries no source")
        return await self.deliver(event, source)
