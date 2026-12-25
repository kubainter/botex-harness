---
id: README
---

# BoteX

[![License: Apache-2.0](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)
[![Python 3.13+](https://img.shields.io/badge/python-3.13+-blue.svg)](pyproject.toml)
[![CI](https://github.com/kubainter/botex-harness/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/kubainter/botex-harness/actions/workflows/ci.yml)
[![BoteX MCP server – quality and maintenance score on Glama](https://glama.ai/mcp/servers/kubainter/botex-harness/badges/card.svg)](https://glama.ai/mcp/servers/kubainter/botex-harness)

BoteX is a guardrail harness and MCP server for autonomous code-editing agents. It sits between an MCP client (Devin, Antigravity, Claude Desktop, Cursor) and your repository, enforcing read-before-write gates, in-memory syntax checks, budget caps, and automatic snapshot rollbacks before changes stay on disk.

## What it does

- **Outline-first edits with syntax gates.** Agents inspect symbol outlines (`get_outline`) and read target line ranges before patching. Patches are whitespace-tolerant, validated in memory (Python AST, Ruff, `bash -n`), and rolled back from pre-mutation snapshots if verification fails.
- **Secret and prompt-injection boundaries.** Blocks reads and writes on `.env*`, SSH keys, and local secret configs, redacts keys from logs and tool output, and wraps external file/web/memory payloads as untrusted data.
- **Hard budget and rate-limit controls.** Checks live provider pricing before running, tracks per-provider RPM/TPM cooldowns, and aborts mid-loop on budget overrun or stagnation. OpenRouter calls enforce Zero Data Retention (`data_collection: deny`) by default; `:free` models require explicit opt-in (`allow_non_zdr` or `provider="openrouter-free"`).
- **Shared memory and multi-agent rooms.** Stores project and global notes with `[[wikilink]]` graph recall (`recall_memory`), read-only live ops log digests (`ops_log_digest`), and isolated agent coordination channels (`swarm_channel_*`).
- **Cloud gateway, Edge bridge, and PWA.** Run locally over stdio or self-host the FastAPI gateway (`botex cloud`) with a Vue 3 control PWA, outbound Edge daemons (`botex edge`), and optional Windows voice assistant (`botex ears`).

## Quickstart

Requires Python 3.13+.

```bash
pip install -r requirements.txt
# Optional: install the `botex` CLI globally
pip install .
```

Create a `.env` file next to `server.py` with the provider keys you use:

```env
OPENROUTER_API_KEY=sk-or-v1-...
# GEMINI_API_KEY=AIza...        # provider "google" (GOOGLE_API_KEY also works)
# GROQ_API_KEY=gsk_...          # provider "groq"
# CLOUDFLARE_API_TOKEN=...      # provider "cloudflare"
# CLOUDFLARE_ACCOUNT_ID=...     # account id for cloudflare
```

*(For Google Cloud Vertex AI via ADC on a headless VPS, see [deploy/oracle-vps/README.md](deploy/oracle-vps/README.md).)*

### Connect an MCP client

**Local stdio** using the bundled launchers (`bin/botex.cmd` on Windows, `bin/botex.sh` on Linux/macOS):

```json
{
  "mcpServers": {
    "botex": {
      "command": "C:/path/to/harness/bin/botex.cmd"
    }
  }
}
```

**Remote Cloud / VPS** (`botex cloud` serves `/mcp/http` and `/mcp/sse`):

```json
{
  "mcpServers": {
    "botex-cloud": {
      "url": "http://127.0.0.1:8000/mcp/http",
      "headers": {
        "Authorization": "Bearer <your_token>"
      }
    }
  }
}
```

## CLI essentials

```bash
# Headless task with verification and a turn cap
botex run "Fix the failing auth test" --files tests/test_auth.py --max-turns 15

# Interactive read-only chat
botex chat --model openrouter/auto

# Start the Cloud gateway + PWA on port 8000
botex cloud --host 127.0.0.1 --port 8000

# Export the caller skill to ~/.ai/skills
botex skills export --force
```

## Safety modes

| Mode | Allowed worker actions |
|---|---|
| `readonly` | `list_dir`, `get_file_outline`, `read_file`, `read_file_lines` (+ `read_url` if `allow_net=true`) |
| `edit` *(default)* | `readonly` + `apply_patch`, `create_file` (+ `verify_command` if `allow_exec=true`) |
| `destructive` | `edit` + `delete_file`, `move_file` (with snapshot backup) |
| `full` | `destructive` + `run_command` |

A task returns `ok: true` only when the result is verified on disk (syntax checks and `verify_command` pass). On failure, BoteX restores the pre-mutation snapshot and either tries the next fallback model or aborts.

## Repository layout

- `server.py` — MCP server (`32` caller tools) and CLI entrypoint
- `botex/` — core engine, providers, memory vault, Edge daemon, MCP bridge, ops sentinel, voice assistant
- `web/` — Vue 3 + Vite + Tailwind control PWA
- `skills/` — caller skill (`skills/botex/SKILL.md`) and worker workflow skills
- `tests/` — offline pytest suite
- `docs/` & `deploy/` — technical guides and Oracle VPS deployment setup

See [docs/REPO_MAP.md](docs/REPO_MAP.md) for the CI-verified module, symbol, and test index.

## Documentation

| Guide | Covers |
|---|---|
| [docs/TUTORIAL.md](docs/TUTORIAL.md) | Architecture walkthrough, capability gates, memory vault, and fallback loop |
| [skills/botex/SKILL.md](skills/botex/SKILL.md) | Full caller-facing MCP tool catalog (32 tools) and parameter contract |
| [docs/MCP_BRIDGE.md](docs/MCP_BRIDGE.md) | Multiplexing stdio-to-Cloud MCP bridge (`/mcp/http` + SSE pool) |
| [docs/EDGE_BRIDGE.md](docs/EDGE_BRIDGE.md) | Outbound WSS Edge daemon for remote workstation access |
| [docs/edge_daemon_services.md](docs/edge_daemon_services.md) | Running the Edge daemon as a background OS service |
| [docs/IMPORT_MAP.md](docs/IMPORT_MAP.md) | Canonical subpackage imports vs legacy flat aliases |
| [docs/TELEGRAM_NOTIFICATIONS.md](docs/TELEGRAM_NOTIFICATIONS.md) | Curator and ops alert notifications via Telegram |
| [docs/PLANS_STATUS_BOT.md](docs/PLANS_STATUS_BOT.md) | On-demand plans-status synthesis workflow |
| [deploy/oracle-vps/README.md](deploy/oracle-vps/README.md) | Self-hosting on Oracle Cloud ARM VPS, Vertex AI ADC, and principal tokens |

## Testing

Run the full test suite offline (no API keys required):

```bash
BOTEX_DISABLE_DOTENV=1 PYTHONPATH=. python -m pytest tests/
```

## License & Trademark

BoteX is licensed under the **Apache License 2.0**. See [LICENSE](LICENSE) for details. Derivative works must retain attribution notices as specified in [NOTICE](NOTICE).

**The BoteX name and logo are trademarks of Jakub Grzesiak** ([jg-webtech.pl](https://jg-webtech.pl)). You are free to fork and modify the code under Apache-2.0, but forks or derived distributions should not use the name "BoteX" or suggest official endorsement without prior written consent.
