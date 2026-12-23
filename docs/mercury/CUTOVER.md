# Mercury cutover preparation

**Status (2026-12-24):** the Vesta host cutover in §12 is **executed**; the
`mercury-mycelium.service` unit runs the accepted stable host. Sections 1–11 are
the preparation record and keep their own dates (the report header below dates
from 2026-12-17 JST, before the A1/A2 deployment).

## 1. Procedural learning

See `docs/mercury/SKILLS.md` for the full design, decision point and evidence.
Summary: Mercury owns `~/.local/share/mercury/skills`; `skills_list`/`skill_view`/`/skills`/`/skill`
discover/retrieve/invoke; `skill_manage` is the only mutation tool, requiring
rationale/evidence/authorization and writing reversible snapshots in
`~/.local/share/mercury/skill-history`. Curator/background skill mutation,
skills sync and default SOUL seeding are disabled under
`MERCURY_CHAT_ENABLED=1`; successful invocation does not mutate anything.

Live checks completed:

- **No-mutation invocation:** `/skills` showed 39 active skills; `/skill
  mind-reading ...` answered with a sourced Ninereeds result; skill tree
  diff was empty and history revisions stayed 0 -> 0.
- **Justified improvement:** `skill_manage` patched `research/mercury`
  (`20261217T134415Z-5b874c1a`), updated its `references/core-cards.md`
  (`20261217T134421Z-2bcb567d`), and created `mercury-cutover-rollback`
  (`20261217T134741Z-1aa2fa11`); all have diffs and rollback instructions.
- `python -B -m unittest ...` (Mercury targeted suite, 40 tests) passes;
  Control Room personal suite: 277 passed, 16 skipped.

## 2. Cross-core conversation continuity

- Control Room PR **#59** (merged `21031ac`) adds optional `conversationUid`
  to `/api/mycelia/<mind>/simple-chat`: an explicit conversation UID travels
  across core cards using the same personal mind and the same captured chat's
  receipt continuation. Existing per-card isolation is unchanged when
  `conversationUid` is absent; older per-card branches are never revived.
- Mercury `conversation_uids(thread_key, conversation_uid)` stores one stable
  UID per Discord thread; one-time migration picks the most recent existing
  branch. `MercuryChat.send` passes `conversationId`/`conversationUid` on
  every later turn while changing only the card selection.
- Live check across two DeepSeek cards on one thread: first turn stored
  `violet-orchid-731`; switching to an alternate card and asking for the code
  recalled it; switching back recalled the new exchange. Captured UID chat had
  all three turns; the UID stayed `19f693f8321e4534a16eb71be5ed3f24`;
  selections were restored/archived after the test.
- Control Room tests include `CrossCardConversationUidTest` (UID moves,
  old branch untouched, absent-UID cross-card thread rejected).

## 3. Service configuration and dependencies

| Unit | Role | State now |
|---|---|---|
| `mercury-mycelium.service` | Personal Control Room host, port 8877, data `~/.local/share/mercury/mycelium`, mind `59733dfb…` | active |
| `mercury-tool-proxy.service` | Mercury loopback tool proxy, port 8878, cwd `/home/aomukai/mercury` | active (healthy) |
| `mercury-gateway.service` | Mercury Discord gateway (Hermes-derived) using isolated `HERMES_HOME=~/.local/share/mercury/hermes-home`, `MERCURY_CHAT_ENABLED=1` | **disabled, inactive** |
| `hermes-gateway.service` | Preserved old Hermes gateway | **active** (untouched) |
| `control-room.service` | Worker Control Room on 8765 | active (PID 782777, untouched) |

Dependencies verified: Mercury gateway imports `gateway.run_inbound`,
`gateway.run`, `hermes_cli.main`, `mercury.{gateway,proxy,skills,history}`
under Hermes venv Python 3.11.15 (discord 2.7.1, aiohttp 3.14.3) with the
isolated home; `hermes gateway --help` works there. Mercury personal/proxy use
`~/Ninereeds/Mycelium/.venv/bin/python` 3.12.3. The gateway unit is
`~/.config/systemd/user/mercury-gateway.service` (copied from
`deploy/mercury-gateway.service`), wanted by `default.target`, with unit
verification passing; it is not enabled.

