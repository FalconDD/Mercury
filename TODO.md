# Mercury TODO

Open work for this repository (`aomukai/Mercury`), in priority order. Items are the
defects and gaps of the 23 December implementation and integration audit
(`MERCURY-AUDIT.md`, not tracked in this repository) with the audit's own acceptance
checks. Completed work is in
[STATUS.md](STATUS.md), not here.

Upstream removed its root `TODO.md` in `74fe1e22542` ("all items tracked as issues").
That convention governs upstream Hermes issues; this file is Mercury's own deployment and
audit-driven work list and is independent of Control Room's TODO.

## P0 — open defects after the Vesta cutover

- [ ] **A3 · Reproducible Vesta host.** `mercury-mycelium.service` **ran** the
      development `personal/host.py` (divergent tree) and real
      launch/memory-inspection failures followed from that. It now runs the accepted
      stable host, after comparing catalog/schema compatibility and the A4 contracts.
      *Accept:* one identifiable deployed revision; loaded paths, version evidence and
      storage mapping recorded; synthetic ACP launch and recall inspection succeed on the
      accepted host. Preserve Vesta's identity, data root, registry, pairing and
      authoritative root. Never downgrade the live catalog or repoint the worker workspace
      at the stable source tree.
      *Cutover deployed 2026-12-24 JST:* the unit now runs
      `/home/aomukai/Control-Room-stable/personal/host.py`; the gateway carries
      `MERCURY_CONTROL_ROOM_ROOT`; backups, the rendered unit and the six live
      checks (hosts, `/cores` installation, Vesta identity, recall plus a labelled
      capture `93497b1f…`, consent code absent, Ninereeds untouched) are in
      [STATUS.md](STATUS.md). *Still open:* the synthetic ACP launch (it starts a
      native turn). *Operator-accepted 2026-12-24 JST* as Task 2.
- [ ] **A4 · Release/storage contract compatibility.** HEAD's `storage.py` requires
      `MERCURY_STORAGE_ROOT`/`MERCURY_STORAGE_PORT` and `/api/version`, which stable's host
      does not serve; `cores.py:card_snapshot` adds a sixth (effort) digest field stable
      projects as null. Target Vesta's own host for its storage projection, keep
      unsupported release controls unavailable, and refuse unsupported explicit effort
      before selection.
      *Accept:* stable-shaped and newer fixtures, wrong-mind rejection, missing capability,
      default-effort digest agreement, explicit-effort refusal. Never substitute the
      worker's storage status.
      *Contracts done:* `optional_version()` (404 only), the summary's own version field
      when `/api/version` is absent, and pre-selection refusal of explicit effort without
      `effort.policy` — verified against fakes; the live host still refuses
      `/api/storage/summary` by host policy. The shared external-model consent is
      **superseded** (2026-12-24): Control Room replaces its blocking memory-access gate
      with a non-blocking informational notice, so there is no consent artifact to
      consume and no attribution work to do — the constant `openai-compatible`
      destination key and the missing core card id in the signed identity are dropped for
      consent, and the Mercury-side `worker_memory_read` gate is retired (nothing to
      consult). A notice is not consent. The patch is implemented, accepted and deployed
      at Control-Room-stable `e9ed537` (what the `control-room` service runs), with the
      store and route names kept and the existing rows left in place (an `allow` row now
      reads as "do not remind me"; a `deny` row behaves like no row):
      `docs/mercury/CONTROL-ROOM-MEMORY-NOTICE.md`; see `docs/mercury/CUTOVER.md` §12.
      The Vesta host is repointed as of 2026-12-24, but `/api/storage/summary` is
      still refused by host policy, so the storage projection remains open under
      **A4 settings projection** below.
