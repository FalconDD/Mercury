"""Inference-free host delivery of Mercury worker-dispatch completion notices.

"Tell me when Ninereeds is done" used to be answerable only by the model polling
``lantern_worker_status`` in a loop. This module makes the host own the wait: a turn registers a
request (``lantern_worker_notify``, recorded by ``mercury/proxy.py``), here the gateway process
binds it to the conversation that asked — from the verified inbound origin, never from
model-supplied text — and posts one plain notice when the dispatch ends.

What fires delivery:

* the normal case is THIS ZERO-INFERENCE SWEEP, which needs no model call, no turn and no
  conversation: :meth:`MercuryNotifier.reconcile` reads the operational registry (the same
  ``MERCURY_STATE_DB`` the dispatcher writes) and posts one notice per watched dispatch whose
  stored state is terminal. A dispatch's terminal state is written by the process that runs the
  worker (the proxy's dispatch thread, or Control Room's own worker host), never by this gateway,
  so the sweep is the event source on both sides of that process boundary;
* a dispatch that ended between registration and the end of the registering turn is delivered
  immediately at bind time, so an answer that arrives during the turn is not delayed a tick;
* after a restart the same sweep is the reconciler: watches are durable rows, a still-running
  dispatch stays pending, and a terminal one is delivered once.

Guards: registration is idempotent (``ON CONFLICT DO NOTHING`` on one watch row per dispatch and
conversation), delivery is exactly once (an atomic claim before the send), a failed send is
released for a later sweep with the error kept, and a notice is never produced for a completion
that predates the request.

Coexistence: delivery is a plain outbound adapter send to the originating conversation. It never
enters a conversation or a turn, never touches the adapter's pending user-message slot or the
``queued_events`` FIFO, and never opens a Control Room request — so an in-flight turn is not
interrupted, queued user messages keep their order, no single-flight guard is collided with, and
notices for different conversations proceed independently.
"""

from __future__ import annotations

import asyncio
import logging
import time

from . import proxy

logger = logging.getLogger(__name__)

# The host sweep: low frequency, zero inference, and idle (one empty read) when nothing is
# watched. A dispatch that is still running is never waited on by anyone.
RECONCILE_INTERVAL = 15.0
# The sweep's first pass waits for the adapters to be connected, like the other host watchers.
STARTUP_DELAY_SECONDS = 5.0
# A claim older than this belonged to a process that died mid-send; that watch is re-claimable.
CLAIM_GRACE_SECONDS = 60.0
# Deliveries are retried by later sweeps; a permanently failing send is retired with the error
# recorded rather than retried forever.
MAX_DELIVERY_ATTEMPTS = 5


def notice_text(payload):
    """The host's notice for one terminal dispatch.

    It states only what the registry knows: whether the worker turn ran or failed, the worker's own
    reported assignment outcome, and where the full report is. A completed turn is never presented
    as a successful assignment.
    """
    dispatch_id = payload.get("id")
    status = str(payload.get("status") or "unknown")
    label = {"completed": "Worker dispatch completed.",
             "failed": "Worker dispatch failed.",
             "cancelled": "Worker dispatch cancelled."}.get(
                 status, f"Worker dispatch {status}.")
    lines = [
        label,
        f"Dispatch: {dispatch_id} ({payload.get('surface')}, core {payload.get('core_id') or '-'})",
        f"Execution: {payload.get('execution')} — what the worker turn itself did.",
    ]
    outcome = str(payload.get("outcome") or "").strip()
    if payload.get("assignment") == "unreported":
        lines.append("Assignment: unreported — the worker stated no outcome for the assignment.")
    else:
        lines.append(f"Assignment: {payload.get('assignment')}" + (f" — {outcome}" if outcome else ""))
    error = str(payload.get("error") or "").strip()
    if error:
        lines.append("Error: " + error[:600])
    if payload.get("result_available"):
        lines.append(f"A stored report of {payload.get('result_length')} characters is available: "
                     f"lantern_worker_result dispatch_id={dispatch_id} (paginated).")
    lines.append("(Posted by the Mercury host when this dispatch ended; no polling was needed.)")
    return "\n".join(lines)


