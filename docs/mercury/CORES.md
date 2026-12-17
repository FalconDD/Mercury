# Mercury — Control Room core cards and explicit selections

Status at 2026-12-17: **core-card integration implemented and exercised in the
isolated Mercury environment. No production cutover.**

## Source of truth

Mercury does not maintain a model or provider registry. `mercury/cores.py`
reads the active cards from Control Room's `/api/core-presets` on two hosts:

- **Personal Control Room** (`127.0.0.1:8877`, dedicated data root
  `~/.local/share/mercury/mycelium`): conversation candidates and local
  agentic-mode candidates.
- **Worker Control Room** (`127.0.0.1:8765`, existing worker installation):
  worker delegation candidates. Worker cards are read live when available.

Card eligibility is derived from the cards themselves, not from a Mercury
list:

- **Conversation**: personal card with an `openai-compatible` endpoint and a
  model (the card points at Mercury's loopback proxy).
- **Local agentic**: personal card with a CLI/runtime binding that is present
  in Control Room's `/api/ide-runtimes`.
- **Worker**: any active worker card with a model/runtime/endpoint binding.

Mercury stores only the explicit selection (`core_selections` table in
`~/.local/share/mercury/mercury.sqlite3`: `scope`, `core_id`, `core_name`,
`host`, `updated`). It does not copy model lists, keys or provider config.

## Explicit selection — no automatic router

Discord commands (implemented in the early Mercury inbound route, before any
Hermes native session/prompt machinery):

- `/cores` (or `/core`) lists personal and worker cards discovered from
  Control Room, marks the current selection, and shows unavailable instances.
- `/core conversation <name-or-id>` selects the conversational core.
- `/core local <name-or-id>` selects the core used by future local agentic
  tasks (an active task keeps its recorded `core_id`).
- `/core worker <name-or-id>` selects the core used by future worker
  dispatches.
- `/core set <scope> <name-or-id>` is accepted as the same explicit selector.

If no selection exists, or the selected card was archived/removed, chat and
tool operations return a clear reselect error. Nothing is auto-selected and
there is no automatic routing. The proxy also exposes a read-only `cores_list`
tool so Mercury can answer questions about available cards without switching
them. `lantern_worker_start` accepts an optional explicit `core` argument; an
omitted argument uses the selected worker core.

## Identity and continuity

- The personal mind id (`59733dfb61c64179a76447754278e401`) and its personal
  Mycelium are never changed by a core selection.
- `core_conversations(thread_key, core_id, conversation_id)` stores Control
  Room conversation mappings per Discord thread *and* card. Switching
  conversation cards starts/uses that card's mapping; switching back resumes
  the old card mapping/continuation. Old histories remain in the same personal
  Mycelium.
- Worker selections never touch the project Mycelium/mind identity; each
  dispatch records its `core_id` so existing dispatches keep their card.
- Local tasks record `core_id` and call Control Room `native/start` with
  `presetId`; the producer/memory provenance remains the same personal mind.

## Personal versus worker failure

- **Personal unavailable:** Control Room is a hard dependency. Chat reports
  personal Mycelium unavailable and saves nothing; local agentic mode does not
  start. Recovery is external. The earlier read-only fallback runner was
  removed; Mercury has no parallel inference or memory architecture.
- **Worker unavailable:** personal Control Room remains up, so conversation
  and core discovery continue normally. Worker delegation tools return a
  clear "Worker Control Room is unavailable; chat continues, and no worker
  task was started" error instead of crashing the turn or substituting
  another card. Mercury can still use local agentic mode on the personal
  instance to investigate/maintain the worker within an explicitly
  commissioned task.

## Verification performed (isolated Mercury environment)

- Provisioned the personal local card `Mercury Local · Qwen4`
  (`153bcaa1b4774ddf8e76850cb3ec758f`) with `cli=omp-model-e394c33d8801adc9f4e502c5`
  discovered from `/api/ide-runtimes`; setup selected conversation
  `Mercury · DeepSeek`, local `Mercury Local · Qwen4`, worker `Qwen・Local`.
- `/cores` returned both hosts' cards and explicit selections; `/core
  conversation Does Not Exist` failed with a clear unknown-card error.
- Created a temporary second personal conversation card `Mercury · DeepSeek
  Alt` (same loopback provider, model `deepseek/deepseek-v4.1-flash`), ran a
  real chat turn on the original (`core-original-ok`), selected Alt, ran
  `core-alt-ok`, switched back, ran `core-return-ok`; the original card mapping
  was reused, Alt had its own conversation mapping, and every call used the
  same personal mind id. The Alt card was archived and the original selection
  restored afterwards.
- Local live task started with `presetId=153bcaa1…` (task `core_id` recorded),
  read `core_probe.txt` and completed with `core-local-ok-77`.
- Worker selection switched to `DS 4.1Flash・OpenRouter` and a real Workbench
  dispatch completed `core-worker-ok` with that card's `core_id`; selection
  was restored to `Qwen・Local`.
- Unit tests: discovery/no-registry, missing-selection error, archived-card
  error without auto-replacement, per-core conversation continuity with the
  same mind, worker-down error while personal discovery/selection works.
