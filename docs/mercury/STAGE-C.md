# Mercury — Stage C local exception runner

Status at 2026-12-17 (updated after core-card integration): **Stage C implemented
and exercised in the isolated Mercury environment. No cutover. The live Hermes
gateway and worker Control Room were not modified or restarted.**

Core selection is delegated to Control Room's configured core cards; see
[CORES.md](CORES.md). Control Room is a hard dependency for the personal
instance: the earlier read-only Control Room-down fallback runner was removed
after Andi approved that dependency. If the personal instance is unavailable,
Mercury may be temporarily unavailable and is recovered externally; if only
the worker instance is unavailable, Mercury remains conversational and worker
tools return a clear error.

## Implementation boundary

The local exception runner uses the dedicated personal Control Room host's
established native runtime as its working loop, with a disposable workspace at
`/home/aomukai/.local/share/mercury-local-workspace` (granted as
`e78bac64536bcaa128650d28`). The selected local core is an explicit Control
Room card (originally the provisioned `Mercury Local · Qwen4` card pointing at
the discovered `omp-model-e394…` runtime), passed to `native/start` as
`presetId`; a task records its `core_id` so changing the selection never
changes an active task's core. *Superseded 2026-12-24:* the conversation and local
cards now come from the **main registry**, not a personal-host card
([CORES.md](CORES.md)); `scripts/setup_stage_b.py` selects `Qwen・Local` (default) for
both instead of creating a personal `Mercury Local · Qwen4` card.

This reuses Control Room's existing OMP
steering, approvals, ripcord/rollover, Mycelium capture and provenance rather
than duplicating a second agent loop in Mercury.

Mercury owns the durable host state machine, explicit mode transitions,
commands, queued conversation, finalization and return to chat. Control Room
owns execution and the actual ripcord/rollover contract. If the intended
"existing Hermes working loop" means Hermes's `AIAgent` specifically rather
than the established Control Room native working loop, confirm that boundary
before release; this choice is recorded explicitly here.

## Host state machine

Durable state lives in `~/.local/share/mercury/mercury.sqlite3`:

- `local_task_requests` — model-requested tasks waiting for host validation at
  the end of the chat turn.
- `local_tasks` — one active local task per conversation in
  `STARTING_LOCAL_TASK -> LOCAL_TASK_ACTIVE -> FINALIZING_LOCAL_TASK -> CHAT`,
  with objective, agreed scope, completion criteria, originating conversation,
  authorization reference, workspace/runtime, Control Room session IDs, event
  cursor, answer, outcome/verified/outstanding, terminal status, checkpoint and
  approval state, cancellation and completion-sent guards.
- `local_task_queue` — ordinary Discord messages queued while a local task is
  active (FIFO; processed as conversation after the task concludes).
- `local_task_steers` — queued fallback instructions for runtimes without
  mid-turn steering.

The gateway routes `MERCURY_CHAT_ENABLED=1` inbound events before native Hermes
pre-turn intercepts, session authority, compression holds, prompt assembly and
agent setup. Native Hermes experiential memory, personality injection and
compaction cannot touch Mercury chat or local tasks.

## Explicit mode transitions

1. In ordinary chat, the model can call `request_local_task` only for an
   explicit, unambiguous agentic commission — to enter its own agentic mode,
   run commands or inspect the Mercury host/services itself, or do a local
   maintenance task — and the commission need not name the tool. The proxy
   records one joint `local_task_requests` row: `origin_question` is the
   operator's own originating chat text (host-supplied), `objective` is the
   model's stated intent, and any scope or completion criterion the model
   leaves out defaults to that same operator text (nothing invented, nothing
   lost). Listing cores is not the switch. The proxy executes and switches
   nothing itself.
2. After the Control Room chat turn completes, the host validates the request
   (non-empty fields, no active task, configured local workspace/runtime),
   consumes it, records the task, starts the native runtime with
   `rollover: true`, announces the switch in Discord and ends the chat segment.
   Chat conversation identity is preserved for return to chat.
3. Activation does not expand permissions beyond the execution it names.
   Mercury's agentic turn runs on the personal-dashboard host (started with
   `--core-registries`), which runs the mind's own agentic execution natively:
   its granted IDE turns run on the host account's own filesystem and runtime
   directory, not in a sandboxed profile, regardless of the install-wide sandbox
   setting. The launch also supplies that account's session runtime --
   `XDG_RUNTIME_DIR`, and the session bus when its socket exists -- so ordinary
   commands such as `systemctl --user` work without the agent reconstructing its
   environment. YOLO stays off unless the operator enables it. Ordinary hosts
   keep the operator's explicit sandbox consent. Generic approval requests
   surface on Discord and require `/approve` or `/deny`. The system-provided
   `python3 /runtime/ripcord.py` handoff command is approved by the host because
   it is part of the established ripcord mechanism, not a broader permission.

