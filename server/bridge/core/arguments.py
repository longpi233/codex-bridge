"""Shared argument coercion and validation helpers."""

from __future__ import annotations

import re
from typing import Any

VALID_REASONING_EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra", "persistent")
LIGHT_REASONING_EFFORTS = frozenset({"none", "minimal", "low", "medium"})
REASONING_EFFORT_TOKEN_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


def _as_bool(val: Any, default: bool, name: str) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    raise ValueError(f"'{name}' must be a boolean, got {type(val).__name__}: {val!r}")


def _as_int(val: Any, default: int, name: str, minimum: int, maximum: int) -> int:
    if val is None:
        return default
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"'{name}' must be an integer, got {val!r}")
    return max(minimum, min(maximum, val))


def _as_float(val: Any, default: float, name: str, minimum: float, maximum: float) -> float:
    if val is None:
        return default
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"'{name}' must be a number, got {val!r}")
    return max(minimum, min(maximum, float(val)))


def _resolve_timeout_seconds(val: Any, reasoning_effort: str | None) -> int:
    """Resolve timeout_seconds: 900s/1800s defaults, 180s/300s floors, up to 3600s, or 0 for no hard limit."""
    is_heavy = reasoning_effort is not None and reasoning_effort not in LIGHT_REASONING_EFFORTS
    if val is not None and not isinstance(val, bool) and val == 0:
        return 0
    if isinstance(val, (int, float)) and val < 0:
        raise ValueError("'timeout_seconds' must be non-negative.")
    default = 1800 if is_heavy else 900
    floor = 300 if is_heavy else 180
    return _as_int(val, default, "timeout_seconds", floor, 3600)


def _validate_cli_token(val: Any, name: str) -> str:
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"'{name}' must be a non-empty string.")
    cleaned = val.strip()
    if cleaned.startswith("-"):
        raise ValueError(f"'{name}' must not start with '-'.")
    if any(ch.isspace() or ord(ch) < 32 or ch == "\x7f" for ch in cleaned):
        raise ValueError(f"'{name}' must not contain whitespace or control characters.")
    return cleaned


def _review_scope(args: dict[str, Any]) -> tuple[bool, str | None, str | None, str | None]:
    base_arg = args.get("base")
    base = _validate_cli_token(base_arg, "base") if base_arg is not None else None

    commit_arg = args.get("commit")
    commit = _validate_cli_token(commit_arg, "commit") if commit_arg is not None else None

    if base and commit:
        raise ValueError("'base' and 'commit' are mutually exclusive.")

    uncommitted_raw = args.get("uncommitted")
    uncommitted = _as_bool(uncommitted_raw, (base is None and commit is None), "uncommitted")
    if (base or commit) and uncommitted_raw is True:
        raise ValueError("'uncommitted=true' cannot be combined with 'base' or 'commit'.")

    focus = args.get("focus")
    if focus is not None and (not isinstance(focus, str) or not focus.strip()):
        raise ValueError("'focus' must be a non-empty string.")
    focus = focus.strip() if isinstance(focus, str) else None

    if not uncommitted and not base and not commit and not focus:
        raise ValueError("Must specify at least one of 'uncommitted=true', 'base', 'commit', or 'focus'.")
    return uncommitted, base, commit, focus
