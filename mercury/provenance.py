"""Host-recorded turn provenance for Mercury's Discord footer.

The footer must name the core card and model the Control Room host actually
recorded for the completed turn (``personal/conversations.py`` writes
``turn_provenance`` when it captures a card-chat exchange), never the model's
self-report and never merely the locally selected card: those can disagree, and
the record is the only evidence of what really ran. The host exposes no HTTP
route for a card-chat turn's provenance, so this reads the host's own store
read-only — the same read-only access ``control_room._pairing`` already uses for
the private pairing database, and no new server endpoint.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from contextlib import closing
from pathlib import Path

logger = logging.getLogger(__name__)

_MIND_ID = re.compile(r"[0-9a-f]{32}")
# The host's own label for a card-chat exchange; Mercury only ever writes those.
_CARD_CHAT_CORE = "card-chat"


def _short(value, limit=8):
    return str(value or "")[:limit]


def read_turn_provenance(personal_root, mind_id, reply):
    """The provenance snapshot the host recorded for the card-chat turn whose
    answer is exactly ``reply`` (host records, not the model's own claim).

    Returns ``None`` when the store, the turn, or its snapshot cannot be read;
    callers report that explicitly rather than substituting the selection.
    """
    text = str(reply or "")
    mind = str(mind_id or "")
    if not text or not _MIND_ID.fullmatch(mind):
        return None
    path = Path(personal_root) / f"chat-{mind}.sqlite3"
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute(
                "SELECT turn_provenance.snapshot AS snapshot FROM turns "
                "LEFT JOIN turn_provenance ON turn_provenance.turn = turns.id "
                "WHERE turns.answer = ? AND turns.core = ? ORDER BY turns.rowid DESC LIMIT 1",
                (text, _CARD_CHAT_CORE),
            ).fetchone()
    except (OSError, sqlite3.Error, ValueError) as error:
        logger.warning("Mercury provenance read failed for mind %s: %s", mind, error)
        return None
    if row is None or row["snapshot"] is None:
        return None
    try:
        snapshot = json.loads(row["snapshot"])
    except (TypeError, ValueError):
        return None
    return snapshot if isinstance(snapshot, dict) else None


def _discrepancies(selected_card, recorded):
    """Mismatches between the selected conversation card and what the host ran."""
    if not selected_card:
        return []
    problems = []
    wanted_id = str(selected_card.get("id") or "")
    if wanted_id and str(recorded.get("presetId") or "") != wanted_id:
        problems.append(
            f"the host recorded card \"{recorded.get('core')}\" [{_short(recorded.get('presetId'))}] but the "
            f"selected conversation card is \"{selected_card.get('name')}\" [{_short(wanted_id)}]")
    wanted_model = str(selected_card.get("model") or "")
    if wanted_model and str(recorded.get("model") or "") != wanted_model:
        problems.append(
            f"the host recorded model {recorded.get('model')} but the selected card's model is {wanted_model}")
    return problems


def footer(selected_card, recorded):
    """The provenance footer for one completed turn.

    Names the host-recorded core card and model, states any routing discrepancy
    between them and the selected card, and says so explicitly when the host
    recorded nothing. It never falls back to the selected card, which would
    misattribute the model that actually produced the reply.
    """
    if not recorded:
        return ("\n\nMercury provenance unavailable: the Control Room host recorded no completed card-chat "
                "turn for this reply, so the core and model behind it cannot be attributed.")
    parts = [
        f"core \"{recorded.get('core') or 'unknown'}\" [{_short(recorded.get('presetId'))}]",
        f"model {recorded.get('model') or 'unknown'}",
        f"provider {recorded.get('modelProvider') or recorded.get('provider') or 'unknown'}",
        f"runtime {recorded.get('runtime') or 'unknown'}",
    ]
    text = "\n\nMercury host-recorded provenance: " + " · ".join(parts)
    problems = _discrepancies(selected_card, recorded)
    if problems:
        text += ("\nMercury routing discrepancy: " + "; ".join(problems)
                 + ". The host-recorded core and model are authoritative for this reply.")
    return text
