# Codex Delegation Agent Playbook

The seven MCP tools (Path A) are the cross-host default. Path B uses the native background shell where available. Path C uses protocol-level Tasks on compatible MCP clients.

> **Tool-naming note**: Examples below use bare tool names (`codex_exec`, etc.). Clients may expose prefixed names based on how the server is registered (e.g., `mcp__plugin_codex-bridge_codex-bridge__<tool>` for a native Claude plugin, `mcp__codex-bridge__<tool>` for direct DSH/`claude mcp add` registration, or `mcp__codex_bridge__<tool>` in WorkBuddy). In Antigravity, wrap arguments in `call_mcp_tool` with `"ServerName": "codex-bridge_codex-bridge"` and `"ToolName": "<tool>"`.

## 1. Select a Provider and Check Codex Quota

The examples use `codex`, the default. Call `codex_list_providers` or `cli providers` to discover `claude`, `antigravity`, `cursor`, `grok`, and custom IDs from `CODEX_BRIDGE_PROVIDERS_FILE`. Pass `provider` on quota, models, exec, or review MCP calls, or `--provider <name>` to the matching shell subcommand. Use the same ID on resume and consult the reported capabilities and sandbox policy. A provider without quota or model discovery returns `source: "provider-unsupported"`.

Tool: `codex_quota_status`

```json
{}
```

Check `recommendation.allowDelegation`, `recommendation.tier`, `recommendation.recommendedModel`, `recommendation.availableModelRoles`, and `recommendation.recommendedReasoningEffort` before choosing a pattern below. For CLI mode, `cli quota` returns the same dynamically resolved guidance (call `codex_list_models` / `cli models` for full model details and `supportedReasoningEfforts`).

## 2. Path A — Fast Pure-Text Q&A (Sync, No File Inspection)

Use synchronous mode **only** for tiny, self-contained questions that do not inspect workspace files (use `availableModelRoles.standard` or omit `model` with `low`). Omit `timeout_seconds` (server defaults to `900s`; never pass `< 180s`).

Tool: `codex_exec`

```json
{
  "prompt": "Compare pros/cons of token-bucket vs sliding-window rate limiting in 5 bullets.",
  "model": "<standard-model-from-codex_quota_status>",
  "reasoning_effort": "low",
  "sandbox": "read-only"
}
```

## 3. Path A — Code Inspection / Deep Analysis (`background: true`)

