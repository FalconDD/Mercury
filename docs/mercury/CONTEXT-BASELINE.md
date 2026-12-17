# Context baseline measurement (Stage A)

Measured from the latest stored system prompt snapshot in
`~/.hermes/state.db` at 2026-12-17 21:2x JST. Content is not copied here;
only lengths, structure and hashes are recorded.

## Method

- Source: `state.db.system_prompts`, latest hash
  `346089d37c1b754a83db49520e55bde09f449981ed36c0fc7371104f2ab0ada6`.
- Character counts are Python `len(str)`; UTF-8 byte lengths are recorded where
  useful.
- Token figures are **estimates** using `chars / 4`; no provider tokenizer was
  available in this Stage A run. Label them as estimates; repeat with the
  provider/model tokenizer when available in Stage B.
- Tool schema JSON is not stored in the `system_prompts` row (the table has
  only `hash` and `prompt`); tool schema count/size and provider request
  envelope are a known measurement gap to capture in Stage B request fixtures.
- `state.db.sessions` records actual token usage per session, but those counts
  include multi-turn tool calling and are not the fixed initial prompt size.

## Measured system prompt (one snapshot)

| Component / boundary | Chars | Bytes | Approx. tokens (chars/4) |
|---|---:|---:|---:|
| Full stored prompt | 18,679 | 19,166 | 4,670 |
| Prefix before `## Skills` (bootstrap/rules/operational guidance in this snapshot) | 9,625 | — | 2,406 |
| `## Skills` section (skill index to memory block) | 4,255 | — | 1,064 |
| Memory block including separator/header (`MEMORY (your personal notes)`) | 2,332 | 2,528 | 583 |
| User profile block including separator/header (`USER PROFILE`) | 1,843 | 2,057 | 461 |
| Trailer after `USER PROFILE` marker (profile date/profile note/runtime environment; overlaps boundary) | 2,467 | — | 617 |

The blocks are boundaries in the assembled prompt, not independent additive
parts: the trailer figure overlaps the user-profile boundary; sum the
subtracted intervals for accounting. The current prompt's `MEMORY.md` file is
2,191 bytes; `USER.md` is 1,395 bytes; `SOUL.md` is 667 bytes.

## Current live session baseline (illustrative, not fixed prompt cost)

Latest session at archive time: `20261217_210547_fe3132` (Discord), model
`deepseek/deepseek-v4.1-flash-1214` via OpenRouter, context length declared
1,048,576. Recorded session usage: input 351,786; output 84,624; cache read
11,810,816; 59 API calls; estimated cost 0.157185108 USD (provider-estimated).
This includes ongoing conversation/tool use and is not a cold-start request.

## Baseline implications for Mercury

- The active prompt is dominated by fixed/operational material and injected
  native memory/profile blocks plus a skills index. Mercury should measure
  again after replacing native blocks and pruning unused surface.
- A cold-start Mercury chat request must be measured with the actual current
  model/provider tokenizer and full tool schema payload; do not claim savings
  until that is captured.
- Existing fixed prompt length is **not** a reason to assume a 64K context is
  required; 8K/16K experiments remain later optimization, not a v0.1 gate.
