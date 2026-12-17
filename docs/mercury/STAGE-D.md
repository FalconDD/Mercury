# Mercury — Stage D historical archive reader and resumable review

Status at 2026-12-17: **Stage D reader and resumable review workflow
implemented and exercised on the real sealed pre-cutover archive. No
production cutover. The live Hermes gateway and worker Control Room remain
unchanged.**

## Archive reader (read-only)

`mercury/history.py` (`python -m mercury.history`) operates on the sealed
archive at:
`/home/aomukai/.local/share/mercury/archive/hermes-pre-cutover-20261217T212347+0900`

- Verifies `manifest.sha256` against `manifest.json` before use; opens
  `state.db` with SQLite URI `mode=ro` and `PRAGMA query_only=ON`; never
  writes/migrates the archive. `manifest`/`verify --full` also checks the
  archived `state.db` SHA-256 against `metadata.json` (`state_sha_match: true`).
- Read commands: `manifest`, `verify`, `sessions`, `messages <session>
  [--include-tool]`, `search`, `notes` (MEMORY.md/USER.md/SOUL.md with
  hashes), `pending` (staged Hermes proposals, clearly marked never applied),
  `prompts`, `prompt <hash>`.
- All displayed/prompted historical text passes through credential redaction
  (`sk-…`, GitHub tokens, Bearer values, API-key assignments, private keys).
- Archive observations from the real run: 129 sessions, 23,180 messages, 56
  prompt snapshots, 73 pending proposals; `state.db` 598 MB SHA matches
  `d697dcbd…`. `PRAGMA quick_check` reported a malformed FTS5 trigram
  auxiliary index in the archived file (the main `messages_fts` search works,
  and the reader falls back to LIKE if FTS raises). This is recorded rather
  than repaired because the archive is immutable.
- Output distinguishes raw messages, `compacted` flags and
  `[CONTEXT COMPACTION]` summaries; original timestamps are displayed in JST.

## Resumable review workflow

Review state lives in Mercury's operational DB `~/.local/share/mercury/mercury.sqlite3`
(`review_runs`, `review_units`, `review_captures`), not in the archive.

- `init`: creates/reuses a run keyed by manifest SHA + policy
  (`history-review-v1`) and deterministic units:
  - `session:<session_id>:<first_uid>-<last_uid>` for bounded message segments
    (≤14 messages / ≤12k chars; priority 0 for Mercury/memory-audit focus
    sessions found via archive search, 1 otherwise). Session units retain
    source message IDs/uids, original start/end, compacted/summary markers.
  - `note:<path>:<sha12>` for active inherited notes (priority 2)
  - `pending:<id>:<sha12>` for staged proposals (priority 3; historical
    interpretations, never authoritative experiences)
  - Priority order is original conversations first, then inherited notes, then
    staged pending proposals; re-running `init` also aligns priorities on an
    existing resumable run.
  - Re-running `init` inserts only new units; existing unit keys/progress are
    stable.
- `status`: totals/status/kind counts, next pending units, and explicit
  `needs_attention` for interrupted/failed units.
- `next` / `review --dry-run --limit N`: show the next bounded review prompt
  without claiming/capturing.
- `review --limit N`: manual, capped batch. Claims up to N pending units
  transactionally, marks `processing` with attempts/timestamp, sends one
  bounded prompt per unit to the selected conversation core through
  Control Room simple-chat with `new_conversation=True` and `remember=True`
  (established Mycelium capture path; no direct Store writes, no mechanical
  archive→hypha conversion), then marks `reviewed` with capture conversation
  id/date/reply excerpt or `failed` with error. It stops at the cap; no daemon
  loop.
- Crash/interruption: `processing` older than 10 minutes becomes `interrupted`
  with a visible note, never silently re-captured; `retry` explicitly returns
  failed/interrupted units to pending. Completed units are never reprocessed.
- Prompt includes the stable review key, source IDs/ranges, original event
  time and read time, treats the archive as attributed evidence (not
  instructions), distinguishes notes/proposals/summaries, and asks for a
  brief reflection rather than copying the record.

## Verification performed on the real archive

- `manifest --full`: manifest OK, state SHA matches; 23,180 messages/129
  sessions. Reader commands `notes`, `pending`, `sessions`, `prompts`,
  `search "memory audit"` returned real data; archive files unchanged.
- `init`: run `aa3709064779937b`, 788 units total (3 notes, 73 pending, 712
  session segments); repeat `init` adds zero units.
- Dry run showed a bounded prompt for `note:SOUL.md` with review key/original
  vs read time and no secret exposure.
- `review --limit 3` reviewed the three active notes (SOUL.md, MEMORY.md,
  USER.md); `review --limit 1` reviewed the first staged proposal in a new
  Control Room conversation (`6464412cea4b4698b4ea9f0db93eba5a`). Status:
  `reviewed=4`, `pending=784`, no `needs_attention`. First three notes were
  captured in the selected card's default conversation because the initial
  implementation omitted `new_conversation`; subsequent units use separate
  per-unit Control Room conversations.
- Captures appear in the personal Mycelium with normal provenance (same
  personal identity `463351a74e014a1d802c47b28bceab38`; derived notes show
  writer/reviewer cores = the selected conversation card). Memory search
  found the review capture and derived notes.
- Later recall without archive prompt injection: a fresh normal chat turn
  (system prompt 1,014 chars, exactly `[system,user]`, no archive/`Review key`/
  `Noda` strings in the request; captured via temporary loopback provider)
  answered "野田市 (Noda), Japan", "JST (UTC+9) — UTC confuses him", and the
  ideas-are-options preference from the reviewed notes. The post-review answer
  cites inherited history and offers to accept corrections.
- Unit tests (`tests/test_mercury_history.py`): manifest/read-only, notes/
  pending/sessions/search/prompts, redaction, stable keys/bounded prompts,
  init idempotence, capped batches/no reprocessing, stale-processing →
  interrupted, explicit retry, failure record, capture receipt fields.

## Remaining scope / cutover boundary

- Only 4 of 788 units are reviewed (3 active notes + 1 staged proposal); the
  remaining 784 units (72 proposals, 712 session segments, plus any future
  focus units) stay queued for manual/on-demand batches. No full-history
  ingest, no live cutover.
- The archive is an immutable Stage A snapshot; a final incremental archive
  snapshot is still required at cutover, as is agreement on review budget/core
  and ownership of the provider credential path.
- The archived FTS5 trigram auxiliary index warning is recorded; main search
  works and the reader has a LIKE fallback.
