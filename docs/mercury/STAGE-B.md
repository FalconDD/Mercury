# Mercury — Stage B vertical slice

Status at 2026-12-17: **Stage B loopback vertical slice implemented and
exercised against a dedicated personal Control Room host; Stage B gaps closed;
Stage C local exception runner implemented in the isolated Mercury environment.
No cutover has been performed; the running Hermes gateway and worker Control
Room are unchanged.** See [STAGE-C.md](STAGE-C.md) for Stage C.

## Stage B gap closures (2026-12-17)

- **Gateway hook / real Discord entry:** inspected the committed
  `gateway/run_turn.py`; the earlier failed edit was only a duplicate-import
  amend (the import was already present), not a missing branch. The real bug
  found by exercising the Discord entry was that `handle_mercury_event` sent
  directly and also returned a dict, making the base adapter try to treat the
  dict as response text. It now returns the reply string to the adapter's
  proven delivery path. Added `tests/gateway/test_mercury_discord_entry.py`,
  using the real `DiscordAdapter` and `GatewayRunner`, and ran a live model
  turn through the same entry: `entry-live-ok`, reply anchor preserved, native
  preagent setup and compression hooks patched to fail were never called.
- **Memory reviewer:** confirmed it is Control Room's Mycelium writer/reviewer
  pipeline (`personal/memory_processing.py`), not Hermes native experiential
  learning. Enabled and approved the reviewer on the Mercury card alongside the
  writer; verified a derived memory note with `reviewed: true` and both writer
  and reviewer cores in provenance. (Some earlier turns were discarded because
  the writer produced no claims, not because review was broken.)
- **Skills ownership:** copied the complete skills tree to
  `/home/aomukai/.local/share/mercury/skills` (659 files, 101 SKILL.md
  including `.archive` and `.curator_backups`; content checksum identical).
  Updated the proxy/config to read this directory; `skills_list` returns 101
  from the Mercury copy; critical bridge scripts are present. A few preserved
  skill docs/scripts still mention Hermes paths or external Mycelium venv
  dependencies (existing dependencies, not a copy gap); they were not rewritten
  because the instruction was not to lose existing skills.
- **Native Hermes isolation:** routed Mercury inbound events in
  `gateway/run_inbound.py` immediately after admission/estop and before native
  pre-turn intercepts, session authority, compression holds, prompt assembly
  and agent setup. Captured the actual Control Room simple-chat request with a
  temporary loopback capture provider/card: messages were exactly
  `[system, user]`, tools `[recall_memories]`, system length 973 chars, with no
  native MEMORY/USER/SOUL snippets or headers. Combined with the Discord entry
  test patching native setup/compression to fail, native experiential memory,
  persona injection and compaction cannot interfere with Mercury's chat path.

Known limits / next work after Stage B are superseded in part by
[STAGE-C.md](STAGE-C.md); live Discord cutover and Stage D remain undone.

## Boundary used

1. **Dedicated personal Control Room host** — stock Control Room code, not a
   fork, on loopback only:
   - port `127.0.0.1:8877`
   - data root `/home/aomukai/.local/share/mercury/mycelium` (`0700`)
   - Mycelium source `/home/aomukai/Ninereeds/Mycelium`
   - user unit `mercury-mycelium.service`
   - personal mind **Hermes** (`59733dfb61c64179a76447754278e401`)
   - card **Mercury · DeepSeek** (`2a5faefab02f4c639970589466ff676d`), model
     `deepseek/deepseek-v4.1-flash-1214`
2. **Mercury tool proxy** — loopback OpenAI-compatible endpoint
   `http://127.0.0.1:8878/v1`, user unit `mercury-tool-proxy.service`.
   The personal card's provider **Mercury Upstream** points here with a
   dummy local key; the proxy forwards model calls to the configured upstream
   using the existing Hermes environment key (never stored in Mercury).
   Control Room's simple-chat still owns fresh-turn context, continuation
   receipts, recall and capture; the proxy adds and executes Mercury's
   ordinary chat tools and returns one final reply to Control Room.
   Because Control Room classifies an `openai-compatible` provider as
   external, the personal card once needed a remembered `allow` memory-access
   decision in the personal data root (explicitly chosen, not local-by-default).
   *Superseded 2026-12-24:* the blocking decision is gone — Control Room shows an
   informational notice instead and consults no decision, so nothing is granted or
   needed (see [CONTROL-ROOM-MEMORY-NOTICE.md](CONTROL-ROOM-MEMORY-NOTICE.md)).
3. **Mercury chat path** — `mercury/gateway.py` plus a one-line hook in
   `gateway/run_turn.py`, disabled unless `MERCURY_CHAT_ENABLED=1`.
   It maps each Discord (chat, thread, user) to one Control Room conversation
   in Mercury's operational state DB, reads the existing browser-pairing HMAC
   read-only, sends the current user message and supported attachments to
   the dedicated host's `POST /api/mycelia/<mind>/simple-chat`, and delivers
   the reply through the existing Hermes Discord adapter. On this branch
   Hermes' native agent loop, native experiential memory, soul prompt and
   compaction are not used.
