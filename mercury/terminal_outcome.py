"""What ended a Mercury turn that produced no answer, and what to tell the operator.

A turn can settle without an answer to deliver on two paths: the card simple-chat
turn (``gateway.handle_mercury_event``) and the host-owned native conversation
turn (``conversation.ConversationService.poll_once``). Both used to collapse every
such ending into one generic sentence, which is how a real failure reached the
operator with no cause: the host had recorded a failed inference and a failed
memory capture, and neither was named.

``classify`` is the one classifier both sites share, so their wording cannot
drift: ``for_chat`` reads a simple-chat response body, ``for_turn`` reads a
terminal Control Room turn row, and ``for_error`` reads the ``ControlRoomError``
that ended a turn instead of answering it. A ``TurnOutcome`` carries the kind, the
sentence shown in place of the missing answer (empty only for a turn that
produced its own), and a short sanitized detail for the log.

No text here claims an exchange was saved: each failure names its own cause and
says only what the recorded facts prove. A save is never inferred from the
absence of an error, and a host error string is redacted rather than quoted back.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# The complete vocabulary. A new way for a turn to end is added here, never as
# another sentence inside a call site.
COMPLETE = "complete"                    # the turn produced its own answer
MISSING_ANSWER = "missing_answer"        # terminal, nothing failed, no answer text
INFERENCE_FAILED = "inference_failed"    # the turn state is failed: no answer was produced
MEMORY_FAILED = "memory_failed"          # the host recorded that the memory write failed
TASK_ACCEPTED = "task_accepted"          # a delegated task took the turn; its answer is elsewhere
CANCELLED = "cancelled"                  # the user cancelled, or the host interrupted, the turn
TIMED_OUT = "timed_out"                  # the host or the provider did not answer in time
RECORDING_FAILED = "recording_failed"    # the host answered but returned no conversation to record
UNAVAILABLE = "unavailable"              # the personal Mycelium could not be reached
REJECTED = "rejected"                    # the host refused the request
KINDS = (COMPLETE, MISSING_ANSWER, INFERENCE_FAILED, MEMORY_FAILED, TASK_ACCEPTED,
         CANCELLED, TIMED_OUT, RECORDING_FAILED, UNAVAILABLE, REJECTED)

# A recorded memory job in one of these states produced no memory: the writer or
# the reviewer failed, or the pipeline blocked the job. Every other state
# (queued, review, ready, stored, discarded) is not evidence of a failed write.
MEMORY_FAILED_STATES = ("failed", "blocked")
# A delegated task's own terminal outcomes. Anything else means the host accepted
# the task and has not settled it, so this turn owes no answer of its own.
DELEGATION_TERMINAL = ("completed", "failed", "aborted", "cancelled")

_MISSING_ANSWER_TEXT = (
    "I couldn't produce a reply this turn: the turn settled without any answer text. "
    "Nothing was claimed as saved.")
_INFERENCE_FAILED_TEXT = (
    "I couldn't produce a reply this turn: the inference ended in error before it produced any "
    "answer text. Nothing was claimed as saved.")
_MEMORY_FAILED_TEXT = (
    "I couldn't produce a reply this turn, and the exchange could not be recorded in memory. "
    "Nothing was saved.")
_MEMORY_FAILED_ANSWERED_TEXT = (
    "This exchange could not be recorded in memory. Nothing was saved.")
_TASK_ACCEPTED_TEXT = (
    "This turn was accepted as a delegated task before producing an answer; the task's own record "
    "holds its answer. Nothing was claimed as saved.")
_CANCELLED_TEXT = "This turn was cancelled before it produced an answer. Nothing was claimed as saved."
_INTERRUPTED_TEXT = (
    "The host interrupted this turn before it produced an answer. Nothing was claimed as saved.")

# Credential shapes a host error string can carry. The classifier's text is shown
# to the operator, so a token is redacted rather than quoted back.
_BEARER = re.compile(r"(?i)\b(bearer|basic)\s+\S+")
_ASSIGNED = re.compile(
    r"(?i)\b(api[-_ ]?key|token|secret|password|credential|authorization)\b\s*[:=]\s*\S+")
_SPACE = re.compile(r"\s+")


def _redact(message: str) -> str:
    """One bounded line with credential shapes removed: never a provider body."""
    text = _SPACE.sub(" ", str(message or "")).strip()
    text = _BEARER.sub(r"\1 [redacted]", text)
    text = _ASSIGNED.sub(r"\1 [redacted]", text)
    return text[:300]


@dataclass(frozen=True)
class TurnOutcome:
    """One classified ending: its kind, the sentence to show, and a log detail."""

    kind: str
    text: str          # shown in place of a missing answer; empty for COMPLETE
    detail: str = ""

    def diagnostic(self) -> str:
        """One log line naming the kind and its sanitized cause, never the answer text."""
        return f"kind={self.kind} detail={self.detail or '-'}"


def classify(*, answer: str = "", state: str = "", status: int = 0,
             accepted: bool = False, memory_failed: bool = False,
             message: str = "") -> TurnOutcome:
    """Classify one turn from the facts its own host recorded.

    ``answer`` is the text the turn produced (empty when it produced none), ``state``
    the host's terminal turn state, ``status`` the HTTP status of the
    ``ControlRoomError`` that ended the turn instead of answering it, ``accepted`` a
    delegated task the host took on, ``memory_failed`` the host's record that a
    memory write failed, and ``message`` that error's own text.
    """
    answer = str(answer or "")
    state = str(state or "")
    status = int(status or 0)
    error_text = _redact(message)

    # A turn that raised ended before any answer existed: the status says which
    # failure it was, and none of them is the same as another.
    if status:
        detail = f"status {status}"
        if status == 400:
            return TurnOutcome(REJECTED, f"I can't run this chat turn: {error_text}",
                               detail)
        if status in (408, 504):
            return TurnOutcome(
                TIMED_OUT,
                "The personal Mycelium did not answer this turn in time (a provider or host "
                f"timeout). Nothing was claimed as saved. ({error_text})", detail)
        if status == 502:
            return TurnOutcome(
                RECORDING_FAILED,
                "The personal Mycelium answered, but did not return this turn's conversation, "
                f"so the exchange could not be recorded. Nothing was saved. ({error_text})",
                detail)
        return TurnOutcome(
            UNAVAILABLE,
            "My personal Mycelium is unavailable right now, so I can't answer with "
            f"memory-backed conversation. Nothing was saved. ({error_text})", detail)

    if accepted:
        return TurnOutcome(TASK_ACCEPTED, _TASK_ACCEPTED_TEXT,
                           "host accepted a delegated task")
    if state in ("canceled", "cancelled"):
        return TurnOutcome(CANCELLED, _CANCELLED_TEXT, f"turn state {state}")
    if state == "interrupted":
        return TurnOutcome(CANCELLED, _INTERRUPTED_TEXT, "turn state interrupted")
    if state == "failed":
        detail = "turn state failed"
        if memory_failed:
            detail += "; memory recording failed"
        return TurnOutcome(INFERENCE_FAILED, _INFERENCE_FAILED_TEXT, detail)
    if memory_failed:
        text = _MEMORY_FAILED_ANSWERED_TEXT if answer.strip() else _MEMORY_FAILED_TEXT
        return TurnOutcome(
            MEMORY_FAILED, text,
            f"turn state {state or 'unknown'}; memory recording failed")
    if answer.strip():
        return TurnOutcome(COMPLETE, "", "answer present")
    return TurnOutcome(MISSING_ANSWER, _MISSING_ANSWER_TEXT,
                       f"turn state {state or 'unknown'} with no answer text")


def for_chat(result) -> TurnOutcome:
    """Classify one simple-chat response body (the card turn path).

    ``memoryWarning`` is the host's own record that this turn's memory write
    failed; it is the only memory evidence a simple-chat body carries.
    """
    return classify(answer=str(result.get("reply") or ""), state="complete",
                    memory_failed=bool(result.get("memoryWarning")))


def for_turn(turn) -> TurnOutcome:
    """Classify one terminal Control Room conversation turn row."""
    memory = turn.get("memoryProcessing") or {}
    snapshot = turn.get("provenance") or {}
    task_state = str(snapshot.get("status") or "")
    accepted = (str(turn.get("core") or "") == "delegation"
                and task_state not in DELEGATION_TERMINAL)
    return classify(
        answer=str(turn.get("answer") or ""), state=str(turn.get("state") or ""),
        accepted=accepted,
        memory_failed=str(memory.get("state") or "") in MEMORY_FAILED_STATES)


def for_error(error) -> TurnOutcome:
    """Classify the Control Room error that ended a turn instead of answering it."""
    return classify(status=getattr(error, "status", 0) or 0, message=str(error))
