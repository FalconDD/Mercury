# Mercury status

Development tracking for this repository (`aomukai/Mercury`, private, `main`). It is
Mercury's own record and is independent of Control Room's STATUS/TODO. The defect
source of truth is the 23 December implementation and integration audit
(`MERCURY-AUDIT.md`, not tracked in this repository); the engineering journal is
[docs/mercury/](docs/mercury/README.md).
Open work is in [TODO.md](TODO.md).

Recorded 2026-12-24 JST.

## Revision

| Item | Value |
|---|---|
| Branch | `main` |
| Repair commit | `2480dcac06f` — queue replay and delivery acknowledgement (see below) |
| Task 3 commit | `2231ea92ae5` — ordinary chat is stateless and the native-continuation engine is deleted (D1/A8; see below). Deployed 2026-12-24 JST; operator-accepted by an ordinary Discord turn |
| Presentation correction | the host-recorded provenance record stays internal (the logger and a 7-day diagnostics journal beside the state database); it is no longer appended to the reply (see below) |
| Task 4 commit | `604b952575` + `9f2622f897` — one authoritative host-owned agentic lifecycle: A5 cancellation and stale watchers, A6 host-outage handling, A7 restart recovery, and the single-dispatcher half of D2 (see below). Deployed 2026-12-24 JST and operator-accepted by Vesta's own native agentic turn |
| Acceptance | Task 1 (A1/A2) accepted and deployed 2026-12-24 JST — operator Discord test, `local_task_queue id=84`, one send; the pre-existing conversation error that reply surfaced is tracked in [TODO.md](TODO.md) (D1). Task 2 (A3/A4) accepted by the operator 2026-12-24 JST. Task 3 (D1/A8) deployed and operator-accepted 2026-12-24 JST — the ordinary turn answered normally and the stale-conversation refusal no longer fires; deployment, acceptance and correction evidence below. Task 4 (A5/A6/A7, D2 routing) deployed and operator-accepted 2026-12-24 JST — Vesta's own native agentic turn through Discord reported the gateway PID, the systemd user-service status and the Git revision, then returned to conversational mode; evidence below |
| Tracking record | this commit — `STATUS.md` and [TODO.md](TODO.md) |
| Remote | published to `origin/main` 2026-12-24 JST — this tip merged with the remote's one owner README commit (`4b8502dd368`), which is preserved |
| Runtime tree | `/home/aomukai/mercury` — the gateway unit's `WorkingDirectory` and `PYTHONPATH` point at exactly this checkout |

## Audit repairs A1 and A2 — done, verified

| Defect | Status | Evidence |
|---|---|---|
| A1 · a processed queued input could be claimed again | Fixed | Every `local_task_queue` claim and head query filters `processed=0` (`LocalStore.queued_head/claim_queued/started_queued`); the upgrade reconciles an existing `processed=1` row left `queued`/`started` to `done` without replaying it |
| A2 · a failed Discord reply could be recorded as delivered | Fixed | Delivery is a step separate from the turn's settlement: the answer/reply is stored first, `delivered` (or the queue row's terminal status) is written only on an adapter-confirmed send, a failure is released for a bounded backed-off retry of the STORED text, an ambiguous claim is reconciled against adapter evidence (`notify.delivery_evidence`), and a task's completion notice keeps the task in `FINALIZING_LOCAL_TASK` when its send fails |

Files: `mercury/notify.py`, `mercury/conversation.py`, `mercury/local_tasks.py`.
Records: [docs/mercury/STAGE-C.md](docs/mercury/STAGE-C.md) (delivery acknowledgement
and queued-input replay), [docs/mercury/README.md](docs/mercury/README.md) status line.

Bounded retry uses 5 attempts everywhere (`DELIVERY_MAX_ATTEMPTS`,
`COMPLETION_MAX_ATTEMPTS`) with exponential backoff to a 300 s ceiling; a reply that
exhausts its attempts retires with its text and error kept for explicit hand
recovery. Inference is never re-run to redeliver text.

### Verification

| Check | Result |
|---|---|
| `py_compile` + import of the three modules | OK |
| `tests/test_mercury_conversation.py` + `tests/test_mercury_stage_c.py` | 55 passed (45 pre-existing + 10 new) |
| Delivery/queue-adjacent files: `tests/gateway/test_mercury_busy_queue.py`, `test_mercury_notify_delivery.py`, `test_mercury_shutdown_durability.py`, `tests/test_mercury_terminal_outcome.py`, `test_mercury_notifications.py`, `test_mercury_lifecycle.py`, `test_mercury_continuation.py`, `test_mercury_steering.py`, `test_mercury_commands.py`, `test_mercury_decisions.py` | 176 passed, 2 subtests passed |

New regressions cover: a pre-`status` database (one settled and one pending row on a
thread) through two boots and an idle drain; the same database through two consecutive
boots asserting single execution; a rejected, a raising and an ambiguous send; no
transport; the bounded retire; a queued reply re-sent without re-running the turn; and
a rejected completion notice keeping `FINALIZING_LOCAL_TASK`.

Test environment (no usable system interpreter): Hermes
test-environment venv `gen-6f7e2d494b41440d965542876605376d` with
`env -i PATH=/usr/bin:/bin HOME=/home/aomukai TZ=UTC LANG=C.UTF-8 PYTHONHASHSEED=0
PYTHONUTF8=1 PYTHONPATH=/home/aomukai/mercury`.

## Deployment record (authorized restart, 2026-12-24)

A1/A2 were deployed to the live gateway in an authorized restart window.
Deployed tree revision `c6e7559a75a` (`main` HEAD; code byte-identical to
`2480dcac06f` / `581b229afcb` — docs-only changes in between).

