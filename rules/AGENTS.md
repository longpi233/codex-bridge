# Codex GPT Bridge

The `codex-bridge` MCP server exposes `codex_list_providers`, `codex_quota_status`, `codex_list_models`, `codex_exec`, `codex_review`, `codex_job_status`, and `codex_job_cancel`. The default provider is `codex`.

- Use `codex_list_providers` or `cli providers` to discover `claude`, `antigravity`, `cursor`, `grok`, and custom IDs from `CODEX_BRIDGE_PROVIDERS_FILE`. Select with MCP `provider` or shell `--provider <name>` on quota, models, exec, and review. Check the provider's capabilities and permission policy before delegating.
- Before delegating heavy verification or subtasks to Codex, check `codex_quota_status` to sync live 5-hour/7-day quota and reset times, and route model/reasoning effort accordingly.
- Prefer `sandbox: "read-only"` (or `codex_review`), default to `background: true` for file inspection/reviews, and omit `timeout_seconds` (defaults `900s`/`1800s`, `0` = no limit; never pass `30`–`120`).
- Poll efficiently: keep `wait_seconds` safely below your MCP host's call timeout (`~20` on 30s hosts, `30`–`45` on 60s hosts or `low`/`medium`, `90`–`120` for `high`/`xhigh`/`max`/`gpt-6.2-astra` on 180s+ hosts). Omit `job_id` with `include_results: true` when waiting on multiple jobs; for resumable `codex_exec` jobs (`resumable: true` with `sessionId`, unlike ephemeral `codex_review`), you can cancel + resume `session_id` (`low` effort) for early wrap-up.
- **After a chat interruption**: background MCP jobs keep running while the server is alive. Call `codex_job_status()` before editing files or launching new writable tasks to check `activeWritableJobs`, and use `codex_job_cancel(all: true)` to stop all active background jobs at once when needed.
- **Antigravity note**: Antigravity mounts this server under `ServerName: "codex-bridge_codex-bridge"` and also provides the `codex_worker` subagent and `codex-delegate` skill.
- **Path B** runs `python -u "<plugin_or_repo_root>/server/codex_mcp_server.py" cli exec|review ...` in a host's native background shell. Use `cli quota` for quota routing. Hosts with completion notifications enabled report when the process finishes with zero polling.
- **Path C** supports MCP `2025-11-25` Tasks for `codex_exec` and `codex_review` when the client supports protocol-level Tasks.
