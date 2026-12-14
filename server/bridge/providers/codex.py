"""Codex CLI and app-server integration."""

from __future__ import annotations

import collections
import glob
import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .. import CLIENT_INFO
from .._compat import LegacyState
from ..core import jobs
from ..core.arguments import (
    REASONING_EFFORT_TOKEN_RE,
    VALID_REASONING_EFFORTS,
    _as_bool,
    _resolve_timeout_seconds,
    _review_scope,
    _validate_cli_token,
)
from ..core.encoding import _decode_bytes, _mask_account
from ..core.git_utils import _apply_workspace_change_check, _git_fingerprint
from ..core.jobs import _cancelled_result
from ..core.process import (
    _WinJobObject,
    _filter_stderr_noise,
    _guard_win_batch_argv,
    _is_benign_codex_warning,
    _terminate_process_tree,
)
from ..core.sessions import (
    VALID_SANDBOXES, _check_resume_binding, _enforce_sandbox_cap, _resume_session, _validate_cwd, _validate_session_binding, _validate_session_id,
)
from .base import BaseProvider, ProviderCapabilities
from .common import RunProgress, _has_nonzero_usage, _windows_launcher, run_process


MAX_IMAGES_PER_CALL = 10
codex_state = LegacyState(globals())

_MODEL_CACHE_LOCK = threading.Lock()
_LAST_MODELS_CACHE: list[dict[str, Any]] = []
_DISCOVERED_EFFORTS: set[str] = set()
_EFFORT_LADDER = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent")
_SLUG_SPLIT_RE = re.compile(r"[-_.\s/]+")
_FLAGSHIP_SLUG_TOKENS = frozenset({"astra", "pro", "opus", "max"})
_STANDARD_SLUG_TOKENS = frozenset({"sol", "sonnet", "codex"})
_LIGHTWEIGHT_SLUG_TOKENS = frozenset({"mini", "nano", "luna", "flash", "haiku", "spark", "lite"})
_SPECIALIST_SLUG_TOKENS = frozenset({"terra"})


def _codex_home() -> str:
    return os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")


def _default_model() -> str | None:
    val = os.environ.get("CODEX_DEFAULT_MODEL")
    if isinstance(val, str) and val.strip():
        return val.strip()
    return None


def _maybe_inject_npm_env(binary_path: str, env: dict[str, str]) -> None:
    """Populate npm-managed Codex env vars when binary_path points inside `@openai/codex*`."""
    cur = os.path.dirname(os.path.abspath(binary_path))
    saw_openai_codex = False
    pkg_root: str | None = None
    while True:
        base = os.path.basename(cur).lower()
        parent = os.path.dirname(cur)
        parent_base = os.path.basename(parent).lower()
        grandparent = os.path.dirname(parent)
        grandparent_base = os.path.basename(grandparent).lower()
        if parent_base == "@openai" and grandparent_base == "node_modules":
            if base == "codex":
                saw_openai_codex = True
                pkg_root = cur
                break
            if base.startswith("codex-"):
                saw_openai_codex = True
                sibling = os.path.join(parent, "codex")
                if os.path.isdir(sibling):
                    pkg_root = sibling
        if parent == cur:
            break
        cur = parent
    if saw_openai_codex:
        env.setdefault("CODEX_MANAGED_BY_NPM", "1")
        if pkg_root and os.path.isdir(pkg_root):
            env.setdefault("CODEX_MANAGED_PACKAGE_ROOT", pkg_root)


def _resolve_codex_command() -> tuple[str, dict[str, str]]:
    """Resolve native `codex.exe` when possible to skip `.cmd` + `node.exe` wrapper overhead."""
    env = os.environ.copy()
    override = env.get("CODEX_BIN", "").strip()
    which_path = override if override and os.path.isfile(override) else shutil.which(override or "codex")
    if not which_path:
        raise FileNotFoundError(
            "Codex CLI ('codex') was not found in PATH. Install it or set CODEX_BIN."
        )

    if os.name == "nt" and which_path.lower().endswith((".cmd", ".bat", ".ps1")):
        npm_dir = os.path.dirname(which_path)
        pkg_root = os.path.join(npm_dir, "node_modules", "@openai", "codex")
        machine = platform.machine().lower()
        if machine in ("arm64", "aarch64"):
            arch_order = (
                ("codex-win32-arm64", "aarch64-pc-windows-msvc"),
                ("codex-win32-x64", "x86_64-pc-windows-msvc"),
            )
        else:
            arch_order = (
                ("codex-win32-x64", "x86_64-pc-windows-msvc"),
                ("codex-win32-arm64", "aarch64-pc-windows-msvc"),
            )
        for pkg_name, target_triple in arch_order:
            for base_dir in (
                os.path.join(pkg_root, "node_modules", "@openai", pkg_name, "vendor"),
                os.path.join(npm_dir, "node_modules", "@openai", pkg_name, "vendor"),
            ):
                if not os.path.isdir(base_dir):
                    continue
                for sub_dir in ("codex", "bin"):
                    candidate = os.path.join(base_dir, target_triple, sub_dir, "codex.exe")
                    if os.path.isfile(candidate):
                        env["CODEX_MANAGED_BY_NPM"] = "1"
                        if os.path.isdir(pkg_root):
                            env["CODEX_MANAGED_PACKAGE_ROOT"] = pkg_root
                        return candidate, env

    _maybe_inject_npm_env(which_path, env)
    return which_path, env


def _resolve_codex_argv() -> tuple[list[str], dict[str, str]]:
    """Resolve Codex command argv, bypassing Windows `.cmd` wrappers via `node` + `codex.js` when possible."""
    codex_bin, env = codex_state._resolve_codex_command()
    argv = _windows_launcher(codex_bin, "@openai/codex/bin/codex.js") if os.name == "nt" else [codex_bin]
    if argv is None or argv[0].lower().endswith(".ps1"):
        raise FileNotFoundError("Codex PowerShell shim has no native, Node, or .cmd launcher. Set CODEX_BIN.")
    _maybe_inject_npm_env(argv[-1], env)
    return argv, env