Mercury-owned provider path: `scripts/prepare_gateway_home.py` created sealed
`~/.local/share/mercury/upstream.env` (0600) from the existing OpenRouter key;
proxy `upstream_key()` now prefers `MERCURY_UPSTREAM_API_KEY` ->
`~/.local/share/mercury/upstream.env` -> legacy `~/.hermes/.env` fallback.
`config.json` remains 0600; no credentials are in Git.

## 4. Skill changes made by Hermes since the initial copy

Hermes' live tree changed after the initial Stage B copy in:
- `research/mercury/SKILL.md`
- `research/mercury/references/stage-b-chat-host.md`

Both were synced into Mercury's skill tree before Mercury-specific edits.
Hermes live active skills = 39; Mercury active = 40 (`+mercury-cutover-rollback`).
The only remaining active-tree differences are deliberate Mercury updates to
`research/mercury` (SKILL.md + `references/core-cards.md`) and the new skill.
Archived skills and `.curator_backups` are excluded from discovery; they were
not copied as active skills.

## 5. Final historical archive delta

- Immutable Stage A baseline: `~/.local/share/mercury/archive/hermes-pre-cutover-20261217T212347+0900`
  (manifest SHA `c54ad81024933ecb2ff76f53b12fdfcc6289650110e1cccf54381ebdeaac12bb`,
  state.db SHA `d697dcbde31a74558bc46d21b5062572341a637fa6cc4bd152c02df2b6414a67`,
  untouched).
- `scripts/archive_delta.py` was written and validated:
  - `--dry-run` now reports **20 changed/newer items, 1,969 new files, 3
    databases**, ~694 MB (state.db 132 sessions/24,346 messages vs baseline
    129/23,180; changed files include updated skills, logs, auth/config
    metadata, cron state and the new session outputs).
  - A full rehearsal `--apply` to a scratch target produced 1,992 verified
    entries (669 MB on disk), sealed 0700/0600, all manifest checks verified
    (`mismatches: []`), then the scratch copy was removed. SQLite online
    backup was used; baseline and live state were not modified.
- **Final delta is intentionally not captured yet:** capture it at cutover
  after old Hermes is stopped (deployment sequence step 2), using
  `scripts/archive_delta.py --apply --target ~/.local/share/mercury/archive/hermes-delta-<timestamp>`
  then `--verify`.

## 6. Malformed FTS index investigation (original archive untouched)

- The warning `malformed inverted index for FTS5 table
  main.messages_fts_trigram` is **SQLite-version dependent**: the Mycelium
  venv's SQLite **3.45.1** (`python3.12`) reports it on `PRAGMA quick_check`;
  system Python 3.14 / SQLite **3.53.1** and Hermes venv SQLite **3.53.1**
  return `ok` on the same read-only database.
- On a scratch copy, FTS integrity-check and `MATCH` queries work
  (`messages_fts` 4,539 hits; `messages_fts_trigram` 4,705 hits); rebuilding
  the trigram index under 3.53 succeeds but the 3.45.1 check still reports
  the same message, confirming a version-specific integrity-report issue
  rather than unusable data. Original `state.db` SHA stayed
  `d697dcbd…`, size 598,228,992 B.
- Archive reader now opens `state.db` with `mode=ro&immutable=1`, preventing
  SQLite from creating `-shm` sidecars in the sealed archive directory; a
  transient sidecar from earlier investigation was removed and the archive
  state.db is unchanged. `search` returns real archived results; Stage D
  reader remains usable.
- No original archive database was modified.

## 7. Rollback

- `scripts/rollback_to_hermes.py` supports `--dry-run`, `--rehearse`, and
  `--apply`. It is the only state change path; it never edits `~/.hermes`,
  Mercury's archive or personal Mycelium data.
- **Live rehearsal passed** (`rehearse_ok: true`): Mercury support services
  stopped; old Hermes PID `815924` stayed active and was the sole consumer;
  no Mercury gateway process; archive manifest SHA unchanged
  (`c54ad810…`); Mercury support services restored active. Worker Control Room
  PID `782777` unchanged.
