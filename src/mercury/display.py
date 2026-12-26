"""Tool emoji, verb and preview formatting for the activity rail.

Extracted from the Hermes donor ``agent/display.py`` (MIT, (c) 2025 Nous Research), together
with ``agent/redact_approval_display.sanitize_command_for_display``. Only the closed set of
helpers ``mercury/activity.py`` needs is kept: it maps a Control Room tool event onto the
curated tool names and renders one line.

The donor's skin engine, tool registry, i18n catalog, browser/TTS/diff renderers, bridge labels
and remote-device prefix have no Mercury caller and are replaced here by the small native tables
below (specifically ``_TOOL_EMOJIS`` for the registry emoji, ``_TOOL_VERBS``/connector sets for the
``display.verb.*`` catalog, and ``_shell_t`` for the shell-preview catalog strings).
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit

__all__ = [
    "ToolPreview",
    "get_tool_emoji",
    "get_tool_verb",
    "prepare_tool_preview",
    "tool_verb_connector",
    "verb_drops_preview",
]


# ── Emoji ────────────────────────────────────────────────────────────────
# The donor read its emoji from the tool registry (one registration per tool) with a skin
# override. Mercury carries the curated emojis for the tools its rail renders.

_TOOL_EMOJIS = {
    "recall": "🧠",
    "memory": "🧠",
    "web_extract": "📄",
    "skill_manage": "📝",
    "skills_list": "📚",
    "skill_view": "📚",
    "search_files": "🔎",
    "patch": "🔧",
    "read_file": "📖",
    "terminal": "💻",
    "write_file": "✍️",
    "web_search": "🔍",
}


def get_tool_emoji(tool_name: str, default: str = "⚡") -> str:
    """Display emoji for a tool: Mercury's curated table, then *default*."""
    return _TOOL_EMOJIS.get(tool_name) or default


# ── Tool preview (one-line summary of a tool call's primary argument) ─────

def _oneline(text: str) -> str:
    """Collapse whitespace (including newlines) to single spaces."""
    return " ".join(text.split())


def _tail_trunc(text: str, limit: int | None) -> str:
    """Tail-truncate to ``limit`` chars with ``...`` (0/None = unlimited). The result never
    exceeds ``limit``: for 1-3 the ellipsis itself is clipped (``text[:limit - 3]`` would go
    negative and hand back almost the whole string)."""
    if not limit or limit <= 0 or len(text) <= limit:
        return text
    return "." * limit if limit <= 3 else text[:limit - 3] + "..."


def _display_url(value: Any) -> str:
    """Extract a display-only URL without assuming model argument types."""
    value = (value.get("url") or value.get("href")) if isinstance(value, dict) else value
    return value.strip() if isinstance(value, str) else ""


def _http_url(candidate: str) -> str | None:
    """``candidate`` when it parses as an absolute http(s) URL, else None."""
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return None
    return candidate if parsed.scheme.lower() in {"http", "https"} and parsed.netloc else None


@dataclass(frozen=True)
class ToolPreview:
    """A compact tool preview plus presentation facts lost to truncation."""

    text: str
    truncated: bool = False
    url: str | None = None


# ── Command sanitisation (from agent/redact_approval_display.py) ─────────
# Display integrity: a command string must not hide what it does behind invisible code points or
# padding. Every control, format, private-use, unassigned and surrogate code point (category C*,
# except tab/newline), line/paragraph separators, and blank-rendering marks/letters becomes a
# visible escape; long space runs collapse to a marker. Ordinary text is untouched.

_NON_ASCII_RE = re.compile(r"[^\x20-\x7e\t\n]+")
_BLANK_GLYPHS = frozenset(
    "\u034f\u115f\u1160\u17b4\u17b5\u180b\u180c\u180d\u180f\u2800\u3164\uffa0"
    + "".join(map(chr, range(0xFE00, 0xFE10))) + "".join(map(chr, range(0xE0100, 0xE01F0))))
_SPACE = r"[ \t\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]"
# Mid-line runs (after visible text) of 21+, or line-leading runs past any sane indentation.
_PAD_RE = re.compile(rf"(?<=\S){_SPACE}{{21,}}|(?m:^){_SPACE}{{65,}}")
# 3+ consecutive blank or whitespace-only lines; the match ends at a newline so the next line keeps its indent.
_BLANK_RE = re.compile(rf"\n(?:{_SPACE}*\n){{3,}}")
_SAME_CHAR_RUN_RE = re.compile(r"(.)\1*", re.DOTALL)


def _escape_run(run: str) -> str:
    """Escape the invisible code points of a non-ASCII run; 4+ repeats of one show once with their count."""
    def one(m: re.Match) -> str:
        ch, n = m.group(1), len(m.group())
        cat = unicodedata.category(ch)
        if not (ch in _BLANK_GLYPHS or cat[0] == "C" or cat in ("Zl", "Zp")):
            return m.group()
        esc = ch.encode("unicode_escape").decode("ascii")
        return f"⟨{esc} ×{n}⟩" if n >= 4 else esc * n
    return _SAME_CHAR_RUN_RE.sub(one, run)


