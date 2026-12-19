# Mercury — Control Room core cards and explicit selections

Status at 2026-12-19: **core selection unified on the MAIN Control Room
registry; conversation and local turns bind the resolved registry definition
per turn. No production cutover.** The personal host does not yet implement the
execution contract below, so a live Vesta turn fails clearly until it does.

## Source of truth

Mercury does not maintain a model or provider registry. `mercury/cores.py`
reads cards from Control Room hosts, and the registry that owns the
conversation/local cards is the **MAIN Control Room** (default
`127.0.0.1:8765`, `registry_id` `main`; `MERCURY_REGISTRY_ROOT/PORT/ID`):

- **Registry host** (`127.0.0.1:8765`): conversation candidates and local
  agentic-mode candidates. Read from `/api/core-presets`.
- **Personal Control Room** (`127.0.0.1:8877`, dedicated data root
  `~/.local/share/mercury/mycelium`): executes conversation and local turns,
  keeps the personal Mycelium. It is *not* the selection registry.
- **Worker Control Room** (`127.0.0.1:8765`): worker delegation candidates,
  read live from `/api/core-presets`. The worker role stays separate: a worker
  selection never leaks into chat, and a worker card carries no registry
  execution fields.

Card eligibility is derived from the cards themselves, not from a Mercury
list:

- **Conversation**: registry card with an `openai-compatible` endpoint and a
  model (the card points at Mercury's loopback proxy).
- **Local agentic**: registry card with a CLI/runtime binding that is present
  in the personal host's `/api/ide-runtimes`.
- **Worker**: any active worker card with a model/runtime/endpoint binding.

Mercury stores only the explicit selection (`core_selections` table in
`~/.local/share/mercury/mercury.sqlite3`: `scope`, `core_id`, `core_name`,
`host`, `updated`, `registry`, `digest`, `definition`). It does not copy model
lists, keys or provider config.

## Explicit selection — no automatic router

Discord commands (implemented in the early Mercury inbound route, before any
Hermes native session/prompt machinery):

- `/cores` (or `/core`) lists registry and worker cards, marks the current
  selection, and shows unavailable instances and the personal execution host.
- `/core conversation <name-or-id>` selects the conversational core.
- `/core local <name-or-id>` selects the core used by future local agentic
  tasks (an active task keeps its recorded snapshot).
- `/core worker <name-or-id>` selects the core used by future worker
  dispatches.
- `/core set <scope> <name-or-id>` is accepted as the same explicit selector.
- `/settings` (alias `/options`) replies with the Mercury dashboard link
  `http://127.0.0.1:8877`, where the same selections are edited through the
  operator settings API below.

If no selection exists, or the selected card was archived/removed, chat and
tool operations return a clear reselect error. Nothing is auto-selected and
there is no automatic routing. The proxy also exposes a read-only `cores_list`
tool so Mercury can answer questions about available cards without switching
them. `lantern_worker_start` accepts an optional explicit `core` argument; an
omitted argument uses the selected worker core.

## Operator settings API

The personal Control Room's dashboard page reads and edits the same selections
over Mercury's existing proxy (`mercury/settings.py`), through a closed,
operator-only API. It is not a general-purpose proxy: only the two routes below
exist, and no model or runtime credential authorises them.

- **Auth is the operator's Control Room browser session, never a model
  credential.** The request must present the personal host's
  `control_room_session_<port>` cookie together with a `Host` header for the
  same loopback host (`127.0.0.1:<port>`, or `127.0.0.1` for port 80). Mercury
  opens `<personal_root>/browser-pairing.sqlite3` read-only (URI `mode=ro`),
  checks `PRAGMA application_id == 0x43525031`, reads `key`/`port` from
  `pairing` id 1, and compares the presented cookie in constant time to
  `hmac.digest(key, b"browser-session:<host>:", "sha256").hex()`. A wrong,
  missing or foreign cookie, or a malformed `Host`, is `401`; a pairing store
  that is absent or unreadable is `503`. The endpoint bearer that authorises a
  model turn (`MERCURY_ENDPOINT_BEARER`) never satisfies this and is never read
  here.
- `GET /settings/cores` → the core directory summary restricted to the
  `conversation` and `local` scopes (the worker scope is omitted), keeping
  `registry_id`, `registry_available`, `registry_error`, `personal_available`
  and `personal_error`. A registry or personal host that is unreachable answers
  `503`.
- `POST /settings/select` body `{"scope": "conversation"|"local", "coreId":
  "<32-lowercase-hex>"}` → `{"scope": ..., "selected": {...}}`. The id is the
  registry's own id (a display name is rejected); the selection is persisted by
  the same `CoreDirectory.select`/`CoreSelectionStore` path as `/core`, so it
  lands in the `core_selections` table. A bad scope is `400`, and an unknown or
  ineligible id surfaces `CoreDirectory`'s own status (`400`).

The dashboard maps its two roles onto these scopes: **Chat core** =
`conversation`, **Agentic core** = `local`. Control Room forwards the browser's
`Cookie` header to the proxy (`GET /api/mercury-settings/cores`,
`POST /api/mercury-settings/select`; proxy base URL from
`CONTROL_ROOM_MERCURY_PROXY`, default `http://127.0.0.1:8878`) and never writes
Mercury's SQLite file itself.

## Execution contract (personal host)

A selection names a card that lives in the registry, but the personal host
executes the turn. The two are joined by a contract the personal host must
implement:

- `GET /api/core-registry` → `{"protocol": "core-registry/v1", "registries":
  [{"id": "main"}, …]}` advertises the registry ids the host will resolve.
  A host without the route answers `404`; Mercury reads that as "cannot
  execute registry cores" and never falls back to a personal card.
- A personal-scope turn body carries `coreRegistry` (the registry id),
  `coreDigest` (the definition digest) and `coreSnapshot` (the exact
  `{id, name, endpoint, model, cli, internet, provider, runtimeId}`). The host
  resolves the registry reference once and freezes the snapshot for the turn.
- Conversation turns send these on `POST /api/mycelia/{mind}/native/start`
  (and on the `simple_chat` path `MercuryChat.send` uses); local-task turns
  send them on the same native start route alongside `presetId`.

`coreDigest` is a SHA-256 over `{id, endpoint, model, cli, internet}` only — the
display name is deliberately excluded, so a **rename keeps the selection
valid** and only an execution-relevant change invalidates it.

## Identity and continuity

- The personal mind id (`59733dfb61c64179a76447754278e401`) and its personal
  Mycelium are never changed by a core selection.
- `conversation_turns(thread_key, …, core_id, core_snapshot)` records the
  thread's turn and the exact registry snapshot it ran with, so history is
  preserved per conversation; `dispatches` keeps the stable conversation UID
  independent of the card.
- Worker selections never touch the project Mycelium/mind identity; each
  dispatch records its `core_id` so existing dispatches keep their card.
- Local tasks record `core_id` and `core_snapshot` and replay the snapshot on
  every rollover/resume: a registry edit mid-task cannot change its execution.

## Migration

The unification is additive; no existing row is rewritten or deleted:

- `core_selections` gains `registry`, `digest`, `definition`.
- `conversation_turns` gains `core_snapshot`; `local_tasks` gains
  `core_snapshot`.

A selection written before the unification keeps its `core_id`/`core_name` and
no registry metadata. It still resolves when that id is present in the
registry; when it is not, it is reported as no longer available and must be
reselected — it is never auto-replaced.

## Personal versus worker failure

- **Personal unavailable or without the contract:** Control Room is a hard
  dependency. Chat reports the personal Mycelium unavailable and saves
  nothing; a personal turn whose host cannot resolve registry cores fails
  with `409 … The host must implement the core-registry/v1 execution
  contract` and no fallback. Local agentic mode does not start. Recovery is
  external.
- **Worker unavailable:** the registry and personal host remain up, so
  conversation and core discovery continue normally. Worker delegation tools
  return a clear "Worker Control Room is unavailable; chat continues, and no
  worker task was started" error instead of crashing the turn or substituting
  another card.

## Registry provider store and in-proxy routing

A conversation/local card whose endpoint is Mercury's loopback proxy is
executed by that same proxy, so the proxy needs the *registry's own* provider
credentials to reach the real model. A verified Control Room turn names the
registry id and one of that registry's endpoint ids (see
[IDENTITY.md](IDENTITY.md)); the proxy resolves `base_url` + `api_key` from
that registry's read-only provider store, `<data_root>/openai-compatible.json`:

