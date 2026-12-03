"""Session bindings and locks for in-process and cross-process resume."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .._compat import LegacyState
from .arguments import _validate_cli_token

MAX_RETAINED_SESSIONS = 200
VALID_SANDBOXES = ("read-only", "workspace-write", "danger-full-access")
_SANDBOX_RANK = {"read-only": 0, "workspace-write": 1, "danger-full-access": 2}

SESSIONS_LOCK = threading.Lock()
SESSION_BINDINGS: dict[str, dict[str, Any]] = {}
SESSION_RUN_LOCKS: dict[str, threading.Lock] = {}
SESSION_LOCK_REFS: dict[str, int] = {}
session_state = LegacyState(globals())


def _max_sandbox_cap() -> str | None:
    raw = os.environ.get("CODEX_BRIDGE_MAX_SANDBOX", "").strip()
    if not raw:
        return None
    if raw not in VALID_SANDBOXES:
        raise ValueError(f"Invalid CODEX_BRIDGE_MAX_SANDBOX={raw!r}; must be one of {VALID_SANDBOXES}.")
    return raw


def _enforce_sandbox_cap(sandbox: str) -> str:
    cap = _max_sandbox_cap()
    if cap is not None and _SANDBOX_RANK.get(sandbox, 0) > _SANDBOX_RANK[cap]:
        raise ValueError(
            f"Sandbox '{sandbox}' exceeds configured CODEX_BRIDGE_MAX_SANDBOX='{cap}'."
        )
    return sandbox


def _session_store() -> Path:
    home = os.environ.get("CODEX_HOME") or Path.home() / ".codex"
    return Path(home).resolve() / ".codex-bridge"


def _validate_session_id(provider: str, value: Any, *, persisted: bool = False) -> str:
    token = _validate_cli_token(value, "session_id")
    if provider == "claude" or (provider == "codex" and persisted):
        # Both CLIs can resolve names to another session. Lock on the canonical UUID.
        try:
            return str(uuid.UUID(token))
        except ValueError as exc:
            raise ValueError(f"{provider.capitalize()} 'session_id' must be a UUID.") from exc
    if provider == "codex":
        if any(ch in token for ch in ("/", "\\", ":")) or token in (".", ".."):
            raise ValueError("'session_id' must be a session ID.")
        return token
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", token):
        raise ValueError("'session_id' must be a provider session ID.")
    return token


def _session_key(provider: str, session_id: str) -> str:
    return session_id if provider == "codex" else f"{provider}\0{session_id}"


def _split_session_key(key: str) -> tuple[str, str]:
    provider, separator, session_id = key.partition("\0")
    return (provider, session_id) if separator else ("codex", key)


@contextmanager
def _resume_session(
    key: str | None, store: Path | None = None, cancel_event: threading.Event | None = None,
    *, pinned_lock: threading.Lock | None = None,
) -> Iterator[bool]:
    if key is None:
        yield True
        return
    def cancelled() -> bool:
        return cancel_event is not None and cancel_event.is_set()

    lock = pinned_lock if pinned_lock is not None else _acquire_session_lock_ref(key)
    acquired = False
    try:
        while not cancelled():
            if lock.acquire(timeout=0.1):
                acquired = True
                break
        if not acquired or cancelled():
            yield False
        elif store is None:
            yield True
        else:
            filename = hashlib.sha256(key.encode("utf-8")).hexdigest() + ".lock"
            with _session_file_lock(store / "locks" / filename, cancel_event) as locked:
                yield locked
    finally:
        if acquired:
            lock.release()
        if pinned_lock is None:
            _release_session_lock_ref(key)


def _check_resume_binding(
    key: str, requested_cwd: str | None, requested_sandbox: str | None,
    cwd: str | None, sandbox: str,
) -> None:
    checked_cwd, checked_sandbox = _validate_session_binding(key, requested_cwd, requested_sandbox)
    cwd_matches = (
        _canonical_cwd(checked_cwd) == _canonical_cwd(cwd)
        if checked_cwd and cwd else checked_cwd == cwd
    )
    if not cwd_matches or sandbox != checked_sandbox:
        raise ValueError(
            f"Session {_split_session_key(key)[1]} binding changed while waiting for session lock "
            f"(expected sandbox={sandbox}, cwd={cwd}; current sandbox={checked_sandbox}, "
            f"cwd={checked_cwd}). Retry the resume."
        )


def _canonical_cwd(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def _validate_cwd(cwd: Any, required: bool = False) -> str | None:
    if cwd is None:
        if required:
            raise ValueError("'cwd' is required and must be an existing directory path.")
        return None
    if not isinstance(cwd, str) or not cwd.strip():
        raise ValueError("'cwd' must be a non-empty directory path string.")
    cleaned = cwd.strip().strip('"').strip("'")
    norm = os.path.abspath(os.path.expanduser(cleaned))
    if not os.path.isdir(norm):
        raise ValueError(f"Working directory does not exist or is not a directory: {norm}")
    return norm


def _acquire_session_lock_ref(session_id: str) -> threading.Lock:
    """Return a pinned mutex for session_id so concurrent pruning cannot evict it."""
    with session_state.SESSIONS_LOCK:
        session_state.SESSION_LOCK_REFS[session_id] = session_state.SESSION_LOCK_REFS.get(session_id, 0) + 1
        return session_state.SESSION_RUN_LOCKS.setdefault(session_id, threading.Lock())


def _release_session_lock_ref(session_id: str) -> None:
    with session_state.SESSIONS_LOCK:
        refs = session_state.SESSION_LOCK_REFS.get(session_id, 0)
        if refs <= 1:
            session_state.SESSION_LOCK_REFS.pop(session_id, None)
            if session_id not in session_state.SESSION_BINDINGS:
                lock = session_state.SESSION_RUN_LOCKS.get(session_id)
                if lock is not None and not lock.locked():
                    session_state.SESSION_RUN_LOCKS.pop(session_id, None)
        else:
            session_state.SESSION_LOCK_REFS[session_id] = refs - 1


@contextmanager
def _session_file_lock(path: Path, cancel_event: threading.Event | None = None) -> Iterator[bool]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
        else:
            import fcntl

        while cancel_event is None or not cancel_event.is_set():
            try:
                if os.name == "nt":
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                if cancel_event is None:
                    time.sleep(0.1)
                else:
                    cancel_event.wait(0.1)
            else:
                # Closing the file descriptor releases the OS lock on both platforms.
                yield True
                return
        yield False


def _read_session_store(store: Path) -> dict[str, dict[str, Any]]:
    try:
        with (store / "sessions.json").open(encoding="utf-8") as handle:
            bindings = json.load(handle)
    except FileNotFoundError:
        return {}
    if not isinstance(bindings, dict) or not all(isinstance(binding, dict) for binding in bindings.values()):
        raise ValueError(f"Invalid session bindings in {store / 'sessions.json'}.")
    return bindings


def _merge_session_binding(
    existing: dict[str, Any] | None, session_meta: dict[str, Any],
) -> dict[str, Any]:
    now = time.time()
    existing = existing or {}
    entry = {**session_meta, "createdAt": existing.get("createdAt", now), "lastUsedAt": now}
    if entry.get("model") is None and existing.get("model") is not None:
        entry["model"] = existing["model"]
    old_sandbox = existing.get("sandbox")
    if _SANDBOX_RANK.get(old_sandbox, 0) > _SANDBOX_RANK.get(entry.get("sandbox"), 0):
        entry["sandbox"] = old_sandbox
    return entry


def _save_session_binding(store: Path, session_id: str, session_meta: dict[str, Any]) -> None:
    with _session_file_lock(store / "sessions.lock"):
        bindings = _read_session_store(store)
        bindings[session_id] = _merge_session_binding(bindings.get(session_id), session_meta)
        handle = tempfile.NamedTemporaryFile(dir=store, mode="w", encoding="utf-8", delete=False)
        temp_path = Path(handle.name)
        try:
            with handle:
                json.dump(bindings, handle, ensure_ascii=False)
            # Windows can briefly deny replacement while another process has the JSON open.
            # Readers also take the store lock, so both the read and replacement are serialized.
            temp_path.replace(store / "sessions.json")
        finally:
            temp_path.unlink(missing_ok=True)


def _validate_session_binding(
    session_id: str,
    cwd: str | None,
    sandbox_arg: str | None,
    *,
    session_store: Path | None = None,
) -> tuple[str | None, str]:
    if session_store is None:
        with session_state.SESSIONS_LOCK:
            bound_info = session_state.SESSION_BINDINGS.get(session_id)
    else:
        with _session_file_lock(session_store / "sessions.lock"):
            bound_info = _read_session_store(session_store).get(session_id)
    sandbox = sandbox_arg or "read-only"
    if bound_info is None:
        return cwd, sandbox
    bound_cwd = bound_info.get("cwd")
    if cwd and bound_cwd and _canonical_cwd(cwd) != _canonical_cwd(bound_cwd):
        raise ValueError(
            f"Session {_split_session_key(session_id)[1]} is bound to cwd '{bound_cwd}', cannot resume with '{cwd}'."
        )
    resolved_cwd = cwd or bound_cwd
    bound_sb = bound_info.get("sandbox")
    if sandbox_arg is None and bound_sb:
        sandbox = bound_sb
    elif bound_sb and _SANDBOX_RANK.get(sandbox, 0) < _SANDBOX_RANK.get(bound_sb, 0):
        raise ValueError(
            f"Refusing '{sandbox}' resume on session {_split_session_key(session_id)[1]} which was created with "
            f"sandbox '{bound_sb}'."
        )
    _enforce_sandbox_cap(sandbox)
    return resolved_cwd, sandbox


def _write_session_store_unlocked(store: Path, bindings: dict[str, dict[str, Any]]) -> None:
    handle = tempfile.NamedTemporaryFile(dir=store, mode="w", encoding="utf-8", delete=False)
    temp_path = Path(handle.name)
    try:
        with handle:
            json.dump(bindings, handle, ensure_ascii=False)
        temp_path.replace(store / "sessions.json")
    finally:
        temp_path.unlink(missing_ok=True)


def _session_store_stats(store: Path) -> dict[str, Any]:
    path = store / "sessions.json"
    if not store.exists():
        return {
            "storePath": str(path),
            "exists": False,
            "fileSizeBytes": 0,
            "totalSessions": 0,
            "byProvider": {},
            "oldestLastUsedAt": None,
            "newestLastUsedAt": None,
        }
    with _session_file_lock(store / "sessions.lock"):
        bindings = _read_session_store(store)
        size_bytes = path.stat().st_size if path.exists() else 0
    by_provider: dict[str, int] = {}
    timestamps: list[float] = []
    for key, meta in bindings.items():
        provider, _ = _split_session_key(key)
        by_provider[provider] = by_provider.get(provider, 0) + 1
        ts = meta.get("lastUsedAt")
        if isinstance(ts, (int, float)):
            timestamps.append(float(ts))
    return {
        "storePath": str(path),
        "exists": path.exists(),
        "fileSizeBytes": size_bytes,
        "totalSessions": len(bindings),
        "byProvider": by_provider,
        "oldestLastUsedAt": min(timestamps) if timestamps else None,
        "newestLastUsedAt": max(timestamps) if timestamps else None,
    }


def _prune_session_store(
    store: Path,
    *,
    keep: int | None = None,
    max_age_days: float | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    if keep is not None and (isinstance(keep, bool) or keep < 0):
        raise ValueError("'keep' must be a non-negative integer.")
    if max_age_days is not None and (isinstance(max_age_days, bool) or max_age_days < 0):
        raise ValueError("'max_age_days' must be a non-negative number.")
    if keep is None and max_age_days is None:
        raise ValueError("Specify at least one of 'keep' or 'max_age_days' when pruning sessions.")
    path = store / "sessions.json"
    if not store.exists():
        return {
            "storePath": str(path),
            "dryRun": dry_run,
            "beforeCount": 0,
            "removedCount": 0,
            "afterCount": 0,
            "removedSessionIds": [],
        }
    now = time.time()
    cutoff = now - (max_age_days * 86400.0) if max_age_days is not None else None
    with _session_file_lock(store / "sessions.lock"):
        bindings = _read_session_store(store)
        before = len(bindings)
        to_remove: set[str] = set()
        if cutoff is not None:
            for key, meta in bindings.items():
                ts = meta.get("lastUsedAt", 0.0)
                if not isinstance(ts, (int, float)) or float(ts) < cutoff:
                    to_remove.add(key)
        remaining = [
            (key, meta) for key, meta in bindings.items() if key not in to_remove
        ]
        if keep is not None and len(remaining) > keep:
            remaining.sort(key=lambda kv: float(kv[1].get("lastUsedAt", 0.0)) if isinstance(kv[1].get("lastUsedAt"), (int, float)) else 0.0)
            excess = len(remaining) - keep
            for key, _ in remaining[:excess]:
                to_remove.add(key)
        if to_remove and not dry_run:
            kept = {key: meta for key, meta in bindings.items() if key not in to_remove}
            _write_session_store_unlocked(store, kept)
        return {
            "storePath": str(path),
            "dryRun": dry_run,
            "beforeCount": before,
            "removedCount": len(to_remove),
            "afterCount": before - len(to_remove),
            "removedSessionIds": sorted(_split_session_key(k)[1] for k in to_remove),
        }


def _prune_sessions_unlocked() -> None:
    bindings = session_state.SESSION_BINDINGS
    excess = len(bindings) - session_state.MAX_RETAINED_SESSIONS
    if excess <= 0:
        return
    candidates = sorted(
        bindings.items(),
        key=lambda kv: kv[1].get("lastUsedAt", 0.0),
    )
    removed = 0
    for sid, _ in candidates:
        if removed >= excess:
            break
        if session_state.SESSION_LOCK_REFS.get(sid, 0) > 0:
            continue
        lock = session_state.SESSION_RUN_LOCKS.get(sid)
        if lock is not None and lock.locked():
            continue
        bindings.pop(sid, None)
        session_state.SESSION_RUN_LOCKS.pop(sid, None)
        removed += 1
