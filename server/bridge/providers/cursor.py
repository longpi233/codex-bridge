"""Cursor Agent print-mode adapter."""

from .base import ProviderCapabilities
from .cli_provider import Invocation, SubprocessProvider, option


class CursorProvider(SubprocessProvider):
    id = "cursor"
    display_name = "Cursor Agent"
    commands = ("cursor-agent", "agent")
    overrides = ("CURSOR_AGENT_BIN",)
    sandbox_policy = "ask-mode-for-read-only"
    capabilities = ProviderCapabilities(exec=True, review=True, resume=True, sandboxEnforcement="mode-based")

    def policy(self, sandbox: str) -> str:
        return "ask-mode" if sandbox == "read-only" else "provider-default"

    def build_command(self, argv: list[str], options: Invocation, prompt: str) -> tuple[list[str], None]:
        command = [
            *argv, "--print", "--output-format", "stream-json",
            *option("--model", options.model), *option("--resume", options.session_id),
        ]
        if options.sandbox == "read-only":
            command.append("--mode=ask")
            prompt = "Read-only task. Do not modify files or Git state. " + prompt
        elif prompt.lstrip().startswith("-"):
            prompt = "User request: " + prompt
        return [*command, prompt], None
