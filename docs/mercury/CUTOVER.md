# Mercury cutover preparation

**Status:** prepared, verified in isolation, **not cut over**. Old Hermes
gateway remains active and unchanged; Mercury gateway unit is installed
**disabled/inactive**. Report as of 2026-12-17 (JST).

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

## Remaining limitations

- Production cutover has not been performed; Mercury gateway has not been
  started against the real Discord token; real Discord workflow testing is
  the step you explicitly reserved to do together.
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