- Real rollback plan: stop/disable `mercury-gateway` and Mercury support
  units, enable/start `hermes-gateway`, assert exactly one consumer, verify
  archive manifest. Mercury gateway is installed disabled/inactive now.

## 8. Hermes memory/persona/provider isolation

- `scripts/prepare_gateway_home.py` created
  `~/.local/share/mercury/hermes-home` (0700) with derived `config.yaml`
  (0600): `memory.memory_enabled=false`, `memory.user_profile_enabled=false`,
  `memory.nudge_interval=0`, `skills.creation_nudge_interval=0`,
  `curator.enabled=false`, `curator.consolidate=false`, backup disabled,
  `kanban.dispatch_in_gateway=false`. Only `.env`/`auth.json` copied (0600);
  no `state.db`, `skills/`, `memories/`, `SOUL.md`, `MEMORY.md`, `USER.md`,
  `cron/jobs.json` or plugins copied. Checks report all false and
  `discord_env_present: true`; rerunning cleans forbidden artifacts.
- Code guards under `MERCURY_CHAT_ENABLED=1`: early inbound route
  (`gateway/run_inbound.py:1394`) bypasses native memory/persona/compaction;
  `gateway/run_bootstrap.py::_sync_skills` does not sync Hermes skills;
  `gateway/run.py::_housekeeping_curator` returns without plugin idle tasks;
  `hermes_cli/config.py::_ensure_default_soul_md` does not seed SOUL.md.
  `tests/test_mercury_isolation.py` verifies the curator and SOUL guards and
  the Mercury-owned upstream env preference. `hermes config get
  memory.memory_enabled` and `curator.enabled` in the isolated home both
  return `false`.
- Provider path is independent: proxy prefers Mercury's sealed `upstream.env`.
- Disabled native memory/persona machinery cannot write to Mercury's skill
  tree; old Hermes state/config stays untouched for rollback.

## 9. Historical review prioritisation

`mercury/history.py` now prioritizes **original conversations first**:
focused session segments `p0`, other session segments `p1`, inherited notes
`p2`, staged pending proposals `p3` (previously pending proposals were `p1`
ahead of sessions). Existing resumable review units were updated by
`python -m mercury.history init`; `status`/`next` now show `p0 session ...`
first. Proposals remain marked as staged, never-applied historical
interpretations; review stays manual, resumable and optional (completing it
is not a deployment prerequisite). 788 units: 784 pending, 4 reviewed.

## 10. Production cutover attempt (2026-12-17 23:01 JST) — false positive and correction

- **Actual sequence:** controller `mercury-cutover-production` armed at 23:01:22;
  old Hermes stopped/disabled 23:01:42; final delta captured/verified at
  23:01:56 (2021 entries, 697,216,446 bytes); gateway home prepared 23:01:56;
  `mercury-gateway.service` started 23:01:56 with MainPID **869278**; at
  23:02:04 the verifier raised "old Hermes gateway process still present" for
  PID 869278 and invoked rollback; rollback stopped Mercury at 23:02:07
  (SIGTERM, process exited status 1 due to short stop timeout) and restored
  old Hermes (PID 869536) at ~23:02:12.
- **Root cause:** the verifier matched `pgrep "/home/aomukai/.hermes/hermes-agent.*gateway run"`.
  Mercury intentionally uses the preserved Hermes venv interpreter, so
  Mercury's command line
  `/home/aomukai/.hermes/hermes-agent/venv/bin/python -B /home/aomukai/mercury/hermes gateway run`
  matched the pattern. The Hermes interpreter path is not an ownership signal.
  PID 869278 was the newly started Mercury gateway, owned by
  `mercury-gateway.service` (journal/MainPID; cgroup unit); no old Hermes
  process remained.
- **Correction:** shared `mercury/consumers.py` now classifies gateway
  processes by systemd cgroup/unit (innermost `.service` segment),
  checkout/script argv tokens (ignoring interpreter paths), and runtime env
  (`HERMES_HOME`, `MERCURY_CHAT_ENABLED`). Conflicting or unattributable
  gateway processes are `unknown` and fail strict verification. Both cutover
  and rollback scripts use `verify_sole_consumer`/`verify_no_consumer`; strict
  sole-consumer checks were retained (one process total, expected unit active,
  other unit inactive, expected checkout, no duplicate/unknown).
