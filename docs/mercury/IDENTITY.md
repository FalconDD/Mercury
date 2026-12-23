# Mercury — Control Room conversation and turn identity

Status at 2026-12-19: **the identity contract is implemented on the Mercury
side — `mercury/identity.py` verifies and admits host-issued identity, and
`mercury/proxy.py` wires it into the request path — with the signing and
rejection shapes taken from the Control Room tool-proxy identity contract
(`/home/aomukai/Control-Room/docs/architecture/MERCURY-TOOL-PROXY-IDENTITY-CONTRACT.md`).
Control Room presents a signed identity for the turns it routes through the proxy —
the conversation-profile bridge, and, for a registry-backed local endpoint, the host's
simple-chat path; a request that carries no claim keeps the established direct route
unchanged.** See [STAGE-B.md](STAGE-B.md) for
the proxy this identity guards.

## Why the identity exists

A conversation-profile turn runs its agent inside the Bubblewrap sandbox with
the card's model endpoint reachable. The sandbox must not hold the endpoint
bearer — the shared secret the tool proxy authenticates the installation with
— and the proxy must not trust any identity the model or prompt text could
fabricate. Control Room therefore puts a loopback bridge in the model path for
conversation-profile turns only: the sandbox holds a **per-turn capability**,
the bridge proves it, stamps the **host-owned** identity of the admitted
mycelium, conversation and turn, signs it with the endpoint bearer the bridge
keeps host-side, strips every inbound identity header and the capability, and
relays the request and response byte-for-byte.

The identity is derived from host session state (`session.mycelium`,
`session.conversation`, `session.id`), never from model-visible text, and is
treated as untrusted until its signature verifies. The proxy never relays an
inbound identity header or the bearer upstream, and never puts either in
model-visible output or stored state.

## Request headers

The bridge adds exactly these eight headers to every forwarded request; a
request that carries none of them makes no identity claim and keeps the legacy
direct route, but any one present obliges all eight.

| Header | Meaning |
| --- | --- |
| `X-Control-Room-Mycelium` | The admitted mycelium id. |
| `X-Control-Room-Conversation` | The admitted conversation id. |
| `X-Control-Room-Turn` | The admitted turn id (the native session id). |
| `X-Control-Room-Issued` | Unix seconds at issuance, as decimal digits. |
| `X-Control-Room-Core-Registry` | The core registry id to route by, or empty for a personal card. |
| `X-Control-Room-Core-Endpoint` | The registry's endpoint id to route by, or empty for a personal card. |
| `X-Control-Room-Core-Destination` | The sha256 hex of the trusted upstream base URL that route resolves to, or empty for a personal card. |
| `X-Control-Room-Signature` | Lowercase hex HMAC-SHA256 (see below). |

The two core-route fields are both empty for a personal (non-registry) card and
both non-empty for a routed turn; one without the other is refused. Each is
`[A-Za-z0-9_.-]{0,64}`. The destination is the sha256 hex of the trusted
upstream base URL the route resolves to — `[a-f0-9]{64}` for a routed turn and
empty for a personal card — and it is present exactly when the route is: a route
without its destination, or a destination without a route, is refused.

## Canonical string and signature

```
control-room-identity:3:<mycelium>:<conversation>:<turn>:<issued>:<registry>:<endpoint>:<destination>
```

The version is `3`; the fields are the header values verbatim; the string
is encoded ASCII. Version `1` (the five-header claim without the core-route
fields) and version `2` (the route fields without the destination fingerprint)
are **no longer accepted**: an un-upgraded Control Room is refused `401` with a
message naming the required version, so it fails explicitly instead of silently
collapsing onto the default upstream. The signature is:

```
hex(HMAC-SHA256(key = endpoint-bearer, message = canonical string))
```

`endpoint-bearer` is the card's saved provider key — the same secret the tool
proxy already authenticates the installation with, and the only secret shared
between Control Room and the proxy. The signature is keyed by the endpoint
bearer and nothing else.

## Configuration

Mercury reads the bearer from `MERCURY_ENDPOINT_BEARER`, else `endpoint_bearer`
in Mercury's config (`~/.local/share/mercury/config.json`; `MERCURY_CONFIG`
overrides the path). It reads the mycelium it serves from `MERCURY_MYCELIUM_ID`,
else `mycelium_id` in that config. `scripts/setup_stage_b.py` provisions both
keys into the config when it sets up the personal host.

There is no default and no fallback secret: an unconfigured bearer fails every
identity claim closed.

## Expected Control Room auth mode

The identity exists only where Control Room holds a shared secret it can sign
with. That is a **bearer-backed card**. A card with no bearer (`auth: none`,
keyless) has no shared secret to sign with and no credential to withhold, so
**no identity is issued** there and the turn keeps its direct endpoint route
unchanged. Workspace and IDE turns likewise never enter the bridge and carry
no identity headers.

## Bridge capability shape

