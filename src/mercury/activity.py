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

import json
import re

from .display import (get_tool_emoji, get_tool_verb, prepare_tool_preview,
                      tool_verb_connector)

# Native display labels and ACP titles take precedence over coarse ACP categories.
HOST_TOOL_NAMES = {
    "command": "terminal", "bash": "terminal", "shell": "terminal", "execute": "terminal",
    "file changes": "write_file", "write": "write_file", "edit": "patch", "apply_patch": "patch",
    "read": "read_file", "search": "search_files", "grep": "search_files", "glob": "search_files",
    "skill": "skill_view", "view_skill": "skill_view", "worker_memory_read": "recall",
    "fetch": "web_extract", "web_fetch": "web_extract",
    "readfile": "read_file", "writefile": "write_file", "edit_file": "patch",
    "exec_command": "terminal", "run": "terminal", "load_skill": "skill_view",
}
_CATEGORIES = {"read": "read_file", "edit": "patch", "run": "terminal",
               "search": "search_files", "memory": "recall"}
_PRIMARY_ARG = {"terminal": "command", "write_file": "path", "web_search": "query",
                "read_file": "path", "patch": "path", "search_files": "pattern",
                "skill_view": "name", "skill_manage": "name", "web_extract": "urls"}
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


def _arguments(detail):
    """ACP supplies location lines followed by possibly truncated JSON. Never print that blob."""
    if isinstance(detail, dict):
        return detail, ""
    raw = str(detail or "").strip()
    if not raw or raw.startswith("["):
        return {}, ""
    # A command or query may contain literal braces. Only a line starting with
    # an object is ACP input, preceded by zero or more location lines.
    lines = raw.splitlines()
    payload = next((line for line in lines if line.startswith("{")), None)
    if payload is None:
        return {}, lines[0]
    try:
        args = json.loads(payload)
    except (ValueError, RecursionError):
        args = {}
    return args, "" if lines[0] == payload else lines[0]


def tool_line(name, detail="", category=None):
    """Render only the tool's display argument, never its result or execution metadata."""
    host = _clip(name) or "Tool"
    key = host.lower().replace(" ", "_")
    tool = HOST_TOOL_NAMES.get(host.lower(), key)
    args, plain = _arguments(detail)
    if not get_tool_verb(tool):
        tool = _CATEGORIES.get(category, tool)
    if not get_tool_verb(tool):
        # An unknown ACP title may itself be a full command or a description.
        return f"⚙️ {host}" + (f": {_clip(plain)}" if plain and not category else "")
    field = _PRIMARY_ARG.get(tool)
    preview = ""
    if field:
        value = args.get(field)
        if not value:
            alias = {"path": "file_path", "command": "cmd", "pattern": "query",
                     "name": "skill", "urls": "url"}.get(field)
            value = args.get(alias) or plain
            if not value and tool == "read_file":
                value = args.get("file") or args.get("filepath")
        if not value and category and key not in _CATEGORIES and not get_tool_verb(key):
            value = host.partition(" ")[2]
        if tool == "web_extract" and isinstance(value, list) and value:
            value = value[0]
        if isinstance(value, str) and value:
            if tool == "read_file" and value.lower().endswith("/skill.md"):
                tool, field, value = "skill_view", "name", value.split("/")[-2]
            preview = prepare_tool_preview(tool, {**args, field: value}, fallback="",
                                           max_len=ACTIVITY_PREVIEW_LEN).text
    text = f"{get_tool_emoji(tool)} {get_tool_verb(tool)}"
    return text + tool_verb_connector(tool) + _oneline(preview) if preview else text


def compact(text):
    """Keep the most recent complete lines in a single Discord message."""
    return "\n".join(_clip(line, 180) for line in text.splitlines()[-10:])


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