```json
{"version": 2, "providers": {"<32-hex id>": {"name": "...",
  "base_url": "https://api.deepseek.com/v1", "api_key": "...",
  "models": ["..."], "vision": {}, "detected_vision": {}}}}
```

Both ends read the same file. Control Room resolves the endpoint's `base_url`
from its own read-only copy of `<data_root>/openai-compatible.json` when the
card is selected, binds the sha256 hex of that URL as the turn's
`registryDestination`, and signs it into the turn identity (see
[IDENTITY.md](IDENTITY.md)); Mercury recomputes the fingerprint from its own
read of the same store and refuses the turn `502` **before any upstream
request** when the two differ. A registry edited between signing and posting
therefore cannot redirect an admitted turn to a different upstream, and a
conversation's first turn pins its destination for its whole life.

The registry id → data root map is `MERCURY_CORE_ROUTE_REGISTRIES`
(`{"main": "/abs/data/root"}`) when set, else Mercury's own core config
(`MERCURY_REGISTRY_ID`/`MERCURY_REGISTRY_ROOT` through
`mercury/cores.py:load_core_config`). The store is read-only: Mercury never
writes, logs, or returns it. Resolution lives in `mercury/core_routes.py`, and
a named route that does not resolve (unknown registry or endpoint, missing
key, unusable URL, a base URL whose fingerprint differs from the signed
destination, or a loopback host on `MERCURY_PROXY_PORT`) is an explicit
`502` that **never** falls back to the default ("Mercury Upstream") provider.
Both route fields empty on a claim is a personal card and keeps the default
upstream.

## Verification

`tests/test_mercury_cores.py` covers: registry-host card discovery and
per-scope filtering; explicit-selection-required and no-auto-replacement;
missing/archived card error; definition-digest mismatch (`409`); rename-safe
stable-id selection; the personal-host execution-contract failure (`409`, no
fallback) with worker scope unaffected; legacy selection without registry
metadata still resolving; and per-turn binding — the conversation start body
carries `coreRegistry`/`coreDigest`/`coreSnapshot` and persists
`core_snapshot`, and a local task replays its recorded snapshot while a
task without one sends no registry fields.

`tests/test_mercury_settings.py` covers the operator settings API: a valid
browser-session cookie authorises while a wrong or missing cookie, the endpoint
bearer and a malformed `Host` are refused (`401`); `GET /settings/cores` returns
only the conversation and local scopes and answers `503` when the registry is
unreachable; `POST /settings/select` persists through the real
`CoreSelectionStore` and rejects an unknown/ineligible id or a bad scope
(`400`); and `/settings`/`/options` reply with the dashboard link.

The earlier isolated-environment walkthrough (personal card selection,
per-card conversation continuity, worker dispatch) predates the unification and
does not exercise the host contract; the personal host must implement
`GET /api/core-registry` and resolve `coreRegistry`/`coreDigest`/`coreSnapshot`
before a live Vesta turn succeeds.
