#!/usr/bin/env python3
"""Production Mercury cutover controller.

Runs in its own transient systemd user unit so it survives the old Hermes
gateway's graceful stop. Sequence (per docs/mercury/CUTOVER.md):

1. wait for the old Hermes gateway to be disabled and fully stopped
2. capture and verify the final sealed Hermes archive delta
3. refresh and verify Mercury's isolated gateway environment
4. enable/start Mercury's gateway and verify sole Discord consumer + services
5. post the verified result (or rollback + failure) to the Discord home channel

The old ~/.hermes installation and Python environment are preserved; worker
Control Room and historical data are never modified. On any critical failure
it invokes scripts/rollback_to_hermes.py --apply.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

HOME = Path.home()
REPO = Path("/home/aomukai/mercury")
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
from mercury.consumers import scan_gateway_processes, verify_no_consumer, verify_sole_consumer
PYTHON = "/home/aomukai/.hermes/hermes-agent/venv/bin/python"
ARCHIVE_PARENT = HOME / ".local/share/mercury/archive"
BASELINE = ARCHIVE_PARENT / "hermes-pre-cutover-20261217T212347+0900"
MERCURY_HOME = HOME / ".local/share/mercury/hermes-home"
CUTOVER_DIR = HOME / ".local/share/mercury/cutover"
REPORT_CHANNEL = "1467485080782897328"
REQUIRED_SERVICES = ["mercury-mycelium.service", "mercury-tool-proxy.service", "mercury-gateway.service",
            "control-room.service", "hermes-gateway.service"]


class CutoverFailure(RuntimeError):
    pass


def log(message):
    CUTOVER_DIR.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.chmod(CUTOVER_DIR, 0o700)
    stamp = datetime.now().astimezone().strftime("%H:%M:%S")
    line = f"[{stamp}] {message}"
    print(line, flush=True)
    with open(CUTOVER_DIR / "production.log", "a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def git_commit():
    result = subprocess.run(["git", "-C", str(REPO), "rev-parse", "HEAD"], capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else "unknown"


def run(cmd, *, timeout=60, check=False, env=None, cwd=None):
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env, cwd=cwd)
    if check and result.returncode != 0:
        raise CutoverFailure(f"{cmd[0]} failed ({result.returncode}): {(result.stderr or result.stdout).strip()[:400]}")
    return result


def systemctl(*args, timeout=60):
    return run(["/usr/bin/systemctl", "--user", *args], timeout=timeout)


def active(unit):
    result = systemctl("is-active", unit)
    return result.returncode == 0 and result.stdout.strip() == "active"


def enabled(unit):
    result = systemctl("is-enabled", unit)
    return result.stdout.strip()


def gateway_processes():
    return scan_gateway_processes("/proc")


def active_gateway_units():
    return {"hermes-gateway.service": active("hermes-gateway.service"),
            "mercury-gateway.service": active("mercury-gateway.service")}


def main_pid(unit):
    result = systemctl("show", unit, "-p", "MainPID", "--value")
    try:
        return int(result.stdout.strip())
    except ValueError:
        return 0


def wait_for(predicate, timeout, interval=1.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def read_json_output(result):
    # Scripts print one or more JSON objects; parse the first complete object.
    text = result.stdout.strip()
    decoder = json.JSONDecoder()
    try:
        value, _ = decoder.raw_decode(text)
        return value
    except ValueError:
        # Find first '{' and decode from there.
        start = text.find("{")
        if start < 0:
            raise
        value, _ = decoder.raw_decode(text[start:])
        return value


def mercury_manifest():
    result = run([PYTHON, "-B", "-m", "mercury.history", "manifest", "--full"], cwd=str(REPO), timeout=120)
    if result.returncode != 0:
        raise CutoverFailure(f"archive manifest check failed: {(result.stderr or result.stdout)[:400]}")
    payload = read_json_output(result)
    if payload.get("manifest_ok") is not True:
        raise CutoverFailure("archive manifest checksum is not valid")
    if payload.get("state_sha_match") is not True:
        raise CutoverFailure("archive state.db SHA does not match manifest metadata")
    if payload.get("integrity") != "ok":
        raise CutoverFailure(f"archive state.db integrity is not ok: {payload.get('integrity')}")
    if payload.get("manifest_sha256") != "c54ad81024933ecb2ff76f53b12fdfcc6289650110e1cccf54381ebdeaac12bb":
        raise CutoverFailure("archive manifest SHA changed unexpectedly")
    return payload


def http_health(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as response:
            return response.status == 200 and json.loads(response.read()).get("status") == "ok"
    except Exception:
        return False


def discord_token():
    for path in (MERCURY_HOME / ".env", HOME / ".hermes/.env"):
        try:
            for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
                stripped = line.strip()
                if stripped.startswith("DISCORD_BOT_TOKEN="):
                    value = stripped.split("=", 1)[1].strip().strip('"').strip("'")
                    if value:
                        return value
        except OSError:
            continue
    return ""


def post_discord(content):
    token = discord_token()
    if not token:
        log("Discord report skipped: no bot token env available")
        return False
    content = content[:1900] + ("…" if len(content) > 1900 else "")
    request = urllib.request.Request(
        f"https://discord.com/api/v10/channels/{REPORT_CHANNEL}/messages",
        data=json.dumps({"content": content, "allowed_mentions": {"parse": []}}).encode("utf-8"),
        headers={"Authorization": "Bot " + token, "Content-Type": "application/json",
                 "User-Agent": "DiscordBot (https://github.com/aomukai/Mercury, 1.0)"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            ok = response.status in (200, 201)
            log(f"Discord report posted: {response.status}")
            return ok
    except urllib.error.HTTPError as error:
        log(f"Discord report HTTP error: {error.code}")
        return False
    except Exception as error:
        log(f"Discord report error: {type(error).__name__}")
        return False


def stop_old_hermes():
    log("disabling old Hermes gateway and requesting graceful stop")
    systemctl("disable", "hermes-gateway.service")
    result = systemctl("stop", "hermes-gateway.service", timeout=240)
    if result.returncode != 0:
        log(f"systemctl stop hermes-gateway returned {result.returncode}: {(result.stderr or result.stdout)[:300]}")
    # The graceful drain may still be finishing; wait for inactive and no process.
    if not wait_for(lambda: not active("hermes-gateway.service"), 240, 1.0):
        raise CutoverFailure("old Hermes gateway did not stop within timeout")
    if not wait_for(lambda: not any(p.kind == "hermes" for p in gateway_processes()), 60, 1.0):
        hermes_left = [p.to_dict() for p in gateway_processes() if p.kind == "hermes"]
        raise CutoverFailure(f"old Hermes gateway process still present: {hermes_left}")
    time.sleep(1.0)
    if active("hermes-gateway.service"):
        raise CutoverFailure("old Hermes gateway restarted unexpectedly")
    log("old Hermes gateway is stopped and disabled")


def capture_delta():
    stamp = datetime.now().astimezone().strftime("%Y%m%dT%H%M%S%z")
    target = ARCHIVE_PARENT / f"hermes-delta-{stamp}"
    if target.exists():
        raise CutoverFailure(f"delta target already exists: {target}")
    log(f"capturing final archive delta at {target}")
    result = run([PYTHON, "-B", "scripts/archive_delta.py", "--apply", "--baseline", str(BASELINE),
                  "--target", str(target)], cwd=str(REPO), timeout=600)
    if result.returncode != 0:
        raise CutoverFailure(f"delta capture failed: {(result.stderr or result.stdout)[-500:]}")
    apply_payload = read_json_output(result)
    verify_result = run([PYTHON, "-B", "scripts/archive_delta.py", "--verify", "--target", str(target)],
                        cwd=str(REPO), timeout=300)
    if verify_result.returncode != 0:
        raise CutoverFailure(f"delta verify failed: {(verify_result.stderr or verify_result.stdout)[-500:]}")
    verify_payload = read_json_output(verify_result)
    if verify_payload.get("manifest_ok") is not True or verify_payload.get("mismatches"):
        raise CutoverFailure(f"delta verification mismatch: {verify_payload}")
    baseline_payload = mercury_manifest()
    log(f"delta verified: {verify_payload.get('entry_count')} entries, "
        f"{apply_payload.get('total_bytes', 0)} bytes; baseline manifest intact")
    return {"target": str(target), "apply": apply_payload, "verify": verify_payload,
            "baseline_manifest": baseline_payload}


def prepare_gateway_home():
    log("preparing isolated Mercury gateway environment")
    result = run([PYTHON, "-B", "scripts/prepare_gateway_home.py"], cwd=str(REPO), timeout=120)
    if result.returncode != 0:
        raise CutoverFailure(f"gateway home preparation failed: {(result.stderr or result.stdout)[-500:]}")
    payload = read_json_output(result)
    required_false = ["memory_enabled", "user_profile_enabled", "curator_enabled", "has_state_db",
                      "has_skills", "has_memories", "has_soul", "has_cron_jobs"]
    for key in required_false:
        if payload.get(key) is not False:
            raise CutoverFailure(f"gateway home check failed: {key}={payload.get(key)!r}")
    if payload.get("memory_nudge_interval") != 0 or payload.get("skills_creation_nudge_interval") != 0:
        raise CutoverFailure("gateway home nudge intervals are not zero")
    if payload.get("discord_env_present") is not True:
        raise CutoverFailure("Discord token env is missing from the isolated gateway home")
    for path, want in ((Path(payload["target"]), 0o700), (MERCURY_HOME / "config.yaml", 0o600),
                       (MERCURY_HOME / ".env", 0o600), (Path(payload["upstream_env"]), 0o600)):
        mode = path.stat().st_mode & 0o777
        if mode != want:
            raise CutoverFailure(f"unexpected permissions on {path}: {oct(mode)} != {oct(want)}")
    if not http_health(8878):
        raise CutoverFailure("Mercury tool proxy health check failed before gateway start")
    if not active("mercury-mycelium.service") or not active("mercury-tool-proxy.service"):
        raise CutoverFailure("Mercury support services are not active before gateway start")
    log("gateway home checks passed")
    return payload


def start_mercury_and_verify(worker_pid_before):
    log("starting Mercury gateway")
    if not verify_no_consumer(gateway_processes(), active_gateway_units())["ok"]:
        raise CutoverFailure("existing gateway consumer before Mercury start: "
                             + "; ".join(verify_no_consumer(gateway_processes(), active_gateway_units())["errors"]))
    result = systemctl("enable", "mercury-gateway.service")
    if result.returncode != 0:
        raise CutoverFailure(f"enable mercury-gateway failed: {result.stderr[:300]}")
    result = systemctl("start", "mercury-gateway.service", timeout=120)
    if result.returncode != 0:
        raise CutoverFailure(f"start mercury-gateway failed: {(result.stderr or result.stdout)[:400]}")
    if not wait_for(lambda: active("mercury-gateway.service"), 90, 1.0):
        raise CutoverFailure("mercury-gateway did not become active")
    time.sleep(3.0)
    if not active("mercury-gateway.service"):
        raise CutoverFailure("mercury-gateway exited shortly after start")
    if not wait_for(lambda: any(p.kind == "mercury" for p in gateway_processes()), 30, 1.0):
        raise CutoverFailure("Mercury gateway process not found after service start")
    pid_at_start = main_pid("mercury-gateway.service")
    time.sleep(5.0)
    if not active("mercury-gateway.service"):
        raise CutoverFailure("mercury-gateway crashed during startup stability window")
    if main_pid("mercury-gateway.service") != pid_at_start:
        raise CutoverFailure("mercury-gateway restarted during startup stability window")
    restarts = systemctl("show", "mercury-gateway.service", "-p", "NRestarts", "--value").stdout.strip()
    if restarts not in ("0", ""):
        raise CutoverFailure(f"mercury-gateway has restarted {restarts} time(s) during startup")
    # Strict sole Discord consumer verification by service/cgroup, checkout
    # script token and runtime env (never the shared Python interpreter path).
    processes = gateway_processes()
    active_units = active_gateway_units()
    consumer = verify_sole_consumer("mercury", processes, active_units)
    if not consumer["ok"]:
        raise CutoverFailure("sole-consumer verification failed: " + "; ".join(consumer["errors"]))
    # Required services and worker preservation.
    for unit in ("mercury-mycelium.service", "mercury-tool-proxy.service", "mercury-gateway.service",
                 "control-room.service"):
        if not active(unit):
            raise CutoverFailure(f"required service not active: {unit}")
    if not http_health(8878):
        raise CutoverFailure("Mercury tool proxy health check failed after gateway start")
    worker_pid_after = main_pid("control-room.service")
    if worker_pid_before and worker_pid_after != worker_pid_before:
        raise CutoverFailure(f"worker Control Room PID changed: {worker_pid_before} -> {worker_pid_after}")
    if not (HOME / ".hermes/hermes-agent/.hermes/bin/hermes").exists() or not Path(PYTHON).exists():
        raise CutoverFailure("preserved old Hermes installation/Python environment is missing")
    manifest = mercury_manifest()
    pid = main_pid("mercury-gateway.service")
    log(f"Mercury gateway active PID {pid}; sole gateway consumer verified; support services healthy")
    return {"mercury_gateway_pid": pid,
            "consumer_verification": consumer,
            "worker_control_room_pid": worker_pid_after,
            "services": {unit: active(unit) for unit in REQUIRED_SERVICES},
            "proxy_health": True, "baseline_manifest": manifest}


def rollback(error):
    log(f"critical verification failed: {error}; rolling back to old Hermes")
    result = run([PYTHON, "-B", "scripts/rollback_to_hermes.py", "--apply"], cwd=str(REPO), timeout=180)
    ok = False
    report = {}
    try:
        report = read_json_output(result)
        ok = bool(report.get("rollback_ok"))
    except Exception:
        report = {"output": (result.stdout or result.stderr)[-500:]}
    log(f"rollback result ok={ok} {json.dumps(report, default=str)[:500]}")
    return report, ok


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--delay", type=float, default=8.0,
                        help="seconds to wait after arming so the old gateway delivers the handoff reply")
    parser.add_argument("--preflight", action="store_true", help="check prerequisites only; change nothing")
    args = parser.parse_args()
    if args.preflight:
        payload = {
            "repo_head": git_commit(),
            "old_hermes_active": active("hermes-gateway.service"),
            "old_hermes_pid": main_pid("hermes-gateway.service"),
            "mercury_gateway_active": active("mercury-gateway.service"),
            "mercury_gateway_enabled": enabled("mercury-gateway.service"),
            "mercury_services": {u: active(u) for u in ("mercury-mycelium.service", "mercury-tool-proxy.service",
                                                        "control-room.service")},
            "proxy_health": http_health(8878),
            "baseline_exists": (BASELINE / "manifest.json").is_file(),
            "baseline_manifest": mercury_manifest(),
            "python": PYTHON,
            "python_exists": Path(PYTHON).exists(),
            "discord_env_present": bool(discord_token()),
            "cutover_script": str(Path(__file__)),
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    CUTOVER_DIR.mkdir(parents=True, mode=0o700, exist_ok=True)
    report_path = CUTOVER_DIR / ("production-" + datetime.now().astimezone().strftime("%Y%m%dT%H%M%S%z") + ".json")
    result = {"started": datetime.now().astimezone().isoformat(timespec="seconds"),
              "armed_pid": os.getpid(), "repo_head": git_commit()}
    worker_pid_before = main_pid("control-room.service")
    try:
        log(f"cutover controller armed (pid {os.getpid()}), waiting {args.delay:.1f}s for handoff reply delivery")
        time.sleep(max(0.0, args.delay))
        stop_old_hermes()
        result["delta"] = capture_delta()
        result["gateway_home"] = prepare_gateway_home()
        result["mercury"] = start_mercury_and_verify(worker_pid_before)
        result["ok"] = True
        log("production cutover verified successfully")
        report_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.chmod(report_path, 0o600)
        delta = result["delta"]
        mercury = result["mercury"]
        message = (
            "**Mercury cutover verified — Mercury is live**\n"
            f"• Old Hermes gateway: stopped and disabled (PID gone); preserved at ~/.hermes with its Python environment.\n"
            f"• Final archive delta: `{Path(delta['target']).name}` ({delta['verify']['entry_count']} entries verified, "
            f"manifest OK; baseline {delta['baseline_manifest']['manifest_sha256'][:12]}… intact).\n"
            "• Mercury gateway environment: isolated hermes-home 0700, memory/profile/curator/nudges off, no SOUL/state/skills/cron.\n"
            f"• Mercury gateway: active (PID {mercury['mercury_gateway_pid']}), sole Discord consumer, old Hermes inactive.\n"
            "• Services healthy: personal Mycelium (8877), tool proxy (8878 /health ok), worker Control Room unchanged "
            f"(PID {mercury['worker_control_room_pid']}).\n"
            "• Historical review remains on demand; historical data untouched.\n"
            "Ready to test conversation, memory recall, skills and worker delegation together here."
        )
        post_discord(message)
    except Exception as error:
        result["ok"] = False
        result["error"] = f"{type(error).__name__}: {error}"
        result["traceback"] = traceback.format_exc()[-2000:]
        log(f"cutover failed: {result['error']}")
        try:
            rollback_report, rollback_ok = rollback(error)
            result["rollback_ok"] = rollback_ok
            result["rollback_report"] = rollback_report
            report_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.chmod(report_path, 0o600)
            message = (
                "**Mercury cutover FAILED — rolled back**\n"
                f"Error: {type(error).__name__}: {str(error)[:300]}\n"
                f"Rollback ok: {rollback_ok}; old Hermes gateway "
                f"{'restored and active' if rollback_ok else 'needs operator attention'}.\n"
                f"Report: `{report_path}`; log: `{CUTOVER_DIR / 'production.log'}`\n"
                "No historical data was deleted."
            )
            post_discord(message)
        except Exception as rollback_error:
            log(f"rollback/report itself failed: {type(rollback_error).__name__}: {rollback_error}")
            report_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            post_discord(f"**Mercury cutover FAILED and rollback error**: {type(error).__name__}: {str(error)[:200]} / "
                         f"{type(rollback_error).__name__}: {str(rollback_error)[:200]}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