class _AppServerClient:
    """Supervised, auto-reconnecting stdio JSON-RPC client for `codex app-server`."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._job_obj: _WinJobObject | None = None
        self._next_id = 1
        self._pending: dict[int, tuple[threading.Event, list[Any]]] = {}
        self._pending_lock = threading.Lock()
        self._stderr_tail: collections.deque[str] = collections.deque(maxlen=40)

    def _stop_unlocked(self) -> None:
        proc = self._proc
        job_obj = self._job_obj
        self._proc = None
        self._job_obj = None
        with self._pending_lock:
            for ev, box in self._pending.values():
                box.append({"error": {"message": "codex app-server disconnected"}})
                ev.set()
            self._pending.clear()
        if proc is not None:
            codex_state._terminate_process_tree(proc, job_obj)

    def _start_unlocked(self, timeout: float = 15.0) -> None:
        self._stop_unlocked()
        codex_argv, env = codex_state._resolve_codex_argv()
        app_cmd = [*codex_argv, "app-server", "--listen", "stdio://"]
        _guard_win_batch_argv(app_cmd)
        job_obj = _WinJobObject()
        proc = subprocess.Popen(
            app_cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            start_new_session=(os.name != "nt"),
        )
        job_obj.assign(proc)
        self._proc = proc
        self._job_obj = job_obj
        self._stderr_tail.clear()

        def _read_stdout() -> None:
            assert proc.stdout is not None
            while True:
                raw = proc.stdout.readline()
                if not raw:
                    break
                text = _decode_bytes(raw).strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if isinstance(msg, dict) and "id" in msg:
                    msg_id = msg["id"]
                    with self._pending_lock:
                        if self._proc is not proc:
                            entry = None
                        else:
                            entry = self._pending.pop(msg_id, None)
                    if entry is not None:
                        ev, box = entry
                        box.append(msg)
                        ev.set()
            # EOF reached: wake any remaining waiters belonging to this process instance
            with self._pending_lock:
                if self._proc is proc:
                    for ev, box in self._pending.values():
                        if not box:
                            box.append({"error": {"message": "codex app-server closed stdout"}})
                        ev.set()
                    self._pending.clear()

        def _read_stderr() -> None:
            assert proc.stderr is not None
            while True:
                raw = proc.stderr.readline()
                if not raw:
                    break
                line = _decode_bytes(raw).rstrip()
                if line and not _is_benign_codex_warning(line):
                    self._stderr_tail.append(line)

        threading.Thread(target=_read_stdout, daemon=True).start()
        threading.Thread(target=_read_stderr, daemon=True).start()

        # Codex app-server handshake: initialize -> wait result -> initialized
        init_resp = self._send_rpc_unlocked(
            "initialize",
            {"clientInfo": CLIENT_INFO, "capabilities": {}},
            timeout=timeout,
        )
        if "error" in init_resp:
            err = init_resp["error"]
            self._stop_unlocked()
            raise RuntimeError(f"codex app-server initialize error: {err}")

        self._send_notify_unlocked("initialized", {})

    def _send_notify_unlocked(self, method: str, params: dict[str, Any]) -> None:
        if not self._proc or not self._proc.stdin:
            raise RuntimeError("codex app-server stdin unavailable")
        line = (json.dumps({"jsonrpc": "2.0", "method": method, "params": params}) + "\n").encode("utf-8")
        self._proc.stdin.write(line)
        self._proc.stdin.flush()

    def _send_rpc_unlocked(self, method: str, params: dict[str, Any], timeout: float) -> dict[str, Any]:
        if not self._proc or not self._proc.stdin or self._proc.poll() is not None:
            raise RuntimeError("codex app-server is not running")
        req_id = self._next_id
        self._next_id += 1
        ev = threading.Event()
        box: list[Any] = []
        with self._pending_lock:
            self._pending[req_id] = (ev, box)
        try:
            payload = (json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}) + "\n").encode("utf-8")
            self._proc.stdin.write(payload)
            self._proc.stdin.flush()
        except Exception as exc:
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise RuntimeError(f"Failed to send {method} to app-server: {exc}") from exc

        if not ev.wait(timeout=timeout):
            with self._pending_lock:
                self._pending.pop(req_id, None)
            tail = " | ".join(list(self._stderr_tail)[-5:])
            raise TimeoutError(f"codex app-server timed out on {method} after {timeout}s. {tail}")

        return box[0] if box else {"error": {"message": f"No response for {method}"}}

    def call_batch(
        self,
        requests: list[tuple[str, dict[str, Any]]],
        timeout: float = 15.0,
    ) -> list[dict[str, Any]]:
        total_timeout = max(0.1, float(timeout))
        deadline = time.monotonic() + total_timeout
        lock_wait = deadline - time.monotonic()
        if lock_wait <= 0 or not self._lock.acquire(timeout=lock_wait):
            raise TimeoutError(
                f"codex app-server timed out waiting for client lock after {total_timeout:.1f}s."
            )
        try:
            last_err: Exception | None = None
            for attempt in range(2):
                rem = deadline - time.monotonic()
                if rem <= 0:
                    last_err = TimeoutError(
                        f"codex app-server exceeded total timeout of {total_timeout:.1f}s."
                    )
                    break
                try:
                    if self._proc is None or self._proc.poll() is not None or attempt == 1:
                        self._start_unlocked(timeout=rem)
                    out: list[dict[str, Any]] = []
                    for method, params in requests:
                        rem = deadline - time.monotonic()
                        if rem <= 0:
                            raise TimeoutError(
                                f"codex app-server exceeded total timeout of {total_timeout:.1f}s before {method}."
                            )
                        out.append(self._send_rpc_unlocked(method, params, timeout=rem))
                    return out
                except Exception as exc:
                    last_err = exc
                    self._stop_unlocked()
                    if isinstance(exc, TimeoutError) or (deadline - time.monotonic()) <= 0.2:
                        break
            if isinstance(last_err, TimeoutError):
                raise last_err
            raise RuntimeError(f"codex app-server call failed: {last_err}")
        finally:
            self._lock.release()

    def close(self) -> None:
        with self._lock:
            self._stop_unlocked()


APP_SERVER = _AppServerClient()


def _validate_profile(profile: Any) -> str | None:
    if profile is None:
        return None
    if not isinstance(profile, str) or not profile.strip():
        raise ValueError("'profile' must be a non-empty string.")
    cleaned = profile.strip()
    if cleaned.startswith("-"):
        raise ValueError("'profile' must not start with '-'.")
    if any(ord(ch) < 32 or ch == "\x7f" for ch in cleaned):
        raise ValueError("'profile' must not contain control characters.")
    return cleaned


def _validate_images(images: Any) -> list[str]:
    if images is None:
        return []
    if not isinstance(images, list):
        raise ValueError("'images' must be an array of file path strings.")
    if len(images) > MAX_IMAGES_PER_CALL:
        raise ValueError(f"'images' supports at most {MAX_IMAGES_PER_CALL} files per call.")
    validated: list[str] = []
    for idx, item in enumerate(images):
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"'images[{idx}]' must be a non-empty file path string.")
        cleaned = item.strip().strip('"').strip("'")
        norm = os.path.abspath(os.path.expanduser(cleaned))
        if "," in norm:
            raise ValueError(f"Image file path cannot contain commas: {norm}")
        if not os.path.isfile(norm):
            raise ValueError(f"Image file does not exist or is not a file: {norm}")
        validated.append(norm)
    return validated


def _format_window(win: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(win, dict):
        return None
    used = win.get("usedPercent", win.get("used_percent"))
    if isinstance(used, bool) or not isinstance(used, (int, float)):
        return None
    duration = win.get("windowDurationMins", win.get("window_minutes"))
    resets_at = win.get("resetsAt", win.get("resets_at"))
    remaining = round(max(0.0, 100.0 - float(used)), 2)

    resets_local = None
    resets_utc = None
    minutes_until_reset = None
    if not isinstance(resets_at, bool) and isinstance(resets_at, (int, float)):
        now_ts = time.time()
        minutes_until_reset = round(max(0.0, (resets_at - now_ts) / 60.0), 1)
        try:
            resets_utc = datetime.fromtimestamp(resets_at, tz=timezone.utc).isoformat()
            resets_local = datetime.fromtimestamp(resets_at).astimezone().isoformat()
        except (OSError, OverflowError, ValueError):
            resets_utc = None
            resets_local = None

    return {
        "usedPercent": used,
        "remainingPercent": remaining,
        "windowDurationMins": duration,
        "resetsAtEpoch": resets_at,
        "resetsAtLocal": resets_local,
        "resetsAtUtc": resets_utc,
        "minutesUntilReset": minutes_until_reset,
    }


def _surplus_ratio(remaining_pct: float | None, mins_until_reset: float | None, window_mins: Any) -> float | None:
    """Ratio of remaining quota % to remaining time % in the window (>1.0 = ahead of pace)."""
    if remaining_pct is None or mins_until_reset is None or not window_mins:
        return None
    time_rem_pct = max(0.5, min(100.0, (float(mins_until_reset) / float(window_mins)) * 100.0))
    return round(float(remaining_pct) / time_rem_pct, 2)


def _classify_windows(
    raw_primary: dict[str, Any] | None,
    raw_secondary: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Normalize rate-limit windows into (short_window_5h, long_window_7d) using windowDurationMins."""
    w1 = _format_window(raw_primary)
    w2 = _format_window(raw_secondary)
    d1 = w1.get("windowDurationMins") if w1 else None
    d2 = w2.get("windowDurationMins") if w2 else None
    is_long_1 = isinstance(d1, (int, float)) and d1 >= 1440
    is_short_2 = isinstance(d2, (int, float)) and d2 < 1440

    if w1 is not None and w2 is None:
        return (None, w1) if is_long_1 else (w1, None)
    if w1 is None and w2 is not None:
        return (w2, None) if is_short_2 else (None, w2)
    if w1 is not None and w2 is not None and is_long_1 and is_short_2:
        return (w2, w1)
    return (w1, w2)


def _normalize_model_entry(raw: Any) -> dict[str, Any] | None:
    """Normalize a model entry from live `model/list` or `models_cache.json`."""
    if not isinstance(raw, dict):
        return None
    model_id = raw.get("id") or raw.get("model") or raw.get("slug")
    if not isinstance(model_id, str) or not model_id.strip():
        return None
    model_id = model_id.strip()

    raw_efforts = raw.get("supportedReasoningEfforts")
    if raw_efforts is None:
        raw_efforts = raw.get("supported_reasoning_levels")
    efforts: list[str] = []
    if isinstance(raw_efforts, list):
        for item in raw_efforts:
            if isinstance(item, str) and item.strip():
                eff = item.strip()
            elif isinstance(item, dict):
                eff_val = item.get("reasoningEffort") or item.get("effort")
                eff = eff_val.strip() if isinstance(eff_val, str) and eff_val.strip() else ""
            else:
                eff = ""
            if eff and eff not in efforts:
                efforts.append(eff)

    default_effort = raw.get("defaultReasoningEffort")
    if default_effort is None:
        default_effort = raw.get("default_reasoning_level")
    if not isinstance(default_effort, str) or not default_effort.strip():
        default_effort = None
    else:
        default_effort = default_effort.strip()

    hidden = bool(raw.get("hidden", False)) or raw.get("visibility") == "hide"
    is_default = bool(raw.get("isDefault", raw.get("is_default", False)))

    entry: dict[str, Any] = {
        "id": model_id,
        "displayName": raw.get("displayName") or raw.get("display_name"),
        "description": raw.get("description"),
        "defaultReasoningEffort": default_effort,
        "supportedReasoningEfforts": efforts,
        "hidden": hidden,
        "isDefault": is_default,
    }
    upgrade = raw.get("upgrade")
    if isinstance(upgrade, str) and upgrade.strip():
        entry["upgrade"] = upgrade.strip()
    return entry


