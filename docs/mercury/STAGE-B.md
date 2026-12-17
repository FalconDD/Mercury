# Mercury — Stage B vertical slice

Status at 2026-12-17 21:5x JST: **Stage B loopback vertical slice implemented
and exercised against a dedicated personal Control Room host. No cutover has
been performed; the running Hermes gateway and worker Control Room are
unchanged.**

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
   external, the personal card has a remembered `allow` memory-access
   decision in the personal data root (explicitly chosen, not local-by-default).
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
   - `lantern_worker_start/status/cancel` — existing worker Control Room
     routes: IDE `native/start`, `events`, `cancel`; Workbench `simple-chat`
     run in a background thread. A dispatch id is returned immediately and
     no polling loop is started; status is checked on demand.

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
- `tests/test_mercury_stage_b.py` — unit tests for skills path safety,
  thread keys, attachment conversion, dispatch mapping, tool loops and
  recall passthrough, and memory-failure messaging.

## Verification evidence (actual runs)

- Dedicated personal host active; personal mind and card created; provider
  and memory-access decision verified.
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
- Unit tests: `Ran 7 tests ... OK`.

## Known limits / next Stage B work

- Personal-host memory processing writer is enabled on the Mercury card and
  approved; a derived note was stored with `derivedMemory` provenance
  (`writer` core, `reviewed: false`). Reviewer is disabled initially; enabling
  and verifying review is a later choice. Exchange capture, sealing,
  retrieval and continuation receipts are working.
- Live Discord cutover is not done; the Hermes gateway is untouched and the
  Mercury hook is off unless the flag is set. Discord attachment parity has
  not been exercised against a live event.
- Workbench dispatch uses the existing synchronous worker simple-chat route
  in a background thread; there is no worker-side cancel route for it. IDE
  dispatch exposes start/events/cancel.
- Stage C local agentic mode, `/steer`, `/status`, `/cancel` and queueing are
  not implemented in this slice.
- Skills are read from the existing Hermes skills directory for this slice;
  before cutover Mercury should own a copied/configured skills directory
  while preserving skill provenance.
- The temporary upstream secret read path is the existing
  `~/.hermes/.env` (`OPENROUTER_API_KEY`), read at runtime by the proxy; no
  credential is committed.