- [ ] **S1 · Proxy trust boundary.** Signed claims are checked, but legacy no-claim
      requests enter an unscoped path on a loopback listener. Confirm the intended caller
      inventory and require authenticated authority for privileged operations while
      preserving legitimate auxiliary completions. Resolve before widening access.
      Known caller-inventory gap (2026-12-24): the signed version 3 identity names no core
      card, so a privileged operation whose authority depends on the card (per-card
      dispatch rows) cannot be scoped even on a verified request; also Mercury cards are
      personal loopback cards today, which sign no identity at all. (Re-scoped: the card
      id was also wanted for memory-access consent, which is dropped — Control Room
      replaces the gate with a notice; the card-identity gap stays open only for
      per-card authority.)
      *Accept:* admission policy exercised with synthetic requests in isolation. No live
      security probing.

## P1 — settlement, outages, recovery

- [x] **A5 · Cancellation and stale watchers — done (Task 4).** The deleted
      `mercury/conversation.py` engine (Task 3) acknowledged `/cancel` before the host
      confirmed terminal state and polled by thread alone. The local-task path now keeps
      cancellation pending until the host confirms it and binds every watcher read to the
      turn's identity: `_watch` records `(session_id, turn_id)` per pass and re-reads the
      row before applying, so a superseded turn (rollover, steer, resume) settles nothing.
      `/cancel` with no live session ends the task at once, a checkpointed turn clears its
      checkpoint then asks the host, and a live session stays ACTIVE with `cancel_requested=1`
      until the watcher sees terminal state. *Accept:* covered by
      `tests/test_mercury_stage_c.py` (`test_a_watcher_of_a_superseded_turn_settles_nothing`,
      `test_cancel_with_a_live_session_waits_for_the_host`,
      `test_cancel_of_a_checkpointed_turn_clears_it_and_asks_the_host`,
      `test_cancel_without_a_session_ends_the_task_at_once`); see [STATUS.md](STATUS.md).
- [x] **A6 · Host-outage handling — done (Task 4).** Host I/O is off the loop with bounded
      timeouts: `_mind_scope` resolves the mind via `asyncio.to_thread` (cached
      `MIND_CACHE_SECONDS`), the watcher's events read carries `WATCH_POLL_TIMEOUT`, and
      `start_requested_task` is `async`, its core lookup, continuation learn and start
      request all through `to_thread`. `_host_is_away` separates an away host
      (unreachable/timeout/draining/5xx) from a refusal; the watcher backs off exponentially
      (capped at `WATCH_BACKOFF_MAX_SECONDS`), keeps the task ACTIVE, notices once after
      `WATCH_NOTICE_AFTER` misses and reports recovery. A host that answers but has no turn
      row is reconciled against `_recorded_turn_status` and settled only after
      `RECONCILE_MISSES_BEFORE_FAILURE` consecutive missing rows. *Accept:* covered by
      `test_a_host_outage_keeps_the_task_running_and_is_reported_once`,
      `test_a_404_with_a_live_turn_row_never_fails_the_task`,
      `test_a_404_with_no_turn_row_fails_only_after_the_reconcile_bound`,
      `test_host_is_away_is_silence_not_a_refusal`; see [STATUS.md](STATUS.md).
- [x] **A7 · Restart recovery routing — done (Task 4).** `_replay_queued_input` now iterates
      the union of queued thread keys and `list_active` keys: a thread with an active task is
      resumed by identity (`MercuryTaskService.recover`), otherwise the queue is drained
      through the one dispatcher. `_run_queued` no longer calls `MercuryChat.send` directly —
      a `QueuedInput` rebuilds the durable row (text, parsed `files_json`, durable identity)
      and dispatches through `dispatch_mercury_input`, so a queued message is routed by the
      same live rules and records no second in-flight row. `recover_queued` stops when a
      local task owns the thread, leaving the rows behind it for its own end-of-task drain.
      *Accept:* covered by `test_the_boot_replay_resumes_an_accepted_task_by_identity`,
      `test_an_accepted_task_owns_its_queue_and_drains_it_when_it_ends`,
      `test_a_missing_transport_holds_every_owed_row`,
      `test_a_row_a_dead_process_started_is_reported_once_and_never_rerun`, and the preserved
      `tests/gateway/test_mercury_busy_queue.py`; see [STATUS.md](STATUS.md).

