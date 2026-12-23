# Mercury implementation and integration audit

23 December 2026 · Local inspection around 23:30 JST · Private owner report

## 1. Executive summary

Mercury has working infrastructure and evidence of past use. **I would hold a routine redeployment until the queue migration and delivery defects are addressed and Vesta’s host compatibility is established.** A processed input can become eligible to run again. A failed Discord reply can be recorded as delivered. A restart can also send pending work through a different execution path.

The shared pool is already substantially integrated. The main operational dependency is Vesta’s separate Control-Room host, which executes a modified development tree. The clean stable host serves the shared registry and worker. Neither the presence of a Vesta data directory nor a successful process start alone would establish correct storage routing. The catalog and configured identity also agree with the intended root. I found no evidence of a misplaced authoritative store or confirmed memory loss.

The enabled chat path starts persistent, tool-capable conversation turns. It does not implement the requested stateless chat contract. The separate local-task runner contains much of the requested agent functionality, but ordinary conversation turns bypass its entry point. Turning off the runtime flag would change several behaviors at once and would not establish the requested mode contract.

### Evidence baseline

| Component | Revision or observed runtime |
|---|---|
| Mercury | `~/mercury` main `08de4699e0d82133c5a54e53ff50a62b1a00ae8c`, 11 ahead of local origin/main. Tracked tree clean. Untracked `.control-room/` present before audit. |
| Accepted Control-Room | `~/Control-Room-stable` stable `985aae6b0d64a102338668e2d036c7af83005ee1`, clean. Only STATUS and TODO differ from code tip `71993daead91bda5f353c7b6aac895e8f3f74cf1`. |
| Development Control-Room | `~/Control-Room` main `fc6409832afca5c122243030bf03de59f9b3ad60`, eight behind local origin/main, 94 status entries including staged and unstaged edits. HEAD alone cannot identify this build. |
| Mycelium source | `~/Ninereeds/Mycelium` in repository at `d4db0cae66642ba03bdad05beebd328117a87909`. Scoped status showed an edited AGENTS.md and a deleted screenshot. Both hosts specify this source. |

All four user units were enabled and active, with zero systemd restarts reported for the current activations. Times below are JST. Evidence came from loaded unit properties, process executable, working directory, selected arguments and environment, and loopback listeners.

| User unit | PID / start | Actual configuration |
|---|---|---|
| control-room | 1317738 / Dec 23 23:27 | Stable `personal/host.py`, 8765, data under `~/.local/share/control-room/personal`, root `/mnt/data/mycelium/ninereeds`. Explicit workspace still points at `~/Control-Room`. |
| mercury-mycelium | 1240662 / Dec 23 17:16 | Development `personal/host.py`, 8877, Mycelium virtualenv, data under `~/.local/share/mercury/mycelium`, root `/mnt/data/mycelium/vesta`, trusted registry file `~/.config/control-room/core-registries.json`. |
| mercury-tool-proxy | 1650 / Dec 20 17:20 | Mycelium virtualenv, `-m mercury.proxy` from Mercury, 8878, service override present. |
| mercury-gateway | 65873 / Dec 20 22:50 | Isolated Python 3.14, Mercury checkout, dedicated `~/.local/share/mercury/hermes-home` and tools runtime. Chat enabled. `90-conversation-runtime.conf` enables conversation runtime. Restart always, other three on failure. |

**Limits.** Read source, history, tests, unit and process metadata, selected log patterns and aggregate SQLite metadata. SQLite observations use immutable main-file reads to avoid touching live sidecars. Mercury had a nonempty WAL, so counts and ages describe checkpointed evidence and may lag. No memory records were read for the report. No API calls, model requests, Discord sends, test runs, service changes, checkouts or recovery operations. No live build attestation. Findings below distinguish code behavior from incidents. Paths are Mercury-relative unless marked stable, development or systemd. Suggested checks are future repair acceptance tests using synthetic inputs, never instructions to replay real work.

## 2. Implemented and apparently functional

