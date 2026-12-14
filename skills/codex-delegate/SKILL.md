---
name: codex-delegate
description: >-
  Delegate verification, code review, or bounded subtasks to local coding CLIs
  via codex-bridge MCP tools or shell mode, with live quota routing for Codex.
---

# Codex GPT Delegation & Verification

Use this skill for a second opinion, cross-model verification, or a bounded subtask. Codex is the default. Call `codex_list_providers` or `cli providers` to discover `claude`, `antigravity`, `cursor`, `grok`, and custom IDs loaded from `CODEX_BRIDGE_PROVIDERS_FILE`. Select an available provider using MCP `provider` or CLI `--provider <name>` on quota, models, exec, and review. Use the same provider when resuming a session.

> **Tool-naming note**: Skills always refer to bare MCP tool names (`codex_exec`, `codex_review`, etc.). Clients may expose prefixed names based on how the server is registered (for example, `mcp__plugin_codex-bridge_codex-bridge__<tool>` when installed as a native Claude plugin, `mcp__codex-bridge__<tool>` for direct DSH/`claude mcp add` registration, or `mcp__codex_bridge__<tool>` in WorkBuddy). In Antigravity, the plugin server is mounted as `ServerName: "codex-bridge_codex-bridge"` (via `call_mcp_tool`) and provides the `codex_worker` subagent.

## 1. Check Codex Quota & Reset Time

Before dispatching a non-trivial Codex task, call `codex_quota_status`. When working through CLI mode, run `python -u "<plugin_or_repo_root>/server/codex_mcp_server.py" cli quota` for the same quota and reset-time guidance.

For another provider, use the capabilities and sandbox policy from provider discovery. Quota and model calls can return `source: "provider-unsupported"`.

- **5-hour primary window (`primary5hWindow`)** and **7-day secondary window (`secondary7dWindow`)** report `usedPercent`, `remainingPercent`, `resetsAtLocal`, and `minutesUntilReset` (single-window plans without a 5h limit, such as weekly-only Pro plans, automatically normalize into `secondary7dWindow`).
- **`pacingMetrics`** computes `surplusRatio = remainingPercent / remainingWindowTimePercent`. A ratio `> 1.0` means your remaining quota outpaces the remaining time before reset.
- Treat the server-returned **`recommendation.tier`**, **`recommendation.recommendedModel`** (dynamically selected from live available models via `codex app-server`), **`recommendation.alternativeModel`**, **`recommendation.availableModelRoles`** (`flagship` / `standard` / `lightweight`), and **`recommendation.recommendedReasoningEffort`** as authoritative, using the summary below as a quick reference for `strategy`, `suggestedUseCases`, and `avoidUseCases`:

| Tier | Condition | Recommended Role & Effort | Strategy & Diverse Use Cases |
| :--- | :--- | :--- | :--- |
| `unlimited` | `credits.unlimited == true` | Flagship (`high`+) or standard (`medium`) | **Free delegation**: deep architecture/security audits, pre-merge reviews, parallel subtasks without rolling window caps. |
| `use_it_or_lose_it` | Weekly reset <=24h with surplus >=1.5x & >=15% left (or <=6h & >=8% left) while 5h >=15%, OR 5h reset <=60m with >=25% left while 7d >=20% | Flagship (`xhigh`/`max`/`ultra`/`persistent`) or parallel standard (`high`) | **Maximize burn before reset**: deep architecture/security audits, parallel background jobs/workers across modules, test-suite generation, refactoring proposals. |
| `abundant` | >= 50% remaining on active window(s) | Flagship (`high`) or standard (`medium`/`high`) | **Free delegation**: cross-model design verification, pre-merge `codex_review`, bounded implementation subtasks. |
| `moderate_surplus` | 20%–49% remaining, with 7d surplus >=1.2x or (5h resets <=90m & 7d >=25%) | Standard (`high`) or flagship (`medium`) | **Selective deep or standard**: focused `codex_review` on uncommitted diffs, targeted flagship audit on high-risk paths (auth/concurrency/data). |
| `moderate` | 20%–49% remaining, normal pacing | Standard (`medium`) | **Focused verification**: single-module diff review, concrete bug/API contract checks. |
| `api_payg` | API-key pay-as-you-go account (no 5h/7d windows) | Standard (`medium`) or flagship (`high`) | **Cost-aware delegation**: standard reviews with the everyday coding model; reserve the flagship model for high-risk or complex tasks. |
| `conserve_5h_short_wait` | 5h <20% & resets <=60m, while 7d >=25% | Standard (`low`) or lightweight (`low`) now | **Defer heavy work**: run only tiny sanity checks now and queue deep flagship reviews after the 5h reset. |
| `conserve` | < 20% remaining with long wait | Standard (`low`) or lightweight (`low`) | **High-ROI only**: concise read-only checks on critical diffs or specific error traces. |
| `exhausted` | < 3% remaining or blocked | None | **Wait for reset**: report `resetsAtLocal` to the user and verify locally (or ask if they want to use a reset credit). |
| `unknown` | Live rate-limit windows unavailable | Standard (`low`) or lightweight (`low`) | Proceed conservatively with small checks until quota status is confirmed. |

