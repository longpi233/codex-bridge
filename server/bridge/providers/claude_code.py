"""Claude Code print-mode adapter."""

from .cli_provider import Invocation, SubprocessProvider, option


class ClaudeCodeProvider(SubprocessProvider):
    id = "claude"
    display_name = "Claude Code"
    commands = ("claude",)
    overrides = ("CLAUDE_BIN",)
    npm_entry = "@anthropic-ai/claude-code/cli.js"
    supports_effort = True
    supports_ephemeral = True

    def build_command(self, argv: list[str], options: Invocation, prompt: str) -> tuple[list[str], str]:
        mode = {"read-only": "plan", "workspace-write": "acceptEdits", "danger-full-access": "bypassPermissions"}
        command = [
            *argv, "-p", "--output-format", "stream-json", "--verbose",
            "--permission-mode", mode[options.sandbox], "--permission-prompts", "none",
            *option("--model", options.model), *option("--effort", options.effort),
            *option("--add-dir", options.cwd), *option("--resume", options.session_id),
        ]
        if options.sandbox == "read-only":
            command.extend([
                "--tools", "Read,Grep,Glob", "--strict-mcp-config",
                "--setting-sources", "", "--disable-slash-commands",
            ])
        if options.ephemeral:
            command.append("--no-session-persistence")
        return command, prompt
