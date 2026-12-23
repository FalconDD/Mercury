# Control Room memory lookups: notice, not gate

**Implemented, accepted and deployed 2026-12-24** in the accepted installation
`/home/aomukai/Control-Room-stable` at `e9ed537` ("feat(memory): make per-card memory
access an informational notice"); the deployed `control-room` service serves it. This
file began as the Mercury-side proposal and is kept as the record of what Mercury
needed. The accepted patch differs from the proposal in three respects, each marked
below: the route and table names were kept, with notice semantics inside them (see
*Implemented shape*); the conversation route-key memory element stays conditional — it
is included only for a muted card — so D1's cause is not retired (§7); and no data
migration runs — the existing `core_memory_access` rows are kept (§8).
It supersedes the "corrected" consent reading recorded on 2026-12-24 in
[STATUS.md](../../STATUS.md) (Task 2), [TODO.md](../../TODO.md) (A4), [CUTOVER.md](CUTOVER.md)
§12 and [MERCURY-AUDIT.md](../../MERCURY-AUDIT.md) §9.

## Decision

Control Room replaces its **blocking per-card memory-access consent gate** with a
**non-blocking informational notice**. The notice names the model, the provider and
the endpoint the lookup results are sent to, and states that those results leave the
computer. It carries a dismiss control and a per-card "do not remind me" checkbox
whose value is persisted as a reminder preference. **No authorization decision is
collected and nothing is withheld:** memory lookups proceed whether or not the notice
was seen, dismissed or muted.

Consequence for Mercury: there is no consent artifact to consume and none is wanted.
A notice is not consent, so Mercury must not read the reminder preference as a
permission. The consent blocker on Task 2 dissolves; the notification is
Control Room's own user-facing control and needs nothing from this repository.

## Implemented shape (accepted, `e9ed537`)

Read from the accepted checkout, not invented:

| Aspect | Proposal | Accepted patch |
|---|---|---|
| Route | `POST /api/memory-notice/{check,mute,unmute}` | `POST /api/memory-access/{check,mute,forget}` (name kept) |
| Store | new `core_memory_notice(card, destination, muted)` | `core_memory_access` kept; `decision` now records only "*do not remind me*" (`allow` = muted); an older `deny` row behaves exactly like no row |
| `check` body | `{local, label, endpoint, model, muted}` | same fields plus the provenance-only `destination` key; no `decision` |
| Consent plumbing | delete grants | `permitted`/`memoryGrant`/`_delegate_recall_denied`/`CONTROL_ROOM_RECALL_DENIED` removed from the host, runtimes and plan proxy |

Consequences for Mercury, unchanged by the name: nothing is consulted, `muted` is not a
permission, and the old `choose`/`allow`/`deny` surface no longer exists. The Mercury-side
helpers are therefore removed (see *Mercury side* below).

## Current gate (evidence, superseded by the accepted patch)

| Element | Location |
|---|---|
| Store `core_memory_access(card, destination, decision CHECK allow\|deny)`, temporary grant tokens | `personal/memory_access.py` (`MemoryAccess`), instantiated at `personal/memories.py:278-279` |
| Host route `POST /api/memory-access/{check,choose,release,forget}` | `personal/host.py:917-950`, dispatch `personal/host.py:1376-1377` |
| Destination resolution `(key, label)` | `personal/host.py:894-915` (`_memory_destination`) |
| Blocking modal dialog | `personal/public/index.html:822-833`; driver `personal/public/memory-access.js` |
| Turn-blocking callers (`await authorizeMemoryDestination`) | `personal/public/conversations.js:409,461,508`; `personal/public/native.js:398,417,423,446,574,1709,1722,1845`; `personal/public/presets.js:1412`; `personal/public/simple-chat.js:443` |
| Enforcement (lookups withheld when not allowed) | `personal/conversations.py:1021-1022`; `personal/host.py:1271-1272`; `personal/native_runtime.py:919-934`; `personal/simple_chat.py:1118`; `personal/acp_runtime.py:481-…,858`; `personal/dream_work.py:46`; `personal/recall_tools.py:39-62` |
| Consent element in the conversation route key | `personal/native_runtime.py:899-911` (`_route_key`), used at `:952` and `:1172` |

## Proposed patch (minimal — superseded by the accepted patch above)

### 1. Store — `personal/memory_access.py` → notice preference

Replace `MemoryAccess` with `MemoryNotice`:

- New table `core_memory_notice(card TEXT PRIMARY KEY, destination TEXT NOT NULL,
  muted INTEGER NOT NULL)`. No `decision`, no `allow|deny` check constraint.
- Methods: `muted(card_id, destination)` → bool; `mute(card_id, destination)`;
  `unmute(card_id)`. Delete `allowed`, `choose`, `release`, `forget`, `_temporary`,
  `_clear_grants` and every grant token — there is no per-turn authorization to carry.
- `personal/memories.py:278-279` instantiates `MemoryNotice` unchanged otherwise.

### 2. Host route — `personal/host.py`

- `memory_access(action)` (917-950) → `memory_notice(action)` with actions
  `check` (`{local, label, endpoint, model, muted}`), `mute`, `unmute`. Remove
  `choose`, `release`, `forget` and the `decision`/`remember`/`destination`/`grant`
  body fields. `check` no longer needs a started mind.
- Dispatch `1376-1377` → `/api/memory-notice/`.
- `_memory_destination` (894-915): keep the `(key, label)` result for provenance, and
  add the **endpoint actually reached** (the configured base URL for
  `openai-compatible` and `omp`/CLI cards; `OpenAI` for `chatgpt-plan`) so the notice
  can name it. This is where the truthful endpoint is resolved; it is a display fact
  now, not a consent key, so the constant `openai-compatible` key no longer leaks
  into a permission.
- Delete the `allowed(preset)` closure at `1271-1272` and the `allowed=` argument of
  `service.turn`; drop `memoryGrant` from every body schema tuple (`1051`, `1180`,
  `1192`, `1225`, `1263`).

### 3. Client — `personal/public/memory-access.js` → `memory-notice.js`

- Delete `authorizeMemoryDestination`, `memoryGrantFor`,
  `revalidateMemoryDestinationGrants`, `releaseCardMemoryGrant`,
  `forgetCardMemoryChoice`, `activateMemoryDestination`, the `grants` map and every
  token `release` call.
- Add `window.memoryNoticeFor(route)` (posts `/api/memory-notice/check`) and
  `window.muteMemoryNotice(route)` / `window.unmuteMemoryNotice(cardId)`.
- `syncDestination` renders the notice when the destination is non-local and not
  muted; no `showModal`, no turn-blocking promise.

### 4. Markup — `personal/public/index.html`

- Replace `<dialog id="memory-access-dialog">` (822-833) with a non-modal element,
  e.g. `<aside id="memory-notice" role="status" hidden>`: the description, a
  `#memory-notice-mute` checkbox ("Don't remind me for this core card"), and a
  dismiss button. No `method="dialog"`, no Cancel/OK, no `autofocus`.
- Update the script tag at line 20.

### 5. Callers — notice instead of await

`conversations.js`, `native.js`, `presets.js`, `simple-chat.js`: replace each
`await window.authorizeMemoryDestination(route, stillCurrent)` with a
fire-and-forget `window.memoryNoticeFor(route)`, and remove `memoryGrant` from every
request body. Update the `app.js:873` comment (the modal prompt no longer exists).

### 6. Enforcement sites — remove the gate

| File | Change |
|---|---|
| `personal/conversations.py:1021-1022` | `permitted`/`share_memory` unconditional (identity and local-destination rules unchanged) |
| `personal/native_runtime.py:919-934` | `_recall_access` no longer consults a service; drop `memory_grant` |
| `personal/simple_chat.py:1118` | `permitted` → always true when an identity exists |
| `personal/acp_runtime.py:481-…,858` | delete `_delegate_recall_denied` and `CONTROL_ROOM_RECALL_DENIED` — the mechanism exists only to express a denial that no longer occurs |
| `personal/dream_work.py:46` | drop the `allowed` conjunct; keep the endpoint/model match check |
| `personal/recall_tools.py:39-62` | drop the `permitted` hook; callers construct `RecallTools` only for a turn with an identity and a non-local destination |
| `personal/host.py:1271-1272` | deleted |

### 7. Route key and D1

*Proposed here; the accepted patch does not take it — the element stays conditional.*

The proposal was that `_route_key` append `{memoryDestination, memoryCard}`
**unconditionally**, on the reasoning that with the gate gone recall is always enabled.
The accepted patch keeps it conditional: `_recall_enabled`
(`personal/native_runtime.py:850-857`) is identity plus a bound store, and
`_recall_destination` (`:859-871`) returns the destination only when the card is
**muted** (`service.muted(card_id, destination)`). The element is therefore present for
a muted card and absent otherwise, and **muting or unmuting changes the route key**.

Consequence for D1, unchanged by the patch: a conversation stored while unmuted stops
matching after a mute, and one stored while muted stops after `forget`. On the Vesta
host the two post-grant conversations (`031aa390…`, `d835ebe4…`) keep working while the
card stays muted (their stored routes carry the element); the pre-grant thread
(`80fcf818…`, route `273931092761d155`, identity only) and any thread whose mute state
changes still need a one-time rebind or reset — the operator's call. The patch does
**not** retire D1's *cause*.

### 8. Data migration

*Proposed here; the accepted patch performs no migration — the rows are kept.*

The proposal was one schema step — create `core_memory_notice`, drop
`core_memory_access`, dropping the rows. The accepted patch keeps
`core_memory_access` and every existing row, reinterpreted as a reminder preference:

- Vesta host: seven rows (five `openai-compatible`, two `cli:omp-card-…`), all
  `allow`; main catalog: nine rows, all `allow`. All are **kept** and now read as
  "*do not remind me*" for those cards, so those cards start muted. An older `deny`
  row behaves exactly like no row: the notice is shown and the turn runs.
- Behaviour change to state plainly: a card whose lookups were previously **denied**
  (a `deny` row) or never decided (no row) now shows a notice and proceeds. Nothing
  suppresses memory lookups after this patch; the notice is the only control.

### 9. Tests to update (Control Room)

`personal/tests/test_memory_access.py` (rewrite for mute/unmute),
`test_workspace_card_routes.py:55,190` (`memory_access('check')`),
`test_native_workbench.py:82`, `test_dream_work.py:181-187`,
`test_conversation_identity.py:233`, `test_pending_decisions.py:31`,
`personal/tests/compat_browser.py:504-511` (dialog assertions → notice assertions).
Audit `compat_client.test.js`, `native_rollover.test.js`, `storage_settings.test.js`
for `memoryGrant` in request fixtures.

## Mercury side (done, 2026-12-24)

No change is required for the notice mechanism beyond removing the dead consent calls.

- **Removed:** `mercury/control_room.py` `ControlRoomClient.memory_access_check` and
  its only caller `scripts/setup_stage_b.py` `_allow_memory` (both call sites). The
  granted/refused decision they targeted no longer exists; they must not be replaced
  by a call that reads the reminder preference.
- **Unchanged:** `mercury/proxy.py` `worker_memory_read` and `tool_surface.py` never
  consulted a decision, and Mercury does not display the notice (Control Room's own
  frontend does). No gate on the reminder preference exists anywhere in Mercury.

## Dropped, re-scoped, residual

- **P1 (core card id in the signed identity)** — dropped for consent. Still wanted
  only if a privileged proxy operation must be scoped per card (S1, per-card dispatch
  rows); not required by this patch or by Task 2.
- **P2 (destination bound to the resolved provider base URL)** — dropped for
  consent. The endpoint is still resolved, now to label the notice truthfully; no
  consent key depends on it.
- **P3 (Mercury gates `worker_memory_read` on the card's decision)** — retired: with
  no decision anywhere there is nothing to consult.
- **Residual, unchanged by this patch:** the notice names the endpoint Control Room
  posts to. For a card pointing at the Mercury proxy that is the proxy URL
  (`http://127.0.0.1:8878/v1`), one hop short of the real upstream
  (`mercury/proxy.py` `UPSTREAM_BASE`). Naming the true upstream would require
  Mercury to supply it; out of scope here.
- **Non-goal:** no Control Room change is proposed for `personal/identity_bridge.py`
  or `X-Control-Room-Core-Destination`; the registry-card destination signature is
  the proxy's own integrity check and is independent of consent.
