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

Post-restart checks still open:

1. ~~`local_task_queue` has no row with `processed=1` and a non-terminal status.~~ Done
   above.
2. Restart twice and confirm a queued input executes exactly once across both boots.
3. A synthetic Discord send with the transport down leaves the reply owed, then
   delivers the stored reply when the transport returns, without re-running the turn.
4. Operator Discord smoke test against the deployed gateway.

## Limits

A1/A2 do not repair A3–A8, S1–S5 or D1–D2. Vesta's host divergence (A3) and the
release/storage contract gap (A4) are untouched by this change and remain the
precondition for a Vesta cutover; see [TODO.md](TODO.md). The audit report
(`MERCURY-AUDIT.md`) is not tracked in this repository; its A1/A2 repairs are
recorded in [docs/mercury/STAGE-C.md](docs/mercury/STAGE-C.md).