4. **Ordinary chat tools** in the proxy:
   - `skills_list`, `skill_view` — read the existing user skills directory
     (`~/.hermes/skills` for this slice; 101 entries including `.archive`).
     Chat mode does not expose a local shell; skills guide conversation or
     a worker delegation.
   - `worker_memory_read` — read-only search of worker Mycelium via the
     existing worker Control Room memories route.
   - `lantern_worker_start/status/cancel/steer` — existing worker Control Room
     routes: IDE `native/start`, `events`, `cancel`, `steer`; Workbench
     `simple-chat` run in a background thread. A dispatch id is returned
     immediately and no polling loop is started; status is checked on demand.
     A steer names that dispatch's original id even after a Control Room
     rollover, follows the continuation chain to the turn running now, and
     creates no new dispatch, conversation or turn; the host's acceptance is
     reported separately from delivery, which its steer route cannot confirm.

No Control Room repository changes and no new Control Room endpoints were
added. Mercury operational state (conversation map and dispatch records) is
in `/home/aomukai/.local/share/mercury/mercury.sqlite3`.

## Files added

- `mercury/control_room.py` — small loopback client for existing routes and
  read-only browser-pairing HMAC.
- `mercury/proxy.py` — loopback OpenAI-compatible tool proxy and dispatch
  records.
- `mercury/gateway.py` — Discord-to-Control-Room chat adapter helper.
- `gateway/run_turn.py` — `MERCURY_CHAT_ENABLED=1` early branch.
- `scripts/setup_stage_b.py` — idempotent personal-host setup using existing
  routes; writes non-secret `~/.local/share/mercury/config.json` (`0600`).
  *Since 2026-12-24* it selects the conversation and local cores from the **main
  registry** (`--registry-root`/`--registry-port`, `--conversation-card`,
  `--local-card`; default `Qwen・Local`) instead of creating a personal
  `Mercury Local · Qwen4` card ([CORES.md](CORES.md)).
- `tests/test_mercury_stage_b.py` — unit tests for skills path safety,
  thread keys, attachment conversion, dispatch mapping, tool loops and
  recall passthrough, and memory-failure messaging.

## Verification evidence (actual runs)

- Dedicated personal host active; personal mind and card created; provider
  verified. (The memory-access decision this line recorded was replaced by an
  informational notice on 2026-12-24 and is no longer consulted.)
- Simple-chat turn returned a normal reply; outbox had 2 sealed rows
  (`sealed` x2); personal Mycelium memories route returned entries with
  `origin: chat`, `scopeId` = personal mind, model/provider provenance
  (`Mercury Upstream`, `deepseek/deepseek-v4.1-flash-1214`).
- Memory processing writer enabled on the Mercury card with destination
  approval; a "hojicha" exchange stored a derived memory note with
  `derivedMemory` provenance (`reviewed: false`), counts `stored: 1`.
- Follow-up turn recalled the previous user message; after restarting
  `mercury-mycelium.service`, the stored Discord conversation continued and
  remembered the prior exchange.
- Proxy tool loop called `skills_list` and reported 101 skills with examples.
- `worker_memory_read("Sanctuary gear", limit=2)` returned 2 memories.
- IDE worker dispatch started immediately and returned a dispatch/session;
  a normal Mercury chat turn completed in 2.9 s while that worker ran;
  on-demand status later showed `completed` with answer `comet`. Earlier
  small dispatch also completed with answer `mercury`.
- Gateway path exercised with a fake Discord adapter: reply delivered with
  reply anchor; second turn over the same fake thread answered from the
  previous turn; memory-unavailable error path sends a truthful failure and
  says nothing was saved.
- Unit tests: `Ran 8 tests ... OK` (Stage B suite), plus Stage C suite and
  real DiscordAdapter entry test; see [STAGE-C.md](STAGE-C.md).

## Remaining limits after gap closures

- Personal-host memory writer and reviewer are enabled and approved on the
  Mercury card; writer and reviewer review was verified with `reviewed: true`
  provenance. Exchange capture, sealing, retrieval and continuation receipts
  continue to work.
- Native Hermes experiential memory, persona injection and compaction are
  bypassed by the early Mercury inbound route; see the gap-closure section and
  [STAGE-C.md](STAGE-C.md).
- Live Discord cutover is not done; the Hermes gateway is untouched and the
  Mercury hook is off unless `MERCURY_CHAT_ENABLED=1`. Discord attachment
  parity has not been exercised against a live event.
- Workbench dispatch uses the existing synchronous worker simple-chat route
  in a background thread; there is no worker-side cancel route for it. IDE
  dispatch exposes start/events/cancel.
- Stage C local mode, commands, queueing, ripcord and fallback are implemented
  and recorded in [STAGE-C.md](STAGE-C.md); live cutover and Stage D remain.
- Skills now live in Mercury's own state directory
  `/home/aomukai/.local/share/mercury/skills`; a few preserved skill files
  mention Hermes paths or external Mycelium venv dependencies and were not
  rewritten.
- The temporary upstream secret read path is the existing
  `~/.hermes/.env` (`OPENROUTER_API_KEY`), read at runtime by the proxy; no
  credential is committed.