- **Gateway isolation.** `gateway/run_inbound.py:_handle_message` routes Mercury before native session setup, compression and agent prompt construction. The dedicated config disables memory, user profiles and curator, with no memory provider. Its memories directory was empty. No conflicting native memory injection was established for ordinary inbound turns. This does not qualify every inherited bridge or background path.
- **Core pool.** `mercury/cores.py:CoreDirectory.resolve_selected` rereads cards, checks eligibility, archive state, registry and digest, and checks personal execution support. The configured registry maps main to 8765 with four endpoint mappings. Local selection records for conversation and local both reference main with digests and no explicit effort. Worker resolves on its own host. A snapshot is useful execution evidence, not itself a redundant editable model catalog.
- **Identity and storage.** `mercury/identity.py:verify`, `proxy.py:verify_identity_request/_upstream` and stable `personal/identity_bridge.py` support destination-bound routing. The configured mind matched a manifest-layout catalog row. The recorded storage root equals `/mnt/data/mycelium/vesta` and the corresponding store file exists. `personal/memories.py:Library.__init__/_registered_path/state_path` gives the stored root precedence and keeps installation state separately. Similar filenames under the data root are insufficient evidence of duplicate live memory. Stable `personal/conversations.py:Conversations.finish_native/process/read` implements capture, deferred processing and outcome reporting. Successful end-to-end recall, writes and restoration remain unverified.
- **Agent capabilities.** `conversation.py:_read_chain/command` follows successors and supports steering, approvals and checkpoint answers. `local_tasks.py:MercuryTaskService` adds task-specific steering, Ripcord and completion. `proxy.py:_refresh_chain/lantern_steer` and `notify.py:MercuryNotifier.reconcile` track delegated work. Checkpointed history showed 64 completed dispatches of 74 and 11 local tasks returned to CHAT. These counts do not establish correct delivery or current availability.
- **Skills.** `mercury/skills.py:SkillLibrary` supports creation, edits, evidence, revision history and rollback. Proxy tools and explicit invocation exist independently of Hermes memory. Automatic learning on every active path was not demonstrated.
- **Tests.** Inspected the 25-file `tests/test_mercury_*.py` inventory and relevant contracts, particularly conversation, Stage C, identity, storage, core selection and terminal outcomes. Stable has native conversation, continuation and decision tests. Some tests deliberately encode behavior now at odds with the brief. No pass rate is claimed.

## 3. Confirmed defects and integration problems

### A1 · P0 · Processed input can be claimed again

**Evidence.** `mercury/local_tasks.py:LocalStore.__init__` lines 143–148 adds status defaulting to queued without backfilling processed rows. `queued_thread_keys/queue_count` use processed, while `queued_head/claim_queued` lines 307–343 use status alone. The checkpoint contains one Dec 17 row with processed=1 and status queued. Commit `04e3f5eba58` intended to preserve unstarted messages across restart.

**Impact.** A later drain for that thread can execute an already processed instruction, including side effects. The mismatch is observed. Duplicate execution is unproven.

**Minimal correction and check.** Exclude processed rows from every claim and head query, reconcile existing inconsistent rows conservatively without replay, and backfill during upgrade. Test an old database with one processed and one pending row on the same thread through two recoveries and an idle drain. Only the pending row may execute once.

### A2 · P0 · Discord failure can become permanent success

**Evidence.** `mercury/conversation.py:ConversationStore.claim_delivery` and `ConversationService.poll_once/_send` lines 322–339 and 832–900 mark done and delivered before sending. A nonthrowing failure returns true from the wrapper. An exception leaves the claim settled. `plugins/platforms/discord/adapter.py:send` lines 2562–2580 explicitly returns a failed, retryable SendResult on disconnection. `local_tasks.py:_send/_finalize/_run_queued` also ignore receipts. `notify.py:deliver_notice` already checks them.

**Impact.** The answer or checkpoint can disappear while recovery sees success. Claim-before-send deliberately avoids duplicates, but a definite rejection is distinguishable from an uncertain send.

**Minimal correction and check.** Separate pending delivery from acknowledged delivery. Check receipts everywhere, retain known failures for bounded retry, and reconcile ambiguous sends against existing delivery evidence before resending. Test disconnected, rejected, successful, exception and crash-after-send cases. Confirm inference never reruns to redeliver text.

### A3 · P0 · Vesta depends on the divergent host and deployment versions differ

**Evidence.** `~/.config/systemd/user/mercury-mycelium.service` runs development `personal/host.py:main`. The prior host PID logged `acp_runtime._launch` missing hermes_store on Dec 22 00:28 and `memories.inspect → dream_recall.verified_message` missing Library.state_path twice Dec 23 16:57. Both preceded the current activation. Stable has the import and module together. Current development removed that import and now defines state_path. Gateway and proxy started before Mercury’s Dec 22 `08de4699e0d` client changes. The checked-in `deploy/mercury-gateway.service` alone omits the live runtime flag.

