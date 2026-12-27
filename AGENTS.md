# Set up Mercury for the user

When asked to install Mercury, perform the setup and checks yourself. Keep
the user's existing CLI and model. Read README.md for permissions and
messenger details. Report anything that needs a browser pairing or login.

## Identify the installation

1. Check the OS, Python (3.11+), virtual environment support, installed
   Control Room version, running services and requested CLI. Check for
   existing Mercury processes and service units before launching anything.
   Inspect paths and status without printing environment secrets.
2. On Windows follow WINDOWS.md. Run the whole integration in one WSL2
   distribution, including the CLI. Keep any native Windows installation
   separate. Do not move live memory stores between the two.
3. Prefer the user's working Control Room personal host. For a new setup,
   get the Linux tarball and SHA256SUMS from the official
   [Control Room release](https://github.com/aomukai/Control-Room/releases/tag/v0.7.0).
   Verify the tarball against its checksum before extracting. The release
   includes Mycelium. Follow its AGENTS.md. Confirm Vesta browser chat
   works before troubleshooting Mercury. Keep existing data roots, model
   settings, memory stores and messenger credentials intact.

## Install

From the Mercury source root, set MERCURY_CONTROL_ROOM_ROOT to the absolute
directory containing Control Room's run.sh and personal/ directory. Reuse
the existing Mercury environment if present. For a fresh install run

```sh
python3 -m venv .venv
.venv/bin/python -m pip install .
.venv/bin/mercury --version
.venv/bin/mercury --install-skills
```

Control Room 0.7.0 includes the dashboard files. Check for
personal/public/mercury-mcp.js and personal/public/mercury-options.js.
If missing on a compatible older checkout, review local changes first.
The command below edits that checkout. Preserve local edits and stop if
the installer reports an unsupported host.

```sh
.venv/bin/python dashboard/install.py "$MERCURY_CONTROL_ROOM_ROOT"
```

Restart the personal host if its files changed, after checking for active
work. Use existing managed services where available. For a fresh setup
run these as separate long-lived processes with the same Linux account,
home and exported Control Room root. Keep the proxy on loopback.

```sh
.venv/bin/python -m mercury.proxy
.venv/bin/mercury
```

## Connect and verify

- Open the paired personal dashboard (often http://127.0.0.1:8877/).
  Go to Options → Control-Room connection → Mercury MCP server. Use its
  generated command and arguments for the requested client. Merge only
  the Mercury entry, preserving other MCP servers. Reconnect the CLI.
- On a fresh install check that only recall appears. Tool discovery
  verifies connectivity without sending private memories to a provider.
  Existing policies may differ. Permissions apply to all connected clients.
  Enable additional capabilities only when requested. Direct chat can
  delegate and capture memories even if individual tools are hidden.
- If Skills is enabled, list and read mind-reading and lantern-line-dispatch.
  For a requested messenger, let the user enter credentials in the paired
  dashboard and set allowed senders. Do not send a test message without
  permission. A CLI-only installation requires no messenger.
- If discovery fails, check gateway status, the generated executable path,
  account, home and MERCURY_STATE_DB. Do not delete state to retry.
- Report the installed versions, service status, CLI discovery result,
  permissions and any pending user action. Omit credentials and memory text.
