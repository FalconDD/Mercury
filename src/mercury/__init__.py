"""Mercury — the messenger bridge for Control Room and Mycelium.

Mercury is a thin integration layer, not an agent harness. Control Room owns
configuration, providers, inference, agentic execution, tool execution,
delegation, context management, Ripcord, checkpoints and steering; Mycelium owns
memory. Mercury connects those to messenger platforms and carries:

* the messenger adapters and the transport that operates them (delivery,
  attachments, reconnect);
* the Control Room / Vesta bridge — stateless chat, agentic task orchestration,
  cancellation and asynchronous completion;
* procedural skill learning and maintenance;
* the compact tool/skill activity display.

Mercury deliberately has no inference engine, provider layer, agent turn loop,
terminal execution substrate or memory system of its own.

Portions of this package are extracted from the Hermes agent
(https://github.com/NousResearch/hermes-agent, MIT, (c) 2025 Nous Research);
see NOTICE for the module-by-module attribution.
"""

__all__ = ["__version__"]

__version__ = "0.1.0"
