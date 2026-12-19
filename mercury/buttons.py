"""Resolution seam for Mercury's operator cards.

A card's button press arrives from the Discord plugin, which has already enforced the platform
allowlist. This module is the Mercury-side authority on the press: it refuses an actor who is not
the operator embedded in the card's thread key, then performs the action against the host (a native
approval decision) or the operator YOLO store. It is stateless — every dependency is rebuilt from
the Mercury config, so a press that lands after a Mercury restart still resolves against the host.
"""
from __future__ import annotations

import json

from .control_room import ControlRoomClient, ControlRoomError
from .conversation import (ConversationStore, _json_list, drop_pending_approval,
                           host_request_resolved, load_config)
from .yolo import YoloStore, describe, operator_key, operator_user_id


def _unannounce(store, thread_key, request_id):
    """Make the next poll re-announce one approval (used when YOLO is disabled mid-warning)."""
    row = store.get(thread_key) or {}
    announced = [rid for rid in _json_list(row.get("announced_approvals")) if rid != request_id]
    store.update(thread_key,
                 announced_approvals=json.dumps(announced) if announced else None)


def _decide(store, config, thread_key, session_id, request_id, decision):
    """Answer one host approval. Blocking; returns ``(status, text)``."""
    if not request_id or not session_id:
        return "gone", "That approval is no longer pending."
    client = ControlRoomClient(config["personal_root"], port=config["personal_port"])
    try:
        mind = client.personal_ai()
        mind_id = mind["id"] if isinstance(mind, dict) else None
    except (ControlRoomError, KeyError, TypeError):
        return "refused", "Control Room is unavailable right now; the card stays open."
    if not mind_id:
        return "refused", "The personal mind is not available; the card stays open."
    try:
        client.native_decide(mind_id, session_id, request_id, decision)
    except ControlRoomError as error:
        if error.status == 400:
            # A refusal does not say whether the request settled. Verify against the host's own
            # event log: only a settled request is dropped; a still-pending or unreadable one
            # leaves the card live rather than claim the press was answered.
            if host_request_resolved(client, mind_id, session_id, request_id):
                drop_pending_approval(store, thread_key, request_id)
                return ("gone",
                        f"Approval request {request_id} is no longer pending on the host; nothing was answered.")
        return "refused", f"Control Room refused the decision ({error}); the card stays open."
    drop_pending_approval(store, thread_key, request_id)
    return ("approved" if decision == "approve" else "denied",
            f"Approval request {request_id} {'approved' if decision == 'approve' else 'denied'}.")


def resolve_mercury_action(*, thread_key, action, actor_id, session_id=None, request_id=None):
    """Resolve one Mercury card press. Blocking: the caller runs it off-loop.

    Returns ``(status, text)`` with ``status`` one of ``approved``/``denied``/``gone`` (the card is
    settled with ``text``) or ``refused`` (the press is rejected and the card stays live).
    """
    operator = operator_user_id(thread_key)
    if not operator or str(actor_id or "") != operator:
        return ("refused",
                "Only the operator who owns this conversation may answer this card.")
    config = load_config()
    store = ConversationStore(config["state_db"])
    yolo = YoloStore(config["state_db"])
    key = operator_key(thread_key)

    if action == "cancel":
        return "gone", "Cancelled."
    if action == "yolo_enable":
        return "approved", describe(yolo.enable(key)) + " It now auto-approves tool requests."
    if action == "yolo_disable":
        yolo.disable(key)
        note = ""
        if request_id:
            _unannounce(store, thread_key, request_id)
            yolo.forget_warning(key, request_id)
            note = " The pending approval is being re-posted for you to answer."
        return "gone", "YOLO mode disabled." + note
    if action == "yolo_continue":
        yolo.confirm(key)
        status, text = _decide(store, config, thread_key, session_id, request_id, "approve")
        if status == "approved":
            text += " YOLO mode renewed for another 3 hours."
        return status, text
    if action in ("approve", "deny"):
        return _decide(store, config, thread_key, session_id, request_id,
                       "approve" if action == "approve" else "decline")
    return "refused", "That action is not available."
