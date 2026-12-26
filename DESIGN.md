# Mercury — design and extraction record

Mercury is assembled from (a) the Mercury-specific integration code already written in the
Hermes donor at `/home/aomukai/mercury/mercury/`, and (b) the components genuinely needed from
Hermes. It is **not** a pruned Hermes. The donor is a donor and a working reference; it stays
intact until the operator replaces the running installation.

## Authority split

| Concern | Authority |
|---|---|
| Core configuration, providers, inference, agentic execution, tool execution, delegation, context management, Ripcord, checkpoints, steering | **Control Room** |
| Memory | **Mycelium** |
| Messenger adapters + transport (delivery, attachments, reconnect) | **Mercury** |
| Control Room / Vesta bridge (stateless chat, task orchestration, cancellation, async completion) | **Mercury** |
| Procedural skill learning and maintenance | **Mercury** (no external marketplaces/databases) |
| Compact tool/skill activity display | **Mercury** |

Mercury must not duplicate Control Room or Mycelium responsibilities.

## Target tree

```
mercury-next/
  pyproject.toml          # package "mercury", src layout, stdlib-only core
  LICENSE                 # MIT (Nous Research) — retained for attribution
  NOTICE                  # module-by-module attribution
  DESIGN.md               # this file
  src/mercury/
    __init__.py           # package docstring + version
    platform.py           # NEW native: the Platform enum (replaces gateway.config.Platform)
    source.py             # NEW native: SessionSource (replaces gateway.session.SessionSource)
    display.py            # EXTRACTED: tool emoji/verb/preview (replaces agent.display.*)
    ...                   # ported integration core (see table)
    __main__.py           # the entry point: config → host → adapters → notifier → serve
    transport/            # BUILT: base (send/ledger/turn loop), delivery, attachments, events, inbound
    platforms/            # BUILT: registry + discord/ (more adapters to be ported)
    skills/               # TO BUILD/EXTRACT: procedural skill learning + maintenance
  tests/
```

## Module disposition — ported integration core

Verbatim port of `donor/mercury/*.py` (23 modules, ~10.9k LOC) into `src/mercury/`. Only four
import sites needed changing (see Compatibility). Roles:

| Module | Role |
|---|---|
| `gateway.py` | Mercury inbound entry, durable busy queue, chat-turn handling, slash commands |
| `proxy.py` | Loopback OpenAI-compatible tool layer for Control Room's simple-chat card |
| `local_tasks.py` | Local agentic task lifecycle (start/steer/cancel/ripcord/approve) |
| `cores.py`, `core_routes.py`, `control_room.py`, `settings.py` | Control Room core directory, selection, HTTP client, settings |
| `notify.py` | Completion-notification sweep and delivery |
| `dispatch_events.py`, `dispatch_view.py` | Worker dispatch records and status rendering |
| `activity.py` | Compact tool/skill activity display |
| `skills.py` | Procedural skill library |
| `commands.py` | Mercury's native slash-command specs |
| `storage.py`, `identity.py`, `history.py`, `provenance.py`, `review.py`, `consumers.py`, `terminal_outcome.py`, `tool_surface.py`, `workshop.py` | supporting stores and helpers |

## Compatibility decisions (donor deps replaced)

| Donor import | Where | Replacement |
|---|---|---|
| `gateway.config.Platform` | `gateway.py:69`, `notify.py:792` | `mercury.platform.Platform` — static enum, no plugin-registry `_missing_` |
| `gateway.session.SessionSource` | `gateway.py:70`, `notify.py:793` | `mercury.source.SessionSource` — the field subset Mercury reads |
| `agent.display.{get_tool_emoji,get_tool_verb,prepare_tool_preview,tool_verb_connector,verb_drops_preview}` | `activity.py:18` | `mercury.display` — extracted closure, inherited deps (`utils.safe_json_loads`, `agent.i18n.t`, `agent.redact.*`, `tools.results.*`) replaced natively |

