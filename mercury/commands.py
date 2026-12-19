"""Mercury's native Discord command surface.

When ``MERCURY_CHAT_ENABLED=1`` the Discord adapter registers exactly these specs
and nothing else, so the picker shows only commands Mercury's inbound pipeline
(``mercury/gateway.py``) actually handles. Registering anything else would send
the user into Hermes' native machinery, and hiding a command Mercury does handle
would make it unreachable: Discord clients refuse to send a plain message whose
text starts with an unregistered ``/`` (discord-api-docs#4845).

Shapes match ``plugins/platforms/discord/adapter.py`` ``_NATIVE_SLASH_COMMAND_SPECS``:
``(name, description, ((arg, type, default, arg description, choices|None), ...),
command-text template, followup catalog key|None)``. Descriptions are literal
English (Mercury has no i18n catalog), the template simply re-creates the text
command ``mercury/gateway.py`` parses, and ``required`` is the caller's sentinel
so ``_slash_proxy`` marks a genuinely required argument.
"""
from __future__ import annotations


def mercury_command_specs(required):
    """Mercury's command specs, using the caller's ``required`` arg sentinel."""
    return (
        ("core", "Choose the core card for a Mercury scope: conversation, local, or worker.",
         (("args", str, "", "scope and card name, e.g. conversation Mercury DeepSeek", None),),
         "/core {args}", None),
        ("cores", "List Mercury core cards, their models, and the current selections.", (),
         "/cores", None),
        ("skills", "List Mercury's active procedural skills.",
         (("filter", str, "", "optional name or description filter", None),),
         "/skills {filter}", None),
        ("skill", "Invoke an active Mercury skill by name.",
         (("name", str, required, "active skill name (see /skills)", None),
          ("request", str, "", "what to apply the skill to", None)),
         "/skill {name} {request}", None),
        ("status", "Show the active Mercury local task, or the chat-mode state.", (), "/status", None),
        ("steer", "Send steering to the active Mercury local task.",
         (("message", str, required, "message for the running task", None),),
         "/steer {message}", None),
        ("cancel", "Cancel the active Mercury task or conversation turn.", (), "/cancel", None),
        ("answer", "Answer the checkpoint the active Mercury conversation is waiting on.",
         (("decision", str, required, "decision id announced with the checkpoint", None),
          ("text", str, required, "your answer to the checkpoint", None)),
         "/answer {decision} {text}", None),
        ("grant", "Grant or revoke a workspace for the active Mercury conversation.",
         (("workspace", str, "", "workspace id, or off to revoke", None),
          ("mode", str, "", "read or write (default read)", None)),
         "/grant {workspace} {mode}", None),
        ("ripcord", "Ripcord the active Mercury local task, keeping its work.", (), "/ripcord", None),
        ("yolo", "Operator toggle: auto-approve conversation tool requests for 3 hours.",
         (("action", str, "", "on, confirm, or off (blank reports the state)", None),),
         "/yolo {action}", None),
        ("approve", "Approve the pending Mercury local-task request.", (), "/approve", None),
        ("deny", "Deny the pending Mercury local-task request.", (), "/deny", None),
        ("settings", "Open the Mercury dashboard settings link.", (), "/settings", None),
        ("options", "Alias for /settings: the Mercury dashboard link.", (), "/options", None),
    )
