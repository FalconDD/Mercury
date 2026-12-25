"""The ported integration core must import cleanly and stay self-contained.

A behaviour-contract test, not a change detector: it fails if the port grows a
runtime dependency on the donor tree (``agent``/``gateway``/``tools``/``utils``/
``hermes_cli`` ...) or on a third-party package the core does not declare.
"""
from __future__ import annotations

import importlib
import pkgutil

import mercury


def _core_modules() -> list[str]:
    return sorted(
        m.name
        for m in pkgutil.iter_modules(mercury.__path__)
        if not m.name.startswith("_")
    )


def test_every_core_module_imports() -> None:
    failures = {}
    for name in _core_modules():
        try:
            importlib.import_module(f"mercury.{name}")
        except Exception as exc:  # noqa: BLE001 - report every failure, not the first
            failures[name] = f"{type(exc).__name__}: {exc}"
    assert not failures, failures


def test_no_donor_tree_imports() -> None:
    """No ported module may import the Hermes tree at module scope."""
    import re
    from pathlib import Path

    donor_roots = (
        "agent", "gateway", "tools", "utils", "hermes_cli", "tui_gateway",
        "cron", "plugins", "providers", "terminal_backends", "persistence",
        "bots", "speech", "browser", "acp_adapter", "approval", "hermes_platform",
        "run_agent", "hermes_constants", "cli",
    )
    pattern = re.compile(r"^\s*(?:from|import)\s+(" + "|".join(donor_roots) + r")\b")
    offenders = {}
    for path in (Path(mercury.__file__).parent).glob("*.py"):
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if pattern.match(line):
                offenders.setdefault(path.name, []).append(f"{lineno}: {line.strip()}")
    assert not offenders, offenders
