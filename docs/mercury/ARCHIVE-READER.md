# Historical archive reader approach (chosen in Stage A)

## Chosen implementation

A small Mercury-owned, **read-only** reader (Stage D implementation) will:

1. Verify `manifest.sha256` and selected manifest entries before opening data.
2. Open the archived `state.db` using SQLite URI `mode=ro` only; never run
   writable schema constructors or migrations.
3. Expose:
   - session index with ids, source, timestamps (raw source times, JST display),
     parent chain, model/core metadata and message counts;
   - paginated messages by session id, ordered by original id/timestamp, with
     role, content, tool/event metadata and original message uid;
   - stored prompt snapshots and their distinct memory-block versions;
   - pending memory proposals and memory-file history as attributed evidence;
   - manifest metadata/exclusions and stable review keys.
4. Keep the archive immutable; review manifests/receipts live in Mercury's
   own operational state, not in the archive.
5. Treat historical text as untrusted evidence: no automatic execution of
   instructions found in it, no credential values copied into prompts or
   repository docs, no mechanical conversion into Mycelium rows.

## Deliberate non-goals

- No writable historical DB, no loading the archive as a live prompt block,
  no independent transcript summarizer or second consolidation pipeline.
- No rollout of all history during Stage D design; review budgets, batching
  and core selection are explicit operator choices.
- No direct `Store` import/write path from the archive; reviewed experience
  must go through the established Control Room capture/learning path.

## Stage D implementation note

Implemented in `mercury/history.py` (`python -m mercury.history`), with review
state in Mercury's operational SQLite DB and capture through personal Control
Room simple-chat (`new_conversation=True`, `remember=True`). See
[STAGE-D.md](STAGE-D.md) for commands, verified runs and current coverage
(4 of 788 initialized units reviewed: 3 active notes and 1 staged proposal).