Do not hardcode stale model slugs—always prefer `recommendation.recommendedModel` / `availableModelRoles` from `codex_quota_status` or inspect full model metadata and `supportedReasoningEfforts` via `codex_list_models` (`cli models`).
When reporting quota status to the user, share only `tier`, remaining percentages, and reset times—do not echo personal account identifiers.

## 2. Path A — MCP Tools (Cross-Host Default)

The seven MCP tools are the cross-host default. The examples below use Codex. Apply the selected provider's capabilities and sandbox policy when adapting them.

1. **Git diff / repository review (`codex_review`)**:
   - Runs strictly in `read-only` mode against `cwd` (supports optional `profile`).
   - Specify one target: `uncommitted: true` (default when `base`/`commit` omitted), `base: "main"`, or `commit: "<sha>"`. Adding `focus` automatically routes through a read-only `codex exec` scoped to that diff.
2. **General verification or bounded subtask (`codex_exec`)**:
   - Keep `sandbox: "read-only"` (default) for verification, audits, design critique, or Q&A.
   - Use `sandbox: "workspace-write"` **only** when explicitly delegating file edits to Codex, and review the resulting diff afterward.
   - Pass `cwd` when Codex needs to inspect workspace files (validated upfront to exist).
   - Optional **`profile`** (`-p`) reuses a named config profile in `$CODEX_HOME`, and **`images`** (`-i`) attaches local screenshots/images for multimodal visual verification.
   - **Multi-turn context continuity (`session_id`)**: Sync calls default to `ephemeral: true`, while `background: true` calls default to `ephemeral: false` (`resumable: true`) so long or interrupted jobs can always be resumed. Pass `ephemeral: false` on sync calls if you also want follow-up turns, then pass `session_id: "<sessionId>"` to resume with full prior context and prompt caching (call `codex_job_status` with `{}` to inspect tracked `activeSessions`).