## Commands and queued conversation

- `/status` — immediate state/objective/scope/checkpoint/approval/queue status,
  with an on-demand event refresh; never starts a native turn.
- `/steer <message>` — sends Control Room's native `steer` endpoint when the
  current runtime supports mid-turn steering. The OMP runtime used here does
  not advertise mid-turn steering, so the host queues the instruction through
  Control Room's documented fallback and applies it as the next local-task
  step in the same task conversation. `/steer` does not become an ordinary
  chat message.
- `/ripcord` — requests the native runtime ripcord checkpoint; the watcher
  verifies `/rollover`, then resumes the same task in fresh context with the
  exact `Resume from your verified checkpoint.` contract.
- `/cancel` — immediate cancellation; ends safely, reports the terminal outcome,
  releases working state and returns to chat.
- `/approve`, `/deny` — safety controls for generic pending approvals.
- Ordinary messages while a task is active are queued by default and are not
  executed as steering or additional tasks. They are processed in FIFO order as
  fresh chat turns after the task reaches its terminal status and Mercury
  announces the outcome and returns to chat.

## Ripcord / completion / recovery

- The personal host runs with `--omp-model trainbox-qwen/qwen4-35b-a3b`, so
  the native Oh My Pi runtime has the same local model binding and tunnel as the
  worker Control Room.
- A model- or host-requested ripcord is accepted by Control Room; the host
  watches for the `rollover checkpoint` event, waits for the verified
  `/rollover` ready state, then starts a fresh native context with
  `resumeFrom` and the same task conversation. The task stays
  `LOCAL_TASK_ACTIVE`; the session ID changes but the objective and task state
  do not.
- Completion is explicit: the host waits for the runtime terminal status,
  parses labelled Outcome/Verified/Outstanding lines when present, records the
  terminal state, sends one completion message (`completion_sent` guard),
  returns the thread to `CHAT`, and processes queued chat.
- On gateway restart, the next Mercury inbound event for an active thread
  recovers durable state. A Control Room runtime still alive resumes through a
  new watcher; an unavailable/interrupted session is reported as interrupted
  with a terminal status rather than silently replayed. Finalized tasks with
  `completion_sent=1` never emit a second completion.

## Delivery acknowledgement and queued-input replay (23 December audit repairs)

Two defects the 23 December implementation audit (`MERCURY-AUDIT.md`, A1 and A2)
recorded are repaired. Both are about a restart, a late transport or a
disconnected platform turning owed work into silently lost or duplicated work.

- **A1 — a processed input can no longer be claimed again.** The `status` column
  added to `local_task_queue` defaulted an already-`processed` row to `queued`,
  so `queued_head`/`claim_queued` (which read `status` alone) could hand a settled
  instruction to a later drain. Every claim and head query now also filters
  `processed=0`, `started_queued` does the same, and the upgrade reconciles an
  existing `processed=1` row left `queued`/`started` to `done` without replaying
  it. The input is only marked settled, never re-run.
