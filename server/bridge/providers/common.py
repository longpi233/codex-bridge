"""Shared process, progress, and session handling for CLI providers."""

from __future__ import annotations

import collections
import errno
import os
import shutil
import subprocess
import threading
import time
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Callable

from .._compat import legacy_value
from ..core.encoding import _decode_bytes
from ..core.jobs import _cancelled_result
from ..core.process import MAX_STDERR_BYTES, _WinJobObject, _guard_win_batch_argv, _leader_exited, _terminate_process_tree
from ..core.sessions import (
    _merge_session_binding,
    _prune_sessions_unlocked,
    _resume_session,
    _save_session_binding,
    _session_key,
    _validate_session_id,
    session_state,
)


PIPE_DRAIN_GRACE_SECONDS = 2.0


def run_process(
    argv: list[str], stdin: str | None, timeout: int, on_stdout: Callable[[bytes], None],
    *, cwd: str | None = None, env: dict[str, str] | None = None,
    cancel_event: threading.Event | None = None, job: dict[str, Any] | None = None,
    codex_config: bool = False,
) -> tuple[dict[str, Any], str]:
    """Drain both pipes concurrently and tear down the process tree on interruption."""
    def cancelled() -> bool:
        return bool(
            (cancel_event is not None and cancel_event.is_set())
            or (job is not None and job["cancelEvent"].is_set())
        )

    _guard_win_batch_argv(argv, codex_config=codex_config)
    if cancelled():
        return _cancelled_result(timeout), ""
    try:
        input_bytes = stdin.encode("utf-8") if stdin is not None else None
    except UnicodeEncodeError as exc:
        raise ValueError("The CLI prompt must be valid UTF-8 text.") from exc
    job_obj = _WinJobObject()
    terminate = legacy_value("_terminate_process_tree", _terminate_process_tree)
    proc = None
    stderr = bytearray()
    stderr_lock = threading.Lock()
    reader_errors: list[Exception] = []
    reading = threading.Event()
    reading.set()
    try:
        # Keep inherited cwd for callers that pass their own CLI directory flag.
        options = {"cwd": cwd} if cwd is not None else {}
        try:
            proc = subprocess.Popen(
                argv, stdin=subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                start_new_session=(os.name != "nt"), **options,
            )
        except OSError as exc:
            if exc.errno == errno.E2BIG:
                raise ValueError("CLI arguments exceed the platform limit. Shorten the prompt.") from exc
            raise
        job_obj.assign(proc)
        if job is not None:
            job["runningEvent"].set()
        if cancelled():
            return _cancelled_result(timeout), ""

        def write_stdin() -> None:
            if input_bytes is None or proc.stdin is None:
                return
            try:
                with proc.stdin:
                    proc.stdin.write(input_bytes)
            except OSError:
                pass

        def read_stdout() -> None:
            assert proc.stdout is not None
            try:
                with proc.stdout:
                    for line in proc.stdout:
                        if not reading.is_set():
                            break
                        on_stdout(line)
            except Exception as exc:
                reader_errors.append(exc)

        def read_stderr() -> None:
            assert proc.stderr is not None
            try:
                with proc.stderr:
                    read = getattr(proc.stderr, "read1", proc.stderr.read)
                    for chunk in iter(lambda: read(4096), b""):
                        with stderr_lock:
                            stderr.extend(chunk)
                            del stderr[:-MAX_STDERR_BYTES]
            except Exception as exc:
                reader_errors.append(exc)

        threads = [threading.Thread(target=fn, daemon=True) for fn in (write_stdin, read_stdout, read_stderr)]
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + timeout if timeout else None
        drain_deadline = None
        was_cancelled = timed_out = False
        while True:
            if cancelled():
                was_cancelled = True
                break
            if reader_errors:
                break
            now = time.monotonic()
            if drain_deadline is None and _leader_exited(proc):
                drain_deadline = now + PIPE_DRAIN_GRACE_SECONDS
            if drain_deadline is not None and not any(thread.is_alive() for thread in threads[1:]):
                proc.wait()
                break
            if deadline is not None and now >= deadline:
                timed_out = True
                break
            if drain_deadline is not None and now >= drain_deadline:
                break
            next_check = min(now + 0.05, deadline or float("inf"), drain_deadline or float("inf"))
            time.sleep(max(0, next_check - now))
        if proc.returncode is None:
            terminate(proc, job_obj)
        else:
            job_obj.close()
        for thread, wait in zip(threads, (1.0, 2.0, 1.0)):
            thread.join(timeout=wait)
        if reader_errors:
            raise reader_errors[0]
        result = {
            "exitCode": -2 if was_cancelled else -1 if timed_out else (
                proc.returncode if proc.returncode is not None else 1
            ),
            "timedOut": timed_out,
            "cancelled": was_cancelled,
            "timeoutSeconds": timeout,
            "response": "",
        }
        with stderr_lock:
            return result, _decode_bytes(bytes(stderr))
    finally:
        reading.clear()
        if proc is not None and proc.returncode is None:
            terminate(proc, job_obj)
        else:
            job_obj.close()