**Impact.** Real historical launch and memory-inspection failures, and no reproducible single deployed revision. Current recurrence is unproven. Stable’s workspace argument is a separate work target, not evidence it imports development code.

**Minimal correction and check.** Compare existing catalog/schema compatibility and the contracts in A4 before pointing Vesta at the accepted host. Preserve its identity, data root, registry, pairing and authoritative root. Record the intended runtime switch with deployment configuration. At an approved deployment verify loaded paths, version evidence, storage mapping, synthetic ACP launch and recall inspection. Never blindly downgrade the live catalog or change the worker workspace to the stable source tree.

### A4 · P1 · Release and storage clients exceed stable’s contract

**Evidence.** `mercury/storage.py:_connection/_require_capability/storage_status` requires MERCURY_STORAGE_ROOT and MERCURY_STORAGE_PORT, absent from the proxy environment, then requires /api/version. Stable `personal/host.py` serves /api/storage/summary and /api/core-registry but lacks the development /api/version and /api/activation routes. `control_room.py:ControlRoomClient.version` expects storage, effort and activation capabilities. It is not a universal start gate. `cores.py:card_snapshot` adds non-null effort to the digest. Stable `personal/core_registry.py:execution_digest/_project` uses five fields and projects null effort. Development supports the sixth field.

**Impact.** HEAD’s settings storage view would report unavailable here. Enabling the two settings alone cannot fix stable compatibility. Explicit effort can conflict across versions. No evidence that ordinary default-effort selections are failing or that the pre-update proxy serves the new route.

**Minimal correction and check.** Target Vesta’s own host for its storage projection. Support the accepted versioned summary using strict schema and identity checks, keep unsupported release controls unavailable, and refuse unsupported explicit effort before selection. Verify stable-shaped and newer fixtures, wrong-mind rejection, missing capability, default digest agreement and explicit-effort refusal. Never substitute the worker’s storage status.

### A5 · P1 · Cancellation is acknowledged too early and stale watchers can overwrite newer work

**Evidence.** `conversation.py:ConversationService.command` lines 664–668 discards the cancel response and sets cancelled and delivered immediately. Stable `personal/native_runtime.py:Runtime.cancel` lines 1995–2033 can return cancelling or name a successor. `poll_once` reads a row, awaits host calls, then updates and claims by thread alone. `ConversationStore.start` replaces that same row. Even ordinary completion sets done before claiming, excluding the row from busy checks. `tests/test_mercury_conversation.py:test_cancel_ends_the_recorded_turn` encodes immediate settlement.

**Impact.** Queued work can start before stop is confirmed. An old poll can alter or settle a new turn. The race follows from the control flow, with no identified live occurrence.

**Minimal correction and check.** Keep cancellation pending until the host confirms terminal state or durable decision resolution. Condition updates, delivery and successor changes on the expected turn identity. Keep the thread busy through settlement. Interleave cancel, successor start, delayed old poll and new input in deterministic tests.

### A6 · P1 · Host outages can freeze the gateway, poll indefinitely or falsely finish a task

**Evidence.** `conversation.py:poll_once/_watch` calls synchronous `_mind_id → personal_ai` on the event loop with a client default timeout of 420 seconds. Errors, missing turns and incomplete chains can retry every second indefinitely. `control_room.py:turn` fetches the whole conversation for each lookup. `local_tasks.py:MercuryTaskService._watch` lines 729–755 resolves the mind outside the guarded request and treats an events read error as terminal failure. Gateway errors since Dec 21 included 19 Mercury notifier warnings, 18 refusals around Dec 23 17:37, plus three Discord handshake errors in the journal. These show interruptions, not proof of a stalled watcher.

**Impact.** Other messages may stall, polling cost grows with history, and a local task can return to chat while host work continues.

**Minimal correction and check.** Move all host I/O off the event loop with bounded timeouts. Distinguish unavailable, missing and terminal states. Back off and surface unresolved work while retaining its identity. Reconcile before finalizing. Test a slow host, temporary refusal, persistent missing turn, cyclic successor and eventual recovery with a responsive second channel.

### A7 · P1 · Restart recovery can skip or reroute work

