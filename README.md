# Mercury

The messenger bridge for Control Room and Mycelium.

Mercury connects Control Room (configuration, inference, agentic execution, tools, steering) and
Mycelium (memory) to messenger platforms. It carries the messenger adapters and their transport,
the Control Room / Vesta bridge, procedural skill learning, and the compact tool/skill activity
display. It has no inference engine, provider layer, agent harness, terminal substrate or memory
system of its own.

Extracted from the Hermes agent (MIT, (c) 2025 Nous Research); see `NOTICE` and `DESIGN.md`.

## Layout

```
src/mercury/   the application
tests/         behaviour tests
```

## Development

```
python -m pytest
```

The core is stdlib-only; runtime dependencies are added only when a component genuinely needs one.