class MercuryNotifier:
    """Binds a turn's notification requests and posts one notice per watched dispatch."""

    def __init__(self, interval=RECONCILE_INTERVAL, startup_delay=STARTUP_DELAY_SECONDS):
        self.interval = interval
        self.startup_delay = startup_delay

    # -- registration, bound to the conversation that asked -----------------------
    async def bind_requests(self, runner, *, question, thread_key, origin, conversation_uid=""):
        """Bind the requests this turn registered to the conversation that asked.

        A request that cannot be bound stays unconsumed for a later turn of the same conversation
        instead of being lost.
        """
        for request in proxy.DISPATCHES.pending_notify_requests(question):
            try:
                await self._bind_one(runner, request, thread_key, origin, conversation_uid)
            except Exception:
                logger.exception("Mercury completion notification could not bind dispatch %s",
                                 request.get("dispatch_id"))
                continue
            proxy.DISPATCHES.consume_notify_request(request["id"], thread_key)

    async def _bind_one(self, runner, request, thread_key, origin, conversation_uid):
        dispatch_id = request["dispatch_id"]
        payload = await asyncio.to_thread(proxy.lantern_status, dispatch_id, False)
        if not payload.get("id"):
            logger.warning("Mercury completion notification dropped for %s: %s", dispatch_id,
                           payload.get("error") or "no dispatch record")
            return
        if payload.get("status") in proxy.TERMINAL_STATES and _ended_before_request(payload, request):
            # The dispatch was already finished when the request was made: never a late notice.
            logger.info("Mercury completion notification for %s skipped: it ended before the request",
                        dispatch_id)
            return
        watch = proxy.DISPATCHES.bind_watch(
            dispatch_id=dispatch_id, thread_key=thread_key, origin=origin,
            conversation_uid=conversation_uid, origin_question=request["origin_question"],
            requested_at=request["created_at"])
        if payload.get("status") in proxy.TERMINAL_STATES:
            await self._deliver(runner, watch, payload)

    # -- delivery -----------------------------------------------------------------
    async def reconcile(self, runner):
        """One sweep: post the notice for every watched dispatch that has ended."""
        for watch in proxy.DISPATCHES.pending_watches():
            dispatch_id, thread_key = watch["dispatch_id"], watch["thread_key"]
            try:
                payload = await asyncio.to_thread(proxy.lantern_status, dispatch_id, True)
            except Exception as error:
                # One conversation's read must not hold back another conversation's notice: the
                # row stays pending and a later sweep retries it.
                logger.warning("Mercury completion notification read failed for %s: %r",
                               dispatch_id, error, exc_info=True)
                continue
            if not payload.get("id"):
                proxy.DISPATCHES.close_watch(dispatch_id, thread_key,
                                             payload.get("error") or "no dispatch record")
                logger.warning("Mercury completion notification dropped for %s: %s", dispatch_id,
                               payload.get("error") or "no dispatch record")
                continue
            if payload.get("status") not in proxy.TERMINAL_STATES:
                continue
            await self._deliver(runner, watch, payload)

    async def watch(self, runner):
        """Run the sweep while the gateway lives. It never waits for a dispatch."""
        await asyncio.sleep(self.startup_delay)
        while getattr(runner, "_running", True):
            try:
                await self.reconcile(runner)
            except Exception:
                logger.exception("Mercury completion-notification sweep failed")
            await asyncio.sleep(self.interval)

    async def _deliver(self, runner, watch, payload):
        dispatch_id, thread_key = watch["dispatch_id"], watch["thread_key"]
        if not proxy.DISPATCHES.claim_delivery(dispatch_id, thread_key,
                                              stale_before=time.time() - CLAIM_GRACE_SECONDS):
            return  # another pass owns this notice
        attempts = int(watch.get("attempts") or 0) + 1
        try:
            await deliver_notice(runner, watch, notice_text(payload))
        except Exception as error:
            if attempts >= MAX_DELIVERY_ATTEMPTS:
                proxy.DISPATCHES.close_watch(dispatch_id, thread_key,
                                             f"delivery failed {attempts}x: {error}")
                logger.error("Mercury completion notification for %s was not delivered after %d "
                             "attempts: %r", dispatch_id, attempts, error)
            else:
                proxy.DISPATCHES.release_delivery(dispatch_id, thread_key, error)
                logger.warning("Mercury completion notification for %s deferred (attempt %d): %r",
                               dispatch_id, attempts, error, exc_info=True)
            return
        proxy.DISPATCHES.mark_delivered(dispatch_id, thread_key)
        logger.info("Mercury completion notification for %s delivered to %s/%s", dispatch_id,
                    watch.get("platform"), watch.get("chat_id"))


async def deliver_notice(runner, watch, text):
    """Post one plain host notice into the conversation that asked.

    The same outbound path Mercury's local-task completion uses: the adapter that answers the
    originating conversation sends the text. An outbound send is not user input and carries no
    authorization, does not occupy the adapter's pending user-message slot or its ``queued_events``
    FIFO, and opens no Control Room request.
    """
    adapter = runner._delivery_adapter_for(_origin_source(watch))
    if adapter is None:
        raise RuntimeError(f"no adapter answers {watch.get('platform')} conversation "
                           f"{watch.get('chat_id')}")
    receipt = await adapter.send(watch["chat_id"], text)
    if getattr(receipt, "success", True) is False:
        raise RuntimeError(f"the adapter reported a failed send: "
                           f"{getattr(receipt, 'error', None) or 'unknown'}")


def _origin_source(watch):
    """Rebuild the originating conversation's source from the host-stored origin.

    ``_delivery_adapter_for`` answers exactly this shape — the provenance-less source cron, kanban
    and restored sessions deliver through — so the notice reaches the bot that received the request
    and no conversation but that one. Imported here, not at module scope: this is Mercury's only
    use of the gateway's session model.
    """
    from gateway.config import Platform
    from gateway.session import SessionSource
    return SessionSource(
        platform=Platform(str(watch.get("platform") or "local")),
        chat_id=str(watch.get("chat_id") or ""),
        thread_id=watch.get("thread_id") or None,
        user_id=watch.get("user_id") or None,
        scope_id=watch.get("scope_id") or None,
        profile=watch.get("profile") or None,
    )


def _ended_before_request(payload, request):
    """Whether the terminal write the registry holds predates the notification request."""
    try:
        return float(payload.get("updated") or 0) < float(request.get("created_at") or 0)
    except (TypeError, ValueError):
        return False
