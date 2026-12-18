"""How one Mercury dispatch is read and reported.

A dispatch record is written by the registry and read live from Control Room; this module turns
that record into the read model every Lantern Line tool reports through: the worker's own report
and the assignment outcome it states, how fresh Mercury's contact with the host is, and the brief
and status payloads those tools return. It owns the dispatch status vocabulary that the registry
and the steering layer both settle against. Nothing here writes to the registry or the host —
those reads live in ``mercury/proxy.py``.

Split out of ``mercury/proxy.py`` so that module stays inside its file-size target.
"""
from __future__ import annotations

import json
import re
import time

from .history import format_jst, parse_timestamp

# Inline budget for a stored dispatch result. A longer result is fetched page by
# page through lantern_worker_result so one tool result can never blow the
# context window, and so a long answer is never cut mid-JSON by MAX_TOOL_RESULT.
MAX_RESULT_PAGE = 8_000
TERMINAL_STATES = ("completed", "failed", "cancelled")
# How long a successful host contact is trusted before a dispatch's host status
# reads as stale. Contact is not progress: only a newer live read moves it.
HOST_STALE_AFTER = 600.0


def _summary(message, limit=200):
    for line in str(message or "").splitlines():
        line = line.strip()
        if line:
            return line[:limit]
    return ""


def _short_question(question, limit=200):
    """A one-line rendering of a decision's question for a plain note (whitespace collapsed)."""
    return " ".join(str(question or "").split())[:limit]


def _execution_state(status):
    """Transport/execution state: did the worker process or turn run and produce a result?"""
    status = str(status or "")
    if status == "completed":
        return "succeeded"
    if status == "failed":
        return "failed"
    if status in ("cancelled", "cancelling"):
        return "cancelled"
    if status == "running":
        return "running"
    return status or "unknown"


def _json_objects(text):
    decoder = json.JSONDecoder()
    index = 0
    while True:
        start = text.find("{", index)
        if start < 0:
            return
        try:
            value, end = decoder.raw_decode(text, start)
        except ValueError:
            index = start + 1
            continue
        if isinstance(value, dict):
            yield value
        index = max(end, start + 1)


_FAILED_WORDS = ("fail", "error", "blocked", "unable", "abort", "incomplete", "partial", "denied", "refused")
_SUCCESS_WORDS = ("complet", "success", "done", "accomplish", "verified", "passed")


def _report_outcome(answer):
    """The worker's own report of its assignment outcome, or None when it reported none.

    Read from the report's structured status field: an ``outcome`` or
    ``assignment_status`` key in a JSON object it returned, or an ``Outcome:``
    label line (the local-task report convention). Success is never inferred
    from the transport state, so an unreported assignment stays ``unreported``.
    """
    text = str(answer or "")
    for blob in _json_objects(text):
        for key in ("outcome", "assignment_status"):
            value = blob.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip().splitlines()[0][:64]
    match = re.search(r"(?im)^\s*outcome\s*:\s*(\S.*)$", text)
    return match.group(1).strip()[:64] if match else None


def _assignment_state(outcome):
    if not outcome:
        return "unreported"
    lowered = outcome.lower()
    if any(word in lowered for word in _FAILED_WORDS):
        return "failed"
    if any(word in lowered for word in _SUCCESS_WORDS):
        return "succeeded"
    return "unreported"


def _continuation_brief(record):
    """The checkpoint continuation Control Room reported for this dispatch, or None.

    ``current_turn_id`` is the turn of *this same dispatch* Mercury is following: a chain of
    successor turns stays one dispatch, so a successor turn id is an attribute here and never a
    new dispatch id. A settled chain keeps the owner that drove it and reports no state: the
    continuation that carried the work is over, and only a legacy host reports none of this.
    """
    state = record.get("continuation_state")
    owner = record.get("continuation_owner")
    if not state and not owner and not record.get("continuation_message"):
        return None
    return {"state": state,
            "owner": owner,
            "message": record.get("continuation_message") or None,
            "current_turn_id": record.get("current_turn_id") or record.get("session_id")}


def _pending_decision_brief(record):
    """The durable decision this dispatch holds, or None when it never held one.

    The fields are Control Room's own — its decision id, state, question, the paused turn and the
    one successor an answer started — plus, once resolved, the outcome Mercury recorded from the
    chain. ``awaiting_decision`` (on the brief) is the one fact that says the hold is live; a
    decision whose state is ``answered`` or ``cancelled`` is history, kept so a later read does not
    have to guess what happened.
    """
    decision_id = record.get("decision_id")
    if not decision_id:
        return None
    return {
        "id": decision_id,
        "state": record.get("decision_state"),
        "question": record.get("decision_question"),
        # The paused turn the answer route is addressed by, and the one successor an answer
        # started (both Control Room's own ids; a successor is a turn of this same dispatch).
        "turn_id": record.get("decision_turn_id"),
        "successor_id": record.get("decision_successor_id"),
        "message": record.get("decision_message") or None,
        # The host's ISO stamp of when the pause was created, and when Mercury last read it.
        "created_at": record.get("decision_created_at"),
        "created_at_jst": format_jst(record.get("decision_created_at")),
        "at": record.get("decision_at"),
        "at_jst": format_jst(record.get("decision_at")),
    }


def _host_turn_completed_at(turn):
    """Control Room's own completion time for one worker turn, or None.

    Read from the turn's provenance snapshot (``completedAt``, written when the
    runtime finished the turn). None when the host supplies none — never guessed.
    """
    provenance = turn.get("provenance") if isinstance(turn, dict) else None
    value = provenance.get("completedAt") if isinstance(provenance, dict) else None
    return parse_timestamp(value)


