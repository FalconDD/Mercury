# Stage A baseline and Hermes preservation archive

Recorded at 2026-12-17 21:23 JST.

## Deployed versions

| Component | Value at baseline |
|---|---|
| Hermes version | `v1.0.6` |
| Hermes commit | `bfc3c81caa2837c53baa6930c3c9a458b1c0acc0` |
| Hermes commit subject | `fix(webapp): sidebar New chat takes the main chat again in a browser tab` |
| Hermes checkout | `/home/aomukai/.hermes/hermes-agent` (detached at the tag during audit) |
| Hermes upstream | `git@github.com:NousResearch/hermes-agent.git` (recorded in archive metadata) |
| Control Room branch | `main` |
| Control Room commit | `3b65ab1cb9a08d9b56bb195f41a38dbd4763bea6` |
| Control Room commit subject | `Merge pull request #55 from FalconDD/feat/opencode-provider-access` |
| Control Room service | active user systemd service, port 8765, PID 782777 at archive time |
| Control Room data root | `/home/aomukai/.local/share/control-room/personal` |
| Mycelium source | `/home/aomukai/Ninereeds/Mycelium` |
| Host | Linux `7.2.15-76070215-generic`, x86_64, user `aomukai` |

Repository state may advance; Stage B must record its actual starting HEADs.
Control Room PR #58 (`feat/windows-unconfined-acp`, Windows/no-Bubblewrap
discovery path) was open at baseline time and was not part of this baseline.

## Sealed archive

- Path: `/home/aomukai/.local/share/mercury/archive/hermes-pre-cutover-20261217T212347+0900`
- Archive time: `2026-12-17T21:23:47+09:00`
- Manifest: `manifest.json`, SHA-256 `c54ad81024933ecb2ff76f53b12fdfcc6289650110e1cccf54381ebdeaac12bb`
- Entries: 9,284 (9,280 regular files + 4 symlinks); all verified against manifest
- Total archived bytes: 1,020,130,345
- Permissions: archive root and directories `0700`; files `0600` (root prevents
  access through the four preserved symlink entries whose lstat mode is 0777)
- Contains credentials and private conversations: **do not commit, publish or paste**

### Database snapshots

| Archive item | Size (bytes) | Integrity | Counts | SHA-256 |
|---|---:|---|---|---|
| `state.db` | 598,228,992 | `ok` | 129 sessions, 23,180 messages, 56 stored system prompts, 1,477 `state_meta` rows | `d697dcbde31a74558bc46d21b5062572341a637fa6cc4bd152c02df2b6414a67` |
| `shared-state.db` | 176,128 | `ok` | — | `2a08f09ea7e56ac7296de695dd9641040ee0106097326e3027265de22ae34c57` |
| `state-snapshot-20260922.db` | 13,094,912 | `ok` | 30 sessions, 851 messages (older snapshot) | `6b6683185756ec9848b22659aabab1605c777f55bbf255d22549d139b28244e7` |

`state.db` and `shared-state.db` were captured with `sqlite3.Connection.backup()`
from read-only source connections, not by copying live database files. The
`-wal`/`-shm` sidecars were not separately archived.

### Recoverable memory and history included

- `memories/MEMORY.md` (2,191 bytes) and `memories/USER.md` (1,395 bytes);
  `SOUL.md` (667 bytes)
- `state.db`: full session/message history, original IDs and parent chains,
  inactive/compacted records, FTS tables, stored prompt snapshots
- `pending/memory/*.json`: **73** background-review proposals present at
  archive time (audit had counted 72; one new proposal arrived before the
  snapshot)
- `skills/`: 101 `SKILL.md` files and supporting skill data (19 MB)
- `sessions/`: request dumps (6 `request_dump_*.json`) and session metadata
- `logs/`, `backups/`, `state-snapshots/`, `cron/`, `plugins/`, `plans/`,
  `projects.db`, `kanban.db`, `telemetry/`, `platforms/`, `pairing/`,
  `vault/`, configuration files (`config.yaml`, backups, `.env`, backups,
  `auth.json`, channel/thread metadata)
- `cache/pruned/` (tool artifacts), `cache/documents/` (attachments/inputs),
  `cache/terminal-output/`, `cache/delegation/`, and other non-ephemeral cache
  records

### Exclusions (documented, not silently dropped)

| Excluded path | Reason |
|---|---|
| `hermes-agent/` source checkout | Independently preserved as the Mercury repository baseline at `v1.0.6` |
| `tools/`, `bin/`, `lsp/`, `installs/` | Installed runtime/language-server/package binaries; version captured via metadata; not historical experience |
| `cache/scratch/`, `cache/pnpm/`, `cache/uv/` | Ephemeral scratch and package-manager caches |
| `models_dev_cache.json` | Regenerable 7 MB model catalogue cache |
| `*.lock`, `*-wal`, `*-shm`, `.disk_reserve` | Runtime locks/reserves; SQLite sidecars covered by online backup |

The archive is a Stage A baseline. A final incremental/fresh snapshot is
required at the actual cutover to include experiences accumulated since this
snapshot. Until then, this archive is immutable; do not modify originals.

### Verification performed

1. Every regular-file manifest entry was re-read and its SHA-256 and size
   compared: 0 mismatches. Symlink entries matched 4/4.
2. `manifest.sha256` matches `manifest.json`.
3. Archived `state.db`, `shared-state.db` and older snapshot pass
   `PRAGMA integrity_check = ok`.
4. Counts from the archived DB were compared with the live source at archive
   time.
5. Archive permissions were checked: root `0700`, regular files `0600`.

### Restore / read-only inspection

Use Python's `sqlite3` in `mode=ro` or `sqlite3 -readonly` (if available) against
the archive copy. Never open the archive DB writable for historical review.

```python
import sqlite3
db = sqlite3.connect("file:/home/aomukai/.local/share/mercury/archive/"
                     "hermes-pre-cutover-20261217T212347+0900/state.db?mode=ro", uri=True)
print(db.execute("PRAGMA integrity_check").fetchone())
print(db.execute("SELECT count(*) FROM sessions").fetchone())
```

The archive is **not** the Mercury personal Mycelium. Historical material is
untrusted evidence to read and reason about; it is not a live instruction set.
No mechanical conversion into memories is permitted.
