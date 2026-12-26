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
from typing import TYPE_CHECKING

from .dispatch_view import TERMINAL_STATES

if TYPE_CHECKING:
    import sqlite3
    import threading
    from collections.abc import Callable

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


def identity_columns(admission):
    """The (mycelium, conversation, turn) a request's verified identity stamps, or all ``None``.

    The legacy direct route carries no identity, so its rows keep every identity column NULL and
    stay readable by the prompt-text queries; an identity row is never matched by those.
    """
    if admission is None:
        return None, None, None
    return admission.mycelium, admission.conversation, admission.turn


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

    # The registry that composes this mixin supplies these; declared so a reader and the type
    # checker both see the contract the docstring states.
    lock: threading.Lock
    _connect: Callable[[], sqlite3.Connection]
    _add_column: Callable[..., bool]

    def _init_event_tables(self, db):
        """Create the subscription tables and their additive columns (safe on an old database).

        ``dispatch_event_subscriptions`` is one row per (dispatch, conversation) subscription:
        ``chain_turns`` is the JSON set of the dispatch's own turn ids, ``cursor`` the last event
        id consumed, ``since`` the fixed lower bound and ``unsupported``/``closed`` the two ways a
        subscription stops (a host without the route, or a spent one). ``dispatch_event_
        deliveries`` is the dedupe: one row per event id whose notice was posted.

        ``dispatch_origins`` is what makes a decision notice MANDATORY rather than opt-in: the
        dispatching process records the originating chat text, the host binds it to the verified
        conversation with ``bind_dispatch_origin``, and ``pending_decision_targets`` then reads the
        dispatches that may be waiting on a decision with no subscription at all. ``decision_
        announcements`` is the dedupe for that notice: one row per (dispatch, decision id), claimed
        before the send so at most one is ever posted even when the subscription path and the
        mandatory path both see the same pause.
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
        db.execute("""CREATE TABLE IF NOT EXISTS dispatch_origins(
            dispatch_id TEXT PRIMARY KEY, origin_question TEXT NOT NULL, created_at REAL NOT NULL,
            consumed INTEGER NOT NULL DEFAULT 0, thread_key TEXT, platform TEXT, chat_id TEXT,
            thread_id TEXT, scope_id TEXT, user_id TEXT, profile TEXT, message_id TEXT)""")
        db.execute("""CREATE TABLE IF NOT EXISTS decision_announcements(
            dispatch_id TEXT NOT NULL, decision_id TEXT NOT NULL, claimed REAL, announced REAL,
            closed INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT, PRIMARY KEY(dispatch_id, decision_id))""")
        # The one acceptance receipt a bound dispatch owes the conversation that asked. It lives
        # on the origin row because that is where both halves already meet: the dispatch id alone
        # keys the claim (never the prompt text), and the row's bound origin is the destination.
        # Additive on a row written before receipts existed; such a row is retired below rather
        # than back-filled, because its acceptance happened before anything could record it.
        receipt_added = self._add_column(db, "receipt_claimed", "REAL", table="dispatch_origins")
        for name, definition in (("receipt_announced", "REAL"),
                                 ("receipt_closed", "INTEGER NOT NULL DEFAULT 0"),
                                 ("receipt_attempts", "INTEGER NOT NULL DEFAULT 0"),
                                 ("receipt_last_error", "TEXT")):
            self._add_column(db, name, definition, table="dispatch_origins")
        if receipt_added:
            db.execute("UPDATE dispatch_origins SET receipt_closed=1")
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
                "w.user_id, w.profile, w.message_id FROM dispatch_event_subscriptions s "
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

    # -- mandatory decision notices: the dispatch's origin and its single announcement -------
    # These are not a subscription. A dispatch that may hold a pending decision is announced to
    # the conversation that started it whether or not anything was subscribed, so the two tables
    # here carry the origin the host binds and the one-notice claim that both paths take.
    def record_dispatch_origin(self, dispatch_id, origin_question, admission=None):
        """Record a dispatch's originating chat text; the host binds the conversation after.

        Written by the dispatching process, which knows the turn's own origin text (the gateway
        alone holds the verified inbound origin, so it binds the row in the next turn). A dispatch
        with neither an originating chat text nor a verified identity records nothing — nothing to
        bind it to. Idempotent per dispatch: the first write wins.

        ``admission`` is the request's verified Control Room identity, when it carries one: the row
        is then stamped with the admitted conversation and bound from that conversation alone,
        never from prompt text. The admitted conversation is a destination in its own right, so an
        admitted dispatch records its row with no origin text at all — the native conversation
        runtime sends the user turn as content parts, which is deliberately never read as origin
        text, and gating on text there would drop the row the host has to bind.
        """
        text = str(origin_question or "").strip()
        mycelium, conversation_id, turn_id = identity_columns(admission)
        if not text and mycelium is None:
            return
        with self.lock, self._connect() as db:
            db.execute("INSERT INTO dispatch_origins(dispatch_id,origin_question,created_at,"
                       "mycelium,conversation_id,turn_id) VALUES(?,?,?,?,?,?) "
                       "ON CONFLICT(dispatch_id) DO NOTHING",
                       (str(dispatch_id), text, time.time(), mycelium, conversation_id, turn_id))

    def pending_origin_requests(self, question):
        """Recorded LEGACY dispatch origins this chat turn has not bound yet, oldest first.

        Identity rows are excluded: they are bound by their admitted conversation
        (:meth:`identity_origin_requests`), never by matching prompt text.
        """
        with self._connect() as db:
            rows = db.execute(
                "SELECT dispatch_id, origin_question, created_at FROM dispatch_origins "
                "WHERE origin_question=? AND consumed=0 AND mycelium IS NULL AND created_at>=? "
                "ORDER BY created_at", (str(question or ""), time.time() - 900)).fetchall()
        return [dict(row) for row in rows]

    def identity_origin_requests(self, conversation_id):
        """Unbound dispatch origins recorded under one admitted conversation, oldest first.

        Read by the conversation that owns *conversation_id*; the row's own conversation column is
        the only key, so a successor turn on the same conversation still finds them.
        """
        with self._connect() as db:
            rows = db.execute(
                "SELECT dispatch_id, origin_question, created_at FROM dispatch_origins "
                "WHERE mycelium IS NOT NULL AND conversation_id=? AND consumed=0 "
                "ORDER BY created_at", (str(conversation_id or ""),)).fetchall()
        return [dict(row) for row in rows]

    def bind_dispatch_origin(self, dispatch_id, thread_key, origin):
        """Bind one recorded origin to the conversation that asked, from the verified origin.

        The origin snapshot is the host's own inbound source — platform, chat, thread, scope, user,
        profile — never model text, so a mandatory notice can only reach the chat that dispatched.
        Written once per dispatch (a second bind is a no-op), and marked consumed so only bound
        dispatches are read for a pending decision.
        """
        origin = origin or {}
        with self.lock, self._connect() as db:
            db.execute(
                "UPDATE dispatch_origins SET consumed=1, thread_key=?, platform=?, chat_id=?, "
                "thread_id=?, scope_id=?, user_id=?, profile=?, message_id=? "
                "WHERE dispatch_id=? AND consumed=0",
                (str(thread_key or ""), origin.get("platform"), origin.get("chat_id"),
                 origin.get("thread_id"), origin.get("scope_id"), origin.get("user_id"),
                 origin.get("profile"), origin.get("message_id"), str(dispatch_id)))

    def pending_decision_targets(self):
        """Bound dispatches that may be waiting on a decision, with the origin to announce to.

        Only a dispatch still running can hold a live decision (a paused dispatch stays nonterminal
        until its decision resolves), so a terminal one is never read again. The origin columns are
        joined in whole so the sweep carries a destination without a second lookup.
        """
        with self._connect() as db:
            rows = db.execute(
                "SELECT o.dispatch_id, o.origin_question, o.thread_key, o.platform, o.chat_id, "
                "o.thread_id, o.scope_id, o.user_id, o.profile, o.message_id "
                "FROM dispatch_origins o "
                "JOIN dispatches d ON d.id=o.dispatch_id WHERE o.consumed=1 AND d.status NOT IN "
                "(?,?,?) ORDER BY o.created_at, o.dispatch_id", TERMINAL_STATES).fetchall()
        return [dict(row) for row in rows]

    def claim_decision_announcement(self, dispatch_id, decision_id, *, stale_before):
        """Atomically claim one decision's single announcement; its attempt count, or None.

        The claim is keyed by (dispatch, decision id) — the decision's own identity — so the
        subscription path and the mandatory path racing for the same pause send exactly one notice
        between them, and a re-fetched event or a restart cannot announce it again. A claim older
        than *stale_before* belonged to a process that died mid-send and is re-claimable. An
        announced or retired claim is never returned.
        """
        now = time.time()
        with self.lock, self._connect() as db:
            cursor = db.execute(
                "INSERT OR IGNORE INTO decision_announcements(dispatch_id,decision_id,claimed,"
                "announced,closed,attempts) VALUES(?,?,?,NULL,0,1)",
                (str(dispatch_id), str(decision_id), now))
            if cursor.rowcount != 1:
                cursor = db.execute(
                    "UPDATE decision_announcements SET claimed=?, attempts=attempts+1 "
                    "WHERE dispatch_id=? AND decision_id=? AND announced IS NULL AND closed=0 "
                    "AND (claimed IS NULL OR claimed<?)",
                    (now, str(dispatch_id), str(decision_id), float(stale_before)))
                if cursor.rowcount != 1:
                    return None
            row = db.execute("SELECT attempts FROM decision_announcements WHERE dispatch_id=? AND "
                             "decision_id=?", (str(dispatch_id), str(decision_id))).fetchone()
        return int(row["attempts"]) if row else None

    def mark_decision_announced(self, dispatch_id, decision_id):
        with self.lock, self._connect() as db:
            db.execute("UPDATE decision_announcements SET announced=?, claimed=NULL, last_error=NULL "
                       "WHERE dispatch_id=? AND decision_id=? AND announced IS NULL",
                       (time.time(), str(dispatch_id), str(decision_id)))

    def release_decision_announcement(self, dispatch_id, decision_id, error):
        """A failed send stays pending for a later sweep: recoverable, never silently lost."""
        with self.lock, self._connect() as db:
            db.execute("UPDATE decision_announcements SET claimed=NULL, last_error=? "
                       "WHERE dispatch_id=? AND decision_id=? AND announced IS NULL AND closed=0",
                       (str(error)[:2000], str(dispatch_id), str(decision_id)))

    def retire_decision_announcement(self, dispatch_id, decision_id, error):
        """Retire an announcement whose retries are spent, with the error kept."""
        with self.lock, self._connect() as db:
            db.execute("UPDATE decision_announcements SET closed=1, claimed=NULL, last_error=? "
                       "WHERE dispatch_id=? AND decision_id=? AND announced IS NULL",
                       (str(error)[:2000], str(dispatch_id), str(decision_id)))

    # -- acceptance receipts: one host-generated notice per accepted dispatch ----------------
    # A dispatch the host actually admitted owes the conversation that asked a receipt saying so,
    # independently of any model prose and of whether the dispatch has finished or whether a
    # completion notification was ever registered. It rides the same origin row the decision
    # notices do: the dispatch id alone keys the claim (never prompt text), and the row's bound
    # origin is the destination. Read regardless of the dispatch's own status, because acceptance
    # already happened even when the worker has since ended.
    def receipt_targets(self, dispatch_ids=None):
        """Bound dispatches owing an acceptance receipt, with the facts the notice states.

        A receipt is owed once per dispatch: its claim (``receipt_claimed``) and outcome
        (``receipt_announced``/``receipt_closed``) live on the origin row, so a re-sweep, a restart
        or a second binding never posts it twice. The join supplies the worker identity and
        workspace the receipt names and the dispatch status so the text can state the verified
        registry state; a pre-existing origin row was retired when the columns were added, so an
        acceptance from before receipts existed is never announced.
        """
        if dispatch_ids is not None:
            dispatch_ids = [str(dispatch_id) for dispatch_id in dispatch_ids]
            if not dispatch_ids:
                return []
        # Discord shows tool activity and the outcome. Keep its administrative receipt internal.
        where = ("o.consumed=1 AND o.receipt_announced IS NULL AND o.receipt_closed=0 "
                 "AND o.platform != 'discord'")
        params = []
        if dispatch_ids is not None:
            where += " AND o.dispatch_id IN (" + ",".join("?" for _ in dispatch_ids) + ")"
            params = dispatch_ids
        with self._connect() as db:
            rows = db.execute(
                "SELECT o.dispatch_id, o.origin_question, o.thread_key, o.platform, o.chat_id, "
                "o.thread_id, o.scope_id, o.user_id, o.profile, o.message_id, d.surface, d.core_id, "
                "d.workspace_id, d.workspace_name, d.status FROM dispatch_origins o "
                "JOIN dispatches d ON d.id=o.dispatch_id WHERE " + where +
                " ORDER BY o.created_at, o.dispatch_id", params).fetchall()
        return [dict(row) for row in rows]

    def claim_dispatch_receipt(self, dispatch_id, *, stale_before):
        """Atomically claim one dispatch's single receipt; its attempt count, or None.

        Keyed by the dispatch id alone — the dispatch's own identity, never its prompt text — so
        the bind-time posting and the notifier's rescue sweep racing for the same accepted
        dispatch send exactly one receipt between them. A claim older than *stale_before* belonged
        to a process that died mid-send and is re-claimable. An announced or retired receipt is
        never returned.
        """
        now = time.time()
        with self.lock, self._connect() as db:
            cursor = db.execute(
                "UPDATE dispatch_origins SET receipt_claimed=?, receipt_attempts=receipt_attempts+1 "
                "WHERE dispatch_id=? AND receipt_announced IS NULL AND receipt_closed=0 "
                "AND (receipt_claimed IS NULL OR receipt_claimed<?)",
                (now, str(dispatch_id), float(stale_before)))
            if cursor.rowcount != 1:
                return None
            row = db.execute("SELECT receipt_attempts FROM dispatch_origins WHERE dispatch_id=?",
                             (str(dispatch_id),)).fetchone()
        return int(row["receipt_attempts"]) if row else None

    def mark_dispatch_receipt_announced(self, dispatch_id):
        with self.lock, self._connect() as db:
            db.execute("UPDATE dispatch_origins SET receipt_announced=?, receipt_claimed=NULL, "
                       "receipt_last_error=NULL WHERE dispatch_id=? AND receipt_announced IS NULL",
                       (time.time(), str(dispatch_id)))

    def release_dispatch_receipt(self, dispatch_id, error):
        """A failed send stays owed for a later sweep: recoverable, never silently lost."""
        with self.lock, self._connect() as db:
            db.execute("UPDATE dispatch_origins SET receipt_claimed=NULL, receipt_last_error=? "
                       "WHERE dispatch_id=? AND receipt_announced IS NULL AND receipt_closed=0",
                       (str(error)[:2000], str(dispatch_id)))

    def retire_dispatch_receipt(self, dispatch_id, error):
        """Retire a receipt whose retries are spent, with the error kept."""
        with self.lock, self._connect() as db:
            db.execute("UPDATE dispatch_origins SET receipt_closed=1, receipt_claimed=NULL, "
                       "receipt_last_error=? WHERE dispatch_id=? AND receipt_announced IS NULL",
                       (str(error)[:2000], str(dispatch_id)))
