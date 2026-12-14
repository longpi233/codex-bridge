#!/usr/bin/env python3
"""Compatibility entry point for the Codex bridge CLI and MCP stdio server."""

from __future__ import annotations

# Keep the original module attributes available to existing file-path imports.
import argparse
import base64
import collections
import concurrent.futures
import ctypes
import errno
import glob
import hashlib
import json
import locale
import os
import platform
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

_SERVER_DIR = str(Path(__file__).resolve().parent)
if _SERVER_DIR not in sys.path:
    sys.path.insert(0, _SERVER_DIR)

from bridge import CLIENT_INFO
from bridge._compat import FacadeOverrides as _FacadeOverrides
from bridge.core import arguments, encoding, git_utils, jobs, process, sessions
from bridge.protocol import cli, mcp_stdio
from bridge.providers import codex
from bridge.providers.codex import _resolve_timeout_seconds, _run_codex_exec


# Forward reads to the owner so reassigned state is visible through the facade.
_EXPORT_GROUPS = (
    (encoding, (
        "LOG_LOCK _configure_stdio _decode_bytes _format_epoch_local _log_event _mask_account"
    )),
    (process, (
        "MAX_STDERR_BYTES _WIN_CMD_META_CHARS _WinJobObject _filter_stderr_noise "
        "_guard_win_batch_argv _is_benign_codex_warning _terminate_process_tree"
    )),
    (git_utils, (
        "_git_fingerprint"
    )),
    (sessions, (
        "MAX_RETAINED_SESSIONS SESSIONS_LOCK SESSION_BINDINGS SESSION_LOCK_REFS "
        "SESSION_RUN_LOCKS VALID_SANDBOXES _SANDBOX_RANK _acquire_session_lock_ref "
        "_canonical_cwd _merge_session_binding _prune_sessions_unlocked _read_session_store "
        "_release_session_lock_ref _save_session_binding _session_file_lock _validate_cwd "
        "_validate_session_binding"
    )),
    (jobs, (
        "FINISHED_JOB_TTL_SECONDS ISSUED_TASK_CURSORS JOBS JOBS_LOCK JOB_CREATED_SEQ "
        "JOB_SEMAPHORE MAX_CONCURRENT_JOBS MAX_QUEUED_JOBS MAX_RETAINED_FINISHED_JOBS "
        "MAX_RETAINED_MCP_TASKS MCP_TASK_PAGE_SIZE REQUEST_ID_TO_JOB SHUTDOWN_EVENT "
        "_TERMINAL_JOB_STATUSES _cancel_job _cancel_job_unlocked _cancelled_result "
        "_finish_job_unlocked _get_mcp_task_unlocked _list_mcp_tasks "
        "_prune_finished_jobs_unlocked _publish_job_completion _serialize_job "
        "_serialize_mcp_task _take_mcp_task_notification_unlocked _task_expired tool_job_cancel "
        "tool_job_status"
    )),
    (arguments, (
        "_as_bool _as_float _as_int"
    )),
    (codex, (
        "APP_SERVER MAX_IMAGES_PER_CALL VALID_REASONING_EFFORTS _AppServerClient "
        "_DISCOVERED_EFFORTS _LAST_MODELS_CACHE _MODEL_CACHE_LOCK "
        "_build_session_fallback_quota _classify_windows _codex_home _compute_recommendation "
        "_default_model _fallback_session_rate_limits _format_window _has_nonzero_usage "
        "_launch_background_job _load_models_cache _maybe_inject_npm_env _normalize_model_entry "
        "_parse_timestamp_epoch _pick_effort _resolve_codex_argv _resolve_codex_command "
        "_safe_mtime _select_routing_models _summarize_activity_item _surplus_ratio "
        "_validate_cli_token _validate_codex_reasoning_effort _validate_images _validate_profile "
        "tool_exec tool_list_models tool_quota_status tool_review"
    )),
    (mcp_stdio, (
        "CANCEL_EVENTS CANCEL_LOCK INITIALIZED_SESSION MCP_TASKS_PROTOCOL_VERSION "
        "NEGOTIATED_PROTOCOL_VERSION PROTOCOL_VERSION REQUEST_FUTURES SEND_LOCK SERVER_INFO "
        "SUPPORTED_PROTOCOL_VERSIONS TOOLS TOOL_ALLOWED_ARGS _MAX_SERVER_ICON_BYTES "
        "_MAX_SERVER_INFO_JSON_CHARS _MCP_TASK_METHODS _MCP_TASK_TOOLS _TaskToolUnsupported "
        "_build_server_info _call_tool_result _cancel_inflight_request _clear_cancel_event "
        "_create_mcp_task _dispatch_tool _flush_task_replies _handle_mcp_task_method "
        "_handle_request _is_valid_jsonrpc_id _load_server_icons _mcp_task_result _send "
        "_send_mcp_task_status _send_raw _validate_envelope_error"
    )),
    (cli, (
        "_CliArgumentParser _build_cli_parser"
    )),
)
_EXPORTS = {name: module for module, names in _EXPORT_GROUPS for name in names.split()}


def __getattr__(name: str) -> Any:
    if name in _EXPORTS:
        return getattr(_EXPORTS[name], name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | _EXPORTS.keys())


# Keep real entry points and the two execution hooks in this namespace for
# runpy callers that replace the hooks through entry.__globals__.
def main() -> None:
    mcp_stdio.main()


def _cli_main(argv: list[str]) -> int:
    return cli._cli_main(argv)


_PUBLIC_IMPORTS = (
    "Any CLIENT_INFO Iterator Path argparse base64 collections concurrent contextmanager "
    "ctypes datetime errno glob hashlib json locale main nullcontext os platform shutil "
    "signal subprocess sys tempfile threading time timezone uuid"
).split()
__all__ = sorted(_PUBLIC_IMPORTS + [name for name in _EXPORTS if not name.startswith("_")])
_FACADE_OVERRIDES = _FacadeOverrides(globals())


if __name__ == "__main__":
    if sys.argv[1:2] == ["cli"]:
        sys.exit(_cli_main(sys.argv[2:]))
    main()
