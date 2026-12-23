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

## Stage C decisions

- **Local execution boundary:** local tasks use the dedicated personal Control
  Room host's established native OMP runtime (`omp-model-e394…`) with a
  disposable granted workspace; Control Room owns the actual working loop,
  approvals, ripcord/rollover, steering and capture. Mercury owns durable host
  state, commands, queuing, finalization and return to chat. This avoids a
  second agent loop and a second capture writer. If "existing Hermes working
  loop" was intended to mean Hermes's `AIAgent` specifically, confirm before
  release.
- **State machine:** durable `local_tasks` in Mercury operational SQLite with
  `STARTING_LOCAL_TASK -> LOCAL_TASK_ACTIVE -> FINALIZING_LOCAL_TASK -> CHAT`,
  requests recorded by the proxy and validated by the host after the chat turn;
  one active task per conversation.
- **Queued conversation:** ordinary messages while a task is active are
  queued by default and processed after terminal status; `/steer` is separate
  and never becomes ordinary chat. OMP lacks mid-turn steering, so `/steer`
  uses Control Room's documented fallback as the next local-task step.
- **Ripcord:** native `/ripcord`, verified `/rollover` and `resumeFrom` restart
  the same task conversation in fresh context; the internal
  `python3 /runtime/ripcord.py` approval is auto-granted, while other tool
  approvals require explicit `/approve` or `/deny`.
- **Failure isolation:** when personal Control Room is down, chat reports
  recall unavailable truthfully and local tasks use a bounded read-only local
  fallback with the configured upstream model; no invented memory, no restart
  side effects, no Mycelium capture while down. A fallback interrupted by a
  gateway restart is reported as interrupted.
- **Stage B gaps closed:** real DiscordAdapter entry tested; Control Room
  Mycelium reviewer enabled/verified; skills copied to Mercury's own state dir
  (659 files/101 SKILL.md);Mercury inbound routing moved before native
  pre-turn/session/compression/prompt machinery and an actual simple-chat
  request captured with no native MEMORY/USER/SOUL blocks.

## Stage C / core / Stage D decisions

- **Local execution boundary (approved):** reuse the dedicated personal
  Control Room host's established native runtime instead of a competing Hermes
  execution loop. Local task records `core_id`; `native/start` receives
  `presetId` from the explicit local core selection.
- **Core source of truth:** Control Room configured core cards are the
  single source for available models; Mercury keeps only explicit selections in
  `core_selections` and per-card conversation mappings. No separate model/
  provider registry, no automatic router. Discord `/cores` / `/core
  conversation|local|worker <name>` selects explicitly; identity and
  continuity of the personal mind are unchanged across selections.
- **Hard dependency:** personal Control Room unavailable may make Mercury
  temporarily unavailable and requires external recovery; the earlier read-only
  upstream fallback runner was removed. Worker unavailable keeps chat running
  and returns a clear worker-tool error; local agentic mode remains available
  for maintenance once explicitly commissioned.
- **Stage D reader/review:** historical archive is immutable and opened
  read-only; deterministic priority units (`note`, `pending`, bounded focused
  `session` segments) live in Mercury operational state; manual capped review
  batches feed only a bounded redacted prompt through Control Room simple-chat
  capture (`new_conversation=True`), with stable review keys, attempt/receipt
  state, stale-processing interruption, explicit retry and no reprocessing.
  No archive-wide prompt injection; verified later recall from reviewed notes.
- **Stage C gaps closed earlier:** real DiscordAdapter entry tested; Control
  Room Mycelium reviewer enabled/verified; skills copied to Mercury's own state
  dir (659 files/101 SKILL.md); Mercury inbound routing before native
  pre-turn/session/compression/prompt machinery and an actual simple-chat
  request captured with no native MEMORY/USER/SOUL blocks.

## Open decisions to consult on

1. **Cutover timing:** no production cutover until results are reviewed and a
   transition agreed; live Hermes gateway and worker Control Room untouched.
2. **Personal Control Room host lifecycle:** currently user units
   `mercury-mycelium.service` and `mercury-tool-proxy.service`; confirm
   supervision/upgrade policy at cutover.
3. **Review budget/priority policy:** 788 units initialized; 4 reviewed as
   evidence (3 active notes + 1 staged proposal). Agree review core, batch
   budget, and whether staged proposals/persona notes should be prioritized
   differently before continuing.
4. **Provisioned cards:** personal host has `Mercury · DeepSeek` (memory writer and
   reviewer only). *Superseded 2026-12-24:* conversation and local cores come from the
   **main registry** (`Qwen・Local` by default), not from a personal card — see
   [CORES.md](CORES.md) and `scripts/setup_stage_b.py`; the personal `Mercury Local ·
   Qwen4` card is no longer created or selected. Worker selection defaults to
   `Qwen・Local`. Additional conversation cards are operator-created in Control
   Room; none were left behind from the temporary Alt test card (archived).
5. **Provider credentials:** proxy still reads the existing Hermes env
   upstream key; Mercury should own its provider credential path at cutover.
6. **Repository visibility:** remain private until Andi chooses public.

## Non-goals reaffirmed

No automatic router/Fugu, no model training/weight editing, no new memory
algorithm/category schema/summarizer/consolidation pipeline, no forced persona
or compulsory skill rewriting, no implicit import of worker project memories.
