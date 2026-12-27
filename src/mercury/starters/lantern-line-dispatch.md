---
name: lantern-line-dispatch
description: Delegate an agreed task to a Control Room worker and track its outcome.
---
In Mercury chat inspect lantern_worker_surfaces. Use workbench for research
and ide for repository or shell work. Confirm the intended granted workspace
and any requested core. If unavailable, explain the missing capability and stop.

Call lantern_worker_start once with the agreed message, surface and requires
([] for research, otherwise list required repository_edit, shell or git).
Include the exact IDE workspace and any explicitly selected core. Keep the
returned dispatch ID. If delivery is uncertain check lantern_worker_dispatches
before retrying.

Use lantern_worker_status for progress. For a requested completion alert
register lantern_worker_notify once and end the turn. Forward questions to
the user and pass their exact reply to lantern_worker_answer_decision with
the matching decision and dispatch IDs. Use lantern_worker_steer for requested
changes and lantern_worker_cancel for cancellation. Read lantern_worker_result
through the last page before reporting the outcome and remaining checks.

MCP clients with task permission use dispatch, status, steer and cancel with
their advertised schemas. Keep the full dispatch ID. Use the host for decisions
or results that the client cannot access.
