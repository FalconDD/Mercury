#!/usr/bin/env python3
"""Prepare (but do not start) Mercury's isolated Hermes gateway runtime home.

Run with the Hermes venv Python (needs PyYAML/ruamel):
  /home/aomukai/.hermes/hermes-agent/venv/bin/python -B scripts/prepare_gateway_home.py

Creates ~/.local/share/mercury/hermes-home (0700) with a derived config that
disables native experiential memory/persona loading and the autonomous skill
curator, copies the Discord/runtime .env and auth into sealed 0600 files, and
extracts the existing OpenRouter upstream key into Mercury's own sealed
upstream.env. It does not copy old state.db, sessions, memories, SOUL.md,
skills, pending proposals, cron jobs or plugins, and it never starts a gateway.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

import yaml


def _read_key(env_path: Path, key: str) -> str:
    try:
        for line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            stripped = line.strip()
            if stripped.startswith(key + "="):
                return stripped.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--hermes-home", default=str(Path.home() / ".hermes"))
    parser.add_argument("--target", default=str(Path.home() / ".local/share/mercury/hermes-home"))
    parser.add_argument("--upstream-env", default=str(Path.home() / ".local/share/mercury/upstream.env"))
    args = parser.parse_args()
    source = Path(args.hermes_home).expanduser()
    target = Path(args.target).expanduser()
    upstream_env = Path(args.upstream_env).expanduser()
    if target.resolve() == source.resolve():
        raise SystemExit("Refusing to derive Mercury's home from the live Hermes home in place.")
    target.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.chmod(target, 0o700)
    for sub in ("logs", "cache", "cron", "memories", "skills", "pending"):
        # Empty runtime placeholders only; never copy native history/skills.
        directory = target / sub
        if directory.is_dir():
            for child in list(directory.iterdir()):
                if child.is_dir():
                    shutil.rmtree(child)
                else:
                    child.unlink()
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(directory, 0o700)
    for forbidden in ("SOUL.md", "MEMORY.md", "USER.md", "state.db", "state.db-wal", "state.db-shm",
                      "cron/jobs.json", ".skills_prompt_snapshot.json"):
        path = target / forbidden
        if path.is_file() or path.is_symlink():
            path.unlink()
    for generated in ("audio_cache", "backups", "hooks", "image_cache", "installs", "pairing", "sessions"):
        path = target / generated
        if path.is_dir():
            shutil.rmtree(path)

    config_path = source / "config.yaml"
    if not config_path.is_file():
        raise SystemExit("Live Hermes config.yaml is missing.")
    config = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    memory = config.setdefault("memory", {})
    memory["memory_enabled"] = False
    memory["user_profile_enabled"] = False
    memory["nudge_interval"] = 0
    memory["write_approval"] = False
    skills = config.setdefault("skills", {})
    skills["creation_nudge_interval"] = 0
    skills["external_dirs"] = []
    curator = config.setdefault("curator", {})
    curator["enabled"] = False
    curator["consolidate"] = False
    curator.setdefault("backup", {})["enabled"] = False
    # No old kanban work or cron files are inherited by the Mercury runtime
    # home; keep the embedded kanban dispatcher off and leave the isolated
    # cron directory empty.
    kanban = config.setdefault("kanban", {})
    if isinstance(kanban, dict):
        kanban["dispatch_in_gateway"] = False
    gateway_config = target / "config.yaml"
    gateway_config.write_text(yaml.safe_dump(config, allow_unicode=True, sort_keys=False), encoding="utf-8")
    os.chmod(gateway_config, 0o600)

    for name in (".env", "auth.json"):
        src = source / name
        dst = target / name
        if src.is_file():
            shutil.copy2(src, dst)
            os.chmod(dst, 0o600)
        else:
            dst.write_text("", encoding="utf-8")
            os.chmod(dst, 0o600)

    upstream_key = _read_key(source / ".env", "OPENROUTER_API_KEY")
    if not upstream_key:
        raise SystemExit("OPENROUTER_API_KEY was not found in the existing Hermes .env.")
    upstream_env.parent.mkdir(parents=True, exist_ok=True)
    upstream_env.write_text("OPENROUTER_API_KEY=" + upstream_key + "\n", encoding="utf-8")
    os.chmod(upstream_env, 0o600)

    checks = {
        "target": str(target),
        "target_mode": oct(target.stat().st_mode & 0o777),
        "config_mode": oct(gateway_config.stat().st_mode & 0o777),
        "env_mode": oct((target / ".env").stat().st_mode & 0o777),
        "upstream_env": str(upstream_env),
        "upstream_env_mode": oct(upstream_env.stat().st_mode & 0o777),
        "memory_enabled": memory["memory_enabled"],
        "user_profile_enabled": memory["user_profile_enabled"],
        "memory_nudge_interval": memory["nudge_interval"],
        "skills_creation_nudge_interval": skills["creation_nudge_interval"],
        "curator_enabled": curator["enabled"],
        "has_state_db": (target / "state.db").exists(),
        "has_skills": any((target / "skills").iterdir()),
        "has_memories": any((target / "memories").iterdir()),
        "has_soul": (target / "SOUL.md").exists(),
        "has_cron_jobs": (target / "cron" / "jobs.json").exists(),
        "discord_env_present": bool(_read_key(source / ".env", "DISCORD_BOT_TOKEN") or _read_key(source / ".env", "DISCORD_TOKEN")),
    }
    print(json.dumps(checks, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
