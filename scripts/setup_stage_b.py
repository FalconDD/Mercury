#!/usr/bin/env python3
"""Idempotently configure the dedicated personal Control Room host for Stage B.

Run with the interpreter that has Control Room's dependencies, for example:
  /home/aomukai/Ninereeds/Mycelium/.venv/bin/python -B scripts/setup_stage_b.py

This only uses Control Room's existing routes and writes Mercury's non-secret
operational config under ~/.local/share/mercury/config.json. It never stores
provider credentials: the proxy card points at the loopback Mercury proxy and
the real upstream key stays in the existing Hermes environment.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mercury.control_room import ControlRoomClient


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=str(Path.home() / ".local/share/mercury/mycelium"))
    parser.add_argument("--port", type=int, default=8877)
    parser.add_argument("--proxy-url", default="http://127.0.0.1:8878/v1")
    parser.add_argument("--model", default="deepseek/deepseek-v4.1-flash-1214")
    parser.add_argument("--preset-name", default="Mercury · DeepSeek")
    parser.add_argument("--config", default=str(Path.home() / ".local/share/mercury/config.json"))
    args = parser.parse_args()

    client = ControlRoomClient(args.root, port=args.port)
    mind = client.personal_ai()
    if mind is None:
        created = client.request("POST", "/api/personal-ai", {"name": "Hermes"})
        mind = created.get("mind") or created
    providers = client.request("GET", "/api/openai-providers").get("providers", [])
    provider = next((p for p in providers if p.get("baseUrl") == args.proxy_url), None)
    if provider is None:
        provider = client.request("POST", "/api/openai-providers", {
            "name": "Mercury Upstream", "baseUrl": args.proxy_url,
            "apiKey": "mercury-local-proxy", "models": [],
        })
    presets = client.presets()
    preset = next((p for p in presets if p.get("name") == args.preset_name), None)
    if preset is None:
        preset = client.request("POST", "/api/core-presets", {
            "name": args.preset_name, "endpoint": provider["id"],
            "model": args.model, "internet": True,
        })
    check = client.memory_access_check(preset["id"])
    if check.get("destination") and check.get("decision") != "allow":
        client.request("POST", "/api/memory-access/choose", {
            "presetId": preset["id"], "destination": check["destination"],
            "decision": "allow", "remember": True,
        })
    settings = client.request("GET", f"/api/mycelia/{mind['id']}/memory-settings")
    if (not settings.get("enabled") or settings.get("writerPresetId") != preset["id"]
            or not settings.get("reviewEnabled") or settings.get("reviewerPresetId") != preset["id"]):
        wanted = {
            "enabled": True, "writerPresetId": preset["id"], "reviewEnabled": True,
            "reviewerPresetId": preset["id"], "processingHost": None,
            "revision": settings.get("revision", 0),
        }
        settings = client.request("PUT", f"/api/mycelia/{mind['id']}/memory-settings", wanted)
    roles = settings.get("roles") or {}
    approvals = {
        role: info["binding"] for role in ("writer", "reviewer")
        if (info := roles.get(role)) and info.get("requiresConsent")
        and info.get("binding") and not info.get("approved")
    }
    if approvals:
        client.request("PUT", f"/api/mycelia/{mind['id']}/memory-settings", {
            **{k: settings[k] for k in ("enabled", "writerPresetId", "reviewEnabled", "reviewerPresetId", "processingHost")},
            "revision": settings.get("revision", 0), "approvals": approvals,
        })
    local_workspace = Path.home() / ".local/share/mercury-local-workspace"
    local_workspace.mkdir(parents=True, mode=0o700, exist_ok=True)
    workspace = client.request("POST", "/api/workspaces", {"path": str(local_workspace)}).get("workspace", {})
    runtimes = client.request("GET", "/api/ide-runtimes").get("runtimes", [])
    local_runtime = next((r["id"] for r in runtimes if r.get("family") == "oh-my-pi"
                          and r.get("id", "").startswith("omp-model-") and r.get("available")), "")
    config = {
        "personal_root": args.root, "personal_port": args.port,
        "preset_id": preset["id"], "preset_name": preset["name"],
        "skills_dir": str(Path.home() / ".local/share/mercury/skills"),
        "worker_root": str(Path.home() / ".local/share/control-room/personal"),
        "worker_port": 8765,
        "worker_mind": "2369150e28ed41c6b5573cfcf77e6896",
        "local_workspace_path": str(local_workspace),
        "local_workspace_id": workspace.get("id", ""),
        "local_runtime_id": local_runtime,
    }
    path = Path(args.config)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    path.chmod(0o600)
    print(json.dumps({"mind": mind.get("id"), "name": mind.get("name"),
                      "preset": preset["id"], "provider": provider["id"],
                      "config": str(path)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