def _record_discovered_models(models: list[dict[str, Any]], *, update_cache: bool = True) -> None:
    """Record discovered Codex models and supported reasoning efforts for dynamic routing."""
    discovered: set[str] = set()
    visible: list[dict[str, Any]] = []
    for m in models:
        if not isinstance(m, dict):
            continue
        if not m.get("hidden", False):
            visible.append(dict(m))
        eff_default = m.get("defaultReasoningEffort")
        if isinstance(eff_default, str) and REASONING_EFFORT_TOKEN_RE.fullmatch(eff_default):
            discovered.add(eff_default)
        for eff in m.get("supportedReasoningEfforts") or []:
            if isinstance(eff, str) and REASONING_EFFORT_TOKEN_RE.fullmatch(eff):
                discovered.add(eff)
    with _MODEL_CACHE_LOCK:
        _DISCOVERED_EFFORTS.update(discovered)
        if update_cache and visible:
            _LAST_MODELS_CACHE[:] = visible


def _load_models_cache(*, include_hidden: bool = False) -> list[dict[str, Any]] | None:
    """Load and normalize models from `$CODEX_HOME/models_cache.json`, ordered by priority."""
    cache_path = os.path.join(_codex_home(), "models_cache.json")
    if not os.path.exists(cache_path):
        return None
    try:
        with open(cache_path, encoding="utf-8") as f:
            data = json.load(f)
        raw_models = data.get("models", data) if isinstance(data, dict) else data
        if not isinstance(raw_models, list):
            return None
        indexed = [
            (
                float(m["priority"])
                if isinstance(m.get("priority"), (int, float)) and not isinstance(m.get("priority"), bool)
                else float("inf"),
                idx,
                m,
            )
            for idx, m in enumerate(raw_models)
            if isinstance(m, dict)
        ]
        indexed.sort(key=lambda item: (item[0], item[1]))
        normalized = [
            norm for _, _, raw in indexed
            if (norm := _normalize_model_entry(raw)) is not None
        ]
        _record_discovered_models(normalized, update_cache=False)
        if not include_hidden:
            return [m for m in normalized if not m.get("hidden", False)]
        return normalized
    except Exception:
        return None


def _get_cached_models() -> tuple[list[dict[str, Any]], str]:
    """Return cached Codex models from memory or `$CODEX_HOME/models_cache.json` without spawning CLI."""
    with _MODEL_CACHE_LOCK:
        if _LAST_MODELS_CACHE:
            return [dict(m) for m in _LAST_MODELS_CACHE], "memory-cache"
    cached = _load_models_cache(include_hidden=False)
    if cached:
        return cached, "models_cache.json"
    return [], ("env-default" if _default_model() else "unavailable")


def _validate_codex_reasoning_effort(val: Any) -> str | None:
    """Validate Codex reasoning effort against known values and dynamically discovered model efforts."""
    if val is None:
        return None
    if not isinstance(val, str) or not val.strip():
        raise ValueError("'reasoning_effort' must be a non-empty string.")
    cleaned = val.strip()
    with _MODEL_CACHE_LOCK:
        known = set(VALID_REASONING_EFFORTS) | _DISCOVERED_EFFORTS
    if cleaned in known:
        return cleaned
    if REASONING_EFFORT_TOKEN_RE.fullmatch(cleaned):
        _load_models_cache(include_hidden=True)
        with _MODEL_CACHE_LOCK:
            known = set(VALID_REASONING_EFFORTS) | _DISCOVERED_EFFORTS
        if cleaned in known:
            return cleaned
    ordered = list(VALID_REASONING_EFFORTS) + sorted(known - set(VALID_REASONING_EFFORTS))
    raise ValueError(f"'reasoning_effort' must be one of {tuple(ordered)}.")


def _collect_live_models_from_pages(
    first_msg: dict[str, Any] | None,
    *,
    include_hidden: bool,
    deadline: float,
) -> tuple[list[dict[str, Any]], str | None]:
    """Collect and normalize live models from `codex app-server` `model/list` (handling pagination)."""
    all_raw: list[dict[str, Any]] = []
    cursor: str | None = None
    seen_cursors: set[str] = set()
    truncated_reason: str | None = None
    max_pages = 50

    for page_idx in range(max_pages):
        if page_idx == 0 and first_msg is not None:
            msg = first_msg
        else:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("model/list exceeded total timeout of 25.0s.")
            params: dict[str, Any] = {"includeHidden": include_hidden}
            if cursor:
                params["cursor"] = cursor
            batch = codex_state.APP_SERVER.call_batch([("model/list", params)], timeout=remaining)
            if not isinstance(batch, list) or len(batch) != 1 or not isinstance(batch[0], dict):
                raise RuntimeError("Unexpected response shape from model/list.")
            msg = batch[0]
        if "error" in msg:
            raise RuntimeError(f"model/list error: {msg['error']}")
        result = msg.get("result")
        if not isinstance(result, dict) or not isinstance(result.get("data"), list):
            raise RuntimeError("Missing 'data' list in model/list response.")
        all_raw.extend(m for m in result["data"] if isinstance(m, dict))
        next_cursor = result.get("nextCursor")
        if not next_cursor:
            cursor = None
            break
        if not isinstance(next_cursor, str) or next_cursor in seen_cursors:
            truncated_reason = f"Stopped model/list pagination on repeated or invalid cursor {next_cursor!r}."
            break
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    else:
        if cursor:
            truncated_reason = f"Stopped model/list pagination after reaching page cap ({max_pages})."

    normalized = [
        norm for raw in all_raw
        if (norm := _normalize_model_entry(raw)) is not None
    ]
    _record_discovered_models(normalized, update_cache=True)
    if not include_hidden:
        normalized = [m for m in normalized if not m.get("hidden", False)]
    return normalized, truncated_reason


def _select_routing_models(models: list[dict[str, Any]] | None) -> dict[str, Any]:
    """Dynamically classify available models into flagship, standard, and lightweight routing roles."""
    normalized: list[dict[str, Any]] = []
    if isinstance(models, list):
        for raw in models:
            norm = _normalize_model_entry(raw)
            if norm is not None:
                normalized.append(norm)

    visible = [m for m in normalized if not m.get("hidden", False)] or normalized
    if not visible:
        env_default = _default_model()
        return {
            "default": env_default,
            "flagship": env_default,
            "standard": env_default,
            "lightweight": None,
            "byId": {},
        }

    def _meta(m: dict[str, Any]) -> dict[str, Any]:
        mid = m["id"]
        desc = (m.get("description") or "").lower()
        tokens = set(_SLUG_SPLIT_RE.split(mid.lower()))
        is_legacy = (
            bool(m.get("upgrade"))
            or "legacy" in desc
            or "previous generation" in desc
            or "deprecated" in desc
        )
        is_lightweight = (
            bool(tokens & _LIGHTWEIGHT_SLUG_TOKENS)
            or any(k in desc for k in ("affordable", "easier tasks", "simpler tasks", "lightweight", "budget"))
        )
        is_specialist = (
            (
                bool(tokens & _SPECIALIST_SLUG_TOKENS)
                or any(k in desc for k in ("visual understanding", "computer use", "image generation", "embedding"))
            )
            and "most capable" not in desc
            and "coding and everyday" not in desc
        )
        is_flagship_hint = (
            not is_lightweight
            and (
                bool(tokens & _FLAGSHIP_SLUG_TOKENS)
                or any(k in desc for k in ("most capable", "flagship", "hardest", "complex coding", "deep reasoning"))
            )
        )
        is_standard_hint = (
            not is_lightweight
            and not is_specialist
            and (
                bool(tokens & _STANDARD_SLUG_TOKENS)
                or any(k in desc for k in ("go-to", "everyday", "balanced"))
                or ("coding" in desc and not is_flagship_hint)
            )
        )
        efforts = m.get("supportedReasoningEfforts") or []
        return {
            "entry": m,
            "id": mid,
            "desc": desc,
            "is_legacy": is_legacy,
            "is_lightweight": is_lightweight,
            "is_specialist": is_specialist,
            "is_flagship_hint": is_flagship_hint,
            "is_standard_hint": is_standard_hint,
            "is_default": bool(m.get("isDefault", False)),
            "effort_count": len(efforts),
        }

    metas = [_meta(m) for m in visible]
    pool = [item for item in metas if not item["is_legacy"]] or metas
    max_efforts = max((item["effort_count"] for item in pool), default=0)

    default_item = next((item for item in visible if item.get("isDefault")), pool[0]["entry"])

    def _flagship_key(idx_item: tuple[int, dict[str, Any]]) -> tuple[float, int]:
        idx, item = idx_item
        score = 0.0
        if item["is_flagship_hint"]:
            score += 3.0
        if item["is_default"] and not item["is_lightweight"]:
            score += 1.5
        if max_efforts > 0 and item["effort_count"] == max_efforts and not item["is_lightweight"] and not item["is_specialist"]:
            score += 1.0
        if item["is_lightweight"]:
            score -= 4.0
        if item["is_specialist"]:
            score -= 2.0
        return (-score, idx)

    flagship_item = min(enumerate(pool), key=_flagship_key)[1]

    non_flagship_general = [
        item for item in pool
        if item["id"] != flagship_item["id"] and not item["is_specialist"]
    ]
    if (
        flagship_item["is_standard_hint"]
        and not flagship_item["is_flagship_hint"]
        and all(item["is_lightweight"] for item in non_flagship_general)
    ):
        standard_item = flagship_item
    elif non_flagship_general:
        def _standard_key(idx_item: tuple[int, dict[str, Any]]) -> tuple[float, int]:
            idx, item = idx_item
            score = 0.0
            if item["is_standard_hint"]:
                score += 3.0
            if "fast" in item["desc"] and not item["is_lightweight"]:
                score += 1.0
            if item["is_lightweight"]:
                score -= 2.0
            return (-score, idx)

        standard_item = min(enumerate(non_flagship_general), key=_standard_key)[1]
    else:
        standard_item = flagship_item

    lightweight_item = next(
        (
            item for item in pool
            if item["is_lightweight"] and item["id"] not in (flagship_item["id"], standard_item["id"])
        ),
        None,
    )

    return {
        "default": default_item["id"],
        "flagship": flagship_item["id"],
        "standard": standard_item["id"],
        "lightweight": lightweight_item["id"] if lightweight_item else None,
        "byId": {m["id"]: m for m in normalized},
    }