| Item | Result |
|---|---|
| Unit | `mercury-gateway.service` (`Restart=always`, `MERCURY_CHAT_ENABLED=1`, drop-in `90-conversation-runtime.conf` sets `MERCURY_CONVERSATION_RUNTIME=1`) |
| Pre-restart backup | `/home/aomukai/.local/share/mercury/backups/pre-a1a2-deploy-20261224-012132` — `trio/` copy of `mercury.sqlite3` (sha256 `9cfa7291…9610`), `-wal`, `-shm`, plus `mercury-consolidated.sqlite3` (sqlite online backup, `PRAGMA integrity_check=ok`, WAL mode) |
| Restart | graceful `systemctl --user stop` (SIGTERM; the gateway exits status 1 on SIGTERM as on all prior restarts), gateway stopped, then started 2026-12-24 01:21:34 JST |
| Process | active, PID 1338592, `NRestarts=0`, `Result=success` |
| Dashboard | `http://127.0.0.1:42259/api/health` HTTP 200 (new ephemeral port of PID 1338592) |
| Vesta host | `http://127.0.0.1:8877/` HTTP 200, PID 1240662 unchanged |
| Journal since restart | no traceback, error or exception lines; two startup warnings that the stored Codex OAuth refresh token is terminally invalid (credential state, unrelated to A1/A2) |

Migration result (read from the live WAL-inclusive database after startup):

- `local_task_queue` gained `reply`, `final_status`, `delivery_attempts`,
  `delivery_claim_at`, `delivery_next_at`. Still 83 rows (`max(id)=83`), no
  `processed=0` row, nothing replayed; the reconciling update set the synthetic
  `id=1` row to `processed=1, status='done', started_at=NULL, error=NULL`.
- `conversation_turns` gained `delivery_status`, `delivery_attempts`,
  `delivery_claim_at`, `delivery_next_at`, `delivery_error`. Its single row is
  `state='done', delivered=1, delivery_status='pending', delivery_attempts=0`;
  `delivered=1` keeps it out of the owed-answer recovery query, so the restart sent
  no Discord message.
- `local_tasks` gained `completion_attempts`. Still 11 rows, all `state='CHAT'`
  (3 cancelled, 7 completed, 1 failed); none in `FINALIZING_LOCAL_TASK`.

Post-restart checks:

1. ~~`local_task_queue` has no row with `processed=1` and a non-terminal status.~~ Done
   above.
2. Restart twice and confirm a queued input executes exactly once across both boots.
3. A synthetic Discord send with the transport down leaves the reply owed, then
   delivers the stored reply when the transport returns, without re-running the turn.
4. ~~Operator Discord smoke test against the deployed gateway.~~ Done 2026-12-24; the
   acceptance record below.

## Task 1 (A1/A2) — accepted and deployed, 2026-12-24 JST

Operator test: Discord thread `discord|1467485080782897328||101349242613805056`,
message `1585332474534174911`, text `hi, you there?`, 2026-12-24 01:25:17 JST. The
gateway returned Mercury's pre-existing conversation error as the reply text (82
characters); it did not answer the message. The A1/A2 invariants held regardless:

| Invariant | Evidence (read-only, live database and journal) |
|---|---|
| Executed exactly once | `local_task_queue` holds exactly one row for the message: `id=84`, `status='done'`, `processed=1`, `error` NULL, `reply`/`final_status` NULL, `delivery_attempts=0`, `started_at` 01:25:17.348; no duplicate in `local_task_queue`, `conversation_queue` or `conversation_turns`; no row with `processed=0` |
| Delivered exactly once | gateway journal 01:25:16 `Flushing text batch (14 chars)`, 01:25:20 `Sending response (82 chars) to 1467485080782897328` — one send, no retry |
| No hidden failure | journal from the 01:21:34 start holds no traceback, error or exception line; the 01:25:20 POST is a handled 400 (the reply is `str(error)` from the host, not a transport failure) |

Accepted on the operator's criterion (the A1/A2 invariants hold): the reply was owed
nothing, was never re-run, and was sent once.

### Cause of the reply text (pre-existing, not A1/A2)

The thread's `conversation_turns` row binds core `bfd9a5b7bbd245409913893bc1168baf`
(DS 4.1Flash); Mercury's conversation-scope selection is now
`cd5577114f6148d4806768b7b0a9bac3` (Qwen·Local), so the turn starts `switched` and
resumes the stored conversation `80fcf818d8174585aaeca74087030d4e` (presetId `cd5577`,
digest `b61244fc…`, registry `main`). The host resolves that card to runtime
`omp-card-0bb43c371a41829b7b3e25ef`, whose database stores the conversation with route
`273931092761d155` — identity only (`59733dfb61c64179a76447754278e401`, no card, no
memory element). The current computation yields identity plus memory
(`5eb1c3b1955f43d8`) because `core_memory_access` now records
`cd5577 → cli:omp-card-0bb43c371a41829b7b3e25ef:2f85cfabc4aa1331d806d472` with decision
`allow`. The mismatch raises at `personal/native_runtime.py:1218` before inference runs,
and the gateway surfaces `str(error)` as the ordinary reply (HTTP 400, 82 characters).

Stored state, not a code regression: two conversations on the same card created after
the grant (`031aa39070854400a1eca369f85524eb`, `d835ebe4109947bbad1966dd14c1ca8b`) store
the identity-plus-memory route and still start; acp-profile mtimes date `80fcf818…` to
2026-12-20 05:20:35 JST and those two to 06:19:27 and 06:38:46, so the grant landed after
`80fcf818…` existed; and the memory element itself predates all of them
(`git log -S memoryDestination` in Control Room → only `c3dfa97`, 2026-12-06).

Recorded as an outstanding issue for the stateless chat task (D1) in [TODO.md](TODO.md).
No fix, no rebind and no conversation reset applied.

## Task 2 (A3/A4) — deployed to Vesta 2026-12-24 JST

Target: bind Vesta to the accepted Control Room host `/home/aomukai/Control-Room-stable`
(HEAD `e9ed537`) and make Mercury contract-compatible with its release/storage
surface. **Cutover executed 2026-12-24 02:58 JST in the authorized window; no Control
Room code changed. The only Mycelium write was one labelled verification capture
through the host's own API.**