def _host_status(record, *, unreachable=False):
    """How much is actually known about the host, without implying progress.

    ``settled`` the dispatch is terminal; ``unreachable`` the last refresh got no
    answer from the host API; ``unknown`` no successful contact was ever recorded;
    ``stale`` the last successful contact is older than ``HOST_STALE_AFTER``;
    otherwise ``contacted``. A successful contact is contact, not progress — only
    ``last_activity`` is the host's own record of what the worker was doing.
    """
    if str(record.get("status") or "") in TERMINAL_STATES:
        return "settled"
    if unreachable:
        return "unreachable"
    contact = record.get("last_contact_at")
    if contact is None:
        return "unknown"
    try:
        age = time.time() - float(contact)
    except (TypeError, ValueError):
        return "unknown"
    return "stale" if age > HOST_STALE_AFTER else "contacted"


def _host_note(status, record):
    """A plain sentence for a host status that observed no worker progress."""
    if status == "unreachable":
        return ("No answer came back from the Control Room host API on the last refresh; no "
                "worker activity was observed. This is not progress.")
    if status == "unknown":
        return ("No successful host contact has been recorded for this dispatch; the registry "
                "shows no observed worker activity.")
    if status == "stale":
        return (f"The last successful host contact was {format_jst(record.get('last_contact_at'))}; "
                "nothing later was observed, so no progress is implied.")
    return None


def _dispatch_brief(record):
    answer = str(record.get("answer") or "")
    outcome = _report_outcome(answer)
    workspace_id = record.get("workspace_id")
    return {
        "id": record.get("id"),
        "surface": record.get("surface"),
        "core_id": record.get("core_id"),
        # The workspace the dispatch actually ran in, as resolved when it was dispatched.
        # A record written before this was recorded names none and reads as unknown; it is
        # never back-filled with the bound workspace.
        "workspace": ({"id": workspace_id, "name": record.get("workspace_name") or workspace_id}
                      if workspace_id else None),
        "status": record.get("status"),
        "execution": _execution_state(record.get("status")),
        "outcome": outcome,
        "assignment": _assignment_state(outcome),
        "result_available": bool(answer.strip()),
        "result_length": len(answer),
        "created": record.get("created"),
        "created_jst": format_jst(record.get("created")),
        "updated": record.get("updated"),
        "updated_jst": format_jst(record.get("updated")),
        # The host's own terminal execution time for the worker turn, and when Mercury first
        # observed the dispatch terminal. Each is recorded once and never moved by a later
        # refresh; a host that supplies no time leaves executed_at unknown, never guessed.
        "executed_at": record.get("executed_at"),
        "executed_jst": format_jst(record.get("executed_at")),
        "terminal_observed_at": record.get("terminal_observed_at"),
        "terminal_observed_jst": format_jst(record.get("terminal_observed_at")),
        # A successful host contact is not progress: last_contact_at is the last successful
        # status/refresh call and last_activity the host's own record of what the worker was
        # doing (null when the host reported none, or before any contact was made).
        "last_contact_at": record.get("last_contact_at"),
        "last_contact_jst": format_jst(record.get("last_contact_at")),
        "last_activity": record.get("last_activity"),
        "terminal": str(record.get("status") or "") in TERMINAL_STATES,
        "host_status": _host_status(record),
        "message": _summary(record.get("message")),
        # The continuation this dispatch rides, when Control Room reported one, and whether the
        # whole chain has resolved. A single-turn dispatch reports no continuation and a terminal
        # chain of one turn.
        "continuation": _continuation_brief(record),
        "chain_terminal": bool(record.get("chain_terminal")),
        # The durable decision-pause this dispatch is holding, when Control Room holds one, and
        # the one fact that says the hold is live: a paused dispatch stays running and terminal is
        # never true for it, so a holder shows awaiting_decision while its state is still pending.
        "pending_decision": _pending_decision_brief(record),
        "awaiting_decision": str(record.get("decision_state") or "") in ("pending", "starting"),
        # The last steering attempt, when a steer was ever sent or refused: the host's own
        # acceptance state and, separately, whether delivery to the live turn is confirmed (a
        # refusal the host never saw reads as ``not_attempted``, never as delivery).
        "steer": ({"state": record.get("steer_state"),
                   "delivery": record.get("steer_delivery"),
                   "delivery_confirmed": record.get("steer_delivery") == "confirmed",
                   "turn_id": record.get("steer_turn_id"),
                   "at": record.get("steer_at"),
                   "at_jst": format_jst(record.get("steer_at")),
                   "reason": record.get("steer_reason")}
                  if record.get("steer_state") else None),
    }


def _status_payload(record, refresh_note=None, unreachable=False):
    answer = str(record.get("answer") or "")
    payload = _dispatch_brief(record)
    # The refresh's own contact outcome decides host_status here (a terminal dispatch stays
    # settled regardless); this is the one field that honestly reports an unreachable host.
    payload["host_status"] = _host_status(record, unreachable=unreachable)
    host_note = _host_note(payload["host_status"], record)
    if host_note:
        payload["host_note"] = host_note
    payload.update({
        "conversation_id": record.get("conversation_id"),
        "session_id": record.get("session_id"),
        "current_turn_id": record.get("current_turn_id") or record.get("session_id"),
        "error": record.get("error"),
    })
    if answer.strip():
        payload["answer"] = answer[:MAX_RESULT_PAGE]
        if len(answer) > MAX_RESULT_PAGE:
            payload["answer_truncated"] = True
            payload["next"] = (f"lantern_worker_result dispatch_id={record.get('id')} "
                               f"offset={MAX_RESULT_PAGE}")
    if refresh_note:
        payload["refresh_note"] = refresh_note
    return payload