## Extraction order

1. **Scaffold + port the integration core** (this session) — done: the 23 `mercury/*.py` modules
   are ported, the three donor import sites are redirected to `platform.py` / `source.py` /
   `display.py`, and `pytest` passes (all modules import; no donor-tree import remains).
2. **Transport** — done: `mercury/transport/` (delivery ledger, attachments, events, inbound
   pump, adapter base) and `mercury/host.py` (Mercury's own `MercuryHost` runner protocol,
   replacing the donor's gateway `runner`).
3. **Messenger adapters** — Discord done (`mercury/platforms/discord/` on the Mercury-native base
   + static registry); the rest of the supported set remains.
4. **Skills** — done by the ported `mercury/skills.py`: the procedural skill library
   (list/resolve/view, create/update/patch/write_file/remove_file with rationale+evidence+
   authorization, versioned before/after snapshots, revisions and rollback, and a `main()` CLI).
   The donor's curator/background auto-mutation (`agent/curator*.py`, the usage counter and nudge
   hooks) is **deliberately not carried**: Mercury's library states in its own docstring that
   nothing runs on a successful use or a chat turn, so creation and updates stay exceptional and
   operator-authorised. No external marketplaces or databases, as the authority table requires.
5. **Entry point** — done: `mercury/__main__.py` wires config + host + adapters + notifier.
6. **Verify** — reuse donor tests that verify Mercury behaviour. Done for the core: 23 of the 25
   `donor/tests/test_mercury_*.py` files are ported with only the `gateway.config.Platform` /
   `gateway.session.SessionSource` imports redirected to `mercury.platform` / `mercury.source`
   (**469 passed**). `donor/tests/waiting.py` (`wait_until`) is copied as the shared poll helper.
   Two files are deferred: `test_mercury_isolation.py` (imports `gateway.run` / `hermes_cli.*`) and
   `test_mercury_review.py` (imports `gateway.platforms.event.MessageEvent`/`MessageType`, a
   transport type Mercury has yet to define). Add coverage where a later extraction changes
   behaviour.

   The donor conftest's Hermes-hermetic fixtures are not needed: the Mercury tests use `tmp_path`
   and `monkeypatch` only.

## Transport design (next slice)

The donor's adapter layer is `donor/gateway/platforms/base*.py` — 5,605 LOC of base plus 20 adapter
packages (62,316 LOC). Most of the base serves features Mercury does not carry (TTS, streaming
drafts, exec-approval prompts, clarify, kanban media, slash-confirm). Mercury writes its own small
adapter base and ports the messenger subset of each adapter onto it.

Mercury's own code already fixes the contract it needs from an adapter:

| Call (from the ported core) | Meaning |
|---|---|
| `await adapter.send(chat_id, content, reply_to=...) -> SendResult` | deliver a message |
| `await adapter.edit_message(chat_id, message_id, content)` | update a sent message (activity rail) |
| `adapter.name` | platform label for logs |
| `delivery_evidence(adapter, message_id)` / `mention_for` / `origin_from_source` | `mercury/notify.py` helpers over the adapter |

So the transport slice is:

1. `mercury/transport/base.py` — a Mercury-native `BaseAdapter` ABC providing send / edit_message /
   typing / attachments / a delivery ledger, and a `SendResult`.
2. `mercury/transport/delivery.py` + `attachments.py` — reliable delivery (retry, dedup, evidence)
   and media download/upload, extracted from `donor/gateway/platforms/base_delivery_ledger.py` and
   the attachment paths, trimmed to what Mercury uses.
3. `mercury/transport/inbound.py` — the pump that turns a platform event into a `SessionSource` and
   hands it to `mercury.gateway.handle_mercury_inbound(runner, event, source)`.
4. `mercury/platforms/<name>/` — adapters ported from `donor/plugins/platforms/<name>/` (Discord
   first) onto the Mercury base, registered in a static registry.