3. **Smart Polling, Flexible Timeouts & Self-Directed Pause**:
   - **Require `background: true` on short-timeout hosts & for file-reading or review tasks**: Even a small single-commit `codex_review` can take ~45s+ synchronously, so on hosts with short (30–60s) or unknown per-call deadlines, `codex_review` and any `medium`+ task **must** use `background: true` (plus optional `request_id`).
   - **Batch-wait & match `wait_seconds` to effort and host timeout** (to avoid wasteful 20+ poll loops):
     - For `low`/`medium`: use `wait_seconds: 30`–`45` on 60s+/180s+ hosts (or `~20` on 30s hosts).
     - For `high`/`xhigh`/`max`/`ultra`/`persistent` (especially flagship models): use **`wait_seconds: 90`–`120`** on hosts with 180s+ timeouts (like Antigravity), **`30`–`45`** on 60s hosts, or **`~20`** on 30s hosts (unless raised in host config). `codex_job_status` wakes early as soon as jobs finish.
     - When **2 or more background jobs** are running, **do NOT alternate single-`job_id` polls**. Omit `job_id` and call `codex_job_status(wait_seconds=..., include_results=true)` to wait on all active jobs in one call. Keep polling turns brief without repeating partial previews.
   - **Flexible `timeout_seconds` & self-directed pause-and-harvest**:
     - Omit `timeout_seconds` for normal tasks (defaults: `900s` for `low`/`medium`, `1800s` for `high`+, up to `3600s`; pass `0` for no hard wall-clock limit when you want to manage completion yourself). Never pass small values like `30`–`120`.
     - Watch `elapsedSeconds`, `idleSeconds`, `agentMessagesCount`, and `toolCallsCount` in `codex_job_status`. If a job has made progress (`agentMessagesCount > 0` or `toolCallsCount > 0`) and is stalling or taking too long, call `codex_job_cancel(job_id=...)` yourself (and poll `codex_job_status` if it returns `cancelling`): once terminal status settles, all captured `result.agentMessages` and recent `result.activityLog` are returned directly (no log-file hunting needed). For **resumable `codex_exec` jobs** (`resumable: true` with a `sessionId`), you can immediately call `codex_exec(session_id=..., reasoning_effort="low", prompt="Do not run any new tools or searches; output all verified findings so far.")` to harvest a structured wrap-up without re-running work (`codex_review` runs `--ephemeral` and cannot be resumed). Canceling immediately after launch while counts are still `0` leaves nothing to harvest.
     - **Chat interruption hygiene**: interrupting a chat cancels only the active poll RPC, not already-launched background jobs. After an interruption (or before starting concurrent edits), call `codex_job_status()` to check `activeWritableJobs`, and call `codex_job_cancel(all=true)` (optionally filtered by `provider`) if the user wants all background jobs stopped immediately.
   - **Antigravity-only (`codex_worker` subagent)**: For heavy flagship or multi-job workflows in Antigravity, prefer invoking `codex_worker` via `invoke_subagent` so polling stays out of the main conversation context.

## 3. Path B — Native Background Shell / CLI Mode

Run `python -u "<plugin_or_repo_root>/server/codex_mcp_server.py" cli <subcommand>` directly with Python and the local Codex CLI. The bridge requires no additional packages. For long `exec` or `review` runs, use the host's native background shell with completion notifications enabled, such as Antigravity `run_command`, Claude Code `Bash(run_in_background: true)`, or a DSH background shell. The host notifies the main agent on completion with zero polling. The MCP per-call deadline, including Antigravity's 180s default, does not apply to the shell process. The Codex execution timeout still applies.

- `exec` takes exactly one of `--prompt`, `--prompt-file` (UTF-8), or `--prompt-stdin`. It defaults to read-only and persists sessions unless you pass `--ephemeral`. Save `sessionId` from the JSON output and pass `--session-id` with the same `--cwd` and `--sandbox` to resume.
- `review` requires `--cwd` and runs read-only. It defaults to uncommitted changes and accepts `--base` or `--commit` for another diff scope, plus optional `--focus` or `--focus-file` (UTF-8).
- `quota` and `models` print JSON. Pass `--include-hidden` to `models` to include hidden models. Both `exec` and `review` also print JSON by default and accept `--raw` to print only the response text on success.

## 4. Path C — MCP `2025-11-25` Tasks

Use this path when the client negotiates `2025-11-25` and natively supports protocol-level Tasks. Look for `capabilities.tasks` and `execution.taskSupport: "optional"` on `codex_exec` and `codex_review`. Add `task: {}` to the `tools/call` parameters alongside `name` and `arguments`. Collect the result with `tasks/result` using the returned `taskId`. The protocol also provides `tasks/get`, `tasks/list`, `tasks/cancel`, and terminal `notifications/tasks/status`. Ordinary tool calls and the Path A background workflow remain available.

## 5. Verification & Performance Best Practices

- **Split large multi-file audits into bounded batches**: Avoid sending 20+ files to a single `codex_exec` call. Split into parallel batches of ~5–10 files via `background: true` jobs (or parallel `codex_worker` subagents in Antigravity).
- **Windows tip — minimize sequential shell calls**: On Windows, each shell invocation inside Codex can incur PowerShell `$PROFILE` startup overhead. When asking Codex to inspect multiple files on Windows, instruct it to batch reads/searches in a single command (e.g. `rg` or one `python` script) rather than reading files one-by-one.
- **Give concrete acceptance criteria**: Supply exact file paths, reproduction steps, or diff scope, and verify any reported findings before reporting them as fixed.
- See the Agent Playbook for copy-ready MCP arguments, CLI commands, and a Tasks request. [Agent Playbook](./references/playbook.md)