def _pick_effort(desired: str, model_entry: dict[str, Any] | None) -> str:
    """Clamp a desired reasoning effort to what the selected model actually supports."""
    if not isinstance(model_entry, dict):
        return desired
    supported = [e for e in (model_entry.get("supportedReasoningEfforts") or []) if isinstance(e, str) and e]
    if not supported or desired in supported:
        return desired
    ladder_index = {name: idx for idx, name in enumerate(_EFFORT_LADDER)}
    if desired in ladder_index:
        target = ladder_index[desired]
        ranked = [
            (abs(ladder_index[eff] - target), 0 if ladder_index[eff] <= target else 1, idx, eff)
            for idx, eff in enumerate(supported)
            if eff in ladder_index
        ]
        if ranked:
            return min(ranked)[3]
    default_eff = model_entry.get("defaultReasoningEffort")
    if isinstance(default_eff, str) and default_eff in supported:
        return default_eff
    return supported[0]


def _model_label(model_id: str | None) -> str:
    return model_id if model_id else "the default Codex model"


def _compute_recommendation(
    ordinary_allowed: bool | None,
    primary: dict[str, Any] | None,
    secondary: dict[str, Any] | None,
    *,
    credits: dict[str, Any] | None = None,
    account: dict[str, Any] | None = None,
    models: list[dict[str, Any]] | None = None,
    model_source: str | None = None,
) -> dict[str, Any]:
    """Recommend model, reasoning effort, and diverse task strategies based on quota, reset pacing, and live models."""
    p_rem = primary.get("remainingPercent") if primary else None
    p_mins = primary.get("minutesUntilReset") if primary else None
    p_dur = primary.get("windowDurationMins") if primary else 300
    p_ratio = _surplus_ratio(p_rem, p_mins, p_dur)

    s_rem = secondary.get("remainingPercent") if secondary else None
    s_mins = secondary.get("minutesUntilReset") if secondary else None
    s_dur = secondary.get("windowDurationMins") if secondary else 10080
    s_ratio = _surplus_ratio(s_rem, s_mins, s_dur)

    pacing = {
        "primary5hSurplusRatio": p_ratio,
        "secondary7dSurplusRatio": s_ratio,
        "note": "SurplusRatio > 1.0 means remaining quota % exceeds remaining time % in that window.",
    }

    roles = _select_routing_models(models)
    by_id: dict[str, dict[str, Any]] = roles["byId"]
    flagship: str | None = roles["flagship"]
    standard: str | None = roles["standard"]
    lightweight: str | None = roles["lightweight"]
    resolved_source = (
        model_source
        or ("provided" if models else ("env-default" if _default_model() else "unavailable"))
    )
    available_roles = {
        k: v
        for k, v in (
            ("default", roles["default"]),
            ("flagship", flagship),
            ("standard", standard),
            ("lightweight", lightweight),
        )
        if v
    }

    flagship_label = _model_label(flagship)
    standard_label = _model_label(standard)
    flagship_entry = by_id.get(flagship) if flagship else None
    standard_entry = by_id.get(standard) if standard else None
    lightweight_entry = by_id.get(lightweight) if lightweight else None
    flagship_efforts = (flagship_entry.get("supportedReasoningEfforts") or []) if flagship_entry else []
    deep_efforts_hint = "/".join(
        e for e in ("high", "xhigh", "max", "ultra", "persistent")
        if (not flagship_efforts or e in flagship_efforts)
    ) or "high/xhigh"

    def _build_rec(
        *,
        tier: str,
        strategy: str,
        allow_delegation: bool | None,
        rec_model: str | None,
        rec_effort: str | None,
        alt_model: str | None = None,
        alt_effort: str | None = None,
        suggested: list[str],
        avoid: list[str],
        guidance: str,
    ) -> dict[str, Any]:
        rec_entry = by_id.get(rec_model) if rec_model else None
        alt_entry = by_id.get(alt_model) if alt_model else None
        final_rec_effort = _pick_effort(rec_effort, rec_entry) if rec_effort else None
        final_alt_effort = _pick_effort(alt_effort, alt_entry) if (alt_model and alt_effort) else None

        rec_out: dict[str, Any] = {
            "tier": tier,
            "strategy": strategy,
            "allowDelegation": allow_delegation,
            "recommendedModel": rec_model,
            "recommendedReasoningEffort": final_rec_effort,
        }
        if alt_model and alt_model != rec_model:
            rec_out["alternativeModel"] = alt_model
            rec_out["alternativeReasoningEffort"] = final_alt_effort
        rec_out["modelSelectionSource"] = resolved_source
        if available_roles:
            rec_out["availableModelRoles"] = available_roles
        if rec_entry and rec_entry.get("supportedReasoningEfforts"):
            rec_out["recommendedModelEfforts"] = list(rec_entry["supportedReasoningEfforts"])
        rec_out["suggestedUseCases"] = suggested
        rec_out["avoidUseCases"] = avoid
        rec_out["pacingMetrics"] = pacing
        rec_out["guidance"] = guidance
        return rec_out

    if ordinary_allowed is False or (p_rem is not None and p_rem < 3) or (s_rem is not None and s_rem < 3):
        return _build_rec(
            tier="exhausted",
            strategy="wait_for_reset",
            allow_delegation=False,
            rec_model=None,
            rec_effort=None,
            suggested=[
                "Handle verification locally in your main agent until the blocking window resets.",
                "Optionally consume a RateLimitResetCredit in Codex if urgent.",
            ],
            avoid=["All codex_exec / codex_review calls"],
            guidance="Codex quota is exhausted (<3% or blocked). Do not delegate until reset.",
        )

    if isinstance(credits, dict) and credits.get("unlimited") is True:
        rec_eff = _pick_effort("high", flagship_entry)
        alt_eff = _pick_effort("medium", standard_entry)
        alt_clause = (
            f" or parallel tasks to {standard_label} ({alt_eff}/{_pick_effort('high', standard_entry)})"
            if standard and standard != flagship
            else ""
        )
        return _build_rec(
            tier="unlimited",
            strategy="free_delegation",
            allow_delegation=True,
            rec_model=flagship,
            rec_effort=rec_eff,
            alt_model=standard,
            alt_effort=alt_eff,
            suggested=[
                f"Deep architecture, security, and root-cause audits ({flagship_label}, {deep_efforts_hint}).",
                "Pre-commit / pre-merge codex_review and parallel background subtasks.",
            ],
            avoid=["Trivial one-line questions that your main agent can answer directly."],
            guidance=(
                "Account has unlimited Codex credits. Freely delegate complex verification "
                f"to {flagship_label} ({rec_eff}){alt_clause}."
            ),
        )

    if (primary is None and secondary is None) or (p_rem is None and s_rem is None):
        if isinstance(account, dict) and account.get("type") == "apiKey":
            rec_eff = _pick_effort("medium", standard_entry)
            alt_eff = _pick_effort("high", flagship_entry)
            alt_line = (
                f"Targeted {flagship_label} ({alt_eff}) verification on complex or high-risk diffs."
                if flagship and flagship != standard
                else f"Targeted {standard_label} ({alt_eff}) verification on complex or high-risk diffs."
            )
            alt_clause = (
                f" and reserve {flagship_label} ({alt_eff}) for critical paths"
                if flagship and flagship != standard
                else f" and raise reasoning effort to {alt_eff} on critical paths"
            )
            return _build_rec(
                tier="api_payg",
                strategy="cost_aware_delegation",
                allow_delegation=True,
                rec_model=standard,
                rec_effort=rec_eff,
                alt_model=flagship,
                alt_effort=alt_eff,
                suggested=[
                    f"Standard code reviews and bounded checks ({standard_label}, {rec_eff}).",
                    alt_line,
                ],
                avoid=["Unbounded whole-repo scans without file targets (pay-as-you-go billing)."],
                guidance=(
                    "Account uses API-key pay-as-you-go billing with no rolling 5h/7d window limits. "
                    f"Default to {standard_label} ({rec_eff}){alt_clause}."
                ),
            )
        rec_eff = _pick_effort("low", standard_entry)
        alt_eff = _pick_effort("low", lightweight_entry) if lightweight else None
        return _build_rec(
            tier="unknown",
            strategy="verify_quota_before_heavy_delegation",
            allow_delegation=None,
            rec_model=standard,
            rec_effort=rec_eff,
            alt_model=lightweight,
            alt_effort=alt_eff,
            suggested=[
                f"Quota window data was unavailable; start with a small {standard_label} ({rec_eff}) check.",
            ],
            avoid=["Heavy xhigh/max/ultra/persistent audits until quota status is confirmed."],
            guidance="Rate-limit windows were missing from the response. Proceed conservatively.",
        )

    weekly_burn_opportunity = (
        s_rem is not None
        and s_mins is not None
        and ((s_mins <= 24 * 60 and s_rem >= 15 and (s_ratio or 0) >= 1.5) or (s_mins <= 6 * 60 and s_rem >= 8))
        and (p_rem is None or p_rem >= 15)
    )
    primary_burn_opportunity = (
        p_rem is not None
        and p_mins is not None
        and p_mins <= 60
        and p_rem >= 25
        and (s_rem is None or s_rem >= 20)
    )

    if weekly_burn_opportunity or primary_burn_opportunity:
        reason = (
            f"Weekly reset is in {round(s_mins / 60, 1)}h with {s_rem}% left (surplus {s_ratio}x)."
            if weekly_burn_opportunity and s_mins is not None
            else f"5h reset is in {p_mins}m with {p_rem}% left."
        )
        rec_eff = _pick_effort("xhigh", flagship_entry)
        alt_eff = _pick_effort("high", standard_entry)
        alt_clause = f" or parallel {standard_label} ({alt_eff})" if standard and standard != flagship else ""
        return _build_rec(
            tier="use_it_or_lose_it",
            strategy="maximize_burn_before_reset",
            allow_delegation=True,
            rec_model=flagship,
            rec_effort=rec_eff,
            alt_model=standard,
            alt_effort=alt_eff,
            suggested=[
                f"Deep module/repo architectural & security audits ({flagship_label}, {deep_efforts_hint}, background: true).",
                "Parallel background jobs across modules.",
                "Thorough edge-case hunting, refactoring proposals, and test-suite generation.",
                "Cross-model second opinions on every non-trivial change before reset.",
            ],
            avoid=["Holding back unnecessarily — unused quota expires at reset."],
            guidance=(
                f"Reset is approaching with surplus quota ({reason}) "
                f"Prefer generous, high-value delegation ({flagship_label} {rec_eff}{alt_clause}) "
                "to utilize remaining balance before it expires."
            ),
        )

    effective_rem = min([v for v in (p_rem, s_rem) if v is not None], default=100.0)

    if effective_rem >= 50:
        if primary is not None and secondary is not None:
            abundant_desc = "Both 5h and 7d quotas are abundant (>=50% remaining)."
        elif secondary is not None:
            abundant_desc = f"Weekly 7d quota is abundant ({s_rem}% remaining; no 5h window limit)."
        else:
            abundant_desc = f"5h quota is abundant ({p_rem}% remaining; no 7d window limit)."
        rec_eff = _pick_effort("high", flagship_entry)
        alt_eff = _pick_effort("medium", standard_entry)
        alt_clause = (
            f" or {standard_label} ({alt_eff}/{_pick_effort('high', standard_entry)}) for parallel subtasks"
            if standard and standard != flagship
            else ""
        )
        return _build_rec(
            tier="abundant",
            strategy="free_delegation",
            allow_delegation=True,
            rec_model=flagship,
            rec_effort=rec_eff,
            alt_model=standard,
            alt_effort=alt_eff,
            suggested=[
                f"Complex bug root-cause analysis and design verification ({flagship_label}, {rec_eff}).",
                "Pre-commit / pre-merge codex_review on feature diffs.",
                f"Bounded implementation subtasks via background codex_exec ({standard_label}, {alt_eff}/{_pick_effort('high', standard_entry)}).",
            ],
            avoid=["Trivial one-line questions that your main agent can answer directly."],
            guidance=(
                f"{abundant_desc} "
                f"Freely use {flagship_label} ({rec_eff}) for deep verification{alt_clause}."
            ),
        )

    if effective_rem >= 20:
        if (s_ratio is not None and s_ratio >= 1.2) or (p_mins is not None and p_mins <= 90 and (s_rem is None or s_rem >= 25)):
            pacing_parts = []
            if s_ratio is not None:
                pacing_parts.append(f"7d surplus {s_ratio}x")
            if p_mins is not None:
                pacing_parts.append(f"5h resets in {p_mins}m")
            elif s_mins is not None:
                pacing_parts.append(f"7d resets in {round(s_mins / 60, 1)}h")
            pacing_summary = ", ".join(pacing_parts) or "favorable pacing"
            rec_eff = _pick_effort("high", standard_entry)
            alt_eff = _pick_effort("medium", flagship_entry)
            alt_clause = (
                f" or {flagship_label} ({alt_eff}) on critical paths"
                if flagship and flagship != standard
                else ""
            )
            return _build_rec(
                tier="moderate_surplus",
                strategy="selective_deep_or_standard",
                allow_delegation=True,
                rec_model=standard,
                rec_effort=rec_eff,
                alt_model=flagship,
                alt_effort=alt_eff,
                suggested=[
                    f"Focused codex_review on uncommitted changes ({standard_label}, {rec_eff}).",
                    f"Targeted {flagship_label} ({alt_eff}) audit on high-risk logic (auth, concurrency, data).",
                    "Generating or verifying edge-case unit tests for modified modules.",
                ],
                avoid=["Unbounded whole-repo sweeps without specific file targets."],
                guidance=(
                    "Quota is moderate (20-49%), but time-to-reset pacing is favorable "
                    f"({pacing_summary}). "
                    f"Use {standard_label} ({rec_eff}) for focused reviews{alt_clause}."
                ),
            )
        rec_eff = _pick_effort("medium", standard_entry)
        return _build_rec(
            tier="moderate",
            strategy="focused_verification",
            allow_delegation=True,
            rec_model=standard,
            rec_effort=rec_eff,
            suggested=[
                f"Single-module codex_review on specific diffs ({standard_label}, {rec_eff}).",
                "Focused verification of a concrete bug fix or API contract.",
            ],
            avoid=["High-effort xhigh/max/ultra/persistent runs or broad multi-agent fan-outs."],
            guidance=(
                f"Quota is moderate (20-49% remaining). Use {standard_label} ({rec_eff}) for focused "
                "verification, bug hunting, or single-module tasks."
            ),
        )

    if p_rem is not None and p_rem < 20 and p_mins is not None and p_mins <= 60 and (s_rem is None or s_rem >= 25):
        s_note = f" while 7d quota is healthy ({s_rem}%)" if s_rem is not None else ""
        rec_eff = _pick_effort("low", standard_entry)
        alt_eff = _pick_effort("low", lightweight_entry) if lightweight else None
        return _build_rec(
            tier="conserve_5h_short_wait",
            strategy="defer_heavy_until_5h_reset",
            allow_delegation=True,
            rec_model=standard,
            rec_effort=rec_eff,
            alt_model=lightweight,
            alt_effort=alt_eff,
            suggested=[
                f"Tiny read-only sanity checks now ({standard_label}, {rec_eff}).",
                f"Defer heavy {flagship_label} reviews until 5h window resets in {p_mins}m.",
            ],
            avoid=["Heavy audits before the imminent 5h reset."],
            guidance=(
                f"5h quota is low ({p_rem}%), but resets in {p_mins}m{s_note}. "
                "Do only tiny checks now and schedule heavy verification after the 5h reset."
            ),
        )

    rec_eff = _pick_effort("low", standard_entry)
    alt_eff = _pick_effort("low", lightweight_entry) if lightweight else None
    alt_clause = f" (or {lightweight} at {alt_eff} for simpler checks)" if lightweight and lightweight != standard else ""
    return _build_rec(
        tier="conserve",
        strategy="high_roi_only",
        allow_delegation=True,
        rec_model=standard,
        rec_effort=rec_eff,
        alt_model=lightweight,
        alt_effort=alt_eff,
        suggested=[
            f"Concise, high-ROI sanity checks on critical diffs ({standard_label}, {rec_eff}).",
            "Targeted question on a specific function or error trace.",
        ],
        avoid=["Broad codebase scans, xhigh/max/ultra/persistent reasoning, or multi-worker fan-outs."],
        guidance=(
            "Quota is low (<20% remaining) with significant time until reset. "
            f"Restrict Codex to small, targeted read-only checks with {standard_label} ({rec_eff}){alt_clause}."
        ),
    )