5. `mercury/host.py` — the runner object Mercury's `gateway.py` expects (the donor passed the
   gateway `runner`; Mercury defines a narrow protocol: supervised-task spawner, config, adapters).

## Outstanding work (not yet built)

- **Autonomous skill learning / maintenance.** Mercury owns procedural skills
  (`src/mercury/skills.py`: list/resolve/view, plus operator-authorised create/update/
  patch/remove with rationale, evidence, revisions and rollback), but nothing runs on a
  successful use or a chat turn — the donor's curator (`donor/agent/curator*.py`, the usage
  counter and nudge hooks) was deliberately not carried. The authority table puts procedural
  skill learning and maintenance on Mercury, so the missing piece is a consolidator that
  distils repeated successful turns into new or updated skills and prunes stale ones, with no
  external marketplace or database. This is later work, not part of the current cutover.

## Verification

- Static: `python3 -m pytest` in `mercury-next/` (pythonpath=src).
- The ported core is verified by importing every module and by the donor's own Mercury tests
  (`tests/test_mercury_*.py`), copied with the two donor imports redirected and the donor-only
  files deferred. 469 tests pass; the suite takes ~4.5 min (it exercises real HTTP servers and
  polling waits).
- Behaviour is checked against Mercury's intended functionality, not Hermes feature parity.

## Status