- **A2 — a failed reply is no longer recorded as delivered.** Delivery is now a
  step separate from the turn's own settlement: the answer is stored first, and
  `delivered` (or the queue row's terminal status) is recorded only on an
  adapter-confirmed send. A `SendResult` reporting failure, a raised exception or
  a missing transport leaves the answer owed; a failure is released for a
  bounded, backed-off retry that re-sends the STORED answer, so inference never
  runs again to redeliver text. A claim a dead process left in flight is
  reconciled against the adapter's own evidence
  (`notify.delivery_evidence`, the Discord adapter's persistent-completion
  ledger) before it is re-sent, and a reply that exhausts its attempts retires
  with its text and error kept for an explicit hand recovery. The same terms
  cover a local task's completion notice: a rejected notice keeps the task in
  `FINALIZING_LOCAL_TASK` instead of returning to chat as if it had been sent.

Tests added for both (`tests/test_mercury_conversation.py`,
`tests/test_mercury_stage_c.py`): a pre-`status` database with one settled and one
pending row through two boots and an idle drain; a rejected, raising and
ambiguous send; no transport; the bounded retire; and a queued reply and a
completion notice each re-sent without re-running the turn.

## Hard dependency and worker isolation (updated)

Control Room is now a hard dependency for the personal instance. The earlier
read-only fallback runner that called an upstream model directly was removed;
Mercury has no parallel inference or memory architecture for personal-down
operation. If the personal instance is unavailable, chat reports truthfully
that personal Mycelium is unavailable and saves nothing; local agentic mode
does not start and is not claimed. Personal recovery is external (systemd
unit/operator). Stage C unit tests cover the error surface and missing-core
selection path.

If only the worker Control Room is unavailable, Mercury remains conversational
on the personal instance. The core directory lists personal cards normally and
marks worker cards unavailable; worker delegation tools return a clear error
("Worker Control Room is unavailable; chat continues, and no worker task was
started") instead of starting a fake task or crashing the turn.

## Verification evidence (actual runs, isolated Mercury environment)

- **Scaffold**: personal host restarted with OMP model; runtime choices
  included `omp-model-e394c33d8801adc9f4e502c5`; local workspace granted and
  stored in non-secret Mercury config.
- **Chat-to-task transition**: an actual chat turn produced
  `request_local_task`; the host validated and switched with an in-channel
  announcement; later a second commissioned local task ran and completed
  `token=local-ok-42` from `probe.txt` with a completion message.
- **Queueing**: while a local task was active, an ordinary Discord message was
  queued (count 1, no model turn); after completion it was answered as a fresh
  chat turn (`4.`) and the queue drained. Task outcome and completion appeared
  once.
- **Steering**: `/steer` on the OMP runtime returned the documented unsupported
  mid-turn response; the host queued it as the next local-task step; the
  follow-up turn produced `beta` from the initial `alpha` task and completed.
- **Ripcord**: asked the local model to run the `python3 /runtime/ripcord.py`
  handoff; the host approved the system ripcord step, verified the checkpoint
  through `/rollover`, resumed with `Resume from your verified checkpoint.` in
  a fresh session (`e2db…` -> `6189…`), and completed after one `/approve` for
  the resumed model's diagnostic command.
- **Cancellation**: `/cancel` on an active task cancelled it, sent the
  cancelled outcome once, and returned the thread to chat.
- **Restart recovery**: simulated gateway exit (cancelled watcher, discarded
  service); a new service handled `/status`, recovered the active task,
  watched it to completion and sent exactly one completion with
  `completion_sent=1`.
- **Control Room failure isolation:** the read-only fallback runner was removed
  after the hard-dependency decision. Personal-host unavailable surfaces as a
  truthful "unavailable; nothing was saved" chat reply (the same route exercised
  live during Stage B and in unit tests); worker-host unavailable keeps chat
  working and makes worker tools return a clear error (new unit test). No
  silent fake task or parallel inference path remains.
- **Capture**: personal chat DB shows all native turns `state=complete` with
  `capture=1`; outbox rows are `sealed` for user/assistant/activity roles;
  Control Room owns this capture once per turn (no Mercury second writer).
- **Tests**: Stage B 8 tests OK; Stage C 6 unit tests OK; real
  `DiscordAdapter` entry test OK with native setup/compression hooks patched to
  fail; live real DiscordAdapter run returned `entry-live-ok` with
  `reply_to=live-1` and no native hook calls.

## Limits / review points

- No live Discord cutover or live service change; the live gateway is untouched
  and `MERCURY_CHAT_ENABLED` is off there.
- The local runner requires the personal Control Room host; there is no
  fallback execution or capture path if it is unavailable (see the hard
  dependency section).
- Mid-turn steering from the OMP runtime is unavailable; fallback applies the
  instruction as the next local-task step. If immediate mid-turn steering is
  required, change the local runtime or its steering capability rather than
  inventing new semantics.
- Local task approvals are explicit (`/approve`, `/deny`) except the internal
  ripcord script; yolo remains off, and the personal host runs the agentic turn
  natively rather than under the install-wide sandbox setting.
- Model-requested task activation is separated from host validation but the
  host validates fields/state, not intent semantics; the model prompt and
  conversation policy enforce "conversation is not a commission". Review if a
  stronger host-side authorization reference is desired.
- Core discovery and explicit selection are recorded in [CORES.md](CORES.md).
  Mercury has no separate provider/model registry; the proxy still uses the
  existing upstream key path from Hermes' environment, which Mercury should
  own explicitly at cutover.