## P1 — mode contract and integration

- [x] **D1 · Per-turn context — done (Task 3).** Ordinary chat now runs on Control Room's
      simple-chat path: a fresh execution context per turn, a bounded per-input recall
      (`worker_memory` caps the host page to the caller's `limit`; `proxy.worker_memory_read`
      clamps 1..12 and returns `{"error": …}` for an unavailable search against a `count: 0`
      for zero hits), capture preserved and routing identity unchanged; persistent context
      stays for agentic work. The Mercury-side engine that reused `conversationId`,
      requested rollover and resurfaced prior recall ids is deleted, not switchable.
      *Accept:* covered by `tests/test_mercury_stateless_chat.py` (no cross-turn context,
      stable UID, a changed preference changes nothing, an active local task still owns the
      thread) and the focused suites; switching to `MercuryChat.send` alone was not
      sufficient — the competing engine is gone.
      *Outstanding issue (2026-12-24, operator Discord test).* A thread whose stored
      conversation predates a change to its card's memory-access decision fails every turn
      with `Start a new conversation after changing identity, model settings or memory
      access.` (the reply the gateway sent, 82 characters; thread
      `discord|1467485080782897328||101349242613805056`). The thread's `conversation_turns`
      core (`bfd9a5b7…`, DS 4.1Flash) differs from the conversation-scope selection
      (`cd557711…`, Qwen·Local), so the turn resumes stored conversation `80fcf818…`; that
      conversation's stored route (`273931092761d155`, identity only) no longer equals the
      current route (`5eb1c3b1955f43d8`, identity plus memory) now that `core_memory_access`
      allows `cd557711… → cli:omp-card-0bb43c371a41829b7b3e25ef:2f85cfabc4aa1331d806d472`.
      Control Room raises before the turn starts (`personal/native_runtime.py:1218`), so no
      inference and no capture runs. Same-card conversations created after the grant store
      the new route and still start, and the memory element in the route key predates all of
      them (`git log -S memoryDestination` → only `c3dfa97`, 2026-12-06): stored state, not a
      code regression. A fresh execution context per chat input (this task, now done) means
      the stale conversation is never resumed, so the thread starts working again (confirmed
      on the operator's ordinary turn 2026-12-24 03:50 JST: a normal 31-character answer, no
      refusal); an
      explicit rebind or reset of the affected thread remains the operator's decision if a
      native (agentic) turn is wanted on it. Full evidence and cause are in
      [STATUS.md](STATUS.md).
- [ ] **D2 · One lifecycle owner — routing half done (Task 4); acceptance sweep open.** The
      single dispatcher is in place: `gateway.py:dispatch_mercury_input` decides the mode for
      every input — live (`handle_mercury_inbound`) and replayed
      (`MercuryTaskService._run_queued`) alike — and routes a message to the owning session's
      commands (`_local_task_command` while a task is active, `_chat_command` otherwise), so a
      queued message can never take a second, divergent path. Recovery assigns the owner by
      identity (`_replay_queued_input` → `recover`), and `recover_queued` leaves the rows
      behind an active task to that task's own drain. *Remaining:* the end-to-end acceptance
      sweep — chat → accepted agent task → rollover → checkpoint → steer or cancel → chat,
      plus delegation completion and a refusal that stays in chat, asserting core and identity
      at each step. See [STATUS.md](STATUS.md).
- [ ] **A4 settings projection.** Restore honest storage visibility once the contract
      comparison above is done (`/api/storage/summary` is still refused by host policy).
      *Accept:* stable-shaped and newer fixtures project the host's real storage status;
      never substitute the worker's storage status.
- [x] **A8 · Attachments — done (Task 3).** Ordinary chat forwards the message's attachments
      through the selected host contract: `MercuryChat.send` passes `files` to the host
      simple-chat with `remember=True` under the stable UID, and the host reports a withheld
      image as `attachmentNotice`. The deleted `gateway.py:_conversation_turn` passed text
      and message ID only. *Accept:* attachments forwarded per turn, covered by
      `tests/test_mercury_stateless_chat.py`; the host's own attachment handling covers the
      file-only and withheld-image cases, and a live oversize/queued-replay check is the
      operator's.
