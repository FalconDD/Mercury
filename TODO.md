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

- [ ] **A5 · Cancellation and stale watchers.** The defect lived in the deleted
      `mercury/conversation.py` (Task 3): `/cancel` was acknowledged before the host
      confirmed terminal state, and its `poll_once` updated by thread alone, so an old poll
      could settle a newer turn. That engine and its
      `tests/test_mercury_conversation.py:test_cancel_ends_the_recorded_turn` are gone. The
      surviving local-task path keeps cancellation pending until the host confirms it
      (`MercuryTaskService.cancel` sets `cancel_requested=1` and finalises through the
      watcher), so re-verify A5 against `mercury/local_tasks.py` and close it if it holds.
      *Accept:* deterministic interleaving of cancel, successor start, a delayed settlement
      and new input on the local-task path.
- [ ] **A6 · Host-outage handling.** `ControlRoomClient` still carries a synchronous 420 s
      timeout (`mercury/control_room.py`), the local-task watcher still retries on a
      one-second `asyncio.sleep` (`mercury/local_tasks.py`), and a local task can return to
      chat while host work continues. (The "missing turns and incomplete chains" clause was
      the deleted `mercury/conversation.py`; Task 3.) Move host I/O off the loop with
      bounded timeouts, distinguish unavailable/missing/terminal states, back off, and
      reconcile before finalizing.
      *Accept:* slow host, temporary refusal, persistent missing turn and eventual recovery
      with a responsive second channel.
- [ ] **A7 · Restart recovery routing.** `gateway.py:_replay_queued_input` retries only
      unresolved local queue adapters (the `conversation.py:recover` it used to call is gone
      with the engine, Task 3), `local_tasks.py:recover_queued/_run_queued` invokes
      `MercuryChat.send` directly, and `_drain_queue_when_idle` skips a thread whose local
      task is active. Route unstarted inputs through the dispatcher with their existing
      claim IDs and resume accepted turns by identity only.
      *Accept:* late adapter connection, mixed queues and a restart during an owed reply,
      asserting ordering and one execution.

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
- [ ] **D2 · One lifecycle owner.** The local-task handoff in
      `gateway.py:handle_mercury_event` and `_chat_command`/`_local_task_command` disagree
      about the active session and command coverage (`/skill` routed to the older handler;
      the conversation watcher and the native conversation it owned are gone with the
      engine, Task 3). Route status, steering, decisions, Ripcord, cancellation, skill
      invocation and recovery to the owning session.
      *Accept:* chat → accepted agent task → rollover → checkpoint → steer or cancel →
      chat, plus delegation completion and a refusal that stays in chat, asserting core and
      identity at each step.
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
- [ ] Restart twice and confirm a queued input executes exactly once across both boots.
- [ ] After authorization: one controlled live check of Discord delivery with a synthetic
      send — transport down leaves the reply owed, transport back delivers the STORED reply;
      confirm inference does not re-run. Never replay an existing task or private
      conversation as a test.

## Not in scope

- A3–A8, S1–S5 and D1–D2 are outside the A1/A2 repair and remain open above.
- Control Room's own STATUS/TODO belong to that repository; this file is Mercury's.