def _safe_mtime(path: str) -> float:
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def _parse_timestamp_epoch(ts: Any) -> float | None:
    if not isinstance(ts, bool) and isinstance(ts, (int, float)):
        return float(ts)
    if isinstance(ts, str) and ts.strip():
        try:
            dt = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def _fallback_session_rate_limits() -> dict[str, Any] | None:
    pattern = os.path.join(_codex_home(), "sessions", "**", "*.jsonl")
    files = sorted(glob.glob(pattern, recursive=True), key=_safe_mtime, reverse=True)
    for path in files[:5]:
        last_rl = None
        last_ts = None
        try:
            with open(path, encoding="utf-8", errors="ignore") as f:
                for line in f:
                    if '"rate_limits"' in line:
                        obj = json.loads(line)
                        rl = obj.get("payload", {}).get("rate_limits")
                        if rl:
                            last_rl = rl
                            last_ts = obj.get("timestamp")
        except Exception:
            continue
        if last_rl:
            mtime = _safe_mtime(path)
            sample_epoch = _parse_timestamp_epoch(last_ts) or (mtime if mtime else None)
            stale_mins = round(max(0.0, (time.time() - sample_epoch) / 60.0), 1) if sample_epoch else None
            return {
                "source": path,
                "sampledAt": last_ts or (datetime.fromtimestamp(mtime).astimezone().isoformat() if mtime else None),
                "staleMinutes": stale_mins,
                "rateLimits": last_rl,
            }
    return None


