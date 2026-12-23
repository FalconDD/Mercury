# Mercury — Stage A/B/C/D engineering records

Status: **Stage A baseline established; Stage B loopback slice and gap closures
verified; Stage C local exception runner with Control Room core-card integration
implemented and exercised; Stage D read-only archive reader and resumable
review workflow implemented and exercised on the real archive; procedural
learning integration and cross-core conversation UID continuity implemented
and verified; cutover preparation completed and verified in isolation; live
cutover not started. The 23 December implementation audit's A1 (a processed
queued input replaying) and A2 (a failed Discord reply recorded as delivered)
defects are repaired, with regression tests; see [STAGE-C.md](STAGE-C.md). No
changes have been made to the running Hermes gateway or worker Control Room.**

Cutover preparation, procedural learning and rollback evidence: see
[SKILLS.md](SKILLS.md) and [CUTOVER.md](CUTOVER.md).

Baseline recorded at 2026-12-17 21:23 JST; Stage B gap closures and Stage C
implemented on 2026-12-17; core-card integration and Stage D later on
2026-12-17. This directory is the engineering journal required by the Mercury
design specification (v0.1), sections 11–13.

See [STAGE-B.md](STAGE-B.md) for the dedicated personal host, Mercury tool
proxy, Discord chat hook and gap closure evidence. See
[STAGE-C.md](STAGE-C.md) for the durable local-task state machine, explicit
mode transitions, queuing, commands, ripcord, recovery and hard-dependency
behaviour. See [CORES.md](CORES.md) for Control Room card discovery and
explicit selections. See [STAGE-D.md](STAGE-D.md) for the archive reader and
resumable review workflow.

## Stage A exit-gate evidence

| Exit gate | Status | Evidence |
|---|---|---|
| Recoverable Hermes baseline | Pass | Sealed archive at `/home/aomukai/.local/share/mercury/archive/hermes-pre-cutover-20261217T212347+0900`; manifest verified; SQLite integrity OK; see [BASELINE.md](BASELINE.md) |
| Documented current contracts | Pass with one decision open | See [CONTRACTS.md](CONTRACTS.md), [FEATURE-DISPOSITIONS.md](FEATURE-DISPOSITIONS.md), [CONTEXT-BASELINE.md](CONTEXT-BASELINE.md) |
| Isolated Mercury checkout | Pass | `/home/aomukai/mercury`, branch `main`, based on Hermes `v1.0.6` (`bfc3c81caa28`), full history retained, independent repository |
| No changes to active worker behaviour | Pass | Stage A only read source/runtime state, created the archive, wrote docs in Mercury, and created the private repository; live Hermes and Control Room remain running on their prior trees |

## Files

- [BASELINE.md](BASELINE.md) — versions, environment, archive manifest/verification, exclusions, restoration and remaining delta.
- [CONTRACTS.md](CONTRACTS.md) — Hermes integration seams, Control Room contracts, boundary options and recommended boundary.
- [FEATURE-DISPOSITIONS.md](FEATURE-DISPOSITIONS.md) — first-release disposition and dependency map.
- [CONTEXT-BASELINE.md](CONTEXT-BASELINE.md) — measured prompt/context baseline and measurement method.
- [ARCHIVE-READER.md](ARCHIVE-READER.md) — chosen read-only historical reader approach.
- [SKILLS.md](SKILLS.md) — Mercury procedural skill library, decision criterion, versioned history and live verification.
- [CUTOVER.md](CUTOVER.md) — cutover preparation results, FTS investigation, rollback rehearsal, isolation checks and proposed deployment sequence.
- [CONTROL-ROOM-MEMORY-NOTICE.md](CONTROL-ROOM-MEMORY-NOTICE.md) — implemented, accepted and deployed Control Room patch (`e9ed537`) replacing the blocking memory-access consent gate with a non-blocking notice: file inventory, kept store and route, data migration, route-key/D1 compatibility and tests.
- [DECISIONS.md](DECISIONS.md) — accepted clarifications, Stage A decisions and open decisions for consultation.
- [IDENTITY.md](IDENTITY.md) — Control Room conversation and turn identity at the tool proxy: headers, signature, config, fail-closed rejections, rollover and ledger limits.

## Repository provenance

- Origin: `https://github.com/aomukai/Mercury` — private, independent repo (not a GitHub fork), default branch `main`. Stage A baseline `f146f46c5f9` and all existing tags were pushed; remote `main` verified at `f146f46c5f974f744a0d72db5b53f7a75a72ab07` when the repo was established.
- Upstream: `https://github.com/NousResearch/hermes-agent.git` (remote `upstream`).
- Base: Hermes tag `v1.0.6`, commit `bfc3c81caa2837c53baa6930c3c9a458b1c0acc0`.
- License: Hermes licence retained unchanged (MIT; see `LICENSE`, including its third-party credential notice).
- Mercury software name: Mercury. Provisional personal name: Hermes.
- Repository privacy check at handoff: no private archive, credential or runtime state file is tracked; tracked tree is source plus `docs/mercury/` records. Runtime data lives under `/home/aomukai/.local/share/mercury/` and is not in Git.