- **Regression tests:** `tests/test_mercury_consumers.py` covers Mercury
  through the preserved Hermes venv (classified Mercury, not old Hermes), old
  Hermes actual main-process argv, genuine duplicate Hermes+Mercury processes,
  two Mercury processes, service-state mismatch, unattributable/conflicting
  signals and innermost unit parsing. 47 Mercury tests pass.
- **Unit correction:** `deploy/mercury-gateway.service` and the installed unit
  now set `TimeoutStopSec=210` (was 120s vs drain_timeout 180 + cron 30).
- **Rollback state verified after cleanup:** old Hermes active (PID 869536,
  sole consumer, enabled), worker Control Room active (PID 782777, untouched),
  Mercury gateway/mycelium/proxy inactive+disabled (failed state cleared),
  baseline manifest SHA `c54ad810…` intact, final delta
  `hermes-delta-20261217T230142+0900` still 2021/2021 entries verified.
  Production cutover was **not retried**.

## 11. Proposed deployment sequence (not executed)

1. **Freeze old Hermes:** confirm with Andi, then
   `systemctl --user disable --now hermes-gateway.service` and verify no
   Hermes gateway process remains. Record PID/service state.
2. **Capture final delta:** run
   `python -B scripts/archive_delta.py --apply --target ~/.local/share/mercury/archive/hermes-delta-<JST timestamp>`,
   then `--verify`; keep baseline SHA and delta sealed. Ensure the final delta
   includes the last changes to `.hermes` (config/memories/pending/skills/logs/
   state.db) before starting Mercury.
3. **Refresh Mercury runtime files:** rerun
   `scripts/prepare_gateway_home.py` against the frozen `.hermes`; check all
   flags/permissions; confirm Mercury support units active and
   `mercury-gateway.service` still disabled until now.
4. **Start Mercury:** `systemctl --user enable --now mercury-gateway.service`;
   wait for active; verify exactly one Discord gateway consumer and no Hermes
   gateway process; verify archive manifest untouched.
5. **Real Discord workflow test together:** send a normal conversation, check
   `/core`, `/skills`, `/skill`, worker delegation, local-mode exception, and
   a historical review unit on demand; keep review optional/resumable.
6. **Rollback if needed:**
   `python -B scripts/rollback_to_hermes.py --apply`; verify old Hermes sole
   consumer and Mercury data/archive preserved.

## 12. Vesta personal host bind and release/storage contract compatibility (A3/A4)

**Status (2026-12-24 02:58 JST):** **cutover executed.** `mercury-mycelium.service`
now runs `/home/aomukai/Control-Room-stable/personal/host.py` (HEAD `e9ed537`, the
memory-notice patch) with Vesta's identity, data root, `--mycelium-root`, registry
file, pairing and port 8877 unchanged; the gateway carries
`MERCURY_CONTROL_ROOM_ROOT=/home/aomukai/Control-Room-stable`. Backups, the rendered
unit, the six live checks and the one labelled verification capture are recorded in
[STATUS.md](../../STATUS.md).

### Accepted host

| Item | Value |
|---|---|
| Installation | `/home/aomukai/Control-Room-stable` (`personal/host.py` present) |
| `/api/version` | **no route** (an authenticated unknown path answers 404); the development host serves it at `personal/host.py:605` |
| `/api/activation` | no route; the development host serves it at `personal/host.py:610` |
| `/api/core-registry` | present; `status()` is `{protocol, registries}`, identical to the development host |
| `/api/storage/summary` | present, but refused (HTTP 500) when the host starts with `--core-registries` — storage status belongs to the authoritative Control Room host |
| advertised capabilities | none (no `effort.policy`) |
| core projections | `effort` null; five-field execution digest |

### Mercury's bind

Mercury executes personal-scope turns with the installation named by
`MERCURY_CONTROL_ROOM_ROOT` (environment) or `control_room_root` (config). It is
deployment configuration, not a constant: a cutover between checkouts moves the
dependency by changing this one value. `mercury/cores.py:host_installation`
resolves it to `<root>/personal/host.py` and reports whether that entry point
exists; the gateway's `/cores` listing names the installation and flags a stale
path. With the value unset (the current development binding) no installation line
is shown. `deploy/mercury-mycelium.service.in` is the parameterised unit: only
`@CONTROL_ROOM_ROOT@` (and the interpreter/paths it holds) changes; port 8877,
identity, data root, mycelium root, registry file and pairing do not.

