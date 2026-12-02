"""Grok CLI print-mode adapter."""

from .base import ProviderCapabilities
from .cli_provider import Invocation, SubprocessProvider, option


class GrokProvider(SubprocessProvider):
    id = "grok"
    display_name = "Grok"
    commands = ("grok",)
    overrides = ("GROK_BIN",)
    output_mode = "json"
    sandbox_policy = "prompt-and-provider-approvals"
    capabilities = ProviderCapabilities(exec=True, review=True, sandboxEnforcement="advisory")

    def policy(self, sandbox: str) -> str:
        return self.sandbox_policy if sandbox == "read-only" else "provider-auto-approve"

    def build_command(self, argv: list[str], options: Invocation, prompt: str) -> tuple[list[str], None]:
        command = [
            *argv, "--output-format", "json", *option("-m", options.model), *option("--cwd", options.cwd),
        ]
        if options.sandbox == "read-only":
            prompt = "Read-only task. Do not modify files or Git state. " + prompt
        else:
            command.append("--always-approve")
            if options.sandbox == "workspace-write":
                prompt = "Restrict edits to the working directory. " + prompt
            elif prompt.lstrip().startswith("-"):
                prompt = "User request: " + prompt
        return [*command, "-p", prompt], None
