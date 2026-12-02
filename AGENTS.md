# Codex GPT Bridge — Agent & Contributor Guide

This guide is for AI coding agents and contributors modifying `codex-bridge`.
Runtime delegation rules for *other* workspaces live in `rules/AGENTS.md` and `skills/codex-delegate/SKILL.md`.

## Repository Layout

- `assets/logo-full.png`, `assets/logo.png`, & `assets/logo-96.png` — Full-resolution `1254×1254` transparent PNG for READMEs (excluded from lightweight plugin bundles), compressed `512×512` PNG (`< 256 KiB` for DSH/Antigravity, also mirrored at `.claude-plugin/icon.png` per Claude official directory convention), and `96×96` quantized PNG (`< 10 KiB`) inlined into MCP `serverInfo.icons` (`SERVER_INFO` `< 15.5k` chars).
- `.claude-plugin/plugin.json`, `.claude-plugin/icon.png`, `.claude-plugin/marketplace.json`, `.mcp.json`, `claude/agents/codex-worker.md` — **Claude Code / Desktop** plugin manifests (`${CLAUDE_PLUGIN_ROOT}`, `codex-bridge` v`0.3.0`) and native Claude subagent (replaces auto-scanning Antigravity's `agents/`).
- `package.json`, `cordis.patch.yml`, `locale/en.json`, `locale/zh.json` — **DSH-exclusive** native Cordis plugin bundle (`name: "codex-bridge"`, synced to v`0.3.0`), resolving Python and `server/codex_mcp_server.py` dynamically via `!!js` with duplicate `serverName` auto-guard, and auto-mounting `skills/` via `@deepseek-ai/dsh-skill-filesystem` (`includeDefaultRoots: false`, `bundledSkillDir`).
- `plugin.json` & `mcp_config.json` — **Antigravity-exclusive** plugin manifest (`v0.3.0`) and MCP config (`${PLUGIN_ROOT}`). Do not add unsupported top-level fields.
- `server/codex_mcp_server.py` — Zero-dependency Python 3.10+ entry point for MCP stdio (Path A), direct `cli` subcommands (Path B), and MCP `2025-11-25` Tasks (Path C). Path A exposes seven tools: `codex_list_providers`, `codex_quota_status`, `codex_list_models`, `codex_exec`, `codex_review`, `codex_job_status`, and `codex_job_cancel`.
- `server/bridge/` — Bridge implementation with shared runtime services in `core/`, provider integration in `providers/`, and the MCP and CLI entry points in `protocol/`.
- `server/bridge/providers/` — Built-in adapters for `codex` (default), `claude`, `antigravity`, `cursor`, and `grok`. The registry also loads validated custom definitions from `CODEX_BRIDGE_PROVIDERS_FILE`.
- `skills/codex-delegate/SKILL.md` & `skills/codex-delegate/references/playbook.md` — Cross-agent delegation workflow and argument recipes.
- `agents/codex_worker.md` — **Antigravity-exclusive** subagent persona (`codex_worker`).
- `rules/AGENTS.md` — Cross-agent concise delegation rule.
- `scripts/pack_claude_plugin.py` — Builds gitignored `dist/codex-bridge.plugin` from the Claude plugin files and the Python bridge package. The archive uses `.claude-plugin/icon.png` and `assets/logo-96.png`.
- `README.md` & `README_CN.md` — Bilingual project documentation.
- `tests/test_codex_bridge.py` — Cross-OS offline unit/concurrency tests and optional `--live` Codex CLI smoke suite (`run_live_codex`).

## Critical Runtime Invariants (Do Not Break)

1. **Antigravity naming & timeout**:
   - Antigravity mounts this plugin as `ServerName: "codex-bridge_codex-bridge"` and enforces a default **180s** per-call timeout. Heavy runs via Path A must use `background: true` + `codex_job_status(wait_seconds=...)` (`~20` on 30s hosts, `30`–`45` on 60s hosts or `low`/`medium`, `90`–`120` on 180s+ hosts for `high`+).
2. **MCP protocol & model defaults**:
   - `initialize` negotiates across `SUPPORTED_PROTOCOL_VERSIONS` (`2024-11-05`..`2025-11-25`) and responds with empty `resources/list`, `resources/templates/list`, and `prompts/list`. `2025-03-26` accepts receive-side JSON-RPC batches.
   - `main()` validates JSON-RPC 2.0 envelopes (`jsonrpc: "2.0"`, `method`, `_is_valid_jsonrpc_id`), catches `(json.JSONDecodeError, ValueError)` (Python 3.11+ huge ints), validates `additionalProperties: false` via `TOOL_ALLOWED_ARGS`, keeps `codex_job_cancel` on `control_executor`, and dispatches concurrently via `ThreadPoolExecutor` + `SEND_LOCK`.
   - When `model` is omitted, honor `CODEX_DEFAULT_MODEL` or omit `-m` so Codex CLI uses its configured default. Never hardcode a default model slug.
   - Accept optional `provider` for quota, models, exec, and review. Preserve the Codex default and report unsupported quota or model discovery with a structured response.
   - Path C advertises `capabilities.tasks` and `execution.taskSupport: "optional"` on `codex_exec` and `codex_review` only when `2025-11-25` is negotiated. Task-augmented `tools/call` accepts `params.task` alongside `params.arguments` and returns `result.task.taskId`. Support `tasks/get`, `tasks/result`, `tasks/list`, `tasks/cancel`, and terminal `notifications/tasks/status` after the creation response. Keep ordinary tool calls compatible with `2024-11-05` through `2025-06-18`.
   - Measure protocol task TTL from `createdAt`. `params.task.ttl` is in milliseconds, defaults to `1_800_000`, and is clamped to `60_000`–`3_600_000`. Enforce `MAX_RETAINED_MCP_TASKS` at admission to protect unexpired protocol tasks from finished-job eviction.
3. **Codex CLI flag placement**:
   - Parent flags (`-C <dir>`, `-s <sandbox>`, `--color never`, `-p <profile>`) **must precede** subcommands (`review`, `resume`). On `resume`, `-i <image>` goes **after** `resume` and **before** `<session_id>`.
   - `codex exec review` forbids combining positional `[PROMPT]` (`focus`) with `--uncommitted`/`--base`/`--commit`; `tool_review` routes `focus` + diff scope through read-only `codex exec`.
   - `codex app-server` handshake sends `"initialized"` (not `"notifications/initialized"`).
   - Path B exposes `cli providers` and accepts `--provider <name>` on `cli quota|models|exec|review`. The Codex adapter reuses `tool_quota_status`, `tool_list_models`, `tool_exec`, and `tool_review`. Run `exec` and `review` synchronously inside the CLI process so the host shell can manage background execution. Wire `SIGINT` and `SIGTERM` (where available) into the shared cancellation event and always call `APP_SERVER.close()` during CLI cleanup.
4. **Cross-OS encoding & process-tree cleanup**:
   - Subprocess streams are read as raw `bytes` and decoded via `_decode_bytes()` (strict `utf-8`, then Windows ACP/`mbcs`/locale).
   - `_resolve_codex_command()` prefers native `codex.exe` on Windows (x64/ARM64) and injects `CODEX_MANAGED_BY_NPM=1` / `CODEX_MANAGED_PACKAGE_ROOT`; `_resolve_codex_argv()` further bypasses `.cmd` wrappers via `node` + `codex.js` when available and `_guard_win_batch_argv()` rejects cmd metacharacters on `.cmd`/`.bat` wrappers.
   - `_WinJobObject` uses typed Win32 ctypes bindings without `BREAKAWAY_OK` (falling back to `taskkill /F /T` if Job Object assignment fails); POSIX `_terminate_process_tree()` signals `os.killpg` while skipping already-reaped processes (`returncode is not None`) to prevent PGID reuse.
5. **Session & job safety**:
   - Missing or empty `rateLimits` windows return `tier: "unknown"` (except `credits.unlimited` → `unlimited`, `account.type == "apiKey"` → `api_payg`, or `ordinaryUsageAllowed is False` → `exhausted`), and expired fallback windows are excluded from routing recommendations; upstream absent/all-zero usage omits `usage` and sets `usageUnavailable: true`; `account.email` is masked unless `CODEX_BRIDGE_INCLUDE_EMAIL=1`.
   - `SESSION_LOCK_REFS` pins session locks (for resumed sessions at enqueue time and newly created sessions on `thread.started`), re-validates bindings inside the lock before execution, requires explicit `cwd` for writable sandboxes, and blocks sandbox downgrades. Terminal job states are immutable under `JOBS_LOCK` and `request_id` validates a matching request fingerprint.
   - Keep Codex session keys compatible with existing bindings and scope other providers' keys by provider ID. Use the shared process, job, and review fingerprint helpers for CLI adapters.
6. **Packaging, versions & cross-host docs**:
   - Keep version numbers, `assets/logo.png` (`512–2048 px` square PNG, **strictly `< 256 KiB`** for DSH), and `assets/logo-96.png` (`96×96` PNG, **strictly `< 10 KB`** so `SERVER_INFO` stays `< 16,000` chars) in sync across `server/bridge/__init__.py`, `plugin.json`, `.claude-plugin/plugin.json`, `.claude-plugin/marketplace.json`, `package.json`, and `scripts/pack_claude_plugin.py` (`dist/` is gitignored).
   - Keep `_compute_recommendation()`, server `note` strings, `SKILL.md`, and `playbook.md` free of single-host assumptions: keep skill tool names bare, inline host prerequisites for any `wait_seconds > 45`, and never reference `Antigravity` / `codex_worker` / `invoke_subagent` inside `_compute_recommendation()`.

## Verification & Reload Commands

```bash
# Offline tests (zero quota cost — run after any server/packer edit)
python tests/test_codex_bridge.py

# Check the bridge CLI entry point
python -u server/codex_mcp_server.py cli --help
python -u server/codex_mcp_server.py cli providers

# Validate Claude manifests & rebuild dist/codex-bridge.plugin
claude plugin validate --strict .
python scripts/pack_claude_plugin.py

# Live smoke tests (~23k–110k input tokens on gpt-6-luna low; skip when quota is tight)
python tests/test_codex_bridge.py --live
```

The standalone MCP stdio self-check expects two JSON replies and seven tool names.

```powershell
# PowerShell
$p = @'
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}
{"jsonrpc":"2.0","method":"notifications/initialized"}
{"jsonrpc":"2.0","id":2,"method":"tools/list"}
'@
$p | python -u server/codex_mcp_server.py
```

| Client | How to Reload After Edits |
| :--- | :--- |
| **Antigravity** | `curl -sf -H "Content-Type: application/json" -H "x-codeium-csrf-token: ${ANTIGRAVITY_CSRF_TOKEN}" -d '{"serverName": "codex-bridge_codex-bridge"}' "http://${ANTIGRAVITY_LS_ADDRESS:-localhost:5387}/exa.language_server_pb.LanguageServerService/RefreshMcpServers"` |
| **DSH** | Save `~/.dsh/profiles/<profile>/cordis.patch.yml` (Loader hot-reloads without restarting DSH). |
| **WorkBuddy** | Fully quit and restart WorkBuddy after editing `mcp.json` or `.py` files, then trust the custom connector. |
| **Claude Code / Desktop / Cursor / Windsurf** | Restart or reconnect the MCP client after editing `.py` files. |

> Host-side tool-call timeouts (e.g. DSH's default `60000` ms) end the client RPC wait. Background jobs keep running and can be collected via `codex_job_status`.
