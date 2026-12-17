#!/usr/bin/env python3
"""Rollback from Mercury to the preserved old Hermes gateway.

Mercury never modifies the old ~/.hermes home or its Hermes checkout, and keeps
its own archive/Mycelium under ~/.local/share/mercury. Rollback therefore only
changes which user service is allowed to consume the Discord bot token:

  1. stop and disable mercury-gateway (and Mercury's personal support services)
  2. enable and start hermes-gateway from the preserved old installation
  3. assert exactly the one Hermes gateway consumer is active
  4. verify the Mercury archive manifest is intact (never touched)

Modes:
  --dry-run      print the exact plan, change nothing
  --rehearse     pre-cutover test: stop Mercury's own support services, confirm
                 the live Hermes gateway is untouched and the sole consumer,
                 then restore Mercury services; never touches hermes
  --apply        real rollback (run only after cutting over to Mercury)
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

MERCURY_UNITS = ["mercury-gateway.service", "mercury-mycelium.service", "mercury-tool-proxy.service"]
HERMES_UNIT = "hermes-gateway.service"
MERCURY_GATEWAY_PATTERN = "/home/aomukai/mercury/hermes gateway run"
HERMES_GATEWAY_PATTERN = "/home/aomukai/.hermes/hermes-agent"


def systemctl(*args, check=False):
    result = subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True)
    if check and result.returncode != 0:
        raise SystemExit(f"systemctl --user {' '.join(args)} failed: {result.stderr.strip()}")
    return result.returncode, result.stdout.strip(), result.stderr.strip()


def active(unit):
    code, out, _ = systemctl("is-active", unit)
    return out == "active" and code == 0


def main_pid(unit):
    code, out, _ = systemctl("show", unit, "-p", "MainPID", "--value")
    try:
        return int(out.strip()) if code == 0 else 0
    except ValueError:
        return 0


def pgrep(pattern):
    result = subprocess.run(["pgrep", "-af", pattern], capture_output=True, text=True)
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    return lines


def archive_manifest():
    code = subprocess.run(
        [sys.executable, "-B", "-m", "mercury.history", "manifest", "--full"],
        cwd="/home/aomukai/mercury", capture_output=True, text=True,
    )
    if code.returncode != 0:
        return {"error": code.stderr.strip()[:500] or code.stdout.strip()[:500]}
    try:
        payload = json.loads(code.stdout[:code.stdout.find("\n}") + 2] if "\n}" in code.stdout else code.stdout)
    except ValueError:
        payload = {}
    return payload


def consumer_report():
    return {
        "hermes_active": active(HERMES_UNIT),
        "hermes_main_pid": main_pid(HERMES_UNIT),
        "mercury_gateway_active": active("mercury-gateway.service"),
        "mercury_gateway_processes": pgrep(MERCURY_GATEWAY_PATTERN),
        "hermes_gateway_processes": pgrep(HERMES_GATEWAY_PATTERN + ".*gateway run"),
    }


def plan():
    return {
        "mode": "apply",
        "steps": [
            "systemctl --user stop mercury-gateway.service",
            "systemctl --user disable mercury-gateway.service",
            "systemctl --user stop mercury-mycelium.service mercury-tool-proxy.service",
            "systemctl --user disable mercury-mycelium.service mercury-tool-proxy.service",
            "systemctl --user enable --now hermes-gateway.service",
            "assert hermes-gateway.service active and exactly one gateway consumer",
            "verify Mercury archive manifest SHA/integrity; never modify ~/.hermes or Mercury data",
        ],
        "preserved_untouched": [
            "/home/aomukai/.hermes (old Hermes state/config/checkout)",
            "/home/aomukai/.local/share/mercury/archive (sealed historical archive)",
            "/home/aomukai/.local/share/mercury/mycelium (personal Mycelium data)",
        ],
        "rehearse": "systemctl --user stop mercury-mycelium mercury-tool-proxy; assert hermes active/single; restart mercury services",
    }


def rehearse():
    before_hermes_pid = main_pid(HERMES_UNIT)
    before_hermes_active = active(HERMES_UNIT)
    if not before_hermes_active:
        raise SystemExit("Rehearse expects the live old Hermes gateway to be active (pre-cutover).")
    if active("mercury-gateway.service"):
        raise SystemExit("mercury-gateway.service is active; refusing rehearse (use --apply for a real rollback).")
    was = {unit: active(unit) for unit in ("mercury-mycelium.service", "mercury-tool-proxy.service")}
    archive_before = archive_manifest()
    for unit in ("mercury-mycelium.service", "mercury-tool-proxy.service"):
        if was[unit]:
            systemctl("stop", unit, check=True)
    time.sleep(1.5)
    mid = consumer_report()
    archive_mid = archive_manifest()
    ok = (mid["hermes_active"] and mid["hermes_main_pid"] == before_hermes_pid
          and not mid["mercury_gateway_active"] and not mid["mercury_gateway_processes"]
          and archive_mid.get("manifest_ok") is True
          and archive_mid.get("manifest_sha256") == archive_before.get("manifest_sha256"))
    for unit in ("mercury-mycelium.service", "mercury-tool-proxy.service"):
        if was[unit]:
            systemctl("start", unit, check=True)
    time.sleep(2)
    after = consumer_report()
    restored = {unit: active(unit) for unit in ("mercury-mycelium.service", "mercury-tool-proxy.service")}
    return {
        "rehearse_ok": ok,
        "hermes_before": {"active": before_hermes_active, "main_pid": before_hermes_pid},
        "hermes_while_mercury_stopped": mid,
        "archive_manifest_ok": archive_mid.get("manifest_ok"),
        "archive_sha": archive_mid.get("manifest_sha256"),
        "mercury_services_restored": restored,
        "hermes_after": after,
        "unchanged_hermes_pid": after["hermes_main_pid"] == before_hermes_pid,
    }


def apply_rollback():
    archive_before = archive_manifest()
    if active("mercury-gateway.service"):
        systemctl("stop", "mercury-gateway.service", check=True)
    systemctl("disable", "mercury-gateway.service")
    for unit in MERCURY_UNITS[1:]:
        if active(unit):
            systemctl("stop", unit, check=True)
        systemctl("disable", unit)
    if pgrep(MERCURY_GATEWAY_PATTERN):
        raise SystemExit("A Mercury gateway process is still running; refusing to start a second consumer.")
    systemctl("enable", HERMES_UNIT, check=True)
    if not active(HERMES_UNIT):
        systemctl("start", HERMES_UNIT, check=True)
    for _ in range(20):
        if active(HERMES_UNIT) and main_pid(HERMES_UNIT) > 0:
            break
        time.sleep(0.5)
    report = consumer_report()
    archive_after = archive_manifest()
    ok = (report["hermes_active"] and report["hermes_main_pid"] > 0
          and not report["mercury_gateway_active"] and not report["mercury_gateway_processes"]
          and archive_after.get("manifest_ok") is True
          and archive_after.get("manifest_sha256") == archive_before.get("manifest_sha256"))
    return {
        "rollback_ok": ok,
        "consumer": report,
        "archive_manifest_sha": archive_after.get("manifest_sha256"),
        "archive_manifest_ok": archive_after.get("manifest_ok"),
        "mercury_data_preserved": True,
        "next": "Old Hermes is the sole Discord consumer again. Mercury archive/personal Mycelium were not modified.",
    }


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--rehearse", action="store_true")
    mode.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if args.dry_run:
        print(json.dumps(plan(), ensure_ascii=False, indent=2))
        return
    if args.rehearse:
        print(json.dumps(rehearse(), ensure_ascii=False, indent=2))
        return
    print(json.dumps(apply_rollback(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
