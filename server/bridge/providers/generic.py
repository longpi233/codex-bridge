"""Declarative local CLI adapters loaded from a trusted configuration file."""

from __future__ import annotations

import os
import re
from typing import Any

from .base import ProviderCapabilities
from .cli_provider import Invocation, SubprocessProvider, option
from .common import resolve_command


def _string(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or not value.isprintable():
        raise ValueError(f"'{field}' must be a non-empty string without control characters.")
    return value.strip()


def _flag(definition: dict[str, Any], field: str) -> str | None:
    if field not in definition:
        return None
    value = _string(definition[field], field)
    if not re.fullmatch(r"-{1,2}[A-Za-z][A-Za-z0-9_-]*", value):
        raise ValueError(f"'{field}' must be a CLI flag such as '--model'.")
    return value


class GenericCLIProvider(SubprocessProvider):
    id = "generic"
    source = "config"
    sandbox_policy = "configured-cli-and-prompt"

    def __init__(self, definition: Any) -> None:
        fields = {
            "id", "display_name", "command", "exec_args", "cwd_flag", "model_flag",
            "resume_flag", "output_mode", "prompt_mode", "capabilities", "env",
        }
        if not isinstance(definition, dict):
            raise ValueError("Provider definition must be a JSON object.")
        unknown = definition.keys() - fields
        if unknown:
            raise ValueError(f"Unknown provider fields: {', '.join(sorted(unknown))}.")
        self.id = _string(definition.get("id"), "id")
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", self.id):
            raise ValueError("'id' must start with a lowercase letter and use lowercase letters, digits, '-' or '_'.")
        self.display_name = _string(definition.get("display_name"), "display_name")
        self.commands = (_string(definition.get("command"), "command"),)

        exec_args = definition.get("exec_args", [])
        if not isinstance(exec_args, list) or any(
            not isinstance(arg, str) or (arg and not arg.isprintable()) for arg in exec_args
        ):
            raise ValueError("'exec_args' must be an array of argument strings without control characters.")
        self.exec_args = exec_args.copy()
        self.cwd_flag = _flag(definition, "cwd_flag")
        self.model_flag = _flag(definition, "model_flag")
        self.resume_flag = _flag(definition, "resume_flag")
        self.output_mode = definition.get("output_mode", "text")
        if self.output_mode not in ("text", "json", "jsonl"):
            raise ValueError("'output_mode' must be 'text', 'json', or 'jsonl'.")
        self.prompt_mode = definition.get("prompt_mode", "stdin")
        if self.prompt_mode not in ("stdin", "arg"):
            raise ValueError("'prompt_mode' must be 'stdin' or 'arg'.")

        caps = definition.get("capabilities", {})
        if not isinstance(caps, dict) or any(
            key not in ProviderCapabilities.__dataclass_fields__ or key == "sandboxEnforcement" or not isinstance(value, bool)
            for key, value in caps.items()
        ):
            raise ValueError("'capabilities' must map known capability names to booleans.")
        if any(caps.get(key) for key in ("quota_status", "list_models", "images")):
            raise ValueError("Generic providers cannot enable 'quota_status', 'list_models', or 'images'.")
        can_exec = caps.get("exec", True)
        can_review = caps.get("review", can_exec)
        resumable = caps.get("resume", can_exec and self.resume_flag is not None and self.output_mode != "text")
        if can_review and not can_exec:
            raise ValueError("'review' requires 'exec'.")
        if resumable and (not can_exec or not self.resume_flag or self.output_mode == "text"):
            raise ValueError("'resume' requires 'exec', 'resume_flag', and JSON or JSONL output.")
        self.capabilities = ProviderCapabilities(
            exec=can_exec, review=can_review, resume=resumable, sandboxEnforcement="advisory",
        )

        env = definition.get("env", {})
        if not isinstance(env, dict) or any(
            not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) or not isinstance(value, str) or "\0" in value
            for key, value in env.items()
        ):
            raise ValueError("'env' must map environment variable names to strings without NUL characters.")
        self.env = {(key.upper() if os.name == "nt" else key): value for key, value in env.items()}

    def executable(self) -> list[str]:
        return resolve_command(self.commands, display_name=self.display_name, path=self.env.get("PATH"))

    def environment(self) -> dict[str, str]:
        return {**os.environ, **self.env}

    def build_command(self, argv: list[str], options: Invocation, prompt: str) -> tuple[list[str], str | None]:
        if options.model and self.model_flag is None:
            raise ValueError(f"{self.display_name} does not define a model_flag.")
        command = [
            *argv, *self.exec_args, *option(self.cwd_flag, options.cwd),
            *option(self.model_flag, options.model), *option(self.resume_flag, options.session_id),
        ]
        if options.sandbox == "read-only":
            prompt = "Read-only task. Do not modify files or Git state. " + prompt
        elif options.sandbox == "workspace-write":
            prompt = "Restrict edits to the working directory. " + prompt
        if self.prompt_mode == "stdin":
            return command, prompt
        if prompt.lstrip().startswith("-"):
            prompt = "User request: " + prompt
        return [*command, prompt], None