**Evidence.** `gateway.py:_replay_queued_input` only sets its retry flag for unresolved local queue adapters. `conversation.py:recover` silently skips missing adapters. A conversation-only backlog can therefore exhaust recovery on its first pass. `local_tasks.py:recover_queued/_run_queued` invokes MercuryChat.send directly, even with conversation runtime enabled. `gateway.py:_drain_queue_when_idle` checks local activity but not a pending native conversation.

**Impact.** A late Discord connection may strand an answer. A busy follow-up can run as simple chat out of order and bypass the active turn’s lifecycle.

**Minimal correction and check.** Include unresolved conversation work in startup retries or adapter-ready recovery. Route unstarted inputs through the same mode-aware dispatcher with existing claim IDs. Resume accepted turns by identity only. Test late adapter connection, mixed queues and restart during an owed reply, asserting order and one execution.

### A8 · P1 · Ordinary conversation submissions drop attachments

**Evidence.** `gateway.py:_conversation_turn` passes text and message ID only. `conversation.py:submit_turn/start_turn/ConversationStore.enqueue` have no file payload. `gateway.py:_attachment_entries` and MercuryChat.send support files on the separate path. The in-flight record does not forward them.

**Impact.** The model can answer without the referenced file or reject an attachment-only message. No live content was inspected.

**Minimal correction and check.** Forward supported attachments through the selected host contract and queue, or explicitly report unsupported input before starting. Check text plus file, file only, oversize, and queued replay with synthetic files.

## 4. Suspected problems requiring verification

| Finding and evidence | Impact and minimal response | Verification |
|---|---|---|
| S1 · High · `proxy.py:Handler.do_POST/verify_identity_request/run_chat`, `identity.py:verify`. Signed claims are checked, but legacy no-claim requests enter an unscoped path. Listener is loopback. Local trust assumptions were not established. | Possible unintended access to model or tool authority by other local clients. Confirm intended callers and require authenticated authority for privileged operations while preserving legitimate auxiliary completions. | Review caller inventory and test admission policy with synthetic requests in isolation. No live security probing. |
| S2 · Medium · `proxy.py:_refresh_ide_dispatch/dispatch_status_text`. One checkpointed running dispatch had last contact Dec 19 and no terminal observation. Status reads recent registry records. | Could be stale, excluded from the recent list or superseded in WAL. Show unknown or stale contact when warranted and reconcile by original dispatch and successor IDs before closing. | Compare current read-only registry metadata with host terminal evidence after approval. Never redispatch to check. |
| S3 · Medium · `proxy.py:ProxyState.stash_receipts/take_receipts` removes pending receipts only on consumption. Turn cache has a TTL. `conversation.py:_launch_lock` retains one lock per thread. | Abandoned receipts and high thread churn can retain data and memory. No measured runaway growth. Bound or expire abandoned entries without evicting in-flight work if confirmed. | Measure retained counts after synthetic abandoned calls and thread churn. The tool loop already has MAX_LOOP=8. |
| S4 · Medium · `conversation.py:poll_once` calls `terminal_outcome.for_turn` only for empty answers. Stable `Conversations.read/finish_native` exposes asynchronous memoryProcessing. | A useful answer may mask failed capture or later processing. No evidence that a specific memory was lost. Surface confirmed failures separately from pending work. | Exercise answer plus failed capture, delayed processing failure and successful capture. Check whether an existing notification already covers each case. |
| S5 · Medium · `gateway.py:_thread_key/_source_for_thread_key` retains thread ID but `conversation.py:_send` and `local_tasks.py:_send` omit thread metadata. Discord `adapter.send` honors metadata first. | Possible wrong destination where chat ID is a parent. Some adapters already use the thread as chat ID. Preserve explicit destination metadata where needed. | Verify DM, channel, forum thread and reconstructed restart sources with adapter fixtures. |

## 5. Architectural discrepancies

### D1 · P1 · Ordinary chat persists context and reuses stale recall

`gateway.py:_mercury_inbound_turn` selects `ConversationService.start_turn` under the live flag. It reuses conversationId, requests rollover and host continuation, and resends prior nonempty recall IDs. Stable `personal/native_runtime.py` supports thread resume. Commit `5db2b5ee8dd` and `test_a_later_turn_reuses_the_conversation_and_resends_the_same_recall` explicitly establish this as deliberate behavior. `control_room.py:worker_memory` ignores its limit argument, and `_select_recall` requests eight but stops at 16. The checkpointed turn had 16 IDs. Search failures silently produce an empty selection.

