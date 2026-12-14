# Codex GPT Bridge (`codex-bridge`)

<p align="center">
  <img src="./assets/logo-full.png" alt="codex-bridge logo" width="220" />
</p>

<p align="center">
  <a href="./README.md">English</a> | <strong>简体中文</strong>
</p>

<p align="center">
  <code>Python 3.10+</code> · <code>零外部依赖</code> · <code>MCP stdio</code> · <code>Windows / macOS / Linux</code> · <code>MIT License</code>
</p>

**`codex-bridge`** 是一个零第三方依赖的 MCP 服务端与命令行桥接工具，用于把任务和代码审查委派给本地编程助手。默认使用 OpenAI Codex，也支持 Claude Code、Antigravity、Cursor Agent、Grok 以及自定义 CLI。

---

## 目录导航

- [核心特性](#核心特性)
- [MCP 工具一览](#mcp-工具一览)
- [执行后端](#执行后端)
- [前置条件](#前置条件)
- [安装与部署](#安装与部署)
- [快速上手](#快速上手)
- [CLI 用法](#cli-用法)
- [环境变量](#环境变量)
- [故障排查](#故障排查)
- [运行测试](#运行测试)
- [开源协议](#开源协议)

---

## 核心特性

- **动态模型发现与配额感知**：主力 Agent 在委派前可通过 `codex_quota_status` / `codex_list_models` 实时读取 5 小时与 7 天 Codex 配额、重置时间及当前账号最新可用模型，按建议动态路由主力旗舰或日常模型与推理强度。
- **MCP 后台任务**使用 `background: true` 执行长时间分析或代码审查，再用 `codex_job_status` 收取结果。
- **原生后台终端**：可直接运行 Bridge CLI，不受 MCP 单次调用时限约束。支持完成通知的客户端可在任务结束时提醒主力 Agent，无需轮询。
- **MCP `2025-11-25` Tasks**：兼容的客户端可将 `codex_exec` 和 `codex_review` 作为协议级任务提交，并异步收取结果。
- **多轮上下文续接**：保留 Codex 会话上下文，方便“审查 → 修改 → 复验”连续推进，不必每轮从头讲起。
- **多模态传图与配置复用**：支持直接把本地截图喂给 GPT 分析（`images`），也可直接复用 `~/.codex` 中的配置档（`profile`）。
- **零依赖全平台可用**：纯 Python 3.10+ 标准库实现，Windows、macOS 与 Linux 开箱即用。

## MCP 工具一览

| 工具名 | 功能简介 |
| :--- | :--- |
| `codex_list_providers` | 列出已注册的执行后端、可用性、能力和权限策略。 |
| `codex_quota_status` | 查询当前 5 小时 / 7 天 Codex 实时配额、重置时间，并给出模型与推理强度建议。 |
| `codex_list_models` | 列出 Codex 或 Antigravity 的可用模型。 |
| `codex_exec` | 执行非交互任务，支持按后端传入参数和选择后台运行。 |
| `codex_review` | 以只读模式对未提交改动、分支差异、指定 Commit 或自定义关注点进行代码审查。 |
| `codex_job_status` | 查看或等待后台任务完成并收取结果，同时列出当前可续接的活跃会话。 |
| `codex_job_cancel` | 安全取消排队或运行中的后台任务并清理其子进程。 |

## 执行后端

在 `codex_quota_status`、`codex_list_models`、`codex_exec` 或 `codex_review` 中传入 `provider`；在终端中使用 `cli quota|models|exec|review --provider <name>`。省略时使用 `codex`。执行结果和任务状态包含后端 ID。续接会话时应使用同一后端。

| ID | 可执行文件路径变量 | `sandboxEnforcement` | 能力与权限 |
| :--- | :--- | :--- | :--- |
| `codex`（默认） | `CODEX_BIN` | `provider-enforced` | 实时配额、模型列表、会话续接、传图、Profile 与原生沙箱。 |
| `claude` | `CLAUDE_BIN` | `provider-enforced` | 支持通过 UUID 续接和临时会话。只读使用 plan 模式与 Read、Grep、Glob，并禁用设置来源、已配置的 MCP 服务及斜杠命令。 |
| `antigravity` | `ANTIGRAVITY_BIN` 或 `AGY_BIN` | `mode-based` | 支持模型列表和会话续接。只读启用 plan 模式与 CLI 沙箱，并禁用斜杠命令。 |
| `cursor` | `CURSOR_AGENT_BIN` | `mode-based` | 支持续接和只读 Ask 模式。写入权限取决于 Cursor 配置。 |
| `grok` | `GROK_BIN` | `advisory` | 只读依赖提示词与 CLI 默认审批策略。可写模式使用 `--always-approve`。 |
| 自定义后端 | `CODEX_BRIDGE_PROVIDERS_FILE` | `advisory` | 权限取决于所配置的 CLI 和提示词。 |

用 `codex_list_providers` 或 `cli providers` 查询可执行文件是否可用。配额或模型查询遇到不支持的能力时返回 `source: "provider-unsupported"`。`sandboxPolicy` 标明后端的权限策略。带 Git 范围的非 Codex 审查会附带有长度上限的差异或状态。采用 `mode-based` 或 `advisory` 的审查会返回 `sandboxNotice`，说明模式或提示词约束的范围。

MCP 和终端 CLI 在 `<CODEX_HOME>/.codex-bridge` 下共享按后端隔离的会话绑定，并通过操作系统文件锁串行运行同一会话的各轮请求。

将 `CODEX_BRIDGE_PROVIDERS_FILE` 指向可信的 UTF-8 JSON 文件。文件可包含单个定义或定义数组。必填字段为 `id`、`display_name`、`command`，可选字段包括 `exec_args`、`cwd_flag`、`model_flag`、`resume_flag`、`env` 和布尔能力字段 `capabilities.exec`、`capabilities.review`、`capabilities.resume`。输入模式 `prompt_mode` 可设为 `stdin`（默认）或 `arg`，输出模式 `output_mode` 可设为 `text`（默认）、`json` 或 `jsonl`。自定义后端的权限取决于 CLI 配置与提示词。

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

修改配置后重启桥接服务。后端列表会报告无效条目和重复 ID。

---

## 前置条件

1. 已安装 **Python 3.10+**。
2. 已安装至少一个[执行后端](#执行后端)，并按需完成登录。使用默认后端时，可检查 Codex：
   ```bash
   codex --version
   codex login status    # 期望看到：Logged in using ChatGPT
   ```

---

## 安装与部署

选择你正在使用的客户端：

- [1. Antigravity](#1-antigravity)
- [2. Claude Code 与 Claude Desktop](#2-claude-code-与-claude-desktop)
- [3. DeepSeek Harness](#3-deepseek-harness)
- [4. Cursor、Windsurf、WorkBuddy 及其他 MCP 客户端](#4-cursorwindsurfworkbuddy-及其他-mcp-客户端)

---

### 1. Antigravity

一键安装完整插件包，自动加载 MCP 服务、`codex-delegate` 技能、常驻规则以及 `codex_worker` 子代理（Antigravity CLI 与 App 插件自动同步）。

- **通过 Antigravity CLI 安装（`agy`，推荐）**：
  ```bash
  git clone https://github.com/longpi233/codex-bridge.git
  agy plugin install ./codex-bridge
  ```
- **或直接克隆到 Antigravity 插件目录**：
  - **macOS / Linux**：
    ```bash
    git clone https://github.com/longpi233/codex-bridge.git ~/.gemini/config/plugins/codex-bridge
    ```
  - **Windows（PowerShell）**：
    ```powershell
    git clone https://github.com/longpi233/codex-bridge.git "$env:USERPROFILE\.gemini\config\plugins\codex-bridge"
    ```
  - **Windows（`cmd`）**：
    ```cmd
    git clone https://github.com/longpi233/codex-bridge.git "%USERPROFILE%\.gemini\config\plugins\codex-bridge"
    ```
- **或将已有目录注册到 `~/.gemini/config/plugins.json`**：
  ```json
  { "entries": [{ "path": "/path/to/parent-folder", "include_only": ["codex-bridge"] }] }
  ```

---

### 2. Claude Code 与 Claude Desktop

插件安装后提供全部 7 个 MCP 工具、`codex-delegate` 技能以及 Claude 原生的 `codex-worker` 子代理。在 Claude Desktop 中，这些功能适用于 **Cowork** 和 **Claude Code**。使用常规 Desktop **Chat** 标签页时，请参照[手动配置](#手动配置desktop-chat-标签页自定义-python-路径或环境变量)。

#### 方式 A：通过 GitHub 市场在线同步（推荐，便于后续同步更新）

- **Claude Desktop（Cowork）**：
  1. 打开 **Customize（自定义）** → **Plugins（插件）** → **Discover** → 点击 **`+`** *（鼠标悬停在 `+` 上会显示 **Add marketplace**)*.
  2. 输入 `longpi233/codex-bridge`，点击 **Sync**。
  3. 同步完成后安装 **`codex-bridge`** 即可。
- **Claude Code**：
  ```text
  # Claude Code 2.1.275 及以上
  /plugin install codex-bridge --marketplace longpi233/codex-bridge

  # 较早支持 /plugin 的版本
  /plugin marketplace add longpi233/codex-bridge
  /plugin install codex-bridge@codex-bridge
  /reload-plugins
  ```
  也可以直接加载本地克隆目录：`claude --plugin-dir /path/to/codex-bridge`。

#### 方式 B：上传预构建的 `.plugin` 插件包（Claude Desktop Cowork 离线方式）

1. 前往 [GitHub Releases](https://github.com/longpi233/codex-bridge/releases/latest) 下载 **`codex-bridge.plugin`** *（或克隆仓库后运行 `python scripts/pack_claude_plugin.py` 自行打包）*。
2. 在 Claude Desktop 打开 **Customize（自定义）** → **Plugins（插件）** → **Upload local plugin**，拖入或选择 `codex-bridge.plugin`。

#### 手动配置（Desktop Chat 标签页、自定义 Python 路径或环境变量）

- **Claude Desktop（Chat / Cowork）**：打开 **Settings… → Developer → Edit Config**（Windows 为 `%APPDATA%\Claude\claude_desktop_config.json`，macOS 为 `~/Library/Application Support/Claude/claude_desktop_config.json`），按 [第 4 节](#4-cursorwindsurfworkbuddy-及其他-mcp-客户端) 的 JSON 模板填写（macOS/Linux 若无 `python` 请用 `python3` 或完整路径），保存后彻底退出并重启 Claude Desktop。
- **Claude Code CLI**：
  ```bash
  git clone https://github.com/longpi233/codex-bridge.git /path/to/codex-bridge
  # macOS / Linux 若无 python 命令，请改用 python3
  claude mcp add-json codex-bridge '{"command":"python","args":["-u","/path/to/codex-bridge/server/codex_mcp_server.py"]}'
  ```
  *（如需全局生效，在 `codex-bridge` 前加上 `-s user`。）*

---

### 3. DeepSeek Harness

DSH 原生支持以 Cordis 插件包形式安装 `codex-bridge`，并自动挂载全部 7 个 MCP 工具与内置的 `codex-delegate` 技能。

- **通过 DSH 命令行安装（推荐）**：
  ```bash
  # 如使用其他 profile（例如 web / tui），请替换 desktop
  dsh plugin --profile desktop add github:longpi233/codex-bridge
  ```
  *（也可从本地目录安装：`dsh plugin --profile desktop add /path/to/codex-bridge`。）*
  随后在 DSH 的「插件」页面启用 **`codex-bridge`**（或在 `~/.dsh/profiles/<profile>/package.json` 的 `dsh.profile.bundles` 中加入 `"codex-bridge"`）即可。*（如果你此前手动配置过下方的 `cordis.patch.yml` 条目，请先删除旧条目再启用插件包。）*

- **或手动写入 `cordis.patch.yml`**：
  将以下片段追加到 `~/.dsh/profiles/<profile>/cordis.patch.yml` 并保存（DSH 会自动热重载，无需重启）：
  ```yaml
  - insert:
      - id: codex-bridge-mcp-manual
        name: '@deepseek-ai/dsh-mcp-client'
        config:
          serverName: codex-bridge
          transport: stdio
          command: 'C:\Python311\python.exe'    # 填写本机 Python 绝对路径
          args: ['-u', 'D:\tools\codex-bridge\server\codex_mcp_server.py']
          cwd: 'D:\tools\codex-bridge'
          toolCallTimeoutMs: 1800000
          failOnStartupError: true
  ```

---

### 4. Cursor、Windsurf、WorkBuddy 及其他 MCP 客户端

1. **克隆仓库**：
   ```bash
   git clone https://github.com/longpi233/codex-bridge.git /path/to/codex-bridge
   ```
2. **在客户端的 MCP 配置中添加 `codex_bridge`**（例如 `~/.cursor/mcp.json`、`%USERPROFILE%\.workbuddy\mcp.json`、Windsurf 的 `mcp_config.json` 等）：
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
   - 请将 `"/path/to/python"` 替换为本机 Python 可执行文件的完整路径（例如 Windows 用 `C:/Python311/python.exe`，macOS/Linux 用 `/usr/local/bin/python3`）。
   - **WorkBuddy**：保存 `mcp.json` 后需彻底退出并重启 WorkBuddy，然后进入 **连接器管理 → 右上角自定义连接器**，对 `codex_bridge` 点击 **信任**。
3. **安装 Skill 与 Rule（推荐）**：
   - **Skill**：将 `skills/codex-delegate/` 复制或软链接到客户端技能目录（如 `~/.agents/skills/codex-delegate`、`.cursor/skills/codex-delegate`、`~/.workbuddy/skills/codex-delegate` 或 `.codebuddy/skills/codex-delegate`）。
   - **Rule**：将 [`rules/AGENTS.md`](./rules/AGENTS.md) 合并到项目根目录 `AGENTS.md` 或客户端规则目录。

---

## 快速上手

安装完成后，可以直接这样对你的主力 Agent 说：

- *“查一下我现在的 Codex 配额和重置时间，推荐一下现在该用哪个 GPT 模型和推理强度。”*
- *“让 Codex 用推荐的旗舰模型以只读后台模式审查一下我当前未提交的代码改动，重点找边界条件和并发问题。”*
- *“用 `codex_exec` 把这张 UI 截图发给 GPT，结合 `src/App.tsx` 帮我排查对齐问题。”*

## CLI 用法

可在插件或仓库根目录直接运行以下命令，也可在客户端后台终端中使用脚本完整路径。客户端开启完成通知后，主力 Agent 可在进程结束时收取输出。桥接服务的执行时限仍然生效。

```bash
python -u server/codex_mcp_server.py cli --help
python -u server/codex_mcp_server.py cli providers
python -u server/codex_mcp_server.py cli quota
python -u server/codex_mcp_server.py cli models --provider antigravity
python -u server/codex_mcp_server.py cli exec --cwd "/path/to/repo" --prompt-file "prompt.txt"
python -u server/codex_mcp_server.py cli review --provider claude --cwd "/path/to/repo" --uncommitted
```

`exec` 和 `review` 默认输出 JSON。加上 `--raw` 后，命令成功时只输出回复正文。

---

## 环境变量

所有环境变量均为可选：

| 环境变量 | 说明 |
| :--- | :--- |
| `CODEX_BIN` | 显式指定 `codex` / `codex.exe` 路径（未加入 `PATH` 时使用）。 |
| `CLAUDE_BIN`、`ANTIGRAVITY_BIN` / `AGY_BIN`、`CURSOR_AGENT_BIN`、`GROK_BIN` | 指定相应后端的可执行文件路径。 |
| `CODEX_BRIDGE_PROVIDERS_FILE` | 自定义后端 JSON 配置路径。 |
| `CODEX_HOME` | 自定义 Codex 认证与状态目录（默认为 `~/.codex`）。 |
| `CODEX_DEFAULT_MODEL` | 未传 `model` 与 `profile` 时的默认模型 ID。 |
| `CODEX_BRIDGE_PYTHON` | 为 DSH 原生插件包显式指定 Python 路径。 |
| `CODEX_BRIDGE_LOG_FILE` | 填写文件路径即可开启可选的 JSONL 诊断日志。 |
| `CODEX_BRIDGE_INCLUDE_EMAIL` | 设为 `1` 时在配额结果中显示完整邮箱（默认脱敏）。 |

---

## 故障排查

如果客户端里没有出现工具，可以先直接测试服务端本身是否正常工作：

- **Windows（PowerShell）**：
  ```powershell
  $p = @'
  {"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}
  {"jsonrpc":"2.0","method":"notifications/initialized"}
  {"jsonrpc":"2.0","id":2,"method":"tools/list"}
  '@
  $p | python -u server/codex_mcp_server.py
  ```
- **macOS / Linux**：
  ```bash
  printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' \
    '{"jsonrpc":"2.0","method":"notifications/initialized"}' \
    '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' \
    | python3 -u server/codex_mcp_server.py
  ```

- 若收到两行 JSON 回复并列出全部 7 个工具，请检查客户端配置，填写 Python 完整路径并重启客户端。WorkBuddy 需在自定义连接器中点击**信任**。
- **卡住无任何输出**：请检查参数列表中是否保留了 `-u`。

---

## 运行测试

```bash
# 离线测试套件（不消耗任何模型配额）
python tests/test_codex_bridge.py

# 使用本机 Codex CLI 运行真实冒烟测试
python tests/test_codex_bridge.py --live
```

---

## 开源协议

本项目基于 [MIT License](./LICENSE) 开源。