def sanitize_command_for_display(text: str | None) -> str:
    """Make hidden content in a command string visible; clean text comes back unchanged."""
    if not text:
        return ""
    out = _NON_ASCII_RE.sub(lambda m: _escape_run(m.group()), text)
    out = _BLANK_RE.sub(lambda m: f"\n⟨+{m.group().count(chr(10)) - 1} blank lines⟩\n", out)
    return _PAD_RE.sub(lambda m: f" ⟨+{len(m.group())} whitespace chars⟩ ", out)


# ── Shell command summarisation ──────────────────────────────────────────

_SHELL_SILENT_HEADS = {"cd", "pushd", "popd", "export", "set", "unset", "source", ".", "true", "false", ":"}
_SHELL_PIPE_TAIL_HEADS = {"head", "tail", "wc", "sort", "uniq"}


def _shell_basename(head: str) -> str:
    return head.rsplit("/", 1)[-1] if head else ""


def _scan_quoted(text: str) -> Iterator[tuple[int, str, bool]]:
    """Yield ``(index, char, inside_quotes)``; a quote closes unless backslash-escaped."""
    quote: str | None = None
    for i, ch in enumerate(text):
        if quote:
            yield i, ch, True
            if ch == quote and (i == 0 or text[i - 1] != "\\"):
                quote = None
        elif ch in {"'", '"'}:
            quote = ch
            yield i, ch, True
        else:
            yield i, ch, False


def _split_shell_words(segment: str) -> list[str]:
    parts: list[list[str]] = [[]]
    for _, ch, quoted in _scan_quoted(segment):
        if not quoted and ch.isspace():
            parts.append([])
        else:
            parts[-1].append(ch)
    return ["".join(p) for p in parts if p]


def _strip_shell_pipe_tail(segment: str) -> str:
    """Drop a trailing ``| head/tail/wc/sort/uniq ...`` pipeline stage."""
    words = _split_shell_words(segment)
    for i, word in enumerate(words):
        if word == "|" and _shell_basename(words[i + 1] if i + 1 < len(words) else "") in _SHELL_PIPE_TAIL_HEADS:
            words = words[:i]
            break
    return " ".join(words).strip()


def _split_shell_compound(command: str) -> list[str]:
    """Split on unquoted ``&&`` / ``||`` / ``;`` / newline, dropping pipe tails per segment."""
    raw: list[list[str]] = [[]]
    skip = False
    for i, ch, quoted in _scan_quoted(command):
        if skip:
            skip = False
        elif not quoted and (command.startswith("&&", i) or command.startswith("||", i)):
            raw.append([])
            skip = True
        elif not quoted and ch in {";", "\n"}:
            raw.append([])
        else:
            raw[-1].append(ch)
    segments = (_strip_shell_pipe_tail("".join(buf).strip()) for buf in raw)
    return [s for s in segments if s]


def _shell_head_word(segment: str) -> str:
    """Command name of a segment, skipping leading ``VAR=value`` assignments."""
    words = _split_shell_words(segment)
    while words and re.match(r"^[A-Za-z_]\w*=", words[0]):
        words.pop(0)
    return _shell_basename(words[0] if words else "")


def _clean_shell_segment(segment: str) -> str:
    """Drop redirections (``> file``, ``2>&1``) from a segment."""
    words = _split_shell_words(segment)
    out: list[str] = []
    i = 0
    while i < len(words):
        word = words[i]
        if re.match(r"^\d*(?:>>?|<)$", word):
            i += 2  # operator + target
        elif re.match(r"^\d*(?:>&|<&)\d+$", word):
            i += 1
        else:
            out.append(word)
            i += 1
    return " ".join(out).strip()


def _is_shell_boundary_echo(segment: str) -> bool:
    words = _split_shell_words(segment)
    if _shell_basename(words[0] if words else "") != "echo":
        return False
    return bool(re.search(r"-{2,}|_exit=|(?:^|\s|=)\$[?{]|PIPESTATUS", " ".join(words[1:])))


def summarize_shell_command(command: str) -> str:
    """Compact shell wrapper/plumbing for display while preserving raw command elsewhere."""
    original = _oneline(command)
    if not original:
        return ""
    segments = _split_shell_compound(original)
    if len(segments) <= 1:
        return _clean_shell_segment(segments[0] if segments else original) or original
    core: list[str] = []
    for segment in segments:
        cleaned = _clean_shell_segment(segment)
        if cleaned and _shell_head_word(cleaned) not in _SHELL_SILENT_HEADS and not _is_shell_boundary_echo(cleaned):
            core.append(cleaned)
    if not core:
        return original
    count = len(core) - 1
    if not count:
        return core[0]
    return f"{core[0]} + {count} command" if count == 1 else f"{core[0]} + {count} commands"


# ── Preview builders ─────────────────────────────────────────────────────