**Impact and correction.** Topic changes can carry unrelated context. Use fresh execution context and a bounded selection for each chat input while preserving capture and routing identity. Keep persistent context for agentic work. Enforce the requested bound locally and distinguish unavailable search from zero hits. Verify unrelated successive questions, changed recall, unavailable search, and uninterrupted agent continuation. Merely switching to MercuryChat.send still reuses a conversation UID.

### D2 · P1 · Two lifecycle owners and inconsistent command coverage

`gateway.py:handle_mercury_event` consumes a local task request and calls start_requested_task. The enabled `_conversation_turn` starts a watcher instead. `conversation.py:_bind_turn_requests` binds notification and dispatch origins, without this local handoff. `_chat_command` routes /skill through the older handler, reports chat when there is no local task, and rejects Ripcord even during a native conversation. `_local_task_command` offers Ripcord. `local_tasks.py:_watch/_maybe_rollover` separately handles structured reports, queued steering and continuation. A delegated worker assignment is distinct from a Mercury local task.

**Impact and correction.** Users cannot infer which task is active or which commands work. The selected local core is not automatically used by ordinary native turns. Make the existing host’s accepted transition and terminal evidence authoritative. Route status, steering, decisions, Ripcord, cancellation, skill invocation and recovery to the owning session. Retain legacy continuation only where the host contract requires it. Verify chat → accepted agent task → rollover → checkpoint → steer or cancel → chat, plus delegation completion and a refusal that stays in chat. Assert core and identity at each step.

## 6. Prioritised repairs

1. **P0 — A1 and A2.** Protect queued inputs and owed answers before any restart or service cutover.
2. **P0 — A3 with A4’s compatibility check.** Establish a reproducible stable Vesta host and safe catalog compatibility. Resolve S1’s trust boundary before widening access.
3. **P1 — A5, A6 and A7.** Repair settlement, outage handling and restart recovery together at their existing boundaries.
4. **P1 — D1 and D2.** Establish the requested mode contract, per-turn recall and agent controls. Preserve working pool selection and delegation.
5. **P1 — A4 settings projection and A8.** Restore honest storage visibility and file handling. Verify S2, S4 and S5 alongside the relevant repairs.

## 7. Optional improvements that can safely wait

- `mercury/proxy.py` combines HTTP handling, dispatch tracking and model calls. Its size alone is a maintenance concern. Extract only when touching those responsibilities, preserving existing identity and dispatch tests.
- `control_room.py:turn` scans full history. After A6, measure long conversations before adding a narrower lookup. Verify equivalent successor and terminal results. Defer S3 optimizations unless retention is demonstrated.
- `gateway.py:_chat_command` links to a fixed loopback dashboard. Making the link configuration-aware would improve remote Discord usability. Verify local and remote presentation without exposing the dashboard. No new remote service is required.
- Additional dashboards, new core catalogs, native-memory removal across unrelated Hermes clients and wholesale queue rewrites are unnecessary for the identified repairs.

## 8. Recommended implementation order

Commission the queue migration and delivery changes as separate small repairs first. In parallel with review of those changes, compare stable’s existing schema, default core digest, identity and storage contracts against Vesta’s deployment metadata. Make the deployment decision only after compatibility is demonstrated. Keep any data migration or service activation separately authorized.

Next commission host-state reconciliation and recovery with delayed and failed transport fixtures. Then change chat recall and mode routing, updating the tests that currently enforce persistent chat and immediate cancellation. Finish with attachment handling and storage reporting. For final acceptance use synthetic Discord and host fixtures first, followed only with approval by a controlled live check of delivery, Vesta routing, delegation and return to chat. No existing task or private conversation should be replayed as a test.

## 9. Memory-access consent — superseded 2026-12-24: Control Room replaces the gate with a notice

**Supersedes the findings below.** Control Room replaced its blocking per-card
memory-access consent gate with a non-blocking informational notice (model, provider,
endpoint, whether lookup results leave the computer), a dismiss control and a
persisted per-card "do not remind me" preference. No authorization decision is
collected and nothing is withheld. The patch is implemented, accepted and deployed at
Control-Room-stable `e9ed537` (what the `control-room` service runs), keeping the store
and route names and leaving the existing rows in place:
[docs/mercury/CONTROL-ROOM-MEMORY-NOTICE.md](docs/mercury/CONTROL-ROOM-MEMORY-NOTICE.md).