class RunProgress:
    """Record streaming messages and publish a provider-scoped session binding."""

    def __init__(
        self, provider: str, job: dict[str, Any] | None, session_meta: dict[str, Any] | None,
        existing_session_id: str | None, session_store: Path | None,
    ) -> None:
        self.provider = provider
        self.job = job
        self.session_meta = session_meta
        self.existing_session_id = existing_session_id
        self.session_store = session_store
        self.session_id: str | None = None
        self.messages: list[str] = []
        self.activity: collections.deque[dict[str, Any]] = collections.deque(maxlen=30)
        self._guard = threading.Lock()
        self._closed = threading.Event()
        self._owned = ExitStack()
        self._owns_session = False

    def __enter__(self) -> RunProgress:
        return self

    def __exit__(self, *exc: Any) -> None:
        self._closed.set()
        with self._guard:
            self._owned.close()

    def touch(self) -> None:
        if self.job is not None:
            with self.job["progressLock"]:
                self.job["lastActivityAt"] = time.time()

    def message(self, text: str) -> None:
        self.messages.append(text)
        if self.job is not None:
            with self.job["progressLock"]:
                self.job["agentMessagesCount"] += 1
                self.job["lastMessagePreview"] = text[:200]

    def action(self, entry: dict[str, Any] | None, is_tool: bool = True) -> None:
        if entry is not None:
            self.activity.append(entry)
        if is_tool and self.job is not None:
            with self.job["progressLock"]:
                self.job["toolCallsCount"] = self.job.get("toolCallsCount", 0) + 1

    def session(self, session_id: str) -> None:
        if self.session_id is not None or self._closed.is_set():
            return
        try:
            session_id = _validate_session_id(self.provider, session_id, persisted=self.session_store is not None)
        except ValueError:
            return
        if self.session_store is not None and self.existing_session_id and session_id != self.existing_session_id:
            raise ValueError(f"{self.provider} returned a different session ID while resuming.")
        if self.session_meta is not None:
            key = _session_key(self.provider, session_id)
            with ExitStack() as locks:
                if session_id != self.existing_session_id:
                    if not locks.enter_context(_resume_session(key, self.session_store, self._closed)):
                        return
                with self._guard:
                    if self._closed.is_set():
                        return
                    if self.session_store is None:
                        with session_state.SESSIONS_LOCK:
                            bindings = session_state.SESSION_BINDINGS
                            bindings[key] = _merge_session_binding(bindings.get(key), self.session_meta)
                            _prune_sessions_unlocked()
                    else:
                        _save_session_binding(self.session_store, key, self.session_meta)
                    self._owned = locks.pop_all()
                    self._publish_session(session_id)
        else:
            self._publish_session(session_id)

    def _publish_session(self, session_id: str) -> None:
        self.session_id = session_id
        if self.job is not None:
            with self.job["progressLock"]:
                self.job["sessionId"] = session_id


def _has_nonzero_usage(usage: Any) -> bool:
    return isinstance(usage, dict) and any(
        not isinstance(value, bool) and isinstance(value, (int, float)) and value > 0
        for value in usage.values()
    )


def resolve_command(
    commands: tuple[str, ...], overrides: tuple[str, ...] = (), *, npm_entry: str | None = None,
    display_name: str, path: str | None = None,
) -> list[str]:
    """Resolve a local executable, preferring native or Node launchers over npm wrappers."""
    override = next((os.environ[key].strip() for key in overrides if os.environ.get(key, "").strip()), None)
    for command in (override,) if override else commands:
        binary = shutil.which(command, path=path)
        if binary is None and os.path.isfile(command) and (os.name == "nt" or os.access(command, os.X_OK)):
            binary = command
        if binary is None:
            continue
        launcher = Path(binary).resolve()
        if os.name == "nt":
            argv = _windows_launcher(str(launcher), npm_entry, path=path)
            if argv is not None:
                return argv
        elif launcher.suffix.lower() != ".ps1":
            return [str(launcher)]
    hint = f" Set {' or '.join(overrides)} to its executable path." if overrides else ""
    raise FileNotFoundError(f"{display_name} CLI is unavailable ({override or ', '.join(commands)}).{hint}")


def _windows_launcher(binary: str, npm_entry: str | None, *, path: str | None = None) -> list[str] | None:
    stem, suffix = os.path.splitext(binary)
    if suffix.lower() not in (".ps1", ".cmd", ".bat"):
        return [binary]
    native = stem + ".exe"
    if os.path.isfile(native):
        return [native]
    if npm_entry:
        directory = os.path.dirname(binary)
        script = os.path.join(directory, "node_modules", *npm_entry.split("/"))
        if os.path.isfile(script):
            node = os.path.join(directory, "node.exe")
            if not os.path.isfile(node):
                node = shutil.which("node") if path is None else shutil.which("node", path=path)
            if node and not node.lower().endswith((".ps1", ".cmd", ".bat")):
                return [node, script]
    if suffix.lower() != ".ps1":
        return [binary]
    batch = stem + ".cmd"
    return [batch] if os.path.isfile(batch) else None
