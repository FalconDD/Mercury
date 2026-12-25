"""Strict Discord gateway consumer detection shared by cutover/rollback tools.

The old Hermes gateway and Mercury intentionally share the same Python
interpreter (the preserved Hermes venv). Matching an interpreter path or a
generic ``hermes gateway run`` command line therefore misidentifies Mercury's
own gateway as old Hermes. Consumers are classified instead by:

1. systemd cgroup/unit membership from ``/proc/<pid>/cgroup`` (authoritative);
2. the checkout entrypoint token in argv (``/home/aomukai/mercury/hermes`` vs
   the preserved Hermes launcher/checkout), never the interpreter path;
3. the process environment (``HERMES_HOME`` and ``MERCURY_CHAT_ENABLED``),
   used for processes outside a known service cgroup.

If these signals conflict, or a gateway process cannot be attributed, it is
classified ``unknown`` and strict verification fails rather than guessing.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path

KNOWN_UNITS = {
    "hermes-gateway.service": "hermes",
    "mercury-gateway.service": "mercury",
}
MERCURY_CHECKOUT = "/home/aomukai/mercury"
MERCURY_HOME = "/home/aomukai/.local/share/mercury/hermes-home"
HERMES_HOME = "/home/aomukai/.hermes"


@dataclass(frozen=True)
class GatewayProcess:
    pid: int
    kind: str
    unit: str | None
    checkout: str | None
    reason: str

    def to_dict(self):
        return asdict(self)


def parse_unit(cgroup_text):
    """Return the systemd service unit from a /proc/<pid>/cgroup text blob."""
    for line in str(cgroup_text or "").splitlines():
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        for segment in reversed(parts[2].split("/")):
            if segment.endswith(".service"):
                return segment
    return None


def is_gateway_argv(argv):
    tokens = [str(token) for token in (argv or []) if token]
    for index in range(len(tokens) - 1):
        if tokens[index] == "gateway" and tokens[index + 1] == "run":
            return True
    return False


def _checkout_signals(argv, env):
    """Return (kind, checkout_path_label) inferred from argv/env only.

    Interpreter paths are explicitly ignored; only the script/launcher token,
    Hermes home and the Mercury flag count.
    """
    tokens = [str(token) for token in (argv or []) if token]
    signals = set()
    checkout = None
    for token in tokens:
        if token == MERCURY_CHECKOUT + "/hermes" or token.startswith(MERCURY_CHECKOUT + "/"):
            signals.add("mercury")
            checkout = "mercury"
        elif token == HERMES_HOME + "/hermes-agent/.hermes/bin/hermes" or token.startswith(HERMES_HOME + "/hermes-agent/"):
            # This catches the preserved Hermes launcher/script token; the
            # shared venv interpreter sits under the same tree and is handled
            # before this branch by requiring a non-interpreter token below.
            if token.endswith("/.hermes/bin/hermes") or token.endswith("/hermes-agent/hermes"):
                signals.add("hermes")
                checkout = "hermes"
    # A Python interpreter path alone is never a checkout signal. For argv
    # like [venv/bin/python, -B, /home/aomukai/mercury/hermes, gateway, run],
    # the Mercury script token above wins; for the old Hermes main process
    # [tools/python3, -I, -c, <bootstrap>, gateway, run], env decides.
    hermes_home = str((env or {}).get("HERMES_HOME") or "")
    if hermes_home.startswith(MERCURY_HOME):
        signals.add("mercury")
        checkout = checkout or "mercury"
    elif hermes_home == HERMES_HOME or hermes_home.startswith(HERMES_HOME + "/"):
        # Only treat old home as a signal when it is not a Mercury interpreter
        # path; HERMES_HOME is an explicit env value, not an interpreter path.
        signals.add("hermes")
        checkout = checkout or "hermes"
    if str((env or {}).get("MERCURY_CHAT_ENABLED") or "").strip() == "1":
        signals.add("mercury")
        checkout = checkout or "mercury"
    if len(signals) == 1:
        return next(iter(signals)), checkout
    if len(signals) > 1:
        return "unknown", "conflict"
    return "unknown", checkout


def classify_process(pid, argv, cgroup_text, env):
    unit = parse_unit(cgroup_text)
    signal_kind, checkout = _checkout_signals(argv, env)
    if unit in KNOWN_UNITS:
        unit_kind = KNOWN_UNITS[unit]
        if signal_kind not in ("unknown", unit_kind):
            return GatewayProcess(pid, "unknown", unit, checkout,
                                  f"conflicting signals: unit={unit} kind={unit_kind} argv/env={signal_kind}")
        return GatewayProcess(pid, unit_kind, unit, checkout or unit_kind,
                              f"systemd cgroup unit {unit}")
    if signal_kind in ("mercury", "hermes"):
        return GatewayProcess(pid, signal_kind, unit, checkout,
                              "argv/env checkout signals (outside known service unit)")
    return GatewayProcess(pid, "unknown", unit, checkout or "unknown",
                          "unattributable gateway process")


def _read_bytes(path):
    try:
        return Path(path).read_bytes()
    except OSError:
        return b""


def read_env(pid, proc_root="/proc"):
    raw = _read_bytes(Path(proc_root) / str(pid) / "environ")
    env = {}
    for item in raw.split(b"\0"):
        if b"=" in item:
            key, value = item.split(b"=", 1)
            env[key.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
    return env


def scan_gateway_processes(proc_root="/proc"):
    root = Path(proc_root)
    found = []
    try:
        entries = list(root.iterdir())
    except OSError:
        return found
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        raw = _read_bytes(entry / "cmdline")
        if not raw:
            continue
        argv = [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]
        if not is_gateway_argv(argv):
            continue
        try:
            cgroup = (entry / "cgroup").read_text(encoding="utf-8", errors="replace")
        except OSError:
            cgroup = ""
        env = read_env(pid, proc_root=proc_root)
        found.append(classify_process(pid, argv, cgroup, env))
    return sorted(found, key=lambda item: item.pid)


def verify_sole_consumer(expected, processes, active_units):
    """Strictly prove that exactly one gateway consumer exists and owns the bot.

    expected is "mercury" or "hermes"; active_units is a mapping of the two
    known gateway units to booleans. Any unknown gateway process, any process
    from the other side, any duplicate process of the expected side, or a
    service-state mismatch fails verification.
    """
    if expected not in ("mercury", "hermes"):
        raise ValueError("expected must be 'mercury' or 'hermes'")
    expected_unit = "mercury-gateway.service" if expected == "mercury" else "hermes-gateway.service"
    other_kind = "hermes" if expected == "mercury" else "mercury"
    other_unit = "hermes-gateway.service" if expected == "mercury" else "mercury-gateway.service"
    errors = []
    expected_procs = [p for p in processes if p.kind == expected]
    other_procs = [p for p in processes if p.kind == other_kind]
    unknown_procs = [p for p in processes if p.kind not in ("mercury", "hermes")]
    if active_units.get(expected_unit) is not True:
        errors.append(f"expected service is not active: {expected_unit}")
    if active_units.get(other_unit) is True:
        errors.append(f"other gateway service is active: {other_unit}")
    if other_procs:
        errors.append(f"duplicate/other gateway processes present ({other_kind}): "
                      f"{[(p.pid, p.unit, p.reason) for p in other_procs]}")
    if unknown_procs:
        errors.append(f"unattributable gateway processes present: "
                      f"{[(p.pid, p.unit, p.reason) for p in unknown_procs]}")
    if len(expected_procs) != 1:
        errors.append(f"expected exactly one {expected} gateway process, found {len(expected_procs)}: "
                      f"{[(p.pid, p.unit, p.reason) for p in expected_procs]}")
    for proc in expected_procs:
        if proc.unit != expected_unit:
            errors.append(f"{expected} gateway PID {proc.pid} is not owned by {expected_unit} "
                          f"(unit={proc.unit!r})")
        if proc.checkout != expected:
            errors.append(f"{expected} gateway PID {proc.pid} checkout signal is {proc.checkout!r}")
    if len(processes) != 1:
        errors.append(f"expected exactly one gateway process total, found {len(processes)}")
    return {
        "ok": not errors,
        "expected": expected,
        "errors": errors,
        "active_units": dict(active_units),
        "processes": [p.to_dict() for p in processes],
    }


def verify_no_consumer(processes, active_units):
    errors = []
    for unit, kind in KNOWN_UNITS.items():
        if active_units.get(unit) is True:
            errors.append(f"gateway service still active: {unit}")
    if processes:
        errors.append(f"gateway processes still present: {[p.to_dict() for p in processes]}")
    return {"ok": not errors, "errors": errors, "active_units": dict(active_units),
            "processes": [p.to_dict() for p in processes]}
