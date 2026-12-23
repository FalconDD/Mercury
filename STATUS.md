# Mercury status

Development tracking for this repository (`aomukai/Mercury`, private, `main`). It is
Mercury's own record and is independent of Control Room's STATUS/TODO. The defect
source of truth is [MERCURY-AUDIT.md](MERCURY-AUDIT.md) (23 December implementation
and integration audit); the engineering journal is [docs/mercury/](docs/mercury/README.md).
Open work is in [TODO.md](TODO.md).

Recorded 2026-12-24 JST.

## Revision

| Item | Value |
|---|---|
| Branch | `main` |
| Repair commit | `2480dcac06f` — queue replay and delivery acknowledgement (see below) |
| Tracking record | this commit — `STATUS.md` and [TODO.md](TODO.md) |
| Remote | not pushed; local `origin/main` is 13 commits behind `main` at the tracking commit |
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

## Live deployment state (read-only inspection, 2026-12-24)

Read-only. No service was started, stopped or restarted; no live database was written.

| Item | Observed |
|---|---|
| Unit | `mercury-gateway.service` — `WorkingDirectory=/home/aomukai/mercury`, `PYTHONPATH=/home/aomukai/mercury`, `HERMES_HOME=/home/aomukai/.local/share/mercury/hermes-home`, `MERCURY_CHAT_ENABLED=1`, drop-in `90-conversation-runtime.conf` sets `MERCURY_CONVERSATION_RUNTIME=1`, `Restart=always` |
| Process | active, PID 65873, started 2026-12-20 22:50:47 JST — the pre-repair code is what is loaded in memory |
| State database | `/home/aomukai/.local/share/mercury/mercury.sqlite3` (9.4 MB) with a live 4.1 MB WAL and 32 KB shm, `journal_mode=wal` |
| Instrumented client | start piped through `hermes_cli.main gateway run` with an isolated Python 3.14.9 runtime |

`local_task_queue` (83 rows, read from an immutable main-file read and again from a
read-only WAL-inclusive copy — the WAL was stable across the copy):

- 82 rows `processed=1, status='done'`.
- **1 mismatch row: `id=1`, `thread_key='discord|000-stagec-queue||000-andi'`,**
  `processed=1, status='queued'`, text "Unrelated queued question: what is 2+2?
  Reply briefly." — a synthetic Stage C fixture thread (the `000-` prefix threads in
  `discord_conversations`), not user work. No other thread is affected.
- No `processed=0` row, so no queued input is currently owed.

`conversation_turns`: 1 row, `delivered=1` — no answer is owed.
`conversation_queue`: 2 rows, both `done`. `local_tasks`: 11 rows, all `state='CHAT'` —
no task sits in `FINALIZING_LOCAL_TASK`, so no completion notice is outstanding.

The repair's migration columns (`delivery_*`, `reply`, `final_status`,
`completion_attempts`) are absent from the live database, as expected: they are added
by the application's own initialisation on the next start.

## Deployment readiness

**A1/A2 are ready to deploy at the next authorized gateway restart.** Nothing is
activated by committing; the unit loads the working tree, so the repair takes effect at
the first start after the tree carries it.

Precautions:

1. **Back up the live database first.** Copy `mercury.sqlite3` together with its
   `-wal` and `-shm` before the restart. The upgrade alters the live database in place
   (additive `ALTER TABLE ... ADD COLUMN` plus one conservative `UPDATE`).
2. **The upgrade's only data change is one synthetic row.** At first start,
   `LocalStore.__init__` sets `id=1` to `status='done'`. No user row, message or answer
   is touched, and no input is replayed.
3. **One coordinated restart, not a parallel cutover.** The gateway is the database's
   single WAL writer; do not start a second gateway against the same
   `HERMES_HOME`/state database to compare behavior.
4. **Do not restart as part of a documentation or commit change.** Restart only in an
   authorized window; no restart was performed for this record.
5. **A1/A2 do not repair A3–A8, S1–S5 or D1–D2.** Vesta's host divergence (A3) and the
   release/storage contract gap (A4) are untouched by this change and remain the
   precondition for a Vesta cutover; see [TODO.md](TODO.md).
6. Deploy the queue migration and the delivery change together (they share
   `LocalStore` initialisation), and keep `MERCURY_AUDIT.md` and
   `docs/mercury/` records with the tree they describe.

Post-restart checks (future, in an authorized window — recorded, not performed):

1. `local_task_queue` has no row with `processed=1` and a non-terminal status.
2. Restart twice and confirm a queued input executes exactly once across both boots.
3. A synthetic Discord send with the transport down leaves the reply owed, then
   delivers the stored reply when the transport returns, without re-running the turn.

## Provenance and limits

Live observations used immutable main-file reads and a read-only copy of the
main/WAL/shm trio; the original database and its sidecars were never opened for write.
WAL-mode counts describe the checkpointed state at the time of the copy and the WAL's
contents as copied. `MERCURY-AUDIT.md` is currently untracked in this repository, so
references to it resolve only in a working tree that holds the file; its A1/A2 repairs
are recorded in [docs/mercury/STAGE-C.md](docs/mercury/STAGE-C.md).