- [ ] **S2 · Stale dispatch status.** `proxy.py:_refresh_ide_dispatch/dispatch_status_text`
      reads recent registry records; one checkpointed running dispatch had no terminal
      observation. Show unknown/stale contact when warranted and reconcile by the original
      dispatch and successor IDs.
      *Accept:* compare current read-only registry metadata with host terminal evidence
      after approval. Never redispatch to check.
- [ ] **S4 · Capture failures after an answer.** The chat path surfaces only an empty answer
      or a `memoryWarning` (`terminal_outcome.for_chat`; `for_turn` is gone with the engine,
      Task 3), while the host exposes asynchronous `memoryProcessing`. Surface confirmed
      capture/processing failures separately from pending work.
      *Accept:* answer plus failed capture, delayed processing failure, successful capture;
      check whether an existing notification already covers each case.
- [ ] **S5 · Reply destination metadata.** `local_tasks.py:_send` passes only
      `metadata={'notify': True}` and omits thread metadata although the Discord adapter
      honors metadata first. (The `conversation.py:_send` half is gone with the engine,
      Task 3.)
      *Accept:* DM, channel, forum thread and reconstructed restart sources with adapter
      fixtures.
- [ ] **S3 · Retained state (measure first).** Abandoned receipts (the proxy's
      continuation/dispatch rows and the notifier's acceptance rows). The deleted
      `mercury/conversation.py`'s turn-cache TTL and per-thread launch lock are gone with the
      engine (Task 3). Bound or expire abandoned entries without evicting in-flight work,
      only if measurement shows retention.
      *Accept:* retained counts after synthetic abandoned calls and thread churn.

## Deployment tasks (authorized windows only)

- [x] **Task 1 (A1/A2) accepted and deployed** 2026-12-24 JST — the authorized restart
      deployed the repair; the operator Discord test showed exactly one processed row
      (`local_task_queue id=84`) and exactly one send, and the reply's pre-existing
      conversation-error text is recorded under D1 above. Status, evidence and cause:
      [STATUS.md](STATUS.md).
- [x] Back up `mercury.sqlite3` with its `-wal` and `-shm` before the next gateway restart
      (done 2026-12-24 in the authorized restart window:
      `/home/aomukai/.local/share/mercury/backups/pre-a1a2-deploy-20261224-012132`).
- [x] After the first post-repair gateway start: confirm `local_task_queue` has no
      `processed=1` row with a non-terminal status (done; the live `id=1` synthetic row was
      reconciled to `processed=1, status='done'`, and the 83 rows kept `max(id)=83` with
      nothing replayed).
- [x] **Task 2 (A3/A4) deployed** 2026-12-24 JST — unit rendered for
      `/home/aomukai/Control-Room-stable`, gateway bound via
      `MERCURY_CONTROL_ROOM_ROOT`, backups at
      `/home/aomukai/.local/share/mercury/backups/pre-task2-deploy-20261224-025818`,
      six live checks passed. Not pushed. Operator-accepted 2026-12-24 JST. Evidence:
      [STATUS.md](STATUS.md).
- [x] **Task 3 (D1/A8) deployed and operator-accepted** 2026-12-24 JST — ordinary chat is
      stateless and the native-continuation engine is deleted. The `90-conversation-runtime.conf`
      line is inert and the old D1 thread needed no reset. Backups at
      `/home/aomukai/.local/share/mercury/backups/pre-task3-deploy-20261224-033033`; gateway
      restarted 03:30:42 JST into `/home/aomukai/mercury`; `mercury/conversation.py` absent
      (`import mercury.conversation` raises `ModuleNotFoundError`); proxy health ok;
      `tests/test_mercury_stateless_chat.py` 9 passed in the deployed tree; the operator's
      ordinary Discord turn answered normally with no stale-conversation refusal. Not pushed.
      Evidence: [STATUS.md](STATUS.md).
- [x] **Presentation correction deployed** 2026-12-24 JST — the host-recorded provenance
      suffix no longer reaches the operator's reply; it is kept internally (the logger and a
      7-day `diagnostics/provenance.jsonl` journal beside the state database). Gateway
      restarted 04:01:40 JST into the committed tree; the focused suite passed 101 tests; the
      operator's ordinary Discord turn delivered a 52-character reply for a 52-character
      host answer (pre-correction: 198 for 31), with no provenance footer, and wrote one
      journal entry. Not pushed. Evidence: [STATUS.md](STATUS.md).