- 2026-12-25: skeleton created; integration core copied; `platform.py`, `source.py` written and the
  four import sites redirected; `display.py` extracted (activity rail formats emoji/verb/preview
  exactly as the donor — verified by a differential run against the donor for the rail's inputs,
  the only difference being the donor's runtime emoji registry being empty in a bare harness).
  `pytest` green. Next: the transport slice.
- 2026-12-25: transport seam built. `mercury/transport/` carries `base.py` (`SendResult` +
  `BaseAdapter` ABC: send/edit/typing/evidence, with the delivery ledger bracketing `send`),
  `delivery.py` (the durable delivery ledger: record-attempt → settle, so
  `delivery_evidence(reply_to)` attests a delivered final reply across a restart and reads False on
  an ambiguous crash), `attachments.py` (size cap, filename normalisation, mime/classification,
  bounded url download), `events.py` (`MessageEvent`/`MessageType`, the normalized inbound shape),
  and `inbound.py` (`InboundPump` → `handle_mercury_inbound`). `mercury/platforms/__init__.py` is
  the static adapter registry the Discord package will register into. The deferred
  `test_mercury_review.py` is now ported (its three donor imports redirected to
  `mercury.platform`/`mercury.transport.events`/`mercury.source`); a new
  `tests/test_transport_contract.py` locks the seam. Only `test_mercury_isolation.py` remains
  deferred (it needs donor `gateway.run`/`hermes_cli`).
- 2026-12-25: the runner object written. `mercury/host.py` defines `MercuryHost`, the fraction of
  the donor gateway runner the ported core reaches for: the adapter lookup
  (`_delivery_adapter_for`, fail-closed — a platform with no adapter, or one that is not connected,
  delivers nothing), the supervised-task spawner (`_spawn_supervised`: tracked task, crash logged,
  respawned on capped backoff, `_MAX_SUPERVISED_RESTARTS=5` rapid failures then `on_give_up`, a
  healthy run resetting the count), the busy-path overflow queue (`_overflow_queue` /
  `_stage_next_queued_event`, promoting the FIFO head into the adapter's single pending slot), the
  `_running` flag and the three lazy service slots the core memoises. `tests/test_host.py` (15)
  locks the lookup's fail-closed rows, the queue ordering, and the supervision lifecycle.
- 2026-12-25: the adapter's turn loop written (`BaseAdapter.handle_message`), so the transport
  slice is end to end without a platform: one inbound message runs one turn through Mercury's
  dispatcher (`InboundPump` → `handle_mercury_inbound`) and its answer goes back as the ledgered
  final reply (`metadata={'notify': True}`, anchored to the inbound message id); a message arriving
  while a turn holds the conversation is parked — first follow-up in the adapter's single pending
  slot, later ones in the host's overflow FIFO — recorded durably (`persist_busy_input`) and
  acknowledged, then run in arrival order as each turn ends. A turn that raises still answers
  (`_chat_error_reply`); a refused send is logged, not raised; `cancel_session_turns` ends in-flight
  turns at stop/disconnect (the message is in the durable queue). `MercuryHost.register_adapter`
  now binds the adapter back to the host and `stop()` cancels its turns before disconnecting.
  `tests/test_messenger_runner.py` (6) locks the reply shape, the queueing/ordering rows, the
  durable-record-before-ack ordering, error and refusal paths, and cancellation.
- 2026-12-25: the Discord adapter ported. `mercury/platforms/discord/` carries `DiscordAdapter`
  (`BaseAdapter` subclass) and its registry registration: lazy `require_discord` (no discord.py at
  import), `Intents`/`discord.Client` connect with an on_ready/on_message wiring that fast-fails a
  dead or timed-out login, `_normalize_message` (pure, duck-typed: DM/thread/group chat types,
  `SessionSource` + `MessageEvent` fields, self-mention stripped, attachments downloaded to local
  paths), `_authorized`/`_role_authorized` (user-ID allowlist with `"*"` wildcard + guild-role
  allowlist; roles never admit DMs; no allowlist denies once), `_send_impl` (chunked to 2000 via
  `transport.chunk_message`, thread routing, `allowed_mentions` override, first-chunk reply
  reference, degraded when offline), `edit_message`, `delete_message`, `send_typing`, and
  `_resolve_channel` (cache then fetch). `transport.chunk_message` was added to `base.py` and
  exported from `transport/__init__.py`. `tests/test_discord_adapter.py` (43) locks the chunker,
  the normalizer shapes, the allowlist rows, the on_message gate, connect (ready / login-failure /
  timeout / missing-library, via a stub `discord` module injected into `sys.modules`), send
  (dead-client, empty, chunking, thread target, refusal, reply reference, allowed_mentions),
  edit/delete/typing, and the registry. discord.py is not installed, so connection paths run only
  against the stub.
- 2026-12-25: the entry point written. `mercury/__main__.py` is what the `mercury` console script
  runs: `load_config()` (the core's normalized keys via `cores.load_core_config`, plus the raw
  `platforms` map read from the same `~/.local/share/mercury/config.json` / `MERCURY_CONFIG`),
  `build_adapters()` (one adapter per enabled platform entry — each entry is that adapter's own
  keyword arguments, `enabled` gates it; an entry naming an unregistered platform is skipped with
  an error), `connect_adapters()` (connect each, register only the ones that came up), then
  `_serve`: set `host._running`, `spawn_mercury_notifier` (the notification sweep plus the
  durable-queue replay), and block on SIGINT/SIGTERM before `host.stop()`. A boot with no
  connected platform logs and exits 1 rather than idling. The `platforms` config key is the
  surface: `{"discord": {"enabled": true, "allowed_users": [...], "allowed_roles": [...]}}`,
  the bot token staying in `DISCORD_BOT_TOKEN`. `tests/test_mercury_main.py` (11) locks the
  config merge and env override, adapter construction/gating, the connect→register rows, and both
  exit codes; the CLI reports `--version` and the no-platform path was smoke-run for real.
  Mercury is assembled end to end: core + transport + host + Discord adapter + entry point, and
  the procedural-skill library was already carried by the core port (`skills.py`; the donor
  curator is excluded by design — see extraction order step 4). Remaining: the other messenger
  adapters (step 3) and `test_mercury_isolation.py` (deferred — imports donor `gateway.run` /
  `hermes_cli`).
