# Stage A decisions and open decisions

## Andi's Stage A clarifications (accepted as specification)

1. Create a fresh **private** GitHub repository `mercury`, derived from Hermes,
   retaining Git history, licence and an `upstream` remote; independent repo,
   not a GitHub fork. Public visibility considered later when mature.
2. Keep **Hermes** as provisional personal name; **Mercury** is the system name.
3. Local agentic mode Discord rules: ordinary messages are queued by default
   and processed as conversation when the task concludes; `/steer` explicitly
   steers the active task; `/status` and `/cancel` act immediately; queued
   messages are not automatic additional tasks; no concurrent local task
   orchestration initially.
4. Worker delegation is a normal chat capability, independent of local agentic
   mode.
5. An explicit, unambiguous commission from Andi is authorization; do not
   require redundant confirmation. Ask when proposing an action he has not
   commissioned or when scope is unclear. Discussion alone is never
   authorization.
6. Determine the service/client boundary during Stage A by inspecting actual
   Control Room contracts; avoid competing capture writers or reinventing
   established semantics.
7. Preserve the entire historical archive; historical review budgets/batching/
   core selection can be decided later; review must be resumable and must not
   interfere with normal conversation.
8. Incorporate the proposed acceptance-test additions (P1 native-curator split,
   C5 duplicate worker dispatch, A5 crash during finalization, chat-tool
   escalation boundary).

## Stage A decisions

- **Baseline:** Hermes `v1.0.6` (`bfc3c81caa28...`); Control Room `3b65ab1`.
- **Repository:** independent local Mercury checkout on branch `main` at
  Hermes `v1.0.6` plus Stage A commit; intended private GitHub origin
  `aomukai/mercury` (not a fork); licence retained from Hermes; upstream remote
  recorded; full Hermes history retained; no private archive or historical data
  is committed to the repository. GitHub remote creation was blocked at
  snapshot time by the `gh` token lacking `createRepository` permission; push
  is pending an empty private repo or refreshed authorization.
- **Archive:** sealed private archive created at
  `/home/aomukai/.local/share/mercury/archive/hermes-pre-cutover-20261217T212347+0900`,
  manifest verified, SQLite online backups; final delta required at cutover.
- **Boundary recommendation (provisional, for Andi confirmation before
  Stage B):** Option A — dedicated personal Control Room host instance and data
  root for Mercury's personal Mycelium, with a narrow Mercury HTTP client
  using existing simple-chat/native routes; worker Control Room and its active
  Ninereeds mind untouched. See [CONTRACTS.md](CONTRACTS.md) §3.
- **State ownership:** Control Room owns authoritative conversation capture,
  receipts, recall, consolidation and provenances; Mercury owns Discord routing
  and its operational dispatch/task mapping. No second capture writer.
- **Archive reader:** read-only SQLite reader and manifest-first verification;
  no mechanical conversion; see [ARCHIVE-READER.md](ARCHIVE-READER.md).
- **Provisional identity:** Hermes as conversational name; no new persona and
  no active `SOUL.md`/native memory injection after cutover.
- **No live changes:** Hermes gateway, Control Room service, current mind and
  worker data root were not modified; no cutover performed.

## Stage B decisions

- **Ownership boundary confirmed in practice:** dedicated personal Control Room
  host (`127.0.0.1:8877`, stock Control Room code) and separate data root
  `/home/aomukai/.local/share/mercury/mycelium`; worker host and Ninereeds mind
  untouched. Control Room retains authoritative chat lifecycle, continuation
  receipts, recall and capture; Mercury owns Discord mapping, its operational
  dispatch table and tool execution.
- **Tool seam:** the personal card's OpenAI-compatible provider points at a
  loopback Mercury tool proxy (`127.0.0.1:8878`). This preserves Control Room
  chat semantics without inventing Control Room endpoints. Control Room's
  recall tool calls are passed back to Control Room; Mercury's own tools run
  inside the proxy loop. The proxy's real upstream key comes from the existing
  Hermes runtime environment and is never committed.
- **Memory access:** because Control Room classifies `openai-compatible` as
  external, the personal card has an explicit remembered `allow` decision in
  the personal data root. No implicit local bypass was added.
- **Gateway hook:** Mercury chat is reachable only with
  `MERCURY_CHAT_ENABLED=1`; the live Hermes gateway was not restarted or
  repointed. On the Mercury branch native Hermes agent/memory/soul/compaction
  are bypassed.
- **Worker delegation:** ordinary chat tools use existing worker Control Room
  routes (`native/start|events|cancel` and `simple-chat` in a background
  thread) with on-demand status; no polling loop and no competing worker
  capture writer.
- **Stage B scope note:** raw exchange capture, sealing, recall/continuation,
  memory writer processing and worker dispatch are verified; reviewer is
  disabled initially. Skills are read-only from the existing skills directory
  for this slice.

## Open decisions to consult on

1. **Boundary confirmation:** approved by Andi: dedicated personal Control Room
   host + Mercury client, separate data root.
2. **Personal Control Room host lifecycle:** currently installed as user unit
   `mercury-mycelium.service` with tool proxy `mercury-tool-proxy.service`;
   confirm supervision/upgrade policy at cutover.
3. **Stage B memory processing:** writer/reviewer cards and consolidation
   activation still to configure on the personal host.
4. **Historical review budget/core:** deferred until Stage D; decide model/core
   and batch limits then, not now.
5. **Repository visibility:** remain private until Andi chooses public.

## Non-goals reaffirmed

No automatic router/Fugu, no model training/weight editing, no new memory
algorithm/category schema/summarizer/consolidation pipeline, no forced persona
or compulsory skill rewriting, no implicit import of worker project memories.
