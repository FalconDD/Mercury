# Mercury

For an agent-assisted install, point your CLI at [AGENTS.md](AGENTS.md).

**Bring your own CLI.** Connect an MCP client or messenger to Control Room.
Vesta provides browser chat and an IDE. Mercury lets you recall Mycelium
memories, use reusable procedures and delegate work from another client.
You can start with just a local CLI and no messenger account.

Mercury is derived from [Hermes Agent](https://github.com/NousResearch/hermes-agent)
under MIT. See [NOTICE](NOTICE) for attribution and [DESIGN.md](DESIGN.md)
for the integration boundaries.

## Public preview · 0.1.1

Use Linux (on Windows see [WSL2 setup](WINDOWS.md)), Python 3.11 or newer and a working Control Room personal host
with Mycelium and Mercury core selections. Verify browser chat in Vesta
first. Keep the services local and run them under the same OS account.
The dashboard installer modifies the Control Room checkout in place.
Start with a clean checkout so you can review the changes.

From the extracted Mercury source directory, replace the example path below.
Keep these environment settings for the proxy and gateway.

```sh
export MERCURY_CONTROL_ROOM_ROOT=/path/to/Control-Room
python3 -m venv .venv
.venv/bin/python -m pip install .
.venv/bin/mercury --install-skills
# Skip this step with Control Room 0.7.0 which includes these files.
.venv/bin/python dashboard/install.py "$MERCURY_CONTROL_ROOM_ROOT"
```

Restart the personal host using your usual Control Room launcher. Start
each command below in its own terminal from this directory, with the same
`MERCURY_CONTROL_ROOM_ROOT` setting. Stop with Ctrl+C.

```sh
.venv/bin/python -m mercury.proxy
.venv/bin/mercury
```

The proxy defaults to loopback port 8878. The gateway serves local MCP
requests even without a messenger. If your services are already managed,
restart them instead of launching duplicate processes.

### First test

1. In Vesta open **Options → Control-Room connection → Mercury MCP server**.
2. Leave only Recall enabled. Copy the generated settings into your CLI
   and reconnect. Check that only `recall` appears.
3. Ask for a harmless topic you know is in personal memory. A successful
   empty result means the request worked but found no matches.
4. Optionally enable Skills and reconnect. Ask the client to list skills
   and read `lantern-line-dispatch` and `mind-reading`.

The installer adds missing procedures to `~/.local/share/mercury/skills`
or your configured skill directory. It preserves matching local skills.
Use Mercury chat to explicitly request a skill creation or revision.
Changes have a rationale, evidence and a reversible snapshot. MCP skill
access is read-only.

For feedback, include the Mercury version, OS, Python version, Control Room
revision, client, enabled permissions and the smallest steps to reproduce.
Describe expected and observed results. Remove credentials, personal paths,
messages and recalled memories before sharing. Report sensitive issues
privately to the maintainer.

## Development

Install with `python -m pip install '.[dev]'` and run `python -m pytest`.
The application lives in `src/mercury`. Dashboard assets and the installer
are in the source distribution, so keep it for dashboard upgrades.

## Dashboard

The installer extends the personal host's paired settings route and installs the
dashboard assets. It checks for the expected host code before writing. Reapply it
after replacing the Control Room checkout. Start or restart the personal host,
Mercury tool proxy and Mercury gateway under the same OS user. The standard
Control Room dashboard keeps its existing model and provider controls.

Open the paired personal dashboard (default http://127.0.0.1:8877/) and choose
**Options**. General and Mycelium retain the personal host controls. Under
**Control-Room connection**, choose the chat and agentic cores. The same selectors
return to the workbench and IDE when you leave Options.

### Communications

1. Choose **Add** for the desired platform and follow its setup guide. Use a
   dedicated bot or account. Anyone you admit can interact with your personal
   Mycelium and request Mercury actions. Prefer a private channel and explicit IDs.
2. Use **Test connection** to check the account and supported access checks without
   starting a reader or posting a message. This cannot verify event subscriptions,
   every channel permission or a full turn.
3. Save the disabled bridge and choose **Enable**. Check the status and send a
   text message as a trusted user. One account per platform can run concurrently.
4. Edit to change access or credentials. Leave password fields blank to retain
   saved tokens. Saving an active bridge reconnects it. Reconnect, disable and
   removal interrupt that transport's active turns. Removal forgets Mercury's
   saved entry. Revoke the token at the platform to invalidate other copies.

| Bridge | Supported interaction | Access |
| --- | --- | --- |
| Discord | Bot gateway, text, attachments, threads, activity and lifecycle notices | User or server role, plus server/channel filters and a separate DM switch |
| Telegram | Bot API polling, text and forum topic replies | Numeric users and signed chat IDs |
| Slack | Socket Mode text messages in one workspace | Member and conversation IDs |
| Mattermost | HTTPS API and WebSocket text events | User and channel IDs |
| Matrix | Client-server sync, new text in joined unencrypted rooms | Full user and room IDs |

Each adapter enters the same Mercury host and dispatch path. The Hermes plugin
inventory also includes webhook receivers, device-linked clients, relay-backed
services and other protocols. They require their own enrollment, authorization
and delivery implementations and are excluded from the available list.

### Storage and migration

The first gateway start imports existing platform entries, including Discord's
service token and home channel. Subsequent starts use the private store keyed by
the Mercury state database path under `~/.config/mercury/`. A removed configuration
stays removed. The original configuration and service secrets are left intact.
The gateway writes the store atomically with owner-only permissions (directory
0700, file 0600). This is OS access control, not encryption at rest. Protect the
account and backups. The host and gateway communicate locally over a private
Unix socket. Bridge secrets are excluded from status, conversation and model
payloads. The operator dashboard requires the paired browser session.

## Mercury MCP server

Open **Options → Control-Room connection → Mercury MCP server** in the personal
dashboard. Choose OpenCode, Claude Code, Codex or the generic command format.
Copy the generated configuration into the local client's MCP settings and reconnect.
The client starts a stdio process using Mercury's Python environment. Keep the
gateway running. No messenger account, HTTP listener or copied provider key is
needed. The installed `mercury-mcp` command also works when gateway and client
use the same home and state database configuration.

Start a fresh session and ask “Use Mercury to recall what we last worked on
regarding my project.” The selected client model receives the retrieved memories.
For a cloud model, that can send private material to the provider. Only connect
trusted clients. The server uses local OS account access, with one shared policy
for all clients. This policy limits MCP calls. It does not sandbox processes with
independent filesystem or shell access.

| Permission | Tools | Behavior |
| --- | --- | --- |
| Recall (default) | `recall` | Search the personal Mycelium, or omit the query for recent entries |
| Save memories | `remember` | Explicitly capture text in the same Mycelium |
| Skills | `list_skills`, `read_skill` | Read active Mercury skills |
| History | `search_history`, `read_conversation` | Search personal simple-chat text across cores, then use the returned conversation ID to read the latest 30 messages |
| Tasks | `dispatch`, `status`, `steer`, `cancel` | Use Mercury's existing worker dispatch registry, including existing tasks. Choose workbench or ide. IDE starts require a granted workspace name or ID. Use the full dispatch ID for follow-ups. |
| Direct chat | `ask_mercury` | Start a chat using Mercury's selected chat core or reuse the returned thread name |

Direct chat allows Mercury's usual tools, memory capture and worker delegation
even when the corresponding direct MCP tools are hidden. Enable it only for
clients you trust with that authority. Save permissions to apply them to future
calls, including calls from connected clients. Reconnect to refresh discovery.
**Disable all** blocks further tool calls and leaves already started work running.
The private gateway directory holds the policy in `mcp.json`. The generated client
configuration contains local paths and no authentication secrets.