Consequences:

- **CR1 (constant `openai-compatible` destination key) is dropped for consent.** There
  is no consent key any more. The endpoint is still resolved, now only to label the
  notice truthfully, and the notice is the place the constant key stops being a
  security problem.
- **CR2 (no core card id in the signed identity) is dropped for consent.** Nothing
  needs the card to read a decision. A card id may still be wanted to scope a
  privileged proxy operation per card (S1, per-card dispatch rows); that is an S1
  question, not this one.
- **CR3 (Mercury must gate `worker_memory_read` on the card's decision) is retired.**
  With no decision anywhere there is nothing to consult. Mercury must not substitute
  the reminder preference for one: a muted notice is not a denial.
- The security consequence is stated plainly rather than deferred: after the patch
  **nothing suppresses memory lookups**; the notice is the only control. A card whose
  lookups were previously denied now proceeds.
- **Residual, unchanged:** the notice names the endpoint Control Room posts to. For a
  card pointing at the Mercury proxy that is the proxy URL, one hop short of the real
  upstream (`mercury/proxy.py` `UPSTREAM_BASE`); naming the true upstream would
  require Mercury to supply it.

The findings below are kept as the historical record of the gate that was removed. No
Control Room file was edited by Mercury; the patch was authored and accepted in
Control-Room-stable.

### CR1 · Security · `openai-compatible` memory consent uses a constant destination key (superseded)

`personal/host.py:_memory_destination` returns the constant key `openai-compatible`
for every non-CLI OpenAI-compatible card, with only the display label varying
(`openai_providers.label`). Evidence and impact:

- The consent store `core_memory_access(card, destination, decision)` therefore has
  one decision per card that cannot distinguish two different providers, and never
  names the endpoint the data actually reaches. Editing a card's provider from A to
  B keeps B's lookups allowed under the decision taken for A: consent silently
  extends to a different external destination.
- On the Vesta host the recorded label resolves to `Mercury Upstream`
  (`http://127.0.0.1:8878/v1`, the Mercury tool proxy) while the transfer continues
  to the real provider (`mercury/proxy.py` `UPSTREAM_BASE`). The card's dialog
  therefore names neither the provider nor the intermediary truthfully.
- The mechanism to fix it already exists in-tree: a registry card's destination is
  the sha256 of the registry's own provider base URL, computed at resolution
  (`personal/core_registry.py` `destination_fingerprint`), signed as
  `X-Control-Room-Core-Destination` (`personal/identity_bridge.py`
  `identity_payload`) and re-checked by the proxy before posting
  (`mercury/core_routes.py` + `proxy.py:_upstream`). Binding
  `openai-compatible` consent to the same fingerprint, computed where the provider
  is configured, closes the gap without a new consent store or dialog.
- Compatibility: existing rows are keyed `openai-compatible` and carry no base URL,
  so a rebind cannot prove the provider is unchanged; treat those rows as unbound
  (re-prompt once) or rebind only where the provider store is unambiguous.

### CR2 · Consent attribution · no core card in the signed identity (superseded)

The signed version 3 admission (`personal/identity_bridge.py:identity_payload`)
covers mycelium, conversation, turn, issued, registry, endpoint and destination —
no core card id — so a tool host holding the claim (the Mercury tool proxy) cannot
name the card whose decision to read. Registry-routed turns carry a route but still
no card; a personal loopback card carries no identity at all, because
`identity_bridge.turn_route` returns None without a registry route and
`simple_chat._route_headers` then signs nothing. A route cannot substitute: two
distinct cards of a registry resolve to the same endpoint id
(`/home/aomukai/.config/control-room/core-registries.json`, four main-catalog
endpoints aliased to `40821a67766af19905e542c0d6218d98` on the Vesta host). The
card id must be added to the signed claim itself, not inferred from the route.

### CR3 · Mercury-side obligation (not a Control Room defect) (retired)

`mercury/proxy.py:worker_memory_read` (proxy.py:819, tool schema
`tool_surface.py:121`) reads worker-host memories and returns them into an upstream
model turn with no consult of the caller card's decision. Every memory retrieval
must respect the same decision as recall in chat; no separate permission system.