| Change | File |
|---|---|
| `advertises(payload, dotted, minimum)` — the `version()` capability rule for one feature; `ControlRoomClient.optional_version()` returns None only for a 404 and re-raises every other failure | `mercury/control_room.py` |
| Configurable bind: `control_room_root` (env `MERCURY_CONTROL_ROOM_ROOT`, config key, default None); `host_installation(config)` → `{root, host, present}`; `/cores` names the installation and flags a stale path. Pre-selection refusal (409) of an explicit-effort card when the host does not advertise `effort.policy` | `mercury/cores.py` |
| `_require_capability` reads the summary's own `version` field when `/api/version` answers 404, still requires `storage.summary` when capabilities are advertised, still raises on any other failure | `mercury/storage.py` |
| Parameterised host unit (placeholders: installation root, python, port, data root, mycelium source/root, omp-model, registry file, PATH) | `deploy/mercury-mycelium.service.in` |
| Cutover procedure preserving Vesta identity, data root, `--mycelium-root`, registry file, pairing and port 8877; never downgrade the catalog | `docs/mercury/CUTOVER.md` §12 |

The accepted host answers no `/api/version` and no `/api/activation`, returns a
`core_registry.status()` identical to development, projects `effort` null with the
five-field execution digest, and (with `--core-registries`) refuses
`/api/storage/summary` with HTTP 500 by host policy. No downgrade hazard was found in
the live catalog, but compatibility stays a deployment-time gate.

### Deployment (2026-12-24 JST)

Publication first: Control-Room-stable `e9ed537` (code-only; its `STATUS.md`/`TODO.md`
commits were already on both branches) was fast-forwarded to Control Room's `origin/stable`
and `origin/main`. `git ls-remote` reports both at
`e9ed537d546563271b64b7f11357741f910dfc96`. No force, no other branch, and the
development checkout was neither fetched nor modified.

| Step | Result |
|---|---|
| Backups | `/home/aomukai/.local/share/mercury/backups/pre-task2-deploy-20261224-025818` — `mercury-mycelium.service`, `mercury-gateway.service`, `config.json` |
| Unit | rendered from `deploy/mercury-mycelium.service.in` with live values (no placeholder left); diff against the running unit is exactly `WorkingDirectory` and the `host.py` path, now `/home/aomukai/Control-Room-stable`; sha256 `61d64f52…e915775`, mode 0664, no drop-in |
| Bind | `MERCURY_CONTROL_ROOM_ROOT=/home/aomukai/Control-Room-stable` added to `mercury-gateway.service`, not `config.json` (`scripts/setup_stage_b.py` rewrites that file wholesale and would drop the key); `mercury/cores.py` reads the env var before the config key |
| Restart | `systemctl --user daemon-reload`, then restart `mercury-mycelium.service` and `mercury-gateway.service`; both `active`/`running`, `Result=success`, `NRestarts=0`; `mercury-tool-proxy.service` and `control-room.service` deliberately not restarted |
| Live process | `mercury-mycelium` PID 1371816 (02:58:35 JST), cwd and exec both `/home/aomukai/Control-Room-stable`; `mercury-gateway` PID 1371901 (02:58:45 JST), `/proc/<pid>/environ` carries the bind |

### Shared data-transfer consent — superseded (2026-12-24): a notice, not a gate

Supersedes both earlier readings. The first ("no Control Room-side artifact") and the
second corrected one ("`core_memory_access` **is** the consent to consume") are both
retired by a decision: **Control Room replaces the blocking per-card memory-access
gate with a non-blocking informational notice.** The notice names the model, the
provider and the endpoint the lookup results are sent to and states that they leave
the computer; it carries a dismiss control and a persisted per-card "do not remind
me" preference. No authorization decision is collected and nothing is withheld.

Therefore there is **no consent artifact for Mercury to consume, and none is wanted**
— a notice is not consent, and the reminder preference must not be read as one. The
consent blocker on Task 2 dissolves. The two earlier open items retire with it: the
constant `openai-compatible` destination key no longer keys a permission (the endpoint
is still resolved, now only to label the notice truthfully), and the missing core card
id is no longer needed for consent. The Mercury-side obligation to gate
`worker_memory_read` on the card's decision retires too: with no decision anywhere
there is nothing to consult. Stated plainly: after the patch nothing suppresses memory
lookups; the notice is the only control.

The patch is **implemented, accepted and deployed**: Control-Room-stable revision
`e9ed537` ("feat(memory): make per-card memory access an informational notice") is what
the `control-room` service (port 8765) runs. Mercury edited no Control Room file. The
accepted shape keeps the store, the route and both their names — the
`core_memory_access(card, destination, decision)` table and
`POST /api/memory-access/{check,mute,forget}` — with notice semantics inside them
(`muted` ⇔ an `allow` row; `remember`/`forget`), and it keeps the existing rows
**un-migrated**: an old `allow` row now reads as "do not remind me" and a `deny` row
behaves like no row. See
[docs/mercury/CONTROL-ROOM-MEMORY-NOTICE.md](docs/mercury/CONTROL-ROOM-MEMORY-NOTICE.md);
MERCURY-AUDIT.md §9 is re-scoped to match.

The D1 route-key consequence is **not** retired by the accepted patch: the
conversation route key still appends its memory element conditionally, because
`_recall_destination` returns the destination only for a **muted** card. Muting or
unmuting a card therefore **changes the route key** — a conversation stored while
unmuted stops matching after a mute, and one stored while muted stops after `forget`.
The already-stored routes (the identity-only `80fcf818…` thread and any post-grant
thread) still need a one-time rebind or reset, the operator's call.

### Task 2 round (2026-12-24): consent calls removed, core-pool selection fixed

Changed modules: `mercury/control_room.py` and `scripts/setup_stage_b.py`. Deployment
configuration was prepared in that round and **applied 2026-12-24 02:58 JST** (see
above): the live unit now runs `/home/aomukai/Control-Room-stable/personal/host.py` and
the gateway carries `MERCURY_CONTROL_ROOM_ROOT`;
`~/.local/share/mercury/config.json` is untouched and still carries no
`control_room_root`.

| Change | File |
|---|---|
| Removed `ControlRoomClient.memory_access_check` — the granted/refused decision it read no longer exists, and its replacement must not read the reminder preference | `mercury/control_room.py` |
| Removed `_allow_memory` and both its call sites (same reason) | `scripts/setup_stage_b.py` |
| `--local-card-name` replaced by `--registry-root`/`--registry-port` (defaults matching the live `main` registry), `--conversation-card` (default `Qwen・Local`) and `--local-card` (default: the conversation card); the personal-host local-card creation block deleted; conversation and local cores are now selected **from the registry** (`CoreDirectory(registry=…, personal=…, worker=…, store=…)`); the one-time Discord migration seeds `conversation_card["id"]` | `scripts/setup_stage_b.py` |

