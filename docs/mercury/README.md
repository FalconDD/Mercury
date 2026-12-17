# Mercury — Stage A records

Status: **Stage A baseline established; Stage B not started. No cutover and no
changes to the running Hermes or Control Room installations.**

Baseline recorded at 2026-12-17 21:23 JST. This directory is the engineering
journal required by the Mercury design specification (v0.1), sections 11–13.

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
- [DECISIONS.md](DECISIONS.md) — accepted clarifications, Stage A decisions and open decisions for consultation.

## Repository provenance

- Intended origin: `https://github.com/aomukai/mercury.git` — private, independent repo (not a GitHub fork). Local checkout, branch and Stage A commit are ready; GitHub remote creation was blocked by the current `gh` token lacking `createRepository` permission at the time of this snapshot.
- Upstream: `https://github.com/NousResearch/hermes-agent.git` (remote `upstream`).
- Base: Hermes tag `v1.0.6`, commit `bfc3c81caa2837c53baa6930c3c9a458b1c0acc0`.
- License: Hermes licence retained unchanged (MIT; see `LICENSE`, including its third-party credential notice).
- Mercury software name: Mercury. Provisional personal name: Hermes.
