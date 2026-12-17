#!/usr/bin/env python3
"""Create a sealed incremental archive delta from the live Hermes state.

The Stage A baseline archive is immutable. This script compares the live
Hermes home against that baseline manifest and copies only new/changed files
into a separate sealed delta directory, using SQLite online backup for the
live databases. It never modifies the baseline or live state.

Examples:
  python -B scripts/archive_delta.py --dry-run --baseline <baseline-dir>
  python -B scripts/archive_delta.py --apply --target ~/.local/share/mercury/archive/hermes-delta-<timestamp>
  python -B scripts/archive_delta.py --verify --target <delta-dir>
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

HOME = Path.home()
DEFAULT_HERMES = HOME / ".hermes"
DEFAULT_ARCHIVE_PARENT = HOME / ".local/share/mercury/archive"

EXCLUDED_TOP = {
    "hermes-agent", "tools", "bin", "lsp", "installs", "audio_cache", "image_cache", "images",
    "cache/scratch", "cache/pnpm", "cache/uv", "models_dev_cache.json", ".disk_reserve",
}
EXCLUDED_SUFFIXES = (".lock", "-wal", "-shm")
DB_NAMES = {"state.db", "shared-state.db"}


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def latest_baseline():
    candidates = sorted((DEFAULT_ARCHIVE_PARENT).glob("hermes-pre-cutover-*"),
                        key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates[0] if candidates else None


def load_baseline(root):
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    entries = {entry["path"]: entry for entry in manifest.get("entries", [])}
    if (root / "manifest.sha256").is_file():
        claimed = (root / "manifest.sha256").read_text(encoding="utf-8").split()[0]
        actual = sha256_file(root / "manifest.json")
        if claimed != actual:
            raise SystemExit("Baseline manifest checksum does not match baseline manifest.sha256.")
    return manifest, entries


def excluded(rel):
    rel_posix = rel.as_posix()
    if any(rel_posix == item or rel_posix.startswith(item + "/") for item in EXCLUDED_TOP):
        return True
    if any(part in {".git", ".hermes-runtime"} for part in rel.parts):
        return True
    if rel.name.endswith(EXCLUDED_SUFFIXES):
        return True
    if rel.name.startswith(".disk_reserve"):
        return True
    return False


def walk_live(source):
    for path in sorted(source.rglob("*")):
        rel = path.relative_to(source)
        if excluded(rel):
            continue
        if path.is_symlink():
            continue
        if path.is_file():
            yield rel, path


def backup_db(source_path, dest_path):
    source = sqlite3.connect(source_path.as_uri() + "?mode=ro", uri=True, timeout=30)
    try:
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest = sqlite3.connect(dest_path)
        try:
            source.backup(dest)
            dest.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            dest.commit()
        finally:
            dest.close()
        check = sqlite3.connect(dest_path.as_uri() + "?mode=ro", uri=True)
        try:
            integrity = check.execute("PRAGMA quick_check").fetchone()[0]
        finally:
            check.close()
        return integrity
    finally:
        source.close()


def count_changes(source, entries, *, dry_run=True):
    changed, new, changed_bytes = [], [], 0
    for rel, path in walk_live(source):
        key = rel.as_posix()
        if rel.name in DB_NAMES:
            # Live databases always get a fresh online backup in the delta.
            changed.append((key, "database"))
            changed_bytes += path.stat().st_size
            continue
        old = entries.get(key)
        size = path.stat().st_size
        digest = sha256_file(path) if size <= 32 * 1024 * 1024 else None
        if old is None:
            new.append(key)
            changed_bytes += size
        elif digest is None or digest != old.get("sha256") or size != old.get("size"):
            changed.append((key, "modified"))
            changed_bytes += size
    return {"changed": changed, "new": new, "changed_bytes": changed_bytes}


def apply_delta(source, baseline_root, target):
    target = Path(target).expanduser()
    if target.exists():
        raise SystemExit("Target delta directory already exists; refusing to overwrite.")
    baseline_manifest, entries = load_baseline(baseline_root)
    timestamp = datetime.now().astimezone()
    stamp = timestamp.strftime("%Y%m%dT%H%M%S%z")
    target.mkdir(parents=True, mode=0o700)
    os.chmod(target, 0o700)
    manifest_entries = []
    counters = {"changed": 0, "new": 0, "database": 0, "total_bytes": 0}
    db_info = {}
    for rel, path in walk_live(source):
        key = rel.as_posix()
        dest = target / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(dest.parent, 0o700)
        if rel.name in DB_NAMES:
            integrity = backup_db(path, dest)
            os.chmod(dest, 0o600)
            entry_size = dest.stat().st_size
            digest = sha256_file(dest)
            db_info[key] = {"size": entry_size, "sha256": digest, "integrity_check": integrity,
                            "counts": _db_counts(dest)}
            manifest_entries.append({"path": key, "kind": "file", "size": entry_size, "sha256": digest,
                                     "mtime_ns": int(path.stat().st_mtime_ns), "reason": "database-online-backup"})
            counters["database"] += 1
            counters["total_bytes"] += entry_size
            continue
        old = entries.get(key)
        if old is not None and old.get("size") == path.stat().st_size:
            digest = sha256_file(path)
            if digest == old.get("sha256"):
                continue
        reason = "new" if old is None else "modified"
        shutil.copy2(path, dest)
        os.chmod(dest, 0o600)
        digest = sha256_file(dest)
        manifest_entries.append({"path": key, "kind": "file", "size": dest.stat().st_size,
                                 "sha256": digest, "mtime_ns": int(path.stat().st_mtime_ns), "reason": reason})
        counters[reason if reason in counters else "changed"] += 1
        counters["total_bytes"] += dest.stat().st_size
    metadata = {
        "archive_timestamp": timestamp.isoformat(timespec="seconds"),
        "kind": "hermes-delta",
        "source_host": os.uname().nodename,
        "source": str(source),
        "baseline": {"root": str(baseline_root), "archive_timestamp": baseline_manifest.get("archive_timestamp"),
                     "manifest_sha256": sha256_file(Path(baseline_root) / "manifest.json")},
        "counts": counters,
        "databases": db_info,
        "notes": [
            "Incremental delta over the immutable Stage A baseline; apply in path order on top of baseline.",
            "Contains credentials and private conversations; keep 0700/0600 and never commit/publish.",
            "Created with read-only SQLite backup() for live databases; baseline and live state untouched.",
        ],
    }
    (target / "metadata.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(target / "metadata.json", 0o600)
    manifest = {"archive_timestamp": metadata["archive_timestamp"], "kind": "hermes-delta",
                "root": str(target), "baseline_manifest_sha256": metadata["baseline"]["manifest_sha256"],
                "entry_count": len(manifest_entries), "entries": manifest_entries}
    raw = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    (target / "manifest.json").write_bytes(raw)
    os.chmod(target / "manifest.json", 0o600)
    (target / "manifest.sha256").write_text(hashlib.sha256(raw).hexdigest() + "  manifest.json\n", encoding="utf-8")
    os.chmod(target / "manifest.sha256", 0o600)
    return {"target": str(target), **counters, "entry_count": len(manifest_entries), "databases": db_info}


def _db_counts(path):
    try:
        db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
        try:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            counts = {}
            for table in ("sessions", "messages", "system_prompts"):
                if table in tables:
                    counts[table] = db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            return counts
        finally:
            db.close()
    except sqlite3.Error as error:
        return {"error": str(error)}


def verify_delta(target):
    target = Path(target).expanduser()
    manifest_path = target / "manifest.json"
    raw = manifest_path.read_bytes()
    claimed = (target / "manifest.sha256").read_text(encoding="utf-8").split()[0]
    if hashlib.sha256(raw).hexdigest() != claimed:
        raise SystemExit("Delta manifest checksum mismatch.")
    manifest = json.loads(raw)
    mismatches = []
    for entry in manifest.get("entries", []):
        path = target / entry["path"]
        if not path.is_file() or path.stat().st_size != entry["size"] or sha256_file(path) != entry["sha256"]:
            mismatches.append(entry["path"])
    return {"target": str(target), "manifest_ok": True, "entry_count": manifest.get("entry_count"),
            "verified": len(manifest.get("entries", [])) - len(mismatches), "mismatches": mismatches}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--hermes-home", default=str(DEFAULT_HERMES))
    parser.add_argument("--baseline", default=None)
    parser.add_argument("--target", default=None)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    baseline_root = Path(args.baseline).expanduser() if args.baseline else latest_baseline()
    if baseline_root is None:
        raise SystemExit("No baseline archive found; pass --baseline.")
    if args.verify:
        if not args.target:
            raise SystemExit("--verify requires --target.")
        print(json.dumps(verify_delta(args.target), ensure_ascii=False, indent=2))
        return
    source = Path(args.hermes_home).expanduser()
    if args.dry_run:
        manifest, entries = load_baseline(baseline_root)
        delta = count_changes(source, entries, dry_run=True)
        print(json.dumps({
            "baseline": str(baseline_root), "baseline_archive_timestamp": manifest.get("archive_timestamp"),
            "hermes_home": str(source), "changed_or_database": delta["changed"],
            "new": delta["new"], "changed_bytes": delta["changed_bytes"],
            "note": "Dry run only: baseline and live state were not modified.",
        }, ensure_ascii=False, indent=2))
        return
    if not args.target:
        raise SystemExit("--apply requires --target.")
    print(json.dumps(apply_delta(source, baseline_root, args.target), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
