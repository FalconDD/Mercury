# Mercury integration contracts and boundary map (Stage A)

This is a source-level map of the running v1.0.6 Hermes installation and the
Control Room checkout at `3b65ab1`. It records what exists; it does not change
either installation.

## 1. Hermes paths

### Discord gateway and delivery

- Platform plugin: `plugins/platforms/discord/adapter.py` — `DiscordAdapter`
  (line 689), `_dispatch_discord_message` (1228), `_handle_message` (5427),
  `send` (2518), edit/delete handlers (1341/1357).
- Gateway orchestration: `gateway/run.py`, `gateway/run_turn.py`,
  `gateway/session.py`, `gateway/session_transcript.py`,
  `gateway/session_recovery.py`, `gateway/session_prune.py`,
  `gateway/run_resume*.py`, `gateway/run_compression_hold.py`.
- Discord is a plugin platform, not a core module. `plugins/platforms/discord/`
  must be preserved for Mercury's gateway surface; no gateway-side rewrite is
  required for Stage A.

### Prompt assembly and identity

- `agent/system_prompt.py`:
  - `build_system_prompt_parts` (789) and `build_system_prompt` (855) assemble
    the prompt from parts.
  - `_memory_parts` (563) injects built-in `MEMORY.md`/`USER.md` blocks plus
    the optional external provider block.
  - `_identity_parts` (591) loads `SOUL.md` or the default identity.
  - `_guidance_parts` (600), `_context_files_part` (768), and
    `prompt_builder.build_skills_system_prompt` (1295) supply guidance,
    context files and the skills index.
- `agent/prompt_builder.py`: `build_memory_guidance` (200),
  `build_skills_system_prompt` (1295), `load_soul_md` (1586),
  `build_context_files_prompt` (1833).
- `agent/system_prompt.py` is the main seam for replacing native
  memory/persona/summary injection with Mercury's minimal bootstrap.

### Native memory and experiential learning

- Built-in stores: `tools/memory_tool.py`, `tools/memory_tool_store.py`; small
  capped `MEMORY.md`/`USER.md` files under `~/.hermes/memories/`.
- External provider lifecycle: `agent/memory_provider.py` (`MemoryProvider`,
  line 77) and `agent/memory_manager.py` (`MemoryManager`, line 227). Only one
  external provider is allowed; built-in memory is additive, so this hook
  alone is not a complete replacement.
- Background review: `agent/background_review.py` (fork/spawn at 1514;
  prompt modes include memory-only, skill-only and combined); writes to memory
  and skill stores.
- Learning graph/telemetry: `agent/learning_graph.py` (skill nodes, memory
  cards and edges); `agent/monitoring/memory_health.py`.
- Native compaction: `agent/context_compressor.py` and
  `agent/context_compressor_*.py`; used by gateway/session lifecycle.

### Skills and procedural learning

- Tool layer: `tools/skills_tool.py`, `tools/skill_manager_tool.py`,
  `tools/skill_manager_guards.py`, `tools/skill_manager_scan.py`,
  `tools/skill_guard*.py`, `tools/skill_lock.py`, `tools/skill_ledger.py`,
  `tools/skill_linter.py`, `tools/skills_hub*.py`, `tools/skills_sync*.py`.
- Agent layer: `agent/skill_utils.py`, `agent/skill_commands.py`,
  `agent/skill_bundles.py`, `agent/skill_preprocessing.py`,
  `agent/skills_index_delta.py`, `agent/review_engine.py`,
  `agent/review_idle_queue.py`, `agent/review_signals.py`.
- User skills in the live installation: 101 `SKILL.md` files under
  `~/.hermes/skills/` (including `mind-reading` and `ninereeds-whisper`).
- The existing skill builder/curator should be retained for procedural value
  and re-examined so routine successful turns do not cause gratuitous edits.

### Worker bridges and existing delegation

- `~/.hermes/skills/ninereeds-whisper/scripts/bridge.py` — Workbench/simple-chat
  path to configured Control Room cards.
- `~/.hermes/skills/ninereeds-whisper/scripts/chat.sh` and `whisper.sh` —
  native IDE sessions through Control Room's existing native routes.
- `~/.hermes/skills/mind-reading/scripts/mind_read.py` — read-only retrieval
  from the Ninereeds personal mind database.
- These are existing working capabilities; Mercury should keep them and
  unify client ergonomics rather than rebuild Control Room backends.

### State, sessions and recovery

- `~/.hermes/state.db` (SQLite WAL; sessions, messages, system_prompts,
  messages_fts, resumable_subagents, delivery_obligations, worker_receipts,
  etc.), `~/.hermes/sessions/`, `~/.hermes/logs/`.
