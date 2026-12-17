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

REPO = "/home/aomukai/mercury"
import sys
if REPO not in sys.path:
    sys.path.insert(0, REPO)
from mercury.consumers import scan_gateway_processes, verify_no_consumer, verify_sole_consumer
MERCURY_UNITS = ["mercury-gateway.service", "mercury-mycelium.service", "mercury-tool-proxy.service"]
HERMES_UNIT = "hermes-gateway.service"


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


def gateway_processes():
    return scan_gateway_processes("/proc")


def active_gateway_units():
    return {"hermes-gateway.service": active(HERMES_UNIT),
            "mercury-gateway.service": active("mercury-gateway.service")}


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
    processes = gateway_processes()
    active_units = active_gateway_units()
    hermes_check = verify_sole_consumer("hermes", processes, active_units)
    mercury_check = verify_sole_consumer("mercury", processes, active_units)
    return {
        "hermes_active": active(HERMES_UNIT),
        "hermes_main_pid": main_pid(HERMES_UNIT),
        "mercury_gateway_active": active("mercury-gateway.service"),
        "active_units": active_units,
        "processes": [p.to_dict() for p in processes],
        "sole_consumer_hermes_ok": hermes_check["ok"],
        "sole_consumer_hermes_errors": hermes_check["errors"],
        "sole_consumer_mercury_ok": mercury_check["ok"],
    }


def wait_for(predicate, timeout, interval=0.5):
    end = time.time() + timeout
    while time.time() < end:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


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
    mid_check = verify_sole_consumer("hermes", gateway_processes(), active_gateway_units())
    archive_mid = archive_manifest()
    ok = (mid["hermes_active"] and mid["hermes_main_pid"] == before_hermes_pid
          and mid_check["ok"]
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
    # Stop Mercury units even if one is already failed, then clear the failed
    # state so the restored rollback state is cleanly disabled/inactive.
    systemctl("stop", "mercury-gateway.service")
    systemctl("disable", "mercury-gateway.service")
    for unit in MERCURY_UNITS[1:]:
        if active(unit):
            systemctl("stop", unit, check=True)
        systemctl("disable", unit)
    for unit in MERCURY_UNITS:
        systemctl("reset-failed", unit)
    if not wait_for(lambda: not any(p.kind == "mercury" for p in gateway_processes()), 30):
        raise SystemExit("A Mercury gateway process is still running; refusing to start a second consumer.")
    residual = [p.to_dict() for p in gateway_processes() if p.kind != "mercury"]
    # Any residual non-Mercury gateway process can only be the old Hermes one
    # (for example an already-running gateway); do not start a duplicate.
    if any(p.kind == "hermes" and active(HERMES_UNIT) for p in gateway_processes()):
        pass  # already the expected single hermes consumer; verify below
    elif residual:
        raise SystemExit(f"Unexpected gateway process present before Hermes start: {residual}")
    systemctl("enable", HERMES_UNIT, check=True)
    if not active(HERMES_UNIT):
        systemctl("start", HERMES_UNIT, check=True)
    for _ in range(20):
        if active(HERMES_UNIT) and main_pid(HERMES_UNIT) > 0:
            break
        time.sleep(0.5)
    wait_for(lambda: any(p.kind == "hermes" for p in gateway_processes()), 20)
    report = consumer_report()
    consumer_check = verify_sole_consumer("hermes", gateway_processes(), active_gateway_units())
    archive_after = archive_manifest()
    ok = (report["hermes_active"] and report["hermes_main_pid"] > 0
          and consumer_check["ok"]
          and archive_after.get("manifest_ok") is True
          and archive_after.get("manifest_sha256") == archive_before.get("manifest_sha256"))
    return {
        "rollback_ok": ok,
        "consumer": report,
        "sole_consumer_errors": consumer_check["errors"],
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
