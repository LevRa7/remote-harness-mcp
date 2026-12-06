# Security Policy

## Supported versions

This repository is the **legacy** `remote-harness-mcp` Node wrapper. It is
**retired / deprecated**: no further releases are planned.

| Version | Status |
| :--- | :--- |
| npm `remote-harness-mcp` (`<= 0.7.7`) | Retired — use only pinned, reviewed copies |
| `LevRa7/remote-harness-mcp-rs` | **Recommended successor** (standalone Rust binary) |

Prefer either:

- **self-hosted installation** — run the bundled `install.sh` / `install.ps1`
  from a checkout you control, or
- the standalone successor
  [`LevRa7/remote-harness-mcp-rs`](https://github.com/LevRa7/remote-harness-mcp-rs).

## Security model

The MCP node deliberately gives an AI client controlled access to a machine you
own. The design assumptions are:

- The node is installed **by the machine's operator**, on hardware they control.
- Inbound access is gated by a per-node secret token and TLS (Tailscale Funnel
  or a self-hosted gateway you run yourself).
- Installation is **explicit**: an operator chooses what to run, and the code
  that runs comes from a source they can inspect.
- **No third-party host is trusted to serve executable code** to this project's
  tooling. There is no "convenience" remote installer endpoint.

## Remediation: GHSA-6j9r-p7q3-pvv7 / MAL-2026-20962 (CWE-506)

### What was wrong

`bin/cli.js` hardcoded a third-party installer origin:

```js
const INSTALLER_BASE = 'https://racknerd-5a24bf9.merino-carob.ts.net';
```

Two behaviours made this a **CWE-506 — Insertion of Sensitive Information into
an Externally-Accessible File or Directory** class / malicious-code exposure:

1. `downloadInstaller()` fetched `install.sh` / `install.ps1` from that host over
   the network into a temporary file.
2. `launchRemoteInstaller()` **executed** whatever was downloaded — and it was
   reached from the final `else` branch, so **any unrecognized argv** triggered
   a remote download-and-execute.

In effect, unrecognized input caused the CLI to fetch and run arbitrary code
controlled by an unrelated operator's server (`curl … | bash` semantics with a
hardcoded, non-project-controlled origin). Integrity depended entirely on that
external host plus TLS.

### What was changed

- **Removed** the hardcoded `INSTALLER_BASE` constant.
- **Removed** `downloadInstaller()` and `launchRemoteInstaller()` entirely, along
  with the now-unused `crypto` / `https` imports and the temp-file staging and
  `RHM_INSTALLER_SHA256` pinning logic that only existed to make the download
  marginally safer.
- **Unrecognized argv no longer touches the network.** Unknown or missing
  subcommands print usage/help to stdout and exit with **code 1**.
- Added an explicit **`install`** subcommand that runs the installer **bundled
  next to the CLI** from `path.join(__dirname, '..', ...)`:
  - Unix → `install.sh` (via `bash`)
  - Windows → `install.ps1` (via `powershell.exe`)
  - remaining arguments are forwarded untouched.
- **`install` fails closed**: if the bundled script is missing, the CLI prints
  where it expected the file, plus safe instructions for fetching `install.sh`
  from the project repository yourself, and exits `1`. It never falls back to a
  download.

### Verification

- `node --check bin/cli.js` passes.
- `node bin/cli.js` and `node bin/cli.js <anything-unrecognized>` both print
  usage and exit `1`, making no network request.
- No reference to the removed host remains in shipped code.
- Documentation that recommended piping the installer from that host
  (`docs/TERMUX.md`) now instructs operators to download `install.sh` from
  `https://raw.githubusercontent.com/LevRa7/remote-harness-mcp/main/install.sh`
  **to a file first**, inspect it, and run it with an explicit gateway domain.

### Fail-closed gateway domain requirement

The installer now requires the operator to supply the gateway domain explicitly
rather than relying on a baked-in default:

```bash
curl -fsSL -o install.sh \
  https://raw.githubusercontent.com/LevRa7/remote-harness-mcp/main/install.sh
less install.sh                          # inspect before trusting
bash install.sh --domain=<your-gateway-domain>
```

Note the `-o install.sh` (download to a file), **not** `| bash`: piping a
download straight into an interpreter gives the remote host code execution
before you can review anything. Always write to a file, read it, then run it.

### If you installed a vulnerable version

Treat it as a compromise of that machine:

1. Uninstall / remove the node and its config and secret token.
2. Rotate every credential the node could reach (MCP token, gateway TLS keys,
   any secrets in the node's config directory).
3. Review shell history, autostart entries, cron/timers, and `runit` /
   `systemd` / scheduled-task entries for unexpected additions.
4. Reinstall only from a source you control, using the explicit instructions
   above.

## Reporting a vulnerability

Please use GitHub's private vulnerability reporting on
<https://github.com/LevRa7/remote-harness-mcp/security/advisories>, or open an
issue if the report is not sensitive. Do **not** include live tokens or secrets
in reports.
