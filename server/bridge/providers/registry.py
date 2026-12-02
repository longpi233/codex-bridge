"""Registration and lookup of agent providers."""

from __future__ import annotations

import json
import os
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .antigravity import AntigravityProvider
from .base import BaseProvider
from .claude_code import ClaudeCodeProvider
from .codex import CodexProvider
from .cursor import CursorProvider
from .generic import GenericCLIProvider
from .grok import GrokProvider


class ProviderRegistry:
    """Select a registered provider, using Codex for unqualified requests."""

    def __init__(self) -> None:
        self._providers: dict[str, BaseProvider] = {}
        self._warnings: list[str] = []
        for provider_type in (CodexProvider, ClaudeCodeProvider, AntigravityProvider, CursorProvider, GrokProvider):
            self.register(provider_type())
        config = os.environ.get("CODEX_BRIDGE_PROVIDERS_FILE", "").strip()
        if config:
            self._load_config(Path(config))

    def _load_config(self, path: Path) -> None:
        try:
            with path.open("rb") as handle:
                limit = 1_048_576
                raw = handle.read(limit + 1)
            if len(raw) > limit:
                raise ValueError("Provider file exceeds 1 MiB.")
            definitions = json.loads(raw.decode("utf-8-sig"))
        except (OSError, ValueError, RecursionError) as exc:
            self._warnings.append(f"Could not load CODEX_BRIDGE_PROVIDERS_FILE: {exc}")
            return
        if not isinstance(definitions, list):
            definitions = [definitions]
        for index, definition in enumerate(definitions, 1):
            try:
                self.register(GenericCLIProvider(definition))
            except ValueError as exc:
                self._warnings.append(f"CODEX_BRIDGE_PROVIDERS_FILE entry {index}: {exc}")

    def register(self, provider: BaseProvider) -> None:
        if provider.id in self._providers:
            raise ValueError(f"Provider '{provider.id}' is already registered.")
        self._providers[provider.id] = provider

    def get(self, provider_id: str = "codex") -> BaseProvider:
        if not isinstance(provider_id, str) or provider_id not in self._providers:
            raise ValueError(f"Unknown provider {provider_id!r}. Available providers: {', '.join(self._providers)}.")
        return self._providers[provider_id]

    def list_providers(self) -> list[BaseProvider]:
        return list(self._providers.values())

    def describe(self) -> dict[str, Any]:
        result = {"providers": [
            {
                "id": provider.id,
                "displayName": provider.display_name,
                "available": provider.is_available(),
                "capabilities": asdict(provider.capabilities),
                "source": provider.source,
                "sandboxPolicy": provider.sandbox_policy,
                "sandboxEnforcement": provider.capabilities.sandboxEnforcement,
            }
            for provider in self._providers.values()
        ]}
        if self._warnings:
            result["warnings"] = self._warnings.copy()
        return result


PROVIDERS = ProviderRegistry()