# The single primary argument a tool's preview is built from; the host's ``detail`` is that
# argument's value.
_PRIMARY_ARGS = {
    "terminal": "command", "web_search": "query", "web_extract": "urls", "read_file": "path",
    "write_file": "path", "patch": "path", "search_files": "pattern", "browser_navigate": "url",
    "browser_click": "ref", "browser_type": "text", "image_generate": "prompt", "text_to_speech": "text",
    "vision_analyze": "question", "skill_view": "name", "skills_list": "category", "cronjob_manage": "action",
    "execute_code": "code", "browser_exec": "code", "delegate_task": "goal",
    "skill_manage": "name",
}
_FALLBACK_PREVIEW_KEYS = ("query", "text", "command", "path", "name", "prompt", "code", "goal")


def _read_file_line_label(args: dict) -> str:
    offset, limit = args.get("offset"), args.get("limit")
    if not isinstance(offset, int) or offset <= 0:
        return ""
    return f"L{offset}-{offset + limit - 1}" if isinstance(limit, int) and limit > 1 else f"L{offset}"


def _preview_read_file(args: dict, max_len: int) -> str | None:
    path = args.get("path") or args.get("file") or args.get("filepath")
    label = (Path(str(path).replace("\\", "/")).name or str(path)) if path is not None else None
    return None if label is None else _tail_trunc(f"{label} {_read_file_line_label(args)}".strip(), max_len) or None


def _preview_skill_view(args: dict, max_len: int) -> str | None:
    name = _oneline(str(args.get("name") or ""))
    file_path = args.get("file_path")
    label = (f"{name} → {_oneline(str(file_path))}" if name else _oneline(str(file_path))) if file_path else name
    return _tail_trunc(label, max_len) or None


def _preview_shell(key: str):
    def _build(args: dict, max_len: int) -> str | None:
        command = args.get(key)
        # Sanitize before summarizing: the rail must not hide what the command does.
        return None if command is None else _tail_trunc(
            summarize_shell_command(sanitize_command_for_display(str(command))), max_len) or None
    return _build


# Tool-specific preview builders: f(args, max_len) -> preview. Tools not listed fall through to
# the primary-argument lookup in build_tool_preview.
_PREVIEW_BUILDERS = {
    "terminal": _preview_shell("command"),
    "read_file": _preview_read_file,
    "skill_view": _preview_skill_view,
}


def build_tool_preview(tool_name: str, args: dict, max_len: int = 0) -> str | None:
    """Build a short preview of a tool call's primary argument for display (``max_len`` 0 = unlimited)."""
    if not args:
        return None
    builder = _PREVIEW_BUILDERS.get(tool_name)
    return builder(args, max_len) if builder is not None else _primary_arg_preview(tool_name, args, max_len)


def _primary_arg_preview(tool_name: str, args: dict, max_len: int) -> str | None:
    key = _PRIMARY_ARGS.get(tool_name) or next((k for k in _FALLBACK_PREVIEW_KEYS if k in args), None)
    if not key or key not in args:
        return None
    value = args[key]
    preview = _oneline(str((value[0] if value else "") if isinstance(value, list) else value))
    return _tail_trunc(preview, max_len) if preview else None


def prepare_tool_preview(tool_name: str, args: dict | None, *, fallback: str, max_len: int) -> ToolPreview:
    """Compact preview plus explicit truncation/URL facts (the uncapped preview is
    rebuilt from the arguments so an upstream display cap cannot drop its link target)."""
    full_text = build_tool_preview(tool_name, args, max_len=0) or fallback
    text = _tail_trunc(full_text, max_len)
    truncated = text != full_text
    url = _http_url(_display_url(full_text)) if truncated else None
    return ToolPreview(text=text, truncated=truncated, url=url)


# ── Friendly tool verbs: "web_search <q>" -> "Searching the web for <q>" ──
# Curated built-ins only: each tool's verb is fixed, not computed. A tool with no entry (any
# custom/host tool) yields no verb, and the rail falls back to the host's own label.

_TOOL_VERBS = {
    "recall": "Recalling memory",
    "memory": "Updating memory",
    "web_extract": "Reading",
    "skill_manage": "Updating skill",
    "skills_list": "Listing skills",
    "skill_view": "Reading skill",
    "search_files": "Searching files",
    "patch": "Editing",
    "read_file": "Reading",
    "web_search": "Searching the web",
    "write_file": "Writing",
    "terminal": "Running",
}

# Verbs that read better joined to their preview with " for " (search-style phrasing).
_TOOL_VERBS_FOR_CONNECTOR: frozenset[str] = frozenset({"web_search", "search_files"})
# Verbs that read better without the argument preview appended.
_TOOL_VERBS_NO_PREVIEW: frozenset[str] = frozenset({"skills_list", "session_search"})


def get_tool_verb(tool_name: str) -> str | None:
    """Friendly verb for a curated tool, or None; callers compose
    ``f"{verb}{tool_verb_connector(tool)}{preview}"`` themselves."""
    return _TOOL_VERBS.get(tool_name)


def tool_verb_connector(tool_name: str) -> str:
    """Return the connector between a verb and its preview (" for " or " ")."""
    return " for " if tool_name in _TOOL_VERBS_FOR_CONNECTOR else " "


def verb_drops_preview(tool_name: str) -> bool:
    """Whether the verb should render alone, without the argument preview."""
    return tool_name in _TOOL_VERBS_NO_PREVIEW
