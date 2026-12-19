#!/usr/bin/env python3
"""Idempotently configure the dedicated personal Control Room host for Stage B.

Run with the interpreter that has Control Room's dependencies, for example:
  /home/aomukai/Ninereeds/Mycelium/.venv/bin/python -B scripts/setup_stage_b.py

This only uses Control Room's existing routes. It writes Mercury's operational
config to ~/.local/share/mercury/config.json (mode 0600), which now holds the
shared endpoint bearer. That bearer is the same secret stored as the proxy card's
provider key and the key Control Room's loopback identity bridge signs turns
with; the real upstream provider credential stays in the existing Hermes
environment.
"""
from __future__ import annotations

import argparse
import json
import secrets
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mercury.control_room import ControlRoomClient, ControlRoomError
from mercury.cores import CoreDirectory, CoreSelectionStore


def _allow_memory(client, preset_id):
    check = client.memory_access_check(preset_id)
    if check.get("destination") and check.get("decision") != "allow":
        client.request("POST", "/api/memory-access/choose", {
            "presetId": preset_id, "destination": check["destination"],
            "decision": "allow", "remember": True,
        })


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=str(Path.home() / ".local/share/mercury/mycelium"))
    parser.add_argument("--port", type=int, default=8877)
    parser.add_argument("--proxy-url", default="http://127.0.0.1:8878/v1")
    parser.add_argument("--model", default="deepseek/deepseek-v4.1-flash-1214")
    parser.add_argument("--preset-name", default="Mercury · DeepSeek")
    parser.add_argument("--local-card-name", default="Mercury Local · Qwen4")
    parser.add_argument("--worker-root", default=str(Path.home() / ".local/share/control-room/personal"))
    parser.add_argument("--worker-port", type=int, default=8765)
    parser.add_argument("--worker-card", default="Qwen・Local")
    parser.add_argument("--config", default=str(Path.home() / ".local/share/mercury/config.json"))
    parser.add_argument("--endpoint-bearer", default=None,
                        help="Shared endpoint bearer; defaults to the existing config's "
                             "endpoint_bearer, else a freshly generated one.")
    args = parser.parse_args()

    path = Path(args.config)
    existing_config = {}
    if path.exists():
        try:
            existing_config = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing_config = {}
    if not isinstance(existing_config, dict):
        existing_config = {}
    bearer = args.endpoint_bearer or existing_config.get("endpoint_bearer") or secrets.token_urlsafe(32)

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
            "apiKey": bearer, "models": [],
        })
    else:
        # The openai-providers PUT handler reconfigures a provider and accepts
        # apiKey (personal/openai_provider.py configure(): a present apiKey
        # overrides the stored one), so re-sending the same bearer is idempotent.
        # models is omitted to preserve the provider's existing model list.
        client.request("PUT", f"/api/openai-providers/{provider['id']}", {
            "name": provider["name"], "baseUrl": args.proxy_url, "apiKey": bearer,
        })
    presets = client.presets()
    preset = next((p for p in presets if p.get("name") == args.preset_name), None)
    if preset is None:
        preset = client.request("POST", "/api/core-presets", {
            "name": args.preset_name, "endpoint": provider["id"],
            "model": args.model, "internet": True,
        })
    _allow_memory(client, preset["id"])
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
    local_cards = [c for c in client.presets() if c.get("cli") and c.get("provider") == "configured"]
    local_card = next((c for c in local_cards if c.get("name") == args.local_card_name), None)
    if local_card is None:
        if not local_runtime:
            raise SystemExit("No configured Oh My Pi model runtime is available on the personal host.")
        local_card = client.request("POST", "/api/core-presets", {
            "name": args.local_card_name, "cli": local_runtime, "internet": True,
        })
        _allow_memory(client, local_card["id"])
    state_db = Path.home() / ".local/share/mercury/mercury.sqlite3"
    worker_client = ControlRoomClient(args.worker_root, port=args.worker_port, timeout=15)
    directory = CoreDirectory(personal=client, worker=worker_client,
                              store=CoreSelectionStore(state_db))
    directory.select("conversation", preset["id"])
    directory.select("local", local_card["id"])
    worker_selection = None
    try:
        worker_card = directory.select("worker", args.worker_card)
        worker_selection = {"id": worker_card["id"], "name": worker_card["name"]}
    except (ControlRoomError, OSError, ValueError) as error:
        print(f"Worker core not selected ({error}); Mercury can still discover/select it when the worker is up.", file=sys.stderr)
    # One-time migration of pre-core Discord conversation bindings to the
    # per-card mapping so existing conversations keep their threads.
    import sqlite3
    db = sqlite3.connect(state_db)
    try:
        db.execute("""CREATE TABLE IF NOT EXISTS core_conversations(
            thread_key TEXT NOT NULL, core_id TEXT NOT NULL, conversation_id TEXT NOT NULL,
            updated REAL NOT NULL, PRIMARY KEY(thread_key, core_id))""")
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='discord_conversations'").fetchone():
            for thread_key, conversation_id, updated in db.execute(
                    "SELECT thread_key,conversation_id,updated FROM discord_conversations"):
                db.execute("INSERT OR IGNORE INTO core_conversations(thread_key,core_id,conversation_id,updated) "
                           "VALUES(?,?,?,?)", (thread_key, preset["id"], conversation_id, updated))
        db.commit()
    finally:
        db.close()
    config = {
        "personal_root": args.root, "personal_port": args.port,
        "skills_dir": str(Path.home() / ".local/share/mercury/skills"),
        "worker_root": args.worker_root,
        "worker_port": args.worker_port,
        "worker_mind": "2369150e28ed41c6b5573cfcf77e6896",
        "endpoint_bearer": bearer,
        "mycelium_id": mind["id"],
        "local_workspace_path": str(local_workspace),
        "local_workspace_id": workspace.get("id", ""),
        "state_db": str(state_db),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    path.chmod(0o600)
    print(json.dumps({"mind": mind.get("id"), "name": mind.get("name"),
                      "conversation_core": {"id": preset["id"], "name": preset["name"]},
                      "local_core": {"id": local_card["id"], "name": local_card["name"]},
                      "worker_core": worker_selection,
                      "provider": provider["id"], "config": str(path)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