def _build_session_fallback_quota(
    fallback: dict[str, Any],
    reason_msg: str,
    *,
    models: list[dict[str, Any]] | None = None,
    model_source: str | None = None,
) -> dict[str, Any]:
    rl = fallback["rateLimits"]
    primary, secondary = _classify_windows(rl.get("primary"), rl.get("secondary"))
    credits = rl.get("credits")
    now_ts = time.time()
    p_expired = bool(
        primary and isinstance(primary.get("resetsAtEpoch"), (int, float)) and primary["resetsAtEpoch"] <= now_ts
    )
    s_expired = bool(
        secondary and isinstance(secondary.get("resetsAtEpoch"), (int, float)) and secondary["resetsAtEpoch"] <= now_ts
    )
    warning = reason_msg
    expired_windows = [
        label
        for label, is_exp in (("primary 5h", p_expired), ("secondary 7d", s_expired))
        if is_exp
    ]
    if expired_windows:
        warning += (
            f" Note: fallback {', '.join(expired_windows)} rate-limit window(s) "
            "already passed their reset timestamp and were excluded from routing."
        )
    rec_primary = None if p_expired else primary
    rec_secondary = None if s_expired else secondary
    if models is None:
        models, model_source = _get_cached_models()
    return {
        "source": "session-fallback",
        "sessionFile": fallback["source"],
        "sampledAt": fallback["sampledAt"],
        "staleMinutes": fallback["staleMinutes"],
        "warning": warning,
        "primary5hWindow": primary,
        "secondary7dWindow": secondary,
        "credits": credits,
        "recommendation": _compute_recommendation(
            None,
            rec_primary,
            rec_secondary,
            credits=credits,
            models=models,
            model_source=model_source,
        ),
    }


def tool_quota_status(args: dict[str, Any]) -> dict[str, Any]:
    """Fetch live Codex account info, rate limits, available models, reset times, and routing advice."""
    if not isinstance(args, dict):
        raise ValueError("Arguments must be an object.")
    try:
        acc_msg, rl_msg = codex_state.APP_SERVER.call_batch([
            ("account/read", {}),
            ("account/rateLimits/read", {}),
        ], timeout=25.0)
        if "error" in rl_msg:
            raise RuntimeError(f"rateLimits error: {rl_msg['error']}")

        acc = acc_msg.get("result", {}).get("account") if isinstance(acc_msg.get("result"), dict) else None
        rl_res = rl_msg.get("result")
        if not isinstance(rl_res, dict) or not isinstance(rl_res.get("rateLimits"), dict):
            raise RuntimeError("Missing rateLimits object in codex app-server response.")

        # Best-effort live model discovery on the warm app-server; never fail quota status if model/list is slow.
        live_models: list[dict[str, Any]] | None = None
        model_source: str | None = None
        try:
            live_models, _ = _collect_live_models_from_pages(
                None, include_hidden=False, deadline=time.monotonic() + 10.0
            )
            if live_models:
                model_source = "codex-app-server-live"
        except Exception:
            live_models = None
        if not live_models:
            live_models, model_source = _get_cached_models()

        rl = rl_res["rateLimits"]
        primary, secondary = _classify_windows(rl.get("primary"), rl.get("secondary"))
        credits = rl.get("credits")
        ordinary_allowed = rl_res.get("ordinaryUsageAllowed")
        is_unlimited = isinstance(credits, dict) and credits.get("unlimited") is True
        is_api_key = isinstance(acc, dict) and acc.get("type") == "apiKey"

        if primary is None and secondary is None and not (is_unlimited or is_api_key or ordinary_allowed is False):
            fallback = _fallback_session_rate_limits()
            if fallback:
                fb_res = _build_session_fallback_quota(
                    fallback,
                    "Live rate-limit windows were missing.",
                    models=live_models,
                    model_source=model_source,
                )
                if fb_res["recommendation"]["tier"] != "unknown":
                    return fb_res
            return {
                "source": "codex-app-server-live",
                "account": _mask_account(acc),
                "ordinaryUsageAllowed": ordinary_allowed,
                "primary5hWindow": None,
                "secondary7dWindow": None,
                "credits": credits,
                "rateLimitResetCredits": rl_res.get("rateLimitResetCredits"),
                "rateLimitReachedType": rl.get("rateLimitReachedType"),
                "warning": "Rate-limit windows were missing from the live response.",
                "recommendation": _compute_recommendation(
                    ordinary_allowed,
                    None,
                    None,
                    credits=credits,
                    account=acc,
                    models=live_models,
                    model_source=model_source,
                ),
            }

        return {
            "source": "codex-app-server-live",
            "account": _mask_account(acc),
            "ordinaryUsageAllowed": ordinary_allowed,
            "primary5hWindow": primary,
            "secondary7dWindow": secondary,
            "credits": credits,
            "rateLimitResetCredits": rl_res.get("rateLimitResetCredits"),
            "rateLimitReachedType": rl.get("rateLimitReachedType"),
            "recommendation": _compute_recommendation(
                ordinary_allowed,
                primary,
                secondary,
                credits=credits,
                account=acc,
                models=live_models,
                model_source=model_source,
            ),
        }
    except TimeoutError as exc:
        cached_models, cached_source = _get_cached_models()
        return {
            "source": "quota-unavailable",
            "timedOut": True,
            "warning": f"Live app-server quota query timed out; skipped stale session log fallback: {exc}",
            "primary5hWindow": None,
            "secondary7dWindow": None,
            "credits": None,
            "recommendation": _compute_recommendation(
                None, None, None, models=cached_models, model_source=cached_source
            ),
        }
    except Exception as exc:
        cached_models, cached_source = _get_cached_models()
        fallback = _fallback_session_rate_limits()
        if fallback:
            return _build_session_fallback_quota(
                fallback,
                f"Live app-server query failed: {exc}",
                models=cached_models,
                model_source=cached_source,
            )
        return {
            "source": "quota-unavailable",
            "warning": f"Live app-server query failed and no local session rate-limit fallback was found: {exc}",
            "primary5hWindow": None,
            "secondary7dWindow": None,
            "credits": None,
            "recommendation": _compute_recommendation(
                None, None, None, models=cached_models, model_source=cached_source
            ),
        }


def tool_list_models(args: dict[str, Any]) -> dict[str, Any]:
    """List available Codex GPT models (handling pagination and includeHidden)."""
    if not isinstance(args, dict):
        raise ValueError("Arguments must be an object.")
    include_hidden = _as_bool(args.get("include_hidden"), False, "include_hidden")
    try:
        deadline = time.monotonic() + 25.0
        simplified, truncated_reason = _collect_live_models_from_pages(
            None, include_hidden=include_hidden, deadline=deadline
        )
        out: dict[str, Any] = {"source": "codex-app-server-live", "models": simplified}
        if truncated_reason:
            out["truncated"] = True
            out["warning"] = truncated_reason
        return out
    except Exception as exc:
        cached = _load_models_cache(include_hidden=include_hidden)
        if cached is not None:
            return {
                "source": "models_cache.json",
                "warning": f"Live model/list failed: {exc}",
                "models": cached,
            }
        raise


def _summarize_activity_item(item: dict[str, Any]) -> tuple[dict[str, Any] | None, bool]:
    """Extract a compact summary and whether the completed item counts as a tool/action call."""
    itype = item.get("type")
    if itype == "command_execution":
        out = item.get("aggregated_output") or item.get("output") or ""
        if not isinstance(out, str):
            out = str(out)
        entry: dict[str, Any] = {
            "type": "command_execution",
            "command": item.get("command"),
            "exitCode": item.get("exit_code"),
        }
        if out.strip():
            entry["outputTail"] = out.strip()[-800:]
        return entry, True
    if itype == "web_search":
        return {"type": "web_search", "query": item.get("query")}, True
    if itype == "mcp_tool_call":
        return {
            "type": "mcp_tool_call",
            "server": item.get("server"),
            "tool": item.get("tool"),
            "status": item.get("status"),
        }, True
    if itype == "file_change":
        return {"type": "file_change", "changes": item.get("changes")}, True
    if itype == "reasoning":
        text = (item.get("text") or "").strip()
        if text:
            return {"type": "reasoning", "text": text[:500]}, False
    return None, False


