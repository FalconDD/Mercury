# Mercury — Stage C local exception runner

Status at 2026-12-17: **Stage C implemented and exercised in the isolated
Mercury environment. No cutover. The live Hermes gateway and worker Control
Room were not modified or restarted.**

## Implementation boundary

The local exception runner uses the dedicated personal Control Room host's
established native runtime (`omp-model-e394…`, Oh My Pi on the trainbox Qwen
tunnel) as its working loop, with a disposable workspace at
`/home/aomukai/.local/share/mercury-local-workspace` (granted as
`e78bac64536bcaa128650d28`). This reuses Control Room's existing
OMP steering, approvals, ripcord/rollover, Mycelium capture and provenance,
rather than duplicating a second agent loop in Mercury.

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
   explicitly commissioned local maintenance task. The proxy records the
   request with objective, agreed scope, completion criteria and originating
   chat question; it does not execute or switch mode itself.
2. After the Control Room chat turn completes, the host validates the request
   (non-empty fields, no active task, configured local workspace/runtime),
   consumes it, records the task, starts the native runtime with
   `rollover: true`, announces the switch in Discord and ends the chat segment.
   Chat conversation identity is preserved for return to chat.
3. Activation does not expand permissions. The native runtime runs with the
   personal host's sandbox enabled and YOLO off (unless the operator changes
   it); generic approval requests surface on Discord and require `/approve` or
   `/deny`. The system-provided `python3 /runtime/ripcord.py` handoff command
   is approved by the host because it is part of the established ripcord
   mechanism, not a broader permission.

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

## Control Room / Mycelium unavailable fallback

When the dedicated personal Control Room host is unreachable at task start,
Mercury records the same task and runs a bounded **local fallback** instead of
falsely claiming a Control Room task: a small read-only diagnostic loop using
the existing configured upstream model key, with `read_file`/`list_dir` limited
to the workspace, Mercury state, Control Room source/log locations, user
systemd units and Hermes logs, plus read-only `systemctl --user status`,
`journalctl`, `ps`, `ss`, `df`, `free`. It cannot restart services or write
files. It returns a labelled outcome and returns to chat. While Control Room is
down there is no Mycelium capture, no ripcord and no fabricated memory; chat
turns truthfully report recall unavailable. `/ripcord` reports that it is
unavailable during fallback. A gateway restart during a fallback task reports
it interrupted rather than replaying side effects.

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
- **Control Room down**: stopped `mercury-mycelium.service`; chat reply was
  truthful (`My personal Mycelium is unavailable… Nothing was saved`); local
  task entered `local-fallback`, read the workspace probe via the read-only
  fallback and completed with outcome/verified fields; personal host restarted
  and returned active. No service was restarted or memory invented during the
  fallback.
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
- The local runner currently depends on the personal Control Room host being
  up for full native execution; the fallback is deliberately minimal
  read-only diagnostics and does not provide full agentic write tools,
  ripcord or Mycelium capture while Control Room is down.
- Mid-turn steering from the OMP runtime is unavailable; fallback applies the
  instruction as the next local-task step. If immediate mid-turn steering is
  required, change the local runtime or its steering capability rather than
  inventing new semantics.
- Local task approvals are explicit (`/approve`, `/deny`) except the internal
  ripcord script; yolo remains off and sandbox remains on on the personal host.
- Model-requested task activation is separated from host validation but the
  host validates fields/state, not intent semantics; the model prompt and
  conversation policy enforce "conversation is not a commission". Review if a
  stronger host-side authorization reference is desired.
- The dedicated personal host uses the existing upstream key via Hermes'
  runtime environment/proxy; credentials are not committed. At cutover,
  Mercury should own its provider credential path.
