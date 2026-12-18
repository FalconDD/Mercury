"""Durable state for a dispatch's opt-in subscription to Control Room lifecycle events.

A completion notification says only that a dispatch ended. A lifecycle-event subscription is the
opt-in extra: the same dispatch's own continuation chain, read back as Control Room records each
fact about it (a checkpoint accepted, a continuation started or failed, a steer accepted,
delivered or failed). It is off unless a turn names kinds, and it is a per-dispatch, per
conversation subscription — never a turn, never a model call.

This module owns the closed vocabulary, its validation, the two subscription tables and the
Control-Room-host capability cache; the dispatch registry that uses them is the mixin's subclass.
Split out of ``mercury/proxy.py`` so that module keeps inside its file-size target, the same way
``mercury/dispatch_view.py`` was.

Design facts taken from Control Room's contract (dispatch 08e0883f), never invented here:

* the event log is a durable sqlite sequence: each event has a stable integer ``id`` (its ``seq``),
  and an ascending read is ``after=cursor`` (exclusive) plus ``order=asc``;
* events for a conversation are read with ``conversation=<id>`` and filtered to the dispatch's own
  chain in this host, because other turns and tasks share the conversation id;
* ``since`` is a fixed ISO lower bound stamped when the subscription is seeded, so registration
  backfills the events that happened between dispatch creation and registration but never floods
  from the whole log;
* the same event id may be seen again after a restart or a re-fetch, so a notice is delivered once
  per (subscription, event id) — the delivery row is the dedupe;
* the failure to *record* an event is best-effort on the host, so a missing event proves nothing
  and is never reported as a definitive failure.
"""
from __future__ import annotations

import json
import time

# Control Room's closed lifecycle-event vocabulary, in the host's own order. A subscription names
# only these; an unknown value is refused with the allowed set, never silently dropped. The kinds
# and their shapes are fixed by the host: checkpoint.accepted (state null, {"waitingForUser"}),
# checkpoint.decision_requested (state "awaiting_decision", detail {"decisionId", "question"}),
# decision.answered (state "answered", succTurnId = the single successor, detail {"decisionId"}),
# decision.cancelled (state "cancelled", detail {"decisionId", "reason"}), continuation.started
# (the other kind setting succTurnId, detail {"owner"}), continuation.failed (state "failed",
# detail {"reason", "restart"?}), steer.accepted (state "accepted", detail {"pending"}),
# steer.delivered (state "injected") and steer.failed (state = the outcome verbatim).
LIFECYCLE_KINDS = (
    "checkpoint.accepted",
    "checkpoint.decision_requested",
    "decision.answered",
    "decision.cancelled",
    "continuation.started",
    "continuation.failed",
    "steer.accepted",
    "steer.delivered",
    "steer.failed",
)


def validate_lifecycle_kinds(values):
    """Validate an opt-in subscription's kinds against the closed set.

    Returns ``(kinds, refusal)``: the de-duplicated kinds in the vocabulary's own order, or an
    explicit refusal naming every unknown value and the full allowed set. Absent or empty is the
    completion-only default, not a refusal. The closed order is what a delivery key and a stored
    row are written in, so the same subscription is spelled the same way every time.
    """
    if values is None:
        return [], None
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, (list, tuple, set, frozenset)):
        return [], {"error": "events must be a list of lifecycle event kinds from: "
                             + ", ".join(LIFECYCLE_KINDS)}
    wanted = {str(value) for value in values}
    unknown = sorted(wanted - set(LIFECYCLE_KINDS))
    if unknown:
        return [], {"error": f"Unknown lifecycle event kind(s): {', '.join(unknown)}. Allowed "
                             f"kinds: {', '.join(LIFECYCLE_KINDS)}"}
    return [kind for kind in LIFECYCLE_KINDS if kind in wanted], None