- Operational session/recovery code is spread across `gateway/session_*.py`,
  `gateway/run_resume*.py`, `persistence/` and `hermes_state*.py`.
- Not all operational state is prompted context; do not equate persisted
  transcripts/logs with active memory injection.

## 2. Control Room contracts

### HTTP host and authentication

- `personal/host.py` serves loopback HTTP on port 8765.
- Dispatch enforces a `Host` header match and an HMAC-signed browser pairing
  cookie (`personal/pairing.py`; pairing key in
  `~/.local/share/control-room/personal/browser-pairing.sqlite3`).
- `/api/*` requires the pairing cookie; there is no service-token/API-key
  authentication contract for a second local process.
- Relevant routes:
  - `/api/mycelia/<32-hex-mind>/simple-chat[/<conversationId>][/memory-consent]`
    — `SIMPLE_CHAT_ROUTE` at `host.py:46`; handler `simple_chat` at 556.
  - `/api/mycelia/<mind>/native/...` — `NATIVE_ROUTE` at 40; start, history,
    events, decide, cancel, steer, rollover, ripcord.
  - `/api/mycelia/<mind>/memories` and memory settings/retrieval routes.
  - `/api/mycelia` returns only the singleton active personal mind.
- The host's `SCOPE_ROUTE` rejects any mind id that is not the current active
  `personal_ai` singleton (`host.py` around 655–660).

### Simple chat, continuation and receipts

- `personal/simple_chat.py`: `SimpleChat` constructed from
  `(data_root, library, presets, providers, conversations, plan)`.
- `_memory_preamble` (719) sends orientation plus `core_presets.identity_anchor`;
  it does not inject recalled excerpts. The model calls `recall_memories`.
- `turn` (743) guards one active reply per conversation; `_continuation` (769)
  waits (default 45 s) for the previous exchange's `outbox` rows to be sealed
  with receipts; `_session_recall` (797) resolves receipts through Mycelium.
- For a native remembered turn, `_turn` (802–915) clears local summaries/recent
  transcript and sends the current input plus the established
  `[New session]` / `[Continuation]` signal. This is the required Mercury chat
  semantics; do not introduce a rolling transcript window or injection.
- `_record_memory` calls `Conversations.record_exchange` when remember is on.

### Native approvals and the operator YOLO window

Read at Control Room `f2827a2`: the native approval contract a conversation turn
is answered through, and what Mercury must (and must not) do with it.

- Approval events are served by `GET /api/mycelia/<mind>/native/<sessionId>/events`
  (one page; `after` is the exclusive cursor). Each `type="approval"` event
  carries `autoApprovable`, the host's own strict boolean policy verdict
  (`AUTO_APPROVABLE_METHODS` minus `grantRoot`/`networkApprovalContext`). Only a
  host-sent `true` is auto-approvable: a missing (legacy host), `false`,
  malformed or unknown value is a **mandatory human confirmation**.
- `POST /api/mycelia/<mind>/native/<sessionId>/decide` answers one request with
  `{requestId, decision}`, plus an optional `approval` field naming who answered
  (`f2827a2`). Omitted `approval` takes the host's `"operator"` default — the
  authenticated manual path, and the only form a host predating the field
  accepts, because the host rejects unexpected JSON fields. `approval="auto"`
  is the operator-scoped YOLO window acting on its own, and the host refuses it
  for any request it did not mark auto-approvable.
- A refused decision returns a bare HTTP 400 that does **not** say whether the
  request was consumed or is still pending. Neither Mercury caller may assume a
  refusal settled anything: the host's own event log is the authority
  (`conversation.host_request_resolved`), and only a request the host no longer
  holds is dropped.

Mercury obligations (this integration):

- Preserve `autoApprovable` (normalised to a strict bool) on the pending
  approvals it stores, so a later poll or the out-of-band button resolver reads
  the same verdict.
- Auto-approve only when the operator YOLO toggle is *eligible* **and** the host
  marked the request `autoApprovable: true`; otherwise present the ordinary
  interactive card, always.
- Reconfirm the 3-hour window only for an otherwise auto-approvable request; a
  human-only request is always individual and never offers a reconfirm.