def _run_codex_exec(
    cmd: list[str],
    prompt: str | None,
    timeout_seconds: int,
    include_color: bool = True,
    job_record: dict[str, Any] | None = None,
    cancel_event: threading.Event | None = None,
    session_meta: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
    existing_session_id: str | None = None,
    session_store: Path | None = None,
) -> dict[str, Any]:
    with tempfile.NamedTemporaryFile(
        prefix="codex-last-", suffix=".txt", delete=False
    ) as tmp:
        out_file = tmp.name

    try:
        full_cmd = [*cmd, "-o", out_file, "--json"]
        if include_color:
            full_cmd.extend(["--color", "never"])
        if prompt is not None:
            full_cmd.append("-")
        if env is None:
            _, env = codex_state._resolve_codex_argv()

        usage = rate_limits = None
        with RunProgress("codex", job_record, session_meta, existing_session_id, session_store) as progress:
            def on_stdout(raw: bytes) -> None:
                nonlocal usage, rate_limits
                line = _decode_bytes(raw).strip()
                if not line.startswith("{"):
                    return
                try:
                    event = json.loads(line)
                except (ValueError, RecursionError):
                    return
                progress.touch()
                event_type = event.get("type")
                if event_type == "thread.started" and isinstance(event.get("thread_id"), str) and event["thread_id"]:
                    progress.session(event["thread_id"])
                elif event_type == "turn.completed" and "usage" in event:
                    usage = event["usage"]
                elif event_type == "item.completed" and isinstance(event.get("item"), dict):
                    item = event["item"]
                    if item.get("type") == "agent_message" and isinstance(item.get("text"), str) and item["text"]:
                        progress.message(item["text"])
                    else:
                        summary, is_tool = _summarize_activity_item(item)
                        progress.action(summary, is_tool)
                elif event_type == "event_msg" and isinstance(event.get("payload"), dict):
                    payload = event["payload"]
                    if payload.get("type") == "token_count":
                        if isinstance(payload.get("info"), dict):
                            usage = payload["info"].get("last_token_usage") or usage
                        if isinstance(payload.get("rate_limits"), dict):
                            rate_limits = payload["rate_limits"]

            result, stderr = run_process(
                full_cmd, prompt, timeout_seconds, on_stdout, env=env,
                cancel_event=cancel_event, job=job_record, codex_config=True,
            )
        stderr_text = _filter_stderr_noise(stderr)
        thread_id = progress.session_id
        captured_messages = list(progress.messages)
        captured_activity = list(progress.activity)
        last_message = ""
        if os.path.exists(out_file):
            with open(out_file, "rb") as f:
                last_message = _decode_bytes(f.read()).strip()

        if not last_message and captured_messages:
            last_message = "\n\n".join(captured_messages)

        result["response"] = last_message
        exit_code = result["exitCode"]
        timed_out, cancelled = result["timedOut"], result["cancelled"]
        if thread_id:
            result["sessionId"] = thread_id
        if timed_out or cancelled:
            reason = f"exceeded {timeout_seconds}s and was terminated" if timed_out else "was cancelled"
            resume_hint = (
                f" Session '{thread_id}' is persisted and resumable: call "
                f"codex_exec(session_id='{thread_id}', reasoning_effort='low', "
                "prompt='Do not run any new tools or searches; output all verified findings so far.') "
                "to harvest a complete summary without re-running work."
                if (thread_id and session_meta is not None)
                else ""
            )
            result["warning"] = (
                f"Codex exec {reason}. All captured messages (`agentMessages`) and recent "
                f"tool activity (`activityLog`) are included below.{resume_hint}"
            )
        if (timed_out or cancelled or exit_code != 0) and captured_messages:
            result["agentMessages"] = captured_messages
        if (timed_out or cancelled or exit_code != 0) and captured_activity:
            result["activityLog"] = captured_activity
        if _has_nonzero_usage(usage):
            result["usage"] = usage
        else:
            result["usageUnavailable"] = True
        if rate_limits:
            result["rateLimits"] = {
                "primary": _format_window(rate_limits.get("primary")),
                "secondary": _format_window(rate_limits.get("secondary")),
            }
        if (timed_out or cancelled or exit_code != 0) and stderr_text:
            result["stderr"] = stderr_text[-3000:]
        return result
    finally:
        try:
            os.remove(out_file)
        except OSError:
            pass


def _launch_background_job(
    kind: str,
    cmd: list[str],
    prompt: str | None,
    timeout_seconds: int,
    include_color: bool,
    meta: dict[str, Any],
    request_id: str | None = None,
    session_id: str | None = None,
    session_meta: dict[str, Any] | None = None,
    start_fingerprint: dict[str, Any] | None = None,
    cwd: str | None = None,
    cancel_event: threading.Event | None = None,
    env: dict[str, str] | None = None,
    resume_check: tuple[str, str | None, str | None, str] | None = None,
    task_ttl_ms: int | None = None,
    session_store: Path | None = None,
    prepare_resume: Callable[[], tuple[list[str], dict[str, Any], dict[str, Any] | None]] | None = None,
) -> dict[str, Any]:
    def run(job_record: dict[str, Any]) -> dict[str, Any]:
        run_cmd, run_meta, binding = (cmd, meta, session_meta) if prepare_resume is None else prepare_resume()
        result = codex_state._run_codex_exec(
            run_cmd,
            prompt=prompt,
            timeout_seconds=timeout_seconds,
            include_color=include_color,
            job_record=job_record,
            session_meta=binding,
            env=env,
            existing_session_id=session_id,
            session_store=session_store,
        )
        return {**result, **run_meta}

    return jobs._launch_background_job(
        kind=kind,
        run=run,
        request_data={"cmd": cmd, "prompt": prompt},
        timeout_seconds=timeout_seconds,
        meta=meta,
        request_id=request_id,
        session_id=session_id,
        start_fingerprint=start_fingerprint,
        cwd=cwd,
        cancel_event=cancel_event,
        resume_check=resume_check,
        task_ttl_ms=task_ttl_ms,
        provider_name=CodexProvider.display_name,
        session_store=session_store,
    )


def tool_exec(
    args: dict[str, Any], cancel_event: threading.Event | None = None, *,
    task_ttl_ms: int | None = None, session_store: Path | None = None,
) -> dict[str, Any]:
    """Run a non-interactive task or verification prompt with a Codex GPT model."""
    if not isinstance(args, dict):
        raise ValueError("Arguments must be an object.")
    prompt = args.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("'prompt' is required and must be a non-empty string.")

    profile = _validate_profile(args.get("profile"))
    images = _validate_images(args.get("images"))

    model_arg = args.get("model")
    if model_arg is not None:
        model: str | None = _validate_cli_token(model_arg, "model")
    else:
        model = None if profile else _default_model()

    reasoning_effort = _validate_codex_reasoning_effort(args.get("reasoning_effort"))

    requested_cwd = _validate_cwd(args.get("cwd"), required=False)

    sandbox_arg = args.get("sandbox")
    if sandbox_arg is not None and sandbox_arg not in VALID_SANDBOXES:
        raise ValueError(f"'sandbox' must be one of {VALID_SANDBOXES}.")

    session_id_arg = args.get("session_id")
    session_id: str | None = None
    if session_id_arg is not None:
        session_id = _validate_session_id("codex", session_id_arg, persisted=session_store is not None)

    background = _as_bool(args.get("background"), False, "background")
    ephemeral = _as_bool(args.get("ephemeral"), False if (session_id or background) else True, "ephemeral")
    if session_id and ephemeral:
        raise ValueError("'session_id' cannot be combined with 'ephemeral: true'.")
    skip_git_check = _as_bool(args.get("skip_git_repo_check"), True, "skip_git_repo_check")
    timeout_seconds = codex_state._resolve_timeout_seconds(args.get("timeout_seconds"), reasoning_effort)

    request_id = args.get("request_id")
    if request_id is not None:
        if not isinstance(request_id, str) or not request_id.strip():
            raise ValueError("'request_id' must be a non-empty string.")
        request_id = request_id.strip()

    persistent_resume = session_id is not None and session_store is not None
    cwd, sandbox = requested_cwd, sandbox_arg or "read-only"
    if session_id and not persistent_resume:
        cwd, sandbox = _validate_session_binding(session_id, requested_cwd, sandbox_arg)
    else:
        _enforce_sandbox_cap(sandbox)

    codex_argv, env = codex_state._resolve_codex_argv()

    def build(cwd: str | None, sandbox: str) -> tuple[list[str], dict[str, Any], dict[str, Any] | None]:
        # Parent flags (-C, -s, --color, -p) must precede subcommand (`resume`) if used
        cmd = [*codex_argv, "exec"]
        if cwd:
            cmd.extend(["-C", cwd])
        cmd.extend(["-s", sandbox, "--color", "never"])
        if profile:
            cmd.extend(["-p", profile])
        if session_id:
            cmd.append("resume")
            if model:
                cmd.extend(["-m", model])
            if reasoning_effort:
                cmd.extend(["-c", f'model_reasoning_effort="{reasoning_effort}"'])
            cmd.extend(["-c", f'sandbox_mode="{sandbox}"'])
            for img in images:
                cmd.extend(["-i", img])
            if skip_git_check:
                cmd.append("--skip-git-repo-check")
            cmd.append(session_id)
        else:
            if model:
                cmd.extend(["-m", model])
            if reasoning_effort:
                cmd.extend(["-c", f'model_reasoning_effort="{reasoning_effort}"'])
            for img in images:
                cmd.extend(["-i", img])
            if ephemeral:
                cmd.append("--ephemeral")
            if skip_git_check:
                cmd.append("--skip-git-repo-check")

        bound_cwd = cwd or os.path.abspath(os.getcwd())
        session_meta = None if ephemeral else {"cwd": bound_cwd, "sandbox": sandbox, "model": model}
        meta: dict[str, Any] = {
            "provider": "codex",
            "model": model,
            "reasoningEffort": reasoning_effort,
            "requestedSandbox": sandbox,
            "sandboxEnforcement": "provider-enforced",
            "cwd": cwd,
            "resumed": bool(session_id),
            "resumable": not ephemeral,
        }
        if profile:
            meta["profile"] = profile
        if images:
            meta["imagesCount"] = len(images)

        return cmd, meta, session_meta

    def require_writable_cwd(cwd: str | None, sandbox: str) -> None:
        if sandbox != "read-only" and cwd is None:
            raise ValueError(
                f"'cwd' is required when sandbox is '{sandbox}'. Pass an explicit absolute project directory path."
            )

    def prepare_resume() -> tuple[list[str], dict[str, Any], dict[str, Any] | None]:
        assert session_id is not None
        bound_cwd, bound_sandbox = _validate_session_binding(
            session_id, requested_cwd, sandbox_arg, session_store=session_store,
        )
        require_writable_cwd(bound_cwd, bound_sandbox)
        return build(bound_cwd, bound_sandbox)

    if not persistent_resume:
        require_writable_cwd(cwd, sandbox)
    cmd, meta, session_meta = build(cwd, sandbox)

    if background or task_ttl_ms is not None:
        return codex_state._launch_background_job(
            kind="exec",
            cmd=cmd,
            prompt=prompt,
            timeout_seconds=timeout_seconds,
            include_color=False,  # already placed before subcommand
            meta=meta,
            request_id=request_id,
            session_id=session_id,
            session_meta=session_meta,
            cancel_event=cancel_event,
            env=env,
            resume_check=(session_id, requested_cwd, sandbox_arg, sandbox) if session_id else None,
            prepare_resume=prepare_resume if persistent_resume else None,
            task_ttl_ms=task_ttl_ms,
            session_store=session_store,
        )

    with _resume_session(session_id, session_store, cancel_event) as locked:
        if not locked:
            return {**meta, **_cancelled_result(timeout_seconds)}
        if persistent_resume:
            cmd, meta, session_meta = prepare_resume()
        elif session_id:
            _check_resume_binding(session_id, requested_cwd, sandbox_arg, cwd, sandbox)
        res = codex_state._run_codex_exec(
            cmd,
            prompt=prompt,
            timeout_seconds=timeout_seconds,
            include_color=False,  # already placed before subcommand
            cancel_event=cancel_event,
            session_meta=session_meta,
            env=env,
            existing_session_id=session_id,
            session_store=session_store,
        )

    res.update(meta)
    return res


