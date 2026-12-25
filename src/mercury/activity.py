"""Control Room tool-activity lines for Mercury's Discord activity rail (P1).

The personal Control Room emits, on its native event stream, ``tool`` events
(``{id, name, detail, status}``) and ``phase`` events (``thinking``/``working``). Mercury's
Discord rail renders the SAME shape of line from its own tools — emoji from
:func:`mercury.display.get_tool_emoji`, verb + preview from
:func:`mercury.display.get_tool_verb`/:func:`mercury.display.prepare_tool_preview`. This module
is the small adapter: it maps the host's display names onto the curated tool names those
formatters key on, builds one line per tool event, dedups consecutive repeats into a ``(xN)``
suffix, and marks the terminal line. It holds no state and does no I/O:
``mercury/local_tasks.py`` accumulates the text into the task row and edits one Discord bubble in
place.
"""
from __future__ import annotations

import re

from .display import (get_tool_emoji, get_tool_verb, prepare_tool_preview,
                      tool_verb_connector, verb_drops_preview)

# Host display name (Control Room native_runtime TOOL_NAMES) -> the curated tool name whose emoji,
# verb and preview builder the rail already formats. A name with no entry keeps the
# host's own label and a generic emoji, so an unmapped tool still renders (never dropped).
HOST_TOOL_NAMES = {
    "Command": "terminal",
    "File changes": "write_file",
    "Web search": "web_search",
}
# The single primary argument each mapped tool's preview is built from; the host's ``detail`` is
# that argument's value (a command, a path, a query).
_PRIMARY_ARG = {"terminal": "command", "write_file": "path", "web_search": "query"}
ACTIVITY_PREVIEW_LEN = 80
# Genuinely terminal tool statuses; a repeated id still carrying one of these earns a failure line.
FAILED_TOOL_STATES = frozenset({"failed", "declined", "interrupted"})
_REPEAT = re.compile(r"^(?P<base>.*) \(x(?P<count>\d+)\)$")
_MAX_IDS = 500

PHASE_LABELS = {"thinking": "Thinking", "working": "Working"}
FINAL_LABELS = {
    "completed": "✅ Completed.",
    "failed": "❌ Failed.",
    "cancelled": "🚫 Cancelled.",
    "blocked": "⛔ Blocked.",
}


def _oneline(text):
    return " ".join(str(text or "").split())


def _clip(text, limit=ACTIVITY_PREVIEW_LEN):
    text = _oneline(text)
    return text if len(text) <= limit else text[:limit - 3] + "..."


def phase_line(phase):
    """The seed line for a host phase event ("Thinking"/"Working"), or "" for an unknown phase."""
    return PHASE_LABELS.get(str(phase or "").strip().lower(), "")


def tool_line(name, detail=""):
    """One activity line for a host ``tool`` event.

    A host name the inherited rail curates (``Command``/``File changes``/``Web search``) renders
    exactly as a Hermes tool call does — emoji, verb, connector, preview — so Mercury's chat shows
    the same rail the screenshot shows. Any other host tool keeps its own label with a generic
    emoji and the host's detail.
    """
    host = str(name or "").strip() or "Tool"
    hermes = HOST_TOOL_NAMES.get(host)
    clean = _oneline(detail)
    if hermes is None:
        emoji = get_tool_emoji(host, default="⚙️")
        return f"{emoji} {host}" + (f": {_clip(clean)}" if clean else "")
    emoji = get_tool_emoji(hermes, default="⚙️")
    args = {_PRIMARY_ARG[hermes]: clean} if clean else {}
    preview = (prepare_tool_preview(hermes, args, fallback=clean, max_len=ACTIVITY_PREVIEW_LEN).text
               if clean else "")
    verb = get_tool_verb(hermes)
    if verb and not verb_drops_preview(hermes):
        return f"{emoji} {verb}{tool_verb_connector(hermes)}{preview}" if preview else f"{emoji} {verb}"
    return f"{emoji} {host}" + (f": {preview}" if preview else "")


def append_line(text, line):
    """Append *line* to the accumulated activity *text*, collapsing a consecutive repeat.

    A repeat rewrites the trailing identical line as ``"<line> (xN)"`` (the inherited rail's own
    suffix), so a task that runs the same command ten times shows one line with a count rather
    than ten identical lines.
    """
    line = str(line or "").strip()
    if not line:
        return text or ""
    text = text or ""
    if not text:
        return line
    lines = text.split("\n")
    match = _REPEAT.match(lines[-1])
    if lines[-1] == line:
        lines[-1] = f"{line} (x2)"
        return "\n".join(lines)
    if match and match.group("base") == line:
        lines[-1] = f"{line} (x{int(match.group('count')) + 1})"
        return "\n".join(lines)
    return text + "\n" + line


def final_line(status):
    """The one-line marker the activity bubble is edited into once the task settles."""
    return FINAL_LABELS.get(str(status or "").strip().lower(), "⏹ Finished.")


def prune_ids(ids):
    """Bound a consumed-tool-id set so a very long task cannot grow the row without limit."""
    order = list(ids)
    return order[-_MAX_IDS:]