Host side, the sandbox's own credential is `CONTROL_ROOM_TURN_CAPABILITY`; it
is presented to the bridge as `Authorization: Bearer <capability>`, proven
with `hmac.compare_digest`, and never forwarded. The bridge binds
`127.0.0.1:0` with a base URL mirroring the card endpoint's base path. It
refuses a request `403` unless `Host` is exactly `127.0.0.1:<port>` and neither
`Origin` nor a cross-site/same-site `Sec-Fetch-Site` is present; a wrong or
missing capability is refused `401`, and the per-turn request budget is
enforced (`429`). Before forwarding, the bridge drops every inbound header
whose name starts with `x-control-room-`, plus the capability,
`Authorization`, `Host`, `x-forwarded-*`, `Forwarded` and the hop-by-hop set,
then replaces `Authorization` with `Bearer <endpoint-bearer>` for the upstream
leg. One bridge is built per turn and closed in the turn's `finally`; a closed
bridge refuses further requests, so replay after close does not succeed.

## Activation and rollback

Control Room builds the bridge, and so presents a capability-backed claim, for every
conversation-profile turn whose card has an endpoint bearer; a card with no bearer has
no shared secret to sign with and keeps its direct route. The proxy verifies a claim
whenever one is presented. Mercury has no conversation-runtime switch: the
`MERCURY_CONVERSATION_RUNTIME` flag this section used to describe is gone — no Mercury
code reads it, and Control Room's bridge does not consult it — so a gateway drop-in
that still sets it is inert. Ordinary chat runs on the host's simple-chat path, which
signs the same headers for a turn it routes to a registry-backed local endpoint.
Rollback is Control Room-side: stop routing conversation-profile turns through the
bridge and no claim is presented; the direct route is unchanged.

## Fail-closed rejection table

Verification happens before any field is trusted. Every documented refusal is
represented; the proxy answers with the status below.

| Condition | Status |
| --- | --- |
| Endpoint bearer not configured (missing, empty or non-ASCII) | `401` |
| Any identity header present without the signature — incomplete claim | `401` |
| Any identity header duplicated — ambiguous claim | `401` |
| Version 1 claim (the five original headers, neither core-route field) | `401` |
| Version 2 claim (the route fields, no destination fingerprint) | `401` |
| Only one of the two core-route fields named (registry without endpoint, or the reverse) | `401` |
| Route without its destination fingerprint, or a destination without a route | `401` |
| A conversation's successor turn resolves to a different destination than it first bound | `403` |
| A routed turn whose endpoint no longer resolves to the signed destination (the store changed) | `502` |
| Malformed field: `[A-Za-z0-9_-]{1,128}` not matched, `Issued` not all digits, a core-route field outside `[A-Za-z0-9_.-]{0,64}`, a destination that is neither empty nor 64 lowercase hex, or signature not 64 lowercase hex | `401` |
| Signature does not verify | `401` |
| Foreign or unserved mycelium (`X-Control-Room-Mycelium` is not a mycelium this proxy serves) | `403` |
| Turn id issued for another conversation | `403` |
| Superseded conversation turn (a retired predecessor's later request) | `403` |
| First admission outside the accepted clock window | `401` |
| Already-admitted live turn with future skew beyond the window | `401` |

A request with no identity headers at all is **not** an identity claim: the
direct route still accepts it. Presenting any of the eight headers turns the
request into an assertion that must satisfy every rule above.

## Timestamp and rollover semantics

A turn is judged on the full window when it is first admitted — no more than
3600 seconds in the past and no more than 60 seconds in the future. An
already-admitted live turn is identified by the ledger, not by its original
stamp, so a turn that runs longer than the window keeps working; only a future
skew beyond 60 seconds is refused mid-turn.

Rollover starts a successor turn in the same conversation with a distinct turn
id, hence a distinct canonical string and signature. The successor needs a
fresh admission under the full window, and it permanently retires its
predecessor: the predecessor's later requests are refused `403`. A
conversation's first turn pins its destination fingerprint; a successor whose
route now resolves to a different destination is refused `403`, so a
provider-store change after binding cannot redirect an established conversation.

## Identity-scoped state and trusted routing

Once admitted, the (mycelium, conversation, turn) scope keys the proxy's
per-request state: retry dedupe (`turns`) and tool-batch receipts (`pending`)
are keyed by the admitted scope rather than by body content, so a retry replays
or resumes within the turn that produced it. Notification-recipient routing is
resolved from identity-stamped rows bound to the authenticated conversation,
never from prompt text, so a model or prompt cannot redirect where a
notification goes.

A verified claim that names a core registry and endpoint routes the model call
*inside* the proxy: the base URL and key are read from that registry's own
provider store (`<data_root>/openai-compatible.json`, read-only, never logged
or returned), and the sha256 of the resolved base URL is compared with the
signed destination **before** the request is built — a store that changed since
the host signed is refused `502` with no upstream request. A routed turn never
falls back to the default upstream — an unknown registry or endpoint, a missing
key, an unusable URL, a mismatched destination, or a route back into this proxy
is an explicit `502`. Both route fields empty selects today's default upstream (the "Mercury Upstream" provider), and the `/v1/models`
catalogue always reads that default. The store's registry roots come from
`MERCURY_CORE_ROUTE_REGISTRIES` when set, else Mercury's own core config
(`mercury/cores.py:load_core_config`).

## In-process ledger limitation

The admission ledger is process-local. A Mercury proxy restart forgets its
live turns, so the next request for an in-flight turn is re-admitted as a
first admission and must satisfy the full window. A long-running turn that
straddles a proxy restart can therefore be refused. This is stated honestly
rather than papered over: the ledger holds no durable record across restarts.