def tool_review(
    args: dict[str, Any], cancel_event: threading.Event | None = None, *, task_ttl_ms: int | None = None,
) -> dict[str, Any]:
    """Run a read-only Codex code review on a git repository."""
    if not isinstance(args, dict):
        raise ValueError("Arguments must be an object.")
    cwd = _validate_cwd(args.get("cwd"), required=True)
    assert cwd is not None

    profile = _validate_profile(args.get("profile"))

    model_arg = args.get("model")
    if model_arg is not None:
        model: str | None = _validate_cli_token(model_arg, "model")
    else:
        model = None if profile else _default_model()

    reasoning_arg = args.get("reasoning_effort")
    if reasoning_arg is not None:
        reasoning_effort: str | None = _validate_codex_reasoning_effort(reasoning_arg)
    else:
        reasoning_effort = None if profile else "medium"

    uncommitted, base, commit, focus = _review_scope(args)

    background = _as_bool(args.get("background"), False, "background")
    timeout_seconds = codex_state._resolve_timeout_seconds(args.get("timeout_seconds"), reasoning_effort)

    request_id = args.get("request_id")
    if request_id is not None:
        if not isinstance(request_id, str) or not request_id.strip():
            raise ValueError("'request_id' must be a non-empty string.")
        request_id = request_id.strip()

    codex_argv, env = codex_state._resolve_codex_argv()

    # `codex exec review` forbids combining [PROMPT] (`focus`) with `--uncommitted`/`--base`/`--commit`.
    # When `focus` is combined with a diff scope, route through `codex exec -C <cwd> -s read-only`.
    if focus and (uncommitted or base or commit):
        if base:
            scope_desc = f"changes against base `{base}` (`git diff {base}...HEAD` and `git status`)"
        elif commit:
            scope_desc = f"commit `{commit}` (`git show {commit}`)"
        else:
            scope_desc = "all uncommitted changes (`git status`, `git diff`, and untracked files)"
        review_mode = "focused-readonly-exec"
        cmd = [
            *codex_argv, "exec", "-C", cwd, "-s", "read-only", "--color", "never",
        ]
        if profile:
            cmd.extend(["-p", profile])
        if model:
            cmd.extend(["-m", model])
        if reasoning_effort:
            cmd.extend(["-c", f'model_reasoning_effort="{reasoning_effort}"'])
        cmd.extend(["--ephemeral", "--skip-git-repo-check"])
        prompt: str | None = (
            f"Perform a read-only code review of {scope_desc} in `{cwd}`.\n\n"
            f"Focus instructions:\n{focus}\n\n"
            "Report concrete findings ordered by severity with exact file paths and line numbers."
        )
    else:
        review_mode = "cli-review"
        cmd = [
            *codex_argv, "exec", "-C", cwd, "-s", "read-only", "--color", "never",
        ]
        if profile:
            cmd.extend(["-p", profile])
        cmd.append("review")
        if model:
            cmd.extend(["-m", model])
        if reasoning_effort:
            cmd.extend(["-c", f'model_reasoning_effort="{reasoning_effort}"'])
        cmd.append("--ephemeral")
        if base:
            cmd.extend(["--base", base])
            prompt = None
        elif commit:
            cmd.extend(["--commit", commit])
            prompt = None
        elif uncommitted:
            cmd.append("--uncommitted")
            prompt = None
        else:
            # Pure prompt-only `codex exec review -`
            prompt = focus

    meta: dict[str, Any] = {
        "provider": "codex",
        "model": model,
        "reasoningEffort": reasoning_effort,
        "cwd": cwd,
        "requestedSandbox": "read-only",
        "sandboxEnforcement": "provider-enforced",
        "reviewMode": review_mode,
    }
    if profile:
        meta["profile"] = profile

    if cancel_event is not None and cancel_event.is_set():
        return {**meta, **_cancelled_result(timeout_seconds)}
    start_fp = codex_state._git_fingerprint(cwd)

    if background or task_ttl_ms is not None:
        return codex_state._launch_background_job(
            kind="review",
            cmd=cmd,
            prompt=prompt,
            timeout_seconds=timeout_seconds,
            include_color=False,
            meta=meta,
            request_id=request_id,
            start_fingerprint=start_fp,
            cwd=cwd,
            cancel_event=cancel_event,
            env=env,
            task_ttl_ms=task_ttl_ms,
        )

    if cancel_event is not None and cancel_event.is_set():
        return {**meta, **_cancelled_result(timeout_seconds)}
    res = codex_state._run_codex_exec(
        cmd,
        prompt=prompt,
        timeout_seconds=timeout_seconds,
        include_color=False,
        cancel_event=cancel_event,
        env=env,
    )
    _apply_workspace_change_check(
        res, start_fp, cwd, fingerprint_fn=codex_state._git_fingerprint, background=False,
    )
    res.update(meta)
    return res


class CodexProvider(BaseProvider):
    """Run the Codex CLI and query its app-server."""

    id = "codex"
    display_name = "Codex"
    capabilities = ProviderCapabilities(
        quota_status=True,
        list_models=True,
        exec=True,
        review=True,
        resume=True,
        images=True,
    )

    def is_available(self) -> bool:
        try:
            codex_state._resolve_codex_argv()
        except (OSError, RuntimeError):
            return False
        return True

    def quota_status(self, args: dict[str, Any]) -> dict[str, Any]:
        return {**codex_state.tool_quota_status(args), "provider": self.id}

    def list_models(self, args: dict[str, Any]) -> dict[str, Any]:
        return {**codex_state.tool_list_models(args), "provider": self.id}

    def run_exec(
        self, args: dict[str, Any], cancel_event: threading.Event | None = None, *,
        task_ttl_ms: int | None = None, session_store: Path | None = None,
    ) -> dict[str, Any]:
        options: dict[str, Any] = {}
        if task_ttl_ms is not None:
            options["task_ttl_ms"] = task_ttl_ms
        if session_store is not None:
            options["session_store"] = session_store
        return codex_state.tool_exec(args, cancel_event=cancel_event, **options)

    def run_review(
        self, args: dict[str, Any], cancel_event: threading.Event | None = None, *,
        task_ttl_ms: int | None = None,
    ) -> dict[str, Any]:
        if task_ttl_ms is not None:
            return codex_state.tool_review(args, cancel_event=cancel_event, task_ttl_ms=task_ttl_ms)
        return codex_state.tool_review(args, cancel_event=cancel_event)

    def close(self) -> None:
        codex_state.APP_SERVER.close()