- The manual `/approve` and `/deny` path (and the card's own operator press)
  omits `approval`, so it stays valid against a legacy host.
- Answer the automatic path with `approval="auto"`, and on a 400 verify against
  the host's own state before dropping: a still-pending or unreadable request is
  re-presented as the ordinary card, never silently lost.

### Conversations and capture

- `personal/conversations.py`: `Conversations` (line 107).
  - `__init__` takes an **exclusive** `personal-host.lock` in the data root and
    refuses if another process already owns it. This is a verified constraint
    against sharing an active worker data root from a Mercury process.
  - `record_exchange` (204): writes a complete turn, provenance, outbox capture,
    queues memory processing and wakes the memory worker.
  - `record_delegation` (255): delegated execution has separate deterministic
    chat/turn ids and provenance; idempotent per execution id.
  - `recover` (143) marks interrupted running turns; `finish_native` (702)
    finalizes native turns.
- Memory processing worker: `personal/memory_processing.py`; model calls via
  `personal/memory_models.py` (`MemoryModels`, 178) and the standalone
  `control-room-memory-worker` stdio protocol (`memory_models.py:556`), which is
  a one-exchange-at-a-time processing worker authenticated per SSH channel.
  It is not a conversation host or general client API.

### Person and mind identity

- `personal/memories.py`: `Library` (106) owns the data root catalog;
  `personal_ai()` (276) returns the singleton active mind;
  `require_personal` (627) allows only that singleton; `minds` (360) lists
  registered usable minds; `switch_mind` (452) changes the active singleton.
- A dedicated personal Mycelium for Mercury therefore must not be assumed to
  share the worker's active Ninereeds mind; switching the worker's active mind
  would be a worker-visible change and is not a safe integration boundary.

### Mycelium store semantics

- Control Room imports the native store from the configured Mycelium source
  (`/home/aomukai/Ninereeds/Mycelium/mycelium`: `store`, `memory`, `retrieval`,
  optional `associations`). `Library` validates source isolation and opens the
  per-mind SQLite store.
- Capture, deduplication, provenance, receipts, consolidation
  (`personal/consolidate_cells.py`) and dream work are already implemented in
  Control Room. Mercury must call these contracts, not write hyphae directly
  or create a parallel memory/consolidation pipeline.

## 3. Service/client boundary: options and recommendation

| Option | Mechanism | Assessment |
|---|---|---|
| **A. Dedicated personal Control Room host + Mercury client (recommended)** | Run an independent Control Room host/data root/port for Mercury's personal Mycelium; Mercury uses the existing `/api/mycelia/<mind>/simple-chat` and native routes, continuing to own only Discord/gateway/client plumbing. | Reuses established chat/receipt/capture/continuation/delegation semantics in the actual owning process; keeps the worker Control Room and Ninereeds mind untouched; no second capture writer; dependency direction Mercury → Control Room. Requires a Mercury-side client and a documented way to obtain/use the existing pairing session (or a separately approved narrow local credential mechanism); no new Control Room endpoint is invented. |
| B. Direct in-process imports of Control Room `Library`/`Conversations`/`SimpleChat` | Mercury process imports Control Room modules against a data root. | Blocked for the worker's active root by `personal-host.lock`; would make Mercury depend on internal Python modules and schema, and risk competing writers if the host were also running. Rejected as first boundary. |
| C. New Control Room service-token/API endpoint | Add a small authenticated non-browser contract to Control Room. | Would be an endpoint/API invention and a Control Room change; keep as a fallback only if reusing the existing pairing contract proves unsuitable, with Andi's approval. |
| D. Direct Mycelium store + Mercury-owned continuation/capture | Build a Mercury memory pipeline against the store package. | Reimplements established semantics, risks duplicate capture/consolidation and violates the design's reuse rule. Rejected. |

**Stage A recommendation:** Option A, with the personal Mycelium hosted in a
**separate Control Room instance/data root**, not the worker instance. Mercury
owns the Discord gateway, chat/local-task lifecycle, skills and Lantern Line
client; Control Room owns the personal mind's conversation receipt, capture,
recall, provenance, consolidation and (for IDE tasks) native execution. The
boundary is provisional pending Andi's confirmation of the dedicated-host
deployment and the local authentication approach before Stage B.

### Open details for Stage B

- How Mercury obtains an authenticated Control Room session without weakening
  the loopback pairing guarantee (existing pairing HMAC contract vs a
  separately approved local credential).
- Startup/ownership of the dedicated personal Control Room host alongside
  Mercury; version pinning and compatibility checks.
- Mapping Discord channel/thread/message IDs to Control Room conversation/turn
  IDs and receipts (Mercury operational state; Control Room remains the
  authoritative capture writer).
- Verification that a Control Room outage leaves Mercury's local maintenance
  path operable and reports recall unavailable truthfully.

## 4. Historical archive reader

Chosen approach: a read-only Python reader that opens the sealed archive
`state.db` with SQLite `mode=ro`, exposes paginated session/message/prompt
queries and manifest/pending-material access, and never writes to the archive
or converts rows into hyphae. Details: [ARCHIVE-READER.md](ARCHIVE-READER.md).
