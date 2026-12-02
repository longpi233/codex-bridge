"""Google Antigravity CLI adapter."""

from __future__ import annotations

import json
from typing import Any

from ..core.encoding import _decode_bytes
from .base import ProviderCapabilities
from .cli_provider import Invocation, SubprocessProvider, option
from .common import RunProgress, run_process
from .output import CLIOutput, first_text


class AntigravityOutput(CLIOutput):
    def __init__(self, mode: str, progress: RunProgress) -> None:
        super().__init__(mode, progress)
        self.parts: list[str] = []

    def event(self, event: dict[str, Any]) -> None:
        self.record_session(event)
        step = event.get("step_update")
        if event.get("event") != "step_update" or not isinstance(step, dict):
            super().event(event)
            return
        self.record_session(step)
        self.record_usage(step)
        if step.get("step_type") == "agent_response":
            if isinstance(step.get("text_delta"), str):
                self.parts.append(step["text_delta"])
            if step.get("state") == "DONE":
                self.flush_text()
        elif step.get("step_type") == "tool" and step.get("state") == "DONE":
            self.progress.action({"type": "tool_use", "name": first_text(step, "tool_name")})

    def flush_text(self) -> None:
        if self.parts:
            self.progress.message("".join(self.parts))
            self.parts.clear()

    def finish(self, *, succeeded: bool) -> str:
        self.flush_text()
        return super().finish(succeeded=succeeded)


class AntigravityProvider(SubprocessProvider):
    id = "antigravity"
    display_name = "Antigravity"
    commands = ("agy",)
    overrides = ("ANTIGRAVITY_BIN", "AGY_BIN")
    supports_effort = True
    sandbox_policy = "plan-mode-with-cli-sandbox"
    capabilities = ProviderCapabilities(
        list_models=True, exec=True, review=True, resume=True, sandboxEnforcement="mode-based",
    )

    def build_command(self, argv: list[str], options: Invocation, prompt: str) -> tuple[list[str], None]:
        mode, permission_flag = {
            "read-only": ("plan", "--sandbox"),
            "workspace-write": ("accept-edits", "--sandbox"),
            "danger-full-access": ("auto", "--dangerously-skip-permissions"),
        }[options.sandbox]
        if prompt.lstrip().startswith(("-", "/")):
            prompt = "User request: " + prompt
        return [
            *argv, "-p", prompt, "--output-format", "stream-json", "--mode", mode, permission_flag,
            *(["--disable-slash-commands"] if options.sandbox == "read-only" else []),
            *option("--model", options.model), *option("--effort", options.effort),
            *option("--add-dir", options.cwd), *option("--conversation", options.session_id),
        ], None

    def output(self, progress: RunProgress) -> CLIOutput:
        return AntigravityOutput(self.output_mode, progress)

    def list_models(self, args: dict[str, Any]) -> dict[str, Any]:
        info = {"provider": self.id, "supported": True, "available": False}
        try:
            executable = self.executable()
        except FileNotFoundError as exc:
            return {**info, "source": "provider-unavailable", "warning": str(exc)}
        info["available"] = True
        stderr = ""
        for flags in (["--output-format", "json"], []):
            captured = bytearray()
            try:
                result, stderr = run_process([*executable, "models", *flags], None, 10, captured.extend)
            except OSError as exc:
                return {**info, "source": "models-unavailable", "warning": str(exc)}
            if result["exitCode"] != 0:
                continue
            raw = _decode_bytes(bytes(captured)).strip().lstrip("\ufeff")
            models = _parse_models(raw, allow_text=not flags)
            if models is not None:
                return {**info, "source": "provider-cli", "models": models}
        return {**info, "source": "models-unavailable", "warning": stderr.strip()[-1000:] or "agy models returned no model list."}


def _parse_models(raw: str, *, allow_text: bool) -> list[dict[str, Any]] | None:
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        if not allow_text:
            return None
        data = [
            line.split()[0] for line in raw.splitlines()
            if line.strip() and not line.strip().lower().startswith(("model ", "models", "available ", "---", "error"))
        ]
        if not data:
            return None
    if isinstance(data, dict):
        data = data.get("models")
    if not isinstance(data, list):
        return None
    models = []
    for model in data:
        model_id = first_text(model, "id", "model", "name") if isinstance(model, dict) else model
        if isinstance(model_id, str) and model_id:
            models.append({**(model if isinstance(model, dict) else {}), "id": model_id})
    return models
