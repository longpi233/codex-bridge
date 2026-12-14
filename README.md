# Codex GPT Bridge (`codex-bridge`)

<p align="center">
  <img src="./assets/logo-full.png" alt="codex-bridge logo" width="220" />
</p>

<p align="center">
  <strong>English</strong> | <a href="./README_CN.md">简体中文</a>
</p>

<p align="center">
  <code>Python 3.10+</code> · <code>Zero Dependencies</code> · <code>MCP stdio</code> · <code>Windows / macOS / Linux</code> · <code>MIT License</code>
</p>

**`codex-bridge`** is a zero-dependency MCP server and command-line bridge for delegating tasks and code reviews to local coding agents. It defaults to OpenAI Codex and also supports Claude Code, Antigravity, Cursor Agent, Grok, and custom CLI adapters.

---

## Table of Contents

- [Why Use codex-bridge](#why-use-codex-bridge)
- [Available Tools](#available-tools)
- [Providers](#providers)
- [Prerequisites](#prerequisites)
- [Installation and Setup](#installation-and-setup)
- [Quick Start](#quick-start)
- [CLI Usage](#cli-usage)
- [Environment Variables](#environment-variables)
- [Troubleshooting](#troubleshooting)
- [Running Tests](#running-tests)
- [License](#license)

---

## Why Use codex-bridge

- **Smart Quota, Dynamic Model & Reset-Time Routing**: Your main agent can query live 5-hour and 7-day Codex limits alongside available models (`codex_quota_status` / `codex_list_models`) before delegating, automatically recommending the latest flagship or everyday model and appropriate reasoning effort.
- **Background MCP Jobs** run long analyses and reviews with `background: true` and collect results with `codex_job_status`.
- **Native Background Shell** runs the bridge CLI outside the MCP call deadline, with completion notifications and zero polling in hosts that provide them.
- **MCP `2025-11-25` Tasks** let compatible clients run `codex_exec` and `codex_review` as protocol-level tasks and collect their results asynchronously.
- **Multi-Turn Context Continuity**: Preserves Codex sessions across follow-up turns so you can review, fix, and re-verify without starting from scratch.
- **Multimodal and Config Profiles**: Attach local screenshots to prompts (`images`) or reuse your existing `~/.codex` config profiles (`profile`).
- **Zero Dependencies, Cross-Platform**: Built purely on the Python 3.10+ standard library and works out of the box on Windows, macOS, and Linux.

## Available Tools

| Tool | What It Does |
| :--- | :--- |
| `codex_list_providers` | Lists registered providers, executable availability, capabilities, and sandbox policy. |
| `codex_quota_status` | Checks Codex quota and reset times and recommends a model and reasoning effort. |
| `codex_list_models` | Lists models for Codex or Antigravity. |
| `codex_exec` | Runs non-interactive prompts with provider-specific options and optional background execution. |
| `codex_review` | Runs read-only git code reviews on uncommitted changes, branch diffs, specific commits, or custom focus areas. |
| `codex_job_status` | Monitors and collects results from background jobs and lists active resumable sessions. |
| `codex_job_cancel` | Cleanly cancels queued or running background jobs and terminates their child processes. |

## Providers

Set `provider` on `codex_quota_status`, `codex_list_models`, `codex_exec`, or `codex_review`. In shell mode, use `--provider <name>` with `cli quota|models|exec|review`. Omit the option to use `codex`. Results and job status include the provider ID. Pass the same provider when resuming a session.

| ID | Executable override | `sandboxEnforcement` | Capabilities and permissions |
| :--- | :--- | :--- | :--- |
| `codex` (default) | `CODEX_BIN` | `provider-enforced` | Live quota, models, resume, images, profiles, and native sandbox modes. |
| `claude` | `CLAUDE_BIN` | `provider-enforced` | Resume by session UUID and ephemeral runs. Read-only uses plan mode with Read, Grep, and Glob, with settings sources, configured MCP servers, and slash commands disabled. |
| `antigravity` | `ANTIGRAVITY_BIN` or `AGY_BIN` | `mode-based` | Model discovery and resume. Read-only uses plan mode with the CLI sandbox and slash commands disabled. |
| `cursor` | `CURSOR_AGENT_BIN` | `mode-based` | Resume and read-only Ask mode. Writable requests use Cursor's configured permissions. |
| `grok` | `GROK_BIN` | `advisory` | Read-only uses prompt instructions and the CLI's default approval policy. Writable requests use `--always-approve`. |
| Custom provider | `CODEX_BRIDGE_PROVIDERS_FILE` | `advisory` | Permissions depend on the configured CLI and prompt instructions. |

Call `codex_list_providers` or `cli providers` to check which executables resolve. Quota and model calls return `source: "provider-unsupported"` when the selected provider lacks that feature. `sandboxPolicy` identifies the provider's permission policy. Scoped non-Codex reviews receive bounded Git diff or status context. Reviews with `mode-based` or `advisory` enforcement include a `sandboxNotice` describing the limits of the provider mode or prompt policy.

MCP and the shell CLI share provider-scoped session bindings and serialize turns for the same session through OS file locks under `<CODEX_HOME>/.codex-bridge`.

Set `CODEX_BRIDGE_PROVIDERS_FILE` to a trusted UTF-8 JSON file containing one definition or an array. Each definition requires `id`, `display_name`, and `command`. Optional fields include `exec_args`, `cwd_flag`, `model_flag`, `resume_flag`, `env`, and boolean `capabilities` for `exec`, `review`, and `resume`. Set `prompt_mode` to `stdin` (default) or `arg` (appended argument), and `output_mode` to `text` (default), `json`, or `jsonl`. JSON output can include `response`, `session_id`, and `usage`. Custom CLI permissions come from its configuration and the bridge's prompt instructions.

```json
{
  "id": "generic",
  "display_name": "Local Review CLI",
  "command": "local-review",
  "exec_args": ["run"],
  "model_flag": "--model",
  "prompt_mode": "stdin",
  "output_mode": "json"
}
```

Restart the bridge after changing the provider file. Provider discovery reports invalid entries and duplicate IDs.

---

## Prerequisites

1. **Python 3.10+** installed.
2. At least one [provider CLI](#providers) installed and authenticated as required. To use the default provider, check Codex with:
   ```bash
   codex --version
   codex login status    # Should show: Logged in using ChatGPT
   ```

---

## Installation and Setup

Choose your client:

- [1. Antigravity](#1-antigravity)
- [2. Claude Code and Claude Desktop](#2-claude-code-and-claude-desktop)
- [3. DeepSeek Harness](#3-deepseek-harness)
- [4. Cursor, Windsurf, WorkBuddy and Other MCP Clients](#4-cursor-windsurf-workbuddy-and-other-mcp-clients)

---

### 1. Antigravity

Installs the MCP server, `codex-delegate` skill, always-on rule, and `codex_worker` subagent as one bundle (shared across the Antigravity CLI and App).

- **Install via Antigravity CLI (`agy`, Recommended)**:
  ```bash
  git clone https://github.com/longpi233/codex-bridge.git
  agy plugin install ./codex-bridge
  ```
- **Or clone directly into Antigravity's plugins folder**:
  - **macOS / Linux**:
    ```bash
    git clone https://github.com/longpi233/codex-bridge.git ~/.gemini/config/plugins/codex-bridge
    ```
  - **Windows (PowerShell)**:
    ```powershell
    git clone https://github.com/longpi233/codex-bridge.git "$env:USERPROFILE\.gemini\config\plugins\codex-bridge"
    ```
  - **Windows (`cmd`)**:
    ```cmd
    git clone https://github.com/longpi233/codex-bridge.git "%USERPROFILE%\.gemini\config\plugins\codex-bridge"
    ```
- **Or register an existing clone** in `~/.gemini/config/plugins.json`:
  ```json
  { "entries": [{ "path": "/path/to/parent-folder", "include_only": ["codex-bridge"] }] }
  ```

---

### 2. Claude Code and Claude Desktop

The native plugin bundles all 7 MCP tools, the `codex-delegate` skill, and a native `codex-worker` subagent. On Claude Desktop, these apply to **Cowork** and **Claude Code**. For the standard Desktop **Chat** tab, see [Manual Setup](#manual-setup-desktop-chat-tab-custom-python-path-or-env-vars).

#### Option A: Sync via GitHub Marketplace (Recommended — Easy Updates)

- **Claude Desktop (Cowork)**:
  1. Open **Customize** → **Plugins** → **Discover** → click **`+`** *(hovering over `+` shows **Add marketplace**)*.
  2. Enter `longpi233/codex-bridge` and click **Sync**.
  3. Install **`codex-bridge`** from the synced marketplace.
- **Claude Code**:
  ```text
  # Claude Code 2.1.275+
  /plugin install codex-bridge --marketplace longpi233/codex-bridge

  # Earlier versions with /plugin
  /plugin marketplace add longpi233/codex-bridge
  /plugin install codex-bridge@codex-bridge
  /reload-plugins
  ```
  You can also load a local clone directly with `claude --plugin-dir /path/to/codex-bridge`.

#### Option B: Upload Prebuilt `.plugin` Package (Claude Desktop Cowork)

1. Download **`codex-bridge.plugin`** from [GitHub Releases](https://github.com/longpi233/codex-bridge/releases/latest) *(or build it locally with `python scripts/pack_claude_plugin.py`)*.
2. Open **Customize** → **Plugins** → **Upload local plugin** and select `codex-bridge.plugin`.

#### Manual Setup (Desktop Chat Tab, Custom Python Path, or Env Vars)

- **Claude Desktop (Chat / Cowork)**: Open **Settings… → Developer → Edit Config** (`%APPDATA%\Claude\claude_desktop_config.json` on Windows or `~/Library/Application Support/Claude/claude_desktop_config.json` on macOS), use the JSON template in [§4](#4-cursor-windsurf-workbuddy-and-other-mcp-clients) with your Python path (`python` on Windows or `python3` / full path on macOS/Linux), then fully quit and relaunch Claude Desktop.
- **Claude Code CLI**:
  ```bash
  git clone https://github.com/longpi233/codex-bridge.git /path/to/codex-bridge
  # Use `python3` instead of `python` on macOS/Linux if `python` is unavailable
  claude mcp add-json codex-bridge '{"command":"python","args":["-u","/path/to/codex-bridge/server/codex_mcp_server.py"]}'
  ```
  *(Add `-s user` before `codex-bridge` to register globally.)*

---

### 3. DeepSeek Harness

DSH supports `codex-bridge` as a native Cordis plugin bundle and automatically mounts all 7 MCP tools and the bundled `codex-delegate` skill.

- **Install via DSH CLI (Recommended)**:
  ```bash
  # Replace `desktop` with your profile name if different (e.g. `web` or `tui`)
  dsh plugin --profile desktop add github:longpi233/codex-bridge
  ```
  *(Or pass a local clone path: `dsh plugin --profile desktop add /path/to/codex-bridge`.)*
  Then enable **`codex-bridge`** in DSH's Plugins page (or add `"codex-bridge"` to `dsh.profile.bundles` in `~/.dsh/profiles/<profile>/package.json`). *(If you previously added a manual `cordis.patch.yml` entry below, remove it before enabling the plugin bundle.)*

- **Or configure manually via `cordis.patch.yml`**:
  Append the entry below to `~/.dsh/profiles/<profile>/cordis.patch.yml` and save (DSH hot-reloads without restarting):
  ```yaml
  - insert:
      - id: codex-bridge-mcp-manual
        name: '@deepseek-ai/dsh-mcp-client'
        config:
          serverName: codex-bridge
          transport: stdio
          command: 'C:\Python311\python.exe'    # absolute path to Python
          args: ['-u', 'D:\tools\codex-bridge\server\codex_mcp_server.py']
          cwd: 'D:\tools\codex-bridge'
          toolCallTimeoutMs: 1800000
          failOnStartupError: true
  ```

---

### 4. Cursor, Windsurf, WorkBuddy and Other MCP Clients

1. **Clone the repository**:
   ```bash
   git clone https://github.com/longpi233/codex-bridge.git /path/to/codex-bridge
   ```
2. **Add `codex_bridge` to your client's MCP configuration** (`~/.cursor/mcp.json`, `%USERPROFILE%\.workbuddy\mcp.json`, Windsurf `mcp_config.json`, etc.):
   ```json
   {
     "mcpServers": {
       "codex_bridge": {
         "command": "/path/to/python",
         "args": ["-u", "/path/to/codex-bridge/server/codex_mcp_server.py"]
       }
     }
   }
   ```
   - Replace `"/path/to/python"` with your Python executable path (e.g. `C:/Python311/python.exe` on Windows or `/usr/local/bin/python3` on macOS/Linux).
   - **WorkBuddy**: After saving `mcp.json`, completely quit and restart WorkBuddy, then open **Connectors → Custom Connectors** and click **Trust** on `codex_bridge`.
3. **Install the Skill & Rule (Recommended)**:
   - **Skill**: Copy or symlink `skills/codex-delegate/` to your client's skill folder (`~/.agents/skills/codex-delegate`, `.cursor/skills/codex-delegate`, `~/.workbuddy/skills/codex-delegate`, or `.codebuddy/skills/codex-delegate`).
   - **Rule**: Copy [`rules/AGENTS.md`](./rules/AGENTS.md) into your project's `AGENTS.md` or client rules directory.

---

## Quick Start

Once installed, try asking your main agent:

- *"Check my Codex quota and reset time, and recommend which GPT model and reasoning effort we should use."*
- *"Ask Codex in read-only background mode (using the recommended flagship model) to review my uncommitted changes for bugs and edge cases."*
- *"Send this UI screenshot to Codex via `codex_exec` and check layout alignment against `src/App.tsx`."*

## CLI Usage

Run these commands from the plugin or repository root. Use the full script path from a host's background shell. With host completion notifications enabled, the main agent can collect the output when the process finishes. The bridge execution timeout applies.

```bash
python -u server/codex_mcp_server.py cli --help
python -u server/codex_mcp_server.py cli providers
python -u server/codex_mcp_server.py cli quota
python -u server/codex_mcp_server.py cli models --provider antigravity
python -u server/codex_mcp_server.py cli exec --cwd "/path/to/repo" --prompt-file "prompt.txt"
python -u server/codex_mcp_server.py cli review --provider claude --cwd "/path/to/repo" --uncommitted
```

`exec` and `review` return JSON by default. Add `--raw` to print only the response text on success.

---

## Environment Variables

All environment variables are optional:

| Variable | Description |
| :--- | :--- |
| `CODEX_BIN` | Explicit path to `codex` / `codex.exe` if not on `PATH`. |
| `CLAUDE_BIN`, `ANTIGRAVITY_BIN` / `AGY_BIN`, `CURSOR_AGENT_BIN`, `GROK_BIN` | Override the corresponding provider executable. |
| `CODEX_BRIDGE_PROVIDERS_FILE` | Path to JSON definitions for custom providers. |
| `CODEX_HOME` | Custom Codex auth/state directory (defaults to `~/.codex`). |
| `CODEX_DEFAULT_MODEL` | Fallback model id when `model` and `profile` are omitted. |
| `CODEX_BRIDGE_PYTHON` | Explicit Python path for the native DSH plugin bundle. |
| `CODEX_BRIDGE_LOG_FILE` | File path to enable optional JSONL diagnostic logging. |
| `CODEX_BRIDGE_INCLUDE_EMAIL` | Set to `1` to include unmasked `account.email` in quota status (masked by default). |

---

## Troubleshooting

If tools do not show up in your client, verify that the server itself responds cleanly:

- **Windows (PowerShell)**:
  ```powershell
  $p = @'
  {"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}
  {"jsonrpc":"2.0","method":"notifications/initialized"}
  {"jsonrpc":"2.0","id":2,"method":"tools/list"}
  '@
  $p | python -u server/codex_mcp_server.py
  ```
- **macOS / Linux**:
  ```bash
  printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' \
    '{"jsonrpc":"2.0","method":"notifications/initialized"}' \
    '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' \
    | python3 -u server/codex_mcp_server.py
  ```

- If you see two JSON replies and seven tools, check your client's config path, specify the full path to Python, and restart the client. In WorkBuddy, also click **Trust** under Custom Connectors.
- **Hangs with no output**: Make sure `-u` is included in `args` so Python does not buffer stdout.

---

## Running Tests

```bash
# Offline test suite (zero model quota)
python tests/test_codex_bridge.py

# Live smoke tests using your local Codex CLI
python tests/test_codex_bridge.py --live
```

---

## License

Licensed under the [MIT License](./LICENSE).