`directory.select("conversation", …)`/`("local", …)` resolve a name through
`CoreDirectory.find` against the registry source for those scopes, and the script's
default `Qwen・Local` is byte-identical to the live registry card `cd5577…` name.

### Verification

| Check | Result |
|---|---|
| A3/A4 contracts (previous round): focused suite over the eight named files | 189 passed, 13 subtests passed (77.39 s) |
| A3/A4 contracts (previous round): `py_compile` of the three changed modules | Covered by the suite: every changed module is imported (and thus compiled) during collection |
| This round: `tests.test_mercury_control_room`, `test_mercury_cores`, `test_mercury_storage`, `test_mercury_conversation`, `test_mercury_commands`, `test_mercury_stage_b` | 138 tests OK (88.3 s) |
| This round: `py_compile` of `mercury/control_room.py` and `scripts/setup_stage_b.py` | OK |
| This round: script default vs live registry card | `Qwen・Local` byte-equal to registry preset `cd5577…` name |
| Deployment: hosts | `http://127.0.0.1:8877/` HTTP 200 (Vesta PID 1371816) and the gateway dashboard HTTP 200 on PID 1371901's own ephemeral port |
| Deployment: `/cores` with the gateway environment | `control_room_root=/home/aomukai/Control-Room-stable`, `host_installation={root, host, present: true}`, the installation line printed, and registry card `Qwen・Local` (`cd5577…`) selected for conversation and local |
| Deployment: Vesta identity and store | manifest id `59733dfb…`, identity `463351a7…` "Vesta", `kind control-room.mycelium`, `origin.kind=migrated`, `store.integrityScope=main-file-at-manifest-publication`; the store sha256 at inspection was `2121a6b1…d2b2` against the manifest integrity `80344351…` because captures postdate the manifest (manifest 17:10:04 JST, store mtime 17:11:31 JST, and this round's marker added later) — expected drift, not corruption |
| Deployment: recall and capture | `GET /api/mycelia/59733dfb…/memories` 200 with 16 recent entries (including the 2026-12-23 cutover markers); `POST …/memories` 201 stored `93497b1f…` "Vesta Task 2 deployment verification marker task2-20261224…"; `GET …/memories?q=task2-20261224` returned that entry (round-trip) |
| Deployment: memory processing | `GET …/memory-settings` 200: enabled, revision 5, writer and reviewer presets both resolve to the active card `bfd9a5b7…`, counts queued 0 / review 0 / blocked 0 / failed 53 / stored 959 / discarded 52 (before the repair below: revision 4, both presets naming an archived card, blocked 32) |
| Deployment: memory-processing repair (Vesta, 2026-12-24) | the stale writer/reviewer core binding was re-pointed to the active card `bfd9a5b7bbd245409913893bc1168baf`; the `GET …/memory-settings` preview returned the binding key and a `PUT` moved revision 4→5 with both roles approved. The 32 blocked `processing_jobs` were re-queued in a single `BEGIN IMMEDIATE` (blocked 32 → 0, queued 32) and drained: ready/stored 943→959, `memory_derivations` 7101→7205, sealed outbox 10555→10659, `/mnt/data/mycelium/vesta/vesta/store.sqlite3` memories 10555→10662 (7205 of them `memory-processing/<chat>/<turn>/derived/N` sources). The 53 pre-existing failed jobs that `POST /memory-settings/retry` also re-queued were restored from the backup `/home/aomukai/.local/share/mercury/backups/pre-vesta-binding-fix-20261223-183700` and verified |
| Deployment: consent code removed | no `memory_access_check`, `_allow_memory` or `memory-access` in `mercury/` or `scripts/`; `git show --stat c40cb937b22` = `control_room.py` −3, `setup_stage_b.py` −44 |
| Deployment: Ninereeds untouched | `/mnt/data/mycelium/ninereeds/ninereeds` manifest id `2369150e…`, identity "Ninereeds"; `control-room.service` still MainPID 1363626 from 02:38:20 with `--mycelium-root /mnt/data/mycelium/ninereeds`; `http://127.0.0.1:8765/` 200 |

## Task 3 (D1/A8) — ordinary chat is stateless; the native-continuation engine is deleted, 2026-12-24 JST

Target: every ordinary conversational turn starts from a fresh model context. D1 asks
for a fresh execution context with a bounded per-input recall while preserving capture
and routing identity; the A8 attachment half asks that supported attachments be
forwarded. The repair reuses Control Room's own simple-chat path — the one the
deployed stable host serves — and **deletes** Mercury's competing native-continuation
engine rather than leaving it switchable.

### Design evidence (Control-Room-stable `e9ed537`, the deployed host)

| Claim | Evidence |
|---|---|
| An ordinary turn starts fresh | `personal/simple_chat.py:1054` — `native = remember and self.conversations is not None and bool(self.library.personal_ai())`; the native branch resets `summary, recent = "", []` and replays no prior turn. Continuity is offered only as a session note plus selective recall ids (`_continuation_uid` for a `conversationUid`-keyed turn, `_continuation` otherwise) |
| The exchange is still captured | `personal/simple_chat.py:1229` — `_record_memory(...) if remember` records the exchange into the shared Conversations store (queued to memory processing); a capture failure never breaks the reply and is reported as `memoryWarning` |
| That branch is live | `personal/host.py:1576` — `SimpleChat(..., conversations=server.conversations, ...)` |
| The D1 refusal cannot fire on this path | the text "Start a new conversation after changing identity, model settings or memory access." exists only at `personal/native_runtime.py:1147`, on the native conversation path; simple-chat never raises it, so the stale stored conversation of the 2026-12-24 thread no longer blocks an ordinary turn |
| The conversation identity stays stable | the host returns `conversationUid` for a `conversationUid`-keyed turn and derives the Conversations chat id from the card (`_card_chat_id`), so the memory chat identity is stable across turns even though the model context is not |

### Change (Mercury)

Ordinary chat always dispatches through `handle_mercury_event` → `MercuryChat.send`,
which posts to the host simple-chat with `remember=True`, the thread's stable
conversation UID (`conversation_id`/`conversation_uid`) and the message's attachments
(`files`). The Mercury-side engine that resumed one model context across turns is
deleted.

| Change | File |
|---|---|
| Ordinary chat always reaches `handle_mercury_event`; `CONVERSATION_RUNTIME_ENV`, `_conversation_runtime_enabled`, `_conversation_service`, `_conversation_turn`, `_yolo_command` and every `ConversationService` branch removed; `_replay_queued_input` no longer recovers a conversation service; the available-command text lists only `/status,/cancel,/steer,/approve,/deny,/ripcord,/core,/cores,/skills,/skill` | `mercury/gateway.py` |
| The native-continuation engine, its approval view and its YOLO mode deleted | `mercury/conversation.py`, `mercury/buttons.py`, `mercury/yolo.py`, `plugins/platforms/discord/adapter_conversation_approval_view.py` |
| Conversation-approval view wiring removed | `plugins/platforms/discord/adapter.py` |
| `answer`, `grant` and `yolo` command specs removed; `cancel` description reworded | `mercury/commands.py` |
| `for_turn` and its answer/status vocabulary deleted; the classifier is `classify(answer, status, memory_failed, message)` with `for_chat`/`for_error` | `mercury/terminal_outcome.py` |
| `worker_memory` caps the host's page to `limit` (the host ignores the bound) | `mercury/control_room.py` |
| `worker_memory_read` normalises `limit` to 1..12 then forwards it | `mercury/proxy.py` |
| `claim_queued_delivery` docstring | `mercury/local_tasks.py` |

Deleted tests: `tests/test_mercury_conversation.py`, `tests/test_mercury_yolo.py`,
`tests/gateway/test_discord_conversation_approval_card.py`. Rewritten/trimmed:
`tests/test_mercury_terminal_outcome.py`, `tests/test_mercury_cores.py`,
`tests/test_mercury_decisions.py` (the `native_decide` body-shape tests moved in from
the deleted YOLO file), `tests/test_mercury_commands.py`,
`tests/test_mercury_proxy_identity.py`. New: `tests/test_mercury_stateless_chat.py`.

### Verification

| Check | Result |
|---|---|
| Named Mercury suites, run A: `test_mercury_commands`, `test_mercury_terminal_outcome`, `test_mercury_stateless_chat`, `test_mercury_cores`, `test_mercury_decisions`, `test_mercury_proxy_identity` | 130 tests OK (118.5 s) |
| Named Mercury suites, run B: `test_mercury_stage_c`, `test_mercury_notifications`, `test_mercury_lifecycle`, `test_mercury_continuation`, `test_mercury_steering`, `test_mercury_dispatches`, `test_mercury_storage`, `test_mercury_control_room`, `tests/gateway/test_mercury_busy_queue.py` | 214 tests OK (167.8 s) |
| The 15 named modules together | 344 tests OK |
| `py_compile` / import of every changed module | Covered by the suites: every changed module is imported (and thus compiled) during collection |
| No deleted engine remains reachable | no `mercury.conversation` / `mercury.yolo` / `mercury.buttons` import, no `ConversationService`, `for_turn`, `_conversation_turn`, `_yolo_command` or `adapter_conversation_approval_view` reference anywhere in `mercury/`, `plugins/`, `scripts/` or `tests/`; the new test asserts the module's absence and the flag constant's absence |
| No conversation-runtime flag remains | no `MERCURY_CONVERSATION_RUNTIME` or `conversation_runtime` reference in `mercury/` (or in Control-Room-stable's `personal/`) |

New coverage in `tests/test_mercury_stateless_chat.py`: an ordinary turn reaches
`handle_mercury_event` whatever `MERCURY_CONVERSATION_RUNTIME` says; the flag constant
and the `mercury.conversation` module are absent; a turn carries attachments,
`remember=True` and a stable UID with no cross-turn session/turn/reminder field; a
changed legacy preset preference changes neither the UID nor the selected card; an
active local task still queues the message; a queued message is claimed and settled
exactly once; `worker_memory` caps to `limit`; `proxy.worker_memory_read` clamps 1..12
and forwards.

Note: one earlier attempt at run B reported a single error — a `shutil.rmtree`
"Directory not empty" race in a Hermes scratch dir during teardown, unrelated to the
change; the same 15 modules re-ran clean (run B above).

### Deployment (2026-12-24 JST)

Deployed in the authorized window:

| Step | Result |
|---|---|
| Backup | `/home/aomukai/.local/share/mercury/backups/pre-task3-deploy-20261224-033033` — `mercury.sqlite3` with its `-wal`/`-shm` |
| Restart | `mercury-gateway.service` restarted 2026-12-24 03:30:42 JST so the new tree is imported (the unit's `WorkingDirectory` and `PYTHONPATH` are `/home/aomukai/mercury`) |
| Engine gone from the deployed tree | `/home/aomukai/mercury/mercury/conversation.py` absent; `import mercury.conversation` raises `ModuleNotFoundError` |
| Proxy | `http://127.0.0.1:8878/health` ok |
| Deployed-tree tests | `tests/test_mercury_stateless_chat.py` 9 passed via `scripts/run_tests.sh` (~11.8 s) |
| Acceptance turn | operator ordinary Discord turn 2026-12-24 03:50:11 JST in thread `discord|1467485080782897328||101349242613805056`: a normal 31-character answer (`Hey! What is on your mind today?`), not the stale-conversation refusal. `local_task_queue id=86` (`"hey"`, `processed=1`, `status='done'`); the host store `chat-59733dfb…sqlite3` recorded turn `90cdb2fd…` (core `card-chat`, `turn_provenance` core `Qwen/Local`, model `qwen4-35b-a3b-…`) and the gateway delivered it (198 characters — the provenance footer since removed, see the presentation correction below) |

Two points the operator needs:

- The drop-in `90-conversation-runtime.conf` still sets `MERCURY_CONVERSATION_RUNTIME=1`.
  That line is now **inert**: no Mercury code reads it (and neither does the
  Control-Room-stable host), so it can be left in place or removed at leisure; it
  changes nothing either way.
- The **old D1 thread needs no reset or rebind.** The D1 failure came from resuming a
  stored conversation whose route no longer matched; with a fresh context per ordinary
  turn that stored conversation is never resumed, so the affected thread
  (`discord|1467485080782897328||101349242613805056`) starts working again on its own.
  An explicit rebind remains the operator's call if a *native* (agentic) turn is wanted
  on that thread.

## Presentation correction — the host-recorded provenance record stays internal, 2026-12-24 JST

Target: the operator's reply is exactly what the model produced. The host-recorded
turn provenance — which core card and model actually ran — is Mercury's own
operational record: it goes to the logger and to a diagnostics journal beside
Mercury's state database, retained `DIAGNOSTIC_RETENTION_DAYS = 7`, and is never
appended to the reply.

| Change | File |
|---|---|
| `record(state_db, *, reply, recorded, selected_card, mind)` replaces the reply-side footer: it logs one line, appends one JSON entry (`loggedAt`/`mind`/`answerChars`/`recorded`/`detail`) to `<state_db dir>/diagnostics/provenance.jsonl`, prunes entries older than 7 days on each write (entries are appended in time order; a rewrite happens only when the head line has aged out), and warns-and-returns `None` if the journal cannot be written, so it never fails the turn | `mercury/provenance.py` |
| `MercuryChat.provenance_footer(reply)` → `MercuryChat.record_provenance(reply)`; `handle_mercury_event` records `host_answer` instead of appending the footer to `reply`, so the delivered message is the model content plus Mercury's own notes only | `mercury/gateway.py` |

`footer()` is kept for the internal record only (the journal entry's `detail`) and no
longer prefixes the reply. The artifact's size is measured by the acceptance turn
above: 198 characters delivered for a 31-character host answer, so ~167 characters of
provenance footer reached the operator.

### Verification

| Check | Result |
|---|---|
| `tests/test_mercury_provenance.py` | 16 passed — the journal record, an unattributable reply still recorded, the 7-day prune keeping fresher entries, a failed write not failing the turn |
| Focused suite — `test_mercury_provenance`, `test_mercury_terminal_outcome`, `tests/gateway/test_mercury_discord_entry`, `tests/gateway/test_mercury_notify_delivery`, `tests/gateway/test_mercury_busy_queue`, `tests/gateway/test_mercury_shutdown_durability`, `test_mercury_review`, `test_mercury_commands`, `test_mercury_stateless_chat`, `test_mercury_cores` | 101 passed, 0 failed |
| Gateway reply contract | `tests/gateway/test_mercury_discord_entry.py` asserts the reply equals the host answer, keeps the memory note, carries no provenance text, and that the journal was written |
| No real-home pollution before deployment | `/home/aomukai/.local/share/mercury/diagnostics` did not exist before this work |
| `ruff check --config ruff.toml` over the six changed files | clean apart from one pre-existing `unnecessary-return-none` at `tests/gateway/test_mercury_notify_delivery.py:51`, present at HEAD (commit `6c5da59da53`) and not introduced here; the repository's whole-repo lint lane is likewise red at HEAD independently (21 pre-existing errors under `tests/`) |
| Live post-deploy turn | operator Discord turn 2026-12-24 04:05:48 JST in `discord|1467485080782897328||101349242613805056` — the adapter sent a 52-character reply for a 52-character host answer, i.e. the reply is the model content alone (the pre-correction turn sent 198 characters for a 31-character answer); one new `diagnostics/provenance.jsonl` entry recorded the host core/model (`Qwen・Local`, `qwen4-35b-a3b-custom-qwen4-35b-a3b-abliterated`) internally. Operator-confirmed: the reply text "All systems nominal. What would you like to work on?" arrived with no provenance footer |
| Retention | `DIAGNOSTIC_RETENTION_DAYS = 7`; a real `record()` call against a temporary journal pruned an 8-day-old head line and kept a 1-day-old entry, appending the new `loggedAt`/`mind`/`answerChars`/`recorded`/`detail` entry |

Deployment: `mercury-gateway.service` restarted 2026-12-24 04:01:40 JST into
`/home/aomukai/mercury` (the unit's `WorkingDirectory`/`PYTHONPATH`), after the last
edit to the corrected files, so the running process imports exactly the committed tree;
`/api/status` answers 200 with `gateway_running` true, `gateway_state` running, discord
connected and `gateway_exit_reason` null. The operator's next ordinary Discord message
was the live post-deploy turn in the verification table above.

## Task 4 (A5/A6/A7, D2 lifecycle owner) — one authoritative host-owned agentic lifecycle, 2026-12-24 JST

Target: Mercury's local-task path has one lifecycle owner. A conversation's messages —
live and replayed — are routed by one dispatcher; a watcher settles only the turn it was
started for; a host that is away is waited out, not treated as failure; and a restart
resumes an accepted turn by identity rather than running it a second time. No Control Room
change was needed (the one edit under `mercury/control_room.py` is Mercury's own client
method, adding a caller-supplied timeout to `personal_ai`).

### Change (Mercury)

| Change | File |
|---|---|
| The blocking host reads are moved off the event loop: `_mind_id` is cached for `MIND_CACHE_SECONDS`, `_mind_scope` resolves it via `asyncio.to_thread`, and `start_requested_task` is now `async` — its core lookup, continuation learn, and start `request` all run through `to_thread` | `mercury/local_tasks.py` |
| A6 host outage: `_host_is_away` classifies an unreachable, timing-out, draining or 5xx host as *away* (a refusal — including 404 — is not). The watcher then backs off exponentially (`WATCH_BACKOFF_BASE_SECONDS`×2ⁿ, capped at `WATCH_BACKOFF_MAX_SECONDS`), keeps the task ACTIVE, sends one notice after `WATCH_NOTICE_AFTER` consecutive misses, and reports recovery once the host answers again | `mercury/local_tasks.py` |
| A6 reconciliation: a host that ANSWERS but has no record of the turn is checked against the host's own turn row (`_recorded_turn_status`, off-loop). A live row or a lagging read never fails the task; only `RECONCILE_MISSES_BEFORE_FAILURE` consecutive missing rows settle it as interrupted | `mercury/local_tasks.py` |
| A5 stale watchers: `_watch` binds the turn's identity `(session_id, turn_id)` on each pass and re-reads the row before applying; a superseded turn (rollover, steer, resume) makes the read stale, so a watcher can settle nothing that replaced it | `mercury/local_tasks.py` |
| A5 cancellation: `/cancel` on a task with no live session ends it at once (Mercury's own to end); a checkpointed turn clears its checkpoint and then asks the host; a live session keeps the task ACTIVE with `cancel_requested=1` until the host confirms through the watcher — never acknowledged before terminal state | `mercury/local_tasks.py` |
| A7 restart recovery: `_replay_queued_input` iterates the union of queued thread keys and `list_active` keys; a thread with an active task resumes it by identity (`MercuryTaskService.recover`), otherwise the queue is drained through the one dispatcher. `QueuedInput` rebuilds a durable row as the inbound event the dispatcher reads (text, `files_json`, durable identity). `dispatch_mercury_input` skips `_record_inflight` for it (its row already exists) and `_attachment_entries` returns its parsed files, so no second row is recorded and the parsed attachments survive | `mercury/gateway.py`, `mercury/local_tasks.py` |
| D2 one lifecycle owner: `_mercury_inbound_turn` → `dispatch_mercury_input`, the single entry for a live input and a replayed row. `_run_queued` no longer calls `MercuryChat.send` directly — it dispatches through that entry, so a queued message is routed by the same live rules and the same owner. `recover_queued` stops when a local task owns the thread, leaving the rows behind it for that task's own end-of-task drain | `mercury/gateway.py`, `mercury/local_tasks.py` |

New constants in `mercury/local_tasks.py`: `MIND_LOOKUP_TIMEOUT = 30`,
`MIND_CACHE_SECONDS = 30`, `WATCH_POLL_TIMEOUT = 30`, `WATCH_POLL_INTERVAL = 1.5`,
`WATCH_NOTICE_AFTER = 3`, `WATCH_BACKOFF_BASE_SECONDS = 2.0`,
`WATCH_BACKOFF_MAX_SECONDS = 60.0`, `RECONCILE_MISSES_BEFORE_FAILURE = 5`.

### Verification

| Check | Result |
|---|---|
| `scripts/run_tests.sh tests/test_mercury_stage_c.py tests/test_mercury_stateless_chat.py tests/gateway/test_mercury_busy_queue.py` | 3 files, 40 tests passed, 0 failed — 28 pre-existing (with the documented call-site adaptations below) plus 12 new `LifecycleRecoveryTests` |
| A5 interleaving | `test_a_watcher_of_a_superseded_turn_settles_nothing` (a successor turn replaces the row mid-watch; the stale read settles nothing and sends nothing), `test_cancel_with_a_live_session_waits_for_the_host`, `test_cancel_of_a_checkpointed_turn_clears_it_and_asks_the_host`, `test_cancel_without_a_session_ends_the_task_at_once` |
| A6 outage and reconciliation | `test_a_host_outage_keeps_the_task_running_and_is_reported_once` (503s keep the task ACTIVE, one notice), `test_a_404_with_a_live_turn_row_never_fails_the_task`, `test_a_404_with_no_turn_row_fails_only_after_the_reconcile_bound`, `test_host_is_away_is_silence_not_a_refusal` (classification: unreachable/timeout/500/draining away; 404/400/409 refusal) |
| A7 restart routing | `test_the_boot_replay_resumes_an_accepted_task_by_identity` (an accepted task is resumed by identity, not re-run), `test_an_accepted_task_owns_its_queue_and_drains_it_when_it_ends` (rows behind it stay queued for its own drain), `test_a_missing_transport_holds_every_owed_row`, `test_a_row_a_dead_process_started_is_reported_once_and_never_rerun` |
| Stateless-chat guarantees preserved | `tests/test_mercury_stateless_chat.py` (9 passed) — no cross-turn context, stable UID, active local task still owns the thread; the two routing tests now call `dispatch_mercury_input` |
| Busy-queue guarantees preserved | `tests/gateway/test_mercury_busy_queue.py` (8 passed) — queued-input ordering and single execution across boots |

Test adaptations applied (documented, not new behaviour): `FakeClient.personal_ai(timeout=None)`
and `FakeClient.turn(...)`; `RecordingChat.record_provenance` no-op; `QueueRunner(adapter, service)`
with inert review/notify stubs; `await service.start_requested_task(...)`; and the two
`gateway._mercury_inbound_turn` → `gateway.dispatch_mercury_input` call sites in
`tests/test_mercury_stateless_chat.py`.

Deployment: **deployed 2026-12-24 JST.** `mercury-tool-proxy` and `mercury-gateway`
restarted 04:35:09–04:35:10 JST into the committed tree (`code_sha` `9f2622f897` in
`gateway_state.json`), and the gateway was restarted again at 05:08:34 JST into the tree
that carries the agentic-commission fix (recorded `code_sha` `cf022d8d68c`). Live Discord
agentic acceptance: see *Operator acceptance* below.

## Agentic commission reaches the host — joint request record, 2026-12-24 JST

Defect: an operator's explicit commission to enter agentic mode — *without naming a
tool* — did not transition. On the 2026-12-24 failing operator turn the model called
`cores_list`, read the core list as if the listing were the switch, and answered from
memory; no `local_task_requests` row was written, so the host had nothing to transition
on. The switch is a recorded request, not an inference.

### Change (Mercury)

| Change | File |
|---|---|
| The model-facing surface names the mapping: `MERCURY_PROMPT` and the `request_local_task` tool description now say it "is how you enter your own agentic mode" for an unambiguous commission (switch to agentic mode, run commands or inspect the Mercury gateway/host/services, or a local maintenance task) whether or not the tool is named; `cores_list` "only lists Control Room cards and switches nothing"; and "an explicit, unambiguous commission is authorization, and discussion alone is not" | `mercury/tool_surface.py` |
| `LocalStore.record_request` forms one joint origin+intent record: `origin_question` (host-supplied, the operator's own trailing text) and `objective` (the model's stated intent) are required; a scope or completion criterion the model omitted defaults to the operator's own commissioned text — nothing invented, nothing lost | `mercury/local_tasks.py` |
| `cores_list()` returns a `note` on the core summary stating that listing is not the switch and to call `request_local_task` when the operator has commissioned agentic work | `mercury/proxy.py` |

### Verification

| Check | Result |
|---|---|
| `tests/test_mercury_proxy.py` | 22 passed (from 20) |
| `tests/test_mercury_stage_c.py` | 23 passed |
| `tests/test_mercury_stateless_chat.py` | 9 passed, 3 subtests passed |
| `tests/gateway/test_mercury_busy_queue.py` | 8 passed |
| `tests/test_mercury_continuation.py` | 19 passed |
| `tests/test_mercury_skills.py` | 8 passed |
| `tests/test_mercury_decisions.py` | 34 passed, 2 subtests passed |
| `tests/test_mercury_dispatches.py`, `test_mercury_cores.py`, `test_mercury_control_room.py`, `test_mercury_proxy_identity.py` | 137 passed, 26 subtests passed |
| `tests/test_mercury_notifications.py`, `test_mercury_lifecycle.py`, `test_mercury_review.py`, `test_mercury_commands.py`, `test_mercury_steering.py`, `test_mercury_terminal_outcome.py`, `test_mercury_storage.py` | 138 passed, 4 subtests passed |
| Pin check (old logic) | with the pre-fix `record_request` monkeypatched in, `proxy._run_internal_tool("request_local_task", {objective, _origin_question})` returns `{"error": "ValueError: Local task request needs objective, agreed scope, completion criteria and the originating question."}` — the new end-to-end test fails on the old code, so it pins the fix |

New regressions in `tests/test_mercury_proxy.py::LocalTaskCommissionTest`: the failing
operator turn replayed through the proxy stack records a pending request whose
`origin_question`, `objective` and the omitted `agreed_scope`/`completion_criteria` are
the operator's own commission; and the model-facing surface (prompt, tool description,
`cores_list` note) teaches the mapping while keeping the guards.

Deployed: the gateway restarted 2026-12-24 05:08:34 JST into this tree (`gateway_state.json`
`code_sha` `cf022d8d68c`); the two commits above it (`61e9f7431a6`, `c229ca2b0c6`) are
documentation only, so the running code is this fix. Live Discord agentic acceptance: the
operator's Vesta turn below. Published to `origin/main` 2026-12-24 JST.

## Operator acceptance — Vesta's own native agentic turn, 2026-12-24 JST

The operator accepted the deployed Task 4 tree and the agentic-commission fix on the live
system: Vesta, driven through Discord, ran her own native agentic execution and correctly
reported Mercury's gateway PID, the systemd **user**-service status and the Git revision,
then returned to conversational mode on its own.

| Item | Value |
|---|---|
| Gateway | `mercury-gateway.service`, MainPID **1427381**, started 2026-12-24 05:08:34 JST; `gateway_state.json` `code_sha` `cf022d8d68c` |
| Tool proxy | `mercury-tool-proxy.service`, MainPID 1427350, started 2026-12-24 05:08:33 JST |
| Vesta's host | `mercury-mycelium.service`, MainPID 1442306, started 2026-12-24 05:51:24 JST — `/home/aomukai/Control-Room-stable/personal/host.py` at Control-Room-stable `f7528a20de`, whose native launch carries the account's session runtime (`XDG_RUNTIME_DIR` and the session bus), so `systemctl --user` answers from the agent |
| Return to conversational mode | recorded by the operator — the task settled and the mind answered normally afterwards |

## Vesta's workshop note — read from her own Control Room, 2026-12-24 JST

Control Room owns the workshop location, so Mercury keeps no second configuration:
`mercury/workshop.py` reads `GET /api/workshop` from Mercury's **personal** Control Room
(`MERCURY_PERSONAL_ROOT` / `MERCURY_PERSONAL_PORT`, default
`~/.local/share/mercury/mycelium` and port 8877 — the host whose active mind is Vesta,
running Control-Room-stable's `host.py`). The cached answer (300 s) is appended to the
turn's system prompt beside `MERCURY_PROMPT` in `mercury/proxy.py::_chat_turn`: the
first system message gains it, and a turn with no system message gets a new one
carrying both.

Every failure is a silent absence — a host too old to have the route (404), an
unreachable or misconfigured host, an unreadable body, a non-v1 or incomplete payload —
because the note is housekeeping guidance, not an execution contract: a turn must not
break because a scratch directory could not be named. The client validates only the
payload's shape (version 1, a non-empty `workshop` and `mind.name`, a non-empty
`instruction`) and deliberately does **not** cross-check the instruction text against the
path, so Control Room's wording stays Control Room's alone.

No `TMPDIR` relocation: the sandbox sets its `TMPDIR` inside itself
(`personal/agent_sandbox.py`), so pointing it at a workshop would break sandboxed turns;
the bootstrap note is the only channel. See `STATUS.md` → *Per-mind workshop directories*
in Control Room.

**Verified (2026-12-24), in this checkout:**
- `scripts/run_tests.sh tests/test_mercury_workshop.py -q` → **9 passed** (strict v1
  payload; absent route; malformed bodies; a misconfigured binding; a closed port; the
  one-read-then-held cache; and the note reaching both `_chat_turn` composition
  branches beside `MERCURY_PROMPT`).

Committed locally; **not deployed**. Vesta's host still runs the pre-route `host.py`, so
`/api/workshop` answers 404 and the note is absent until that host (and Mercury's
gateway, for `proxy.py`) restarts in an authorized window.

## Limits

A1/A2 do not repair A3–A8, S1–S5 or D1–D2. A3's cutover is deployed and
operator-accepted 2026-12-24 JST; the synthetic ACP-launch leg of its acceptance
remains outstanding. A4's live-host parts remain partly open — the host is repointed, but
`/api/storage/summary` is still refused by host policy; see [TODO.md](TODO.md). Task 4
closes A5, A6 and A7 against the local-task path and makes one dispatcher the single
lifecycle owner for live and replayed input (the routing half of D2); D2's end-to-end
acceptance sweep — rollover → checkpoint → steer or cancel → chat, delegation completion,
and command coverage — remains open, as does S1–S5. Task 4 is **deployed** (2026-12-24
JST) and operator-accepted by Vesta's own native agentic turn. The audit report
(`MERCURY-AUDIT.md`) is not tracked in this repository; its A1/A2 repairs are
recorded in [docs/mercury/STAGE-C.md](docs/mercury/STAGE-C.md).