### A4 contract compatibility

| Surface | Accepted-host behaviour | Mercury behaviour |
|---|---|---|
| `/api/version` | 404 | `ControlRoomClient.optional_version()` returns None only for a 404 and re-raises every other failure, so an outage is never read as a legacy host |
| explicit sealed effort | not advertised | `CoreDirectory` refuses an explicit-effort card **before selection** (before any registry preview), naming the missing `effort.policy` capability; a host that advertises other capabilities without it is refused the same way. The refusal is a 409 on `find()` and an exclusion reason in `summary()`/`format_cores` |
| default (null) effort | five-field digest | a null-effort card needs no advertisement and resolves against the five-field digest without reading `/api/version` |
| storage projection | 500 when `--core-registries` is set | `storage_status()` reads the summary's own `version` field only when `/api/version` is a 404; it still requires `storage.summary` when capabilities are advertised, still refuses everything else (`_project` validates version, allowlisted fields and typed values), and reports unavailable with the host's own reason — it never substitutes the worker's storage status |

Catalog/schema compatibility (read-only `PRAGMA` plus source comparison): the live
data-root databases carry only nullable extra columns over the stable declarations;
`core-presets.sqlite3.presets` already declares `sealed_at` and the partial index
`presets_active_name_key`, so stable's `_seal_schema` and `_scope_names` both
early-return; stable writes named-column `INSERT`s. No downgrade hazard was found,
but compatibility remains a **deployment-time gate**: never downgrade the live
catalog, and re-check it at cutover.

### Shared data-transfer consent — superseded (2026-12-24): a notice, not a gate

Two earlier readings are both retired here. The first said the shared external-model
consent has no Control Room-side artifact; the second corrected it, saying
`core_memory_access(card, destination, decision)` *is* the consent and
`POST /api/memory-access/check` consumes it. A decision supersedes both: **Control
Room replaces the blocking per-card memory-access gate with a non-blocking
informational notice.** The notice names the model, the provider and the endpoint the
lookup results are sent to, and states that they leave the computer; it carries a
dismiss control and a persisted per-card "do not remind me" preference. No
authorization decision is collected and nothing is withheld.

- **Nothing to consume.** There is no consent artifact and none is wanted: a notice is
  not consent, and the reminder preference must not be read as one. The accepted patch
  keeps the store, the route and both their names — `personal/memory_access.py`,
  `POST /api/memory-access/{check,mute,forget}` — with notice semantics inside them:
  `choose`/`release` and every grant token are gone, and `decision` now records only
  "do not remind me" (`MemoryAccess.muted`/`remember`/`forget`). The Mercury-side
  readers of the old decision — `mercury/control_room.py` `memory_access_check` and its
  only caller `scripts/setup_stage_b.py` `_allow_memory` — are deleted, and nothing
  replaces them.
- **The two attribution gaps retire for consent.** The constant `openai-compatible`
  destination key no longer keys a permission (the endpoint is still resolved, now
  only to label the notice truthfully), and the missing core card id in the signed
  identity is no longer needed to read a decision. A card id may still be wanted to
  scope a privileged proxy operation per card (S1, per-card dispatch rows) — an S1
  question, not a consent one.
- **The Mercury-side gate retires.** With no decision anywhere there is nothing for
  `worker_memory_read` to consult; Mercury must not substitute the reminder
  preference.
- **Stated plainly:** after the patch nothing suppresses memory lookups; the notice is
  the only control, and a card whose lookups were previously denied (no row) now
  proceeds. The live `core_memory_access` rows are **kept, not migrated**: an `allow`
  row now reads as "do not remind me", so Vesta's seven and the main catalog's nine
  `allow` rows suppress the notice for those cards, while an older `deny` row behaves
  exactly like no row. Reinterpreting an accepted grant as a reminder preference is the
  accepted trade — no row is dropped, and no card is silently re-granted.