class EventSubscriptions:
    """The lifecycle-event subscription tables and the host capability cache.

    A mixin over the registry that owns :attr:`lock`, :meth:`_connect` and :meth:`_add_column`;
    its only job is these tables, so the proxy's dispatch registry stays one class.
    """

    def _init_event_tables(self, db):
        """Create the subscription tables and their additive columns (safe on an old database).

        ``dispatch_event_subscriptions`` is one row per (dispatch, conversation) subscription:
        ``chain_turns`` is the JSON set of the dispatch's own turn ids, ``cursor`` the last event
        id consumed, ``since`` the fixed lower bound and ``unsupported``/``closed`` the two ways a
        subscription stops (a host without the route, or a spent one). ``dispatch_event_
        deliveries`` is the dedupe: one row per event id whose notice was posted.
        """
        db.execute("""CREATE TABLE IF NOT EXISTS dispatch_event_subscriptions(
            dispatch_id TEXT NOT NULL, thread_key TEXT NOT NULL, kinds TEXT NOT NULL,
            conversation_id TEXT NOT NULL, chain_turns TEXT NOT NULL DEFAULT '[]',
            cursor INTEGER NOT NULL DEFAULT 0, since TEXT,
            unsupported INTEGER NOT NULL DEFAULT 0, closed INTEGER NOT NULL DEFAULT 0,
            attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, subscribed_at REAL NOT NULL,
            PRIMARY KEY(dispatch_id, thread_key))""")
        db.execute("""CREATE TABLE IF NOT EXISTS dispatch_event_deliveries(
            dispatch_id TEXT NOT NULL, thread_key TEXT NOT NULL, event_id INTEGER NOT NULL,
            kind TEXT NOT NULL, delivered REAL NOT NULL,
            PRIMARY KEY(dispatch_id, thread_key, event_id))""")
        # A subscription rides the completion-notification request row: ``kinds`` is the JSON
        # list this turn asked for on one dispatch, NULL for the completion-only default. Additive
        # on a row written before subscriptions existed.
        self._add_column(db, "kinds", "TEXT", table="notify_requests")
        # A separate table, not a column on host_capabilities: a 404 here must never read as a
        # negative continuation verdict (or the reverse), so the two capabilities stay apart.
        db.execute("""CREATE TABLE IF NOT EXISTS host_lifecycle_capabilities(
            host TEXT PRIMARY KEY, supported INTEGER NOT NULL, checked REAL NOT NULL)""")

    def pending_event_subscriptions(self):
        """Open subscriptions, oldest first, joined to the watch that carries the delivery origin.

        The delivery origin (platform, chat, thread, profile) lives on the completion watch, so it
        is joined in; a subscription whose watch is missing still reads, with a NULL origin, and a
        send for it fails loudly rather than silently.
        """
        with self._connect() as db:
            rows = db.execute(
                "SELECT s.dispatch_id, s.thread_key, s.kinds, s.conversation_id, s.chain_turns, "
                "s.cursor, s.since, s.attempts, w.platform, w.chat_id, w.thread_id, w.scope_id, "
                "w.user_id, w.profile FROM dispatch_event_subscriptions s "
                "LEFT JOIN dispatch_watches w ON w.dispatch_id=s.dispatch_id "
                "AND w.thread_key=s.thread_key WHERE s.closed=0 AND s.unsupported=0 "
                "ORDER BY s.subscribed_at, s.dispatch_id").fetchall()
        return [dict(row) for row in rows]

    def advance_event_cursor(self, dispatch_id, thread_key, cursor, chain_turns=None):
        """Move one subscription's cursor (and, when given, the chain it has grown)."""
        with self.lock, self._connect() as db:
            if chain_turns is None:
                db.execute("UPDATE dispatch_event_subscriptions SET cursor=? WHERE dispatch_id=? "
                           "AND thread_key=?", (int(cursor), str(dispatch_id), str(thread_key)))
            else:
                db.execute("UPDATE dispatch_event_subscriptions SET cursor=?, chain_turns=? "
                           "WHERE dispatch_id=? AND thread_key=?",
                           (int(cursor), json.dumps(list(chain_turns)), str(dispatch_id),
                            str(thread_key)))

    def record_event_delivery(self, dispatch_id, thread_key, event_id, kind):
        """Claim one event's single notice; False when it was already claimed.

        ``INSERT OR IGNORE`` decides the winner in one statement, so a re-fetched page or a
        restart after a delivered event can never post it twice. The claim is released on a
        genuine send failure.
        """
        with self.lock, self._connect() as db:
            cursor = db.execute(
                "INSERT OR IGNORE INTO dispatch_event_deliveries(dispatch_id,thread_key,event_id,"
                "kind,delivered) VALUES(?,?,?,?,?)",
                (str(dispatch_id), str(thread_key), int(event_id), str(kind), time.time()))
        return cursor.rowcount == 1

    def event_delivered(self, dispatch_id, thread_key, event_id):
        with self._connect() as db:
            row = db.execute("SELECT 1 FROM dispatch_event_deliveries WHERE dispatch_id=? AND "
                             "thread_key=? AND event_id=?",
                             (str(dispatch_id), str(thread_key), int(event_id))).fetchone()
        return row is not None

    def release_event_delivery(self, dispatch_id, thread_key, event_id):
        """Undo a claim whose send genuinely failed, so a later sweep retries the event."""
        with self.lock, self._connect() as db:
            db.execute("DELETE FROM dispatch_event_deliveries WHERE dispatch_id=? AND "
                       "thread_key=? AND event_id=?",
                       (str(dispatch_id), str(thread_key), int(event_id)))

    def note_event_subscription_error(self, dispatch_id, thread_key, error):
        """Record a failed read or send; the cursor is left where it is so events are retried."""
        with self.lock, self._connect() as db:
            db.execute("UPDATE dispatch_event_subscriptions SET attempts=attempts+1, last_error=? "
                       "WHERE dispatch_id=? AND thread_key=?",
                       (str(error)[:2000], str(dispatch_id), str(thread_key)))

    def close_event_subscription(self, dispatch_id, thread_key, reason, *, unsupported=False):
        """Retire a subscription: a host with no route, or a spent one. Idempotent."""
        with self.lock, self._connect() as db:
            db.execute("UPDATE dispatch_event_subscriptions SET closed=1, unsupported=?, "
                       "last_error=? WHERE dispatch_id=? AND thread_key=?",
                       (1 if unsupported else 0, str(reason)[:2000], str(dispatch_id),
                        str(thread_key)))

    def host_lifecycle_capability(self, host):
        """``(supported, checked)`` for one host's lifecycle-events route, or None if unknown."""
        with self._connect() as db:
            row = db.execute("SELECT supported, checked FROM host_lifecycle_capabilities WHERE "
                             "host=?", (str(host),)).fetchone()
        return (bool(row["supported"]), float(row["checked"])) if row else None

    def set_host_lifecycle_capability(self, host, supported):
        """Record whether a host serves the lifecycle-events route (a 404 is a negative)."""
        with self.lock, self._connect() as db:
            db.execute("INSERT INTO host_lifecycle_capabilities(host,supported,checked) "
                       "VALUES(?,?,?) ON CONFLICT(host) DO UPDATE SET "
                       "supported=excluded.supported, checked=excluded.checked",
                       (str(host), 1 if supported else 0, time.time()))