Use `background: true` whenever Codex reads workspace files, runs shell commands, or uses `medium`/`high`/`xhigh`/`max`/`ultra`/`persistent` reasoning to stay safely below MCP host deadlines (e.g. Antigravity's 3-minute limit). Omit `timeout_seconds` (defaults to `900s` for `low`/`medium`, `1800s` for `high`+), or pass `0` for no hard limit when managing duration yourself.

1. Launch 1 or more parallel batches immediately (generate a fresh, unique `request_id` per logical task and reuse it **only** when retrying that exact request; `background: true` `codex_exec` jobs default to `ephemeral: false` so they are resumable):

Tool: `codex_exec`

```json
{
  "prompt": "Audit batch 1 (files A, B, C) for race conditions. Read all three files in one single python/rg command before analyzing.",
  "model": "<flagship-model-from-codex_quota_status>",
  "reasoning_effort": "xhigh",
  "cwd": "/path/to/repo",
  "sandbox": "read-only",
  "background": true,
  "request_id": "<unique-task-id>"
}
```

2. Poll efficiently (`~20` on 30s hosts, `30`–`45` on 60s hosts or `low`/`medium`, `90`–`120` for `high`/`xhigh`/`max`/`ultra`/`persistent` or flagship models on 180s+ hosts):
   - **Single job** (`120` below assumes a 180s+ host; use `~20` on 30s hosts or `30`–`45` on 60s hosts):
     ```json
     {
       "job_id": "<jobId>",
       "wait_seconds": 120
     }
     ```
   - **Multiple jobs (2+)**: **Omit `job_id`** to wait on all active jobs in a single call instead of alternating polls (`120` assumes a 180s+ host; use `~20` on 30s hosts or `30`–`45` on 60s hosts):
     ```json
     {
       "wait_seconds": 120,
       "include_results": true
     }
     ```

3. Self-directed pause & harvest (wait until `agentMessagesCount > 0` or `toolCallsCount > 0` so there is partial work to harvest; canceling immediately after queuing at `0.0s` yields nothing):
   - Cancel cleanly: `codex_job_cancel({"job_id": "<jobId>"})` (poll `codex_job_status` if it returns `cancelling`) — inspect `result.agentMessages` & `result.activityLog` in the returned payload (no log-file hunting needed).
   - For **resumable `codex_exec` jobs** (`resumable: true` with a `sessionId`; note `codex_review` runs `--ephemeral`), harvest a structured wrap-up via `session_id`:
     ```json
     {
       "session_id": "<sessionId>",
       "model": "<recommended-or-session-model>",
       "reasoning_effort": "low",
       "cwd": "/path/to/repo",
       "sandbox": "read-only",
       "background": true,
       "prompt": "Do not run any new shell commands or searches. Output all verified findings so far in the requested format."
     }
     ```

## 4. Path A — Multi-Turn Review, Fix, and Re-Verify (`session_id`)

Reuse the Codex thread so Codex keeps prior context and achieves high prompt-cache hit rates:

1. **Turn 1**: Pass `"ephemeral": false` in sync `codex_exec` (already default when `"background": true`). Save `sessionId` from the result.
2. **Turn 2+**: Pass `"session_id": "<sessionId>"` (and the same `cwd` / `sandbox`). Avoid changing a `workspace-write` session to `read-only` on resume (rejected by server). Call `codex_job_status` with `{}` to list tracked `activeSessions` if you need to recover a `sessionId`.

## 5. Path A — Git Diff Review (`codex_review`)

Use `background: true` on `codex_review` (even a small single-commit sync review takes ~45s+, exceeding short-timeout host limits):

- **Uncommitted changes**: `{"cwd": "<repo>", "model": "<recommended-model>", "reasoning_effort": "medium", "uncommitted": true, "background": true}` (or omit `model` to use Codex's configured default)
- **Branch diff**: `{"cwd": "<repo>", "base": "main", "background": true}`
- **With custom focus**: `{"cwd": "<repo>", "uncommitted": true, "focus": "Focus on SQL injection and transaction rollback paths.", "background": true}` (automatically runs via `focused-readonly-exec` and checks `workspaceChangedDuringReview`).
- **With Codex config profile or screenshot**: pass `"profile": "<name>"` to `codex_exec`/`codex_review`, or `"images": ["D:/path/to/screenshot.png"]` to `codex_exec`.

## 6. Path B — Native Background Shell / CLI Mode

Replace `<plugin_or_repo_root>` with the installed plugin or repository directory. Use the host's native background shell for long commands, such as Antigravity `run_command`, Claude Code `Bash(run_in_background: true)`, or a DSH background shell. With completion notifications enabled, the host notifies the main agent with zero polling. Shell execution is outside the MCP per-call deadline, including Antigravity's default 180s limit. `--timeout-seconds` still controls the Codex execution timeout.

```bash
python -u "<plugin_or_repo_root>/server/codex_mcp_server.py" cli quota
python -u "<plugin_or_repo_root>/server/codex_mcp_server.py" cli models --include-hidden
python -u "<plugin_or_repo_root>/server/codex_mcp_server.py" cli exec --cwd "/path/to/repo" --prompt-file "prompt.txt" --reasoning-effort high
python -u "<plugin_or_repo_root>/server/codex_mcp_server.py" cli review --cwd "/path/to/repo" --base main --focus-file "focus.txt" --raw
```

- `exec` requires one prompt source. Use `--prompt "your prompt"` for short text, `--prompt-file` for a UTF-8 file, or `--prompt-stdin` with piped input. Use `--image` once per image and `--no-skip-git-repo-check` to require the Git repository check.
- `exec` defaults to read-only. Use `--sandbox workspace-write` with an explicit `--cwd` only for authorized edits. Sessions persist by default. Save `sessionId` and pass `--session-id` with the same workspace and sandbox for follow-up runs. Use `--ephemeral` for one-off `exec` runs.
- `review` is read-only and uses uncommitted changes by default. Choose `--uncommitted`, `--base`, or `--commit` for diff scope. Use either `--focus` or `--focus-file` for custom instructions. For a focus-only review, pass `--no-uncommitted` with a focus and omit `--base` and `--commit`.
- Both `exec` and `review` accept `--model`, `--profile`, `--reasoning-effort`, and `--timeout-seconds`. Output defaults to JSON. `--raw` prints only the response text on success, so keep JSON output when you need `sessionId` or other metadata.

## 7. Path C — MCP `2025-11-25` Tasks

On a client with native Tasks support, negotiate `2025-11-25` and check `capabilities.tasks` and `execution.taskSupport: "optional"` on `codex_exec` and `codex_review`. Send `task` as a sibling of `arguments` in `tools/call`.

```json
{
  "jsonrpc": "2.0",
  "id": 3,
  "method": "tools/call",
  "params": {
    "name": "codex_review",
    "arguments": {"cwd": "/path/to/repo", "uncommitted": true},
    "task": {}
  }
}
```

Use the returned `task.taskId` as `taskId` in `tasks/get`, `tasks/result`, or `tasks/cancel`. `tasks/list` lists retained protocol tasks. After a terminal `notifications/tasks/status`, call `tasks/result` to collect the tool output. `tasks/result` can also wait for an active task, subject to the client's request deadline. If the client neither receives status notifications nor awaits `tasks/result`, poll `tasks/get` at the advertised `pollInterval` until the task reaches a terminal status, then collect the result. The advertised `ttl` is measured from `createdAt`. On clients without Tasks support, use the Path A background workflow.

## 8. Windows Prompt Tip

To avoid per-file PowerShell `$PROFILE` startup delays on Windows, always instruct Codex in your prompt when inspecting multiple files:
> *"Read the target files together in a single command (e.g. one `python` or `rg` invocation) rather than spawning separate shell calls per file."*