- **Residual, unchanged:** the notice names the endpoint Control Room posts to. For a
  card pointing at the Mercury proxy that is the proxy URL, one hop short of the real
  upstream (`mercury/proxy.py` `UPSTREAM_BASE`); naming the true upstream would
  require Mercury to supply it.
- **D1 unchanged, not retired.** The accepted patch keeps the route-key memory element
  conditional: `_recall_destination` returns it only when the card is **muted**
  (`service.muted(card_id, destination)`), and absent otherwise. A conversation stored
  while unmuted therefore stops matching after a *mute*, and one stored while muted
  stops matching after `forget` — muting or unmuting **changes the route key**. The D1
  cause is not retired: the already-stored routes (the identity-only `80fcf818…` thread
  and any post-grant thread) still need a one-time rebind or reset, the operator's call.

The patch is **implemented, accepted and deployed**: Control-Room-stable revision
`e9ed537` ("feat(memory): make per-card memory access an informational notice") is what
the `control-room` service runs. Mercury edited no Control Room file; the accepted shape
is recorded in
[docs/mercury/CONTROL-ROOM-MEMORY-NOTICE.md](CONTROL-ROOM-MEMORY-NOTICE.md) (file
inventory, accepted store and route, data migration, route-key/D1 compatibility,
tests). [MERCURY-AUDIT.md](../../MERCURY-AUDIT.md) §9 is re-scoped to match.

### Cutover procedure (executed 2026-12-24 JST)

Preserve Vesta's identity, data root, `--mycelium-root`, `--core-registries` file,
pairing and port (8877) exactly; only the installation root changes.

1. Confirm the accepted checkout: `git -C /home/aomukai/Control-Room-stable rev-parse
   HEAD` equals the recorded revision, and
   `test -f /home/aomukai/Control-Room-stable/personal/host.py`.
2. Re-run the catalog check above against the live data root (read-only `PRAGMA`).
3. Render `deploy/mercury-mycelium.service.in` into
   `~/.config/systemd/user/mercury-mycelium.service`, substituting
   `@CONTROL_ROOM_ROOT@` with `/home/aomukai/Control-Room-stable` and every other
   placeholder from the live values; diff it against the running unit — only
   `WorkingDirectory` and the `host.py` path may change.
4. Set Mercury's bind: add `MERCURY_CONTROL_ROOM_ROOT=/home/aomukai/Control-Room-stable`
   to the gateway's environment (or `control_room_root` in the gateway config). The
   gateway unit's own workspace is unchanged.
5. `systemctl --user daemon-reload`, then restart `mercury-mycelium.service` inside an
   approved window; verify `http://127.0.0.1:8877/` is 200, the mind identity is
   unchanged, and Mercury's `/cores` names the bound installation.
6. Synthetic acceptance on the accepted host: an ACP launch and a recall inspection,
   then the A4 behaviours above.
7. Rollback: restore the previous unit file and restart. The data root, catalog,
   mycelium root, registry file and pairing are untouched by the swap.

Executed steps 1–5 and the recall half of step 6 on 2026-12-24 JST. The ACP launch
in step 6 was not run (it starts a native turn) and remains with the operator
acceptance. Step 7 was not needed; the previous unit files are in the backup
directory named in [STATUS.md](../../STATUS.md).

## Remaining limitations

- The Vesta host cutover is performed (2026-12-24, §12). The Discord workflow
  against the real token remains the step explicitly reserved to do together.
- Final archive delta must be taken at cutover; the earlier delta was a
  rehearsal and was removed. Final delta size will grow as Hermes stays live.
- `mercury-gateway.service` uses the preserved Hermes venv Python/packages
  (`/home/aomukai/.hermes/hermes-agent/venv`), so the old Hermes checkout must
  remain present for both Mercury runtime dependencies and rollback.
- Archive `history verify` will still print the SQLite 3.45.1 trigram warning
  when run with the Mycelium venv; use system/Hermes Python 3.53 for a clean
  check, while search works in both.
- Historical review completion is intentionally deferred; 784 units remain
  pending, original-conversation sessions first.
- Stage B/C/D docs and skill references now describe the UID continuation and
  skill-lifecycle rules; historical docs retain earlier stage wording where
  explicitly marked as superseded.
