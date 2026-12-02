"""Contract for an agent CLI provider."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Any


@dataclass(frozen=True)
class ProviderCapabilities:
    quota_status: bool = False
    list_models: bool = False
    exec: bool = False
    review: bool = False
    resume: bool = False
    images: bool = False
    sandboxEnforcement: str = "provider-enforced"


class BaseProvider(ABC):
    """Translate bridge requests to a local agent and return bridge result data.

    An unsupported operation may raise NotImplementedError. Execution and
    review receive the caller's cancellation event. A task TTL requests a
    background job with an MCP Task creation result.
    """

    id: str
    display_name: str
    capabilities: ProviderCapabilities
    source = "builtin"
    sandbox_policy = "provider-enforced"

    @abstractmethod
    def is_available(self) -> bool:
        """Check whether the provider's local CLI can be resolved."""

    @abstractmethod
    def quota_status(self, args: dict[str, Any]) -> dict[str, Any]:
        """Return account and quota information."""

    @abstractmethod
    def list_models(self, args: dict[str, Any]) -> dict[str, Any]:
        """Return the provider's models."""

    @abstractmethod
    def run_exec(
        self, args: dict[str, Any], cancel_event: Event | None = None, *,
        task_ttl_ms: int | None = None, session_store: Path | None = None,
    ) -> dict[str, Any]:
        """Run a prompt, optionally using a persisted session store."""

    @abstractmethod
    def run_review(
        self, args: dict[str, Any], cancel_event: Event | None = None, *,
        task_ttl_ms: int | None = None,
    ) -> dict[str, Any]:
        """Run a code review."""

    def close(self) -> None:
        """Release provider resources owned by the current process."""