- [x] **Task 4 (A5/A6/A7, D2 routing) deployed** 2026-12-24 JST — the authorized window ran
      the wider 28-file Mercury regression first: 486 passed, 3 failed, all three the same
      fixture drift (`_mind` now passes `MIND_LOOKUP_TIMEOUT` to
      `ControlRoomClient.personal_ai`, which the fakes mirroring that client did not accept).
      The fakes were taught the parameter, the four affected files re-ran green (100 passed),
      and that fix is committed as `9f2622f897` on top of `604b952575`. `mercury.sqlite3` with
      its `-wal`/`-shm` was backed up beforehand (`backups/pre-task4-deploy-20261224T043130+0900`).
      `mercury-tool-proxy` and `mercury-gateway` restarted 04:35:09–04:35:10 JST into the
      committed tree (`code_sha` 9f2622f897 recorded in `gateway_state.json`);
      `mercury-mycelium` (the Vesta host, which runs the Control Room checkout) was left
      untouched. Both restarted listeners answer, Discord is connected, the gateway reports
      `gateway_running` true with `gateway_state` running and `gateway_busy` false, the
      `config.json` identity and mind ids are unchanged, and the state database is
      `quick_check` ok. Ordinary chat, agentic dispatch/completion/cancellation and a
      restart with a queued input still need the operator; D2's acceptance sweep stays open.
      Not pushed. Evidence: [STATUS.md](STATUS.md).
- [x] **Operator acceptance — Vesta's own native agentic turn** 2026-12-24 JST — the
      operator accepted the deployed Task 4 tree and the agentic-commission fix by driving
      Vesta through Discord: she ran her own native agentic execution and correctly reported
      Mercury's gateway PID, the systemd user-service status and the Git revision, then
      returned to conversational mode on her own. Gateway MainPID 1427381 (started 05:08:34
      JST, `code_sha` `cf022d8d68c`); Vesta's host MainPID 1442306 (05:51:24 JST) running
      Control-Room-stable `f7528a20de`. Published to `origin/main` 2026-12-24 JST. Evidence:
      [STATUS.md](STATUS.md).
- [ ] **Vesta's workshop note deployed.** `mercury/workshop.py` and the `_chat_turn`
      composition are committed locally (`scripts/run_tests.sh
      tests/test_mercury_workshop.py -q` → 9 passed), reading `GET /api/workshop` from
      Mercury's personal Control Room. Deployment needs Control Room's route to exist
      first, so it is a paired restart: Vesta's host (`mercury-mycelium`, which runs
      Control-Room-stable's `host.py`) serves the route, and `mercury-gateway` carries
      the composition. No `TMPDIR` relocation (the sandbox's own `TMPDIR` stays put).
      Evidence: [STATUS.md](STATUS.md).
- [ ] Restart twice and confirm a queued input executes exactly once across both boots.
- [ ] After authorization: one controlled live check of Discord delivery with a synthetic
      send — transport down leaves the reply owed, transport back delivers the STORED reply;
      confirm inference does not re-run. Never replay an existing task or private
      conversation as a test.

## Not in scope

- A3's synthetic ACP-launch leg, A4's storage projection, S1–S5 and D2's acceptance sweep
  remain open above; A5, A6, A7 and D2's routing half are closed by Task 4, D1 by Task 3,
  and A8 by Task 3.
- Control Room's own STATUS/TODO belong to that repository; this file is Mercury's.
