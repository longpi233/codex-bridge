"""MCP stdio transport, request dispatch, and task publication."""

from __future__ import annotations

import base64
import concurrent.futures
import json
import sys
import threading
import time
from pathlib import Path
from typing import Any

from .. import CLIENT_INFO
from .._compat import LegacyState
from ..core import jobs
from ..core.encoding import _configure_stdio, _log_event
from ..core.jobs import (
    TaskWaiter,
    _TERMINAL_JOB_STATUSES,
    _cancel_job,
    _cancel_job_unlocked,
    _get_mcp_task_unlocked,
    _list_mcp_tasks,
    _publish_job_completion,
    _serialize_mcp_task,
    _take_mcp_task_notification_unlocked,
    job_state,
    tool_job_cancel,
    tool_job_status,
)
from ..core.sessions import VALID_SANDBOXES, _session_store
from ..providers.codex import VALID_REASONING_EFFORTS
from ..providers.registry import PROVIDERS


_MAX_SERVER_ICON_BYTES = 10_000
_MAX_SERVER_INFO_JSON_CHARS = 15_500


def _load_server_icons() -> list[dict[str, Any]]:
    icon_path = Path(__file__).resolve().parents[3] / "assets" / "logo-96.png"
    try:
        raw = icon_path.read_bytes()
    except OSError:
        return []
    if not (0 < len(raw) <= _MAX_SERVER_ICON_BYTES):
        return []
    b64 = base64.b64encode(raw).decode("ascii")
    return [{
        "src": f"data:image/png;base64,{b64}",
        "mimeType": "image/png",
        "sizes": ["96x96"],
    }]


def _build_server_info() -> dict[str, Any]:
    info: dict[str, Any] = {
        "name": CLIENT_INFO["name"],
        "title": "Codex GPT Bridge",
        "version": CLIENT_INFO["version"],
    }
    icons = _load_server_icons()
    if icons:
        candidate = {**info, "icons": icons}
        if len(json.dumps(candidate, separators=(",", ":"))) < _MAX_SERVER_INFO_JSON_CHARS:
            return candidate
    return info


SERVER_INFO = _build_server_info()
PROTOCOL_VERSION = "2024-11-05"
MCP_TASKS_PROTOCOL_VERSION = "2025-11-25"
SUPPORTED_PROTOCOL_VERSIONS = (
    "2024-11-05",
    "2025-03-26",
    "2025-06-18",
    MCP_TASKS_PROTOCOL_VERSION,
)


_MCP_TASK_TOOLS = frozenset(("codex_exec", "codex_review"))
_MCP_TASK_METHODS = frozenset(("tasks/get", "tasks/result", "tasks/list", "tasks/cancel"))
_PROVIDER_TOOL_METHODS = {
    "codex_quota_status": "quota_status",
    "codex_list_models": "list_models",
    "codex_exec": "run_exec",
    "codex_review": "run_review",
}
_PROVIDER_ARGUMENT = {
    "type": "string",
    "description": "Provider ID (default 'codex'). Call codex_list_providers to see registered providers.",
}

SEND_LOCK = threading.Lock()
CANCEL_LOCK = threading.Lock()
CANCEL_EVENTS: dict[Any, threading.Event] = {}
REQUEST_FUTURES: dict[Any, concurrent.futures.Future[Any]] = {}
NEGOTIATED_PROTOCOL_VERSION: str = PROTOCOL_VERSION
INITIALIZED_SESSION = False
protocol_state = LegacyState(globals())


def _send_mcp_task_status(task: dict[str, Any] | None) -> None:
    if (
        task is None
        or protocol_state.NEGOTIATED_PROTOCOL_VERSION != MCP_TASKS_PROTOCOL_VERSION
        or job_state.SHUTDOWN_EVENT.is_set()
    ):
        return
    try:
        protocol_state._send({"jsonrpc": "2.0", "method": "notifications/tasks/status", "params": task})
    except (OSError, ValueError):
        pass  # The MCP peer may have closed stdout during shutdown.


TOOLS: list[dict[str, Any]] = [
    {
        "name": "codex_list_providers",
        "description": "List local CLI providers, availability, and capabilities.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "codex_quota_status",
        "description": (
            "Query live quota for a CLI provider when supported. Codex returns rate-limit "
            "windows, reset times, and a model-routing recommendation."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"provider": _PROVIDER_ARGUMENT},
            "additionalProperties": False,
        },
    },
    {
        "name": "codex_list_models",
        "description": (
            "List available models for a CLI provider when supported."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "provider": _PROVIDER_ARGUMENT,
                "include_hidden": {
                    "type": "boolean",
                    "description": "Include hidden/internal models (default false).",
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "codex_exec",
        "description": (
            "Run a non-interactive prompt via a local CLI provider. Use `background: true` for tasks "
            "that may exceed 2-3 minutes, then poll with `codex_job_status`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "provider": _PROVIDER_ARGUMENT,
                "prompt": {
                    "type": "string",
                    "description": "Task or verification prompt.",
                },
                "model": {
                    "type": "string",
                    "description": (
                        "Optional provider model ID. Codex honors CODEX_DEFAULT_MODEL when omitted "
                        "and a profile is not supplied."
                    ),
                },
                "profile": {
                    "type": "string",
                    "description": "Optional Codex config profile (-p / --profile) from $CODEX_HOME.",
                },
                "reasoning_effort": {
                    "type": "string",
                    "description": (
                        "Reasoning effort override for this run (e.g., low, medium, high, xhigh, max, "
                        "ultra, persistent; see codex_list_models for each model's supportedReasoningEfforts)."
                    ),
                },
                "images": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional local image file paths (-i / --image) to attach to the prompt.",
                },
                "cwd": {
                    "type": "string",
                    "description": (
                        "Working directory. Recommended for file inspection "
                        "(omitting inherits the server cwd) and required for writable sandboxes."
                    ),
                },
                "sandbox": {
                    "type": "string",
                    "enum": list(VALID_SANDBOXES),
                    "description": "Requested sandbox (default read-only or the session binding). Enforcement varies by provider.",
                },
                "session_id": {
                    "type": "string",
                    "description": (
                        "Session ID from a previous resumable codex_exec call with the same provider."
                    ),
                },
                "ephemeral": {
                    "type": "boolean",
                    "description": (
                        "Disable session persistence on Codex and Claude Code. Defaults to true for new "
                        "synchronous MCP runs and false for resumptions and background jobs."
                    ),
                },
                "skip_git_repo_check": {
                    "type": "boolean",
                    "description": "Allow running Codex outside a Git repository (default: true).",
                },
                "timeout_seconds": {
                    "type": "integer",
                    "description": (
                        "Backend execution timeout in seconds (180-3600 for low/medium, 300-3600 for high+, "
                        "or 0 for no hard wall-clock limit; omit for defaults: 900s for low/medium, 1800s for "
                        "high/xhigh/max/ultra/persistent). Do not pass small values like 30-120s."
                    ),
                },
                "background": {
                    "type": "boolean",
                    "description": (
                        "Run asynchronously in the background and return a jobId immediately "
                        "(default: false). Recommended for heavy or parallel analyses."
                    ),
                },
                "request_id": {
                    "type": "string",
                    "description": "Optional idempotency key for background jobs; duplicate calls return the same jobId.",
                },
            },
            "required": ["prompt"],
            "additionalProperties": False,
        },
    },
    {
        "name": "codex_review",
        "description": (
            "Run a read-only code review on a git repository (`--uncommitted`, `--base`, "
            "`--commit`, or custom `focus`). Use `background: true` for large diffs."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "provider": _PROVIDER_ARGUMENT,
                "cwd": {
                    "type": "string",
                    "description": "Absolute path to the git repository root.",
                },
                "model": {
                    "type": "string",
                    "description": (
                        "Optional provider model ID. Codex can use a profile or CODEX_DEFAULT_MODEL."
                    ),
                },
                "profile": {
                    "type": "string",
                    "description": "Optional Codex config profile (-p / --profile) from $CODEX_HOME.",
                },
                "reasoning_effort": {
                    "type": "string",
                    "description": (
                        "Reasoning effort (default: 'medium' unless 'profile' is set; e.g., low, medium, "
                        "high, xhigh, max, ultra, persistent — see codex_list_models)."
                    ),
                },
                "uncommitted": {
                    "type": "boolean",
                    "description": "Review staged, unstaged, and untracked changes (default: true when base/commit omitted).",
                },
                "base": {
                    "type": "string",
                    "description": "Optional base git branch to diff against instead of uncommitted.",
                },
                "commit": {
                    "type": "string",
                    "description": "Optional commit SHA/ref to review instead of uncommitted/base.",
                },
                "focus": {
                    "type": "string",
                    "description": "Optional custom review instructions or focus areas.",
                },
                "timeout_seconds": {
                    "type": "integer",
                    "description": (
                        "Backend execution timeout in seconds (180-3600 for low/medium, 300-3600 for high+, "
                        "or 0 for no hard wall-clock limit; omit for defaults: 900s for low/medium, 1800s for "
                        "high/xhigh/max/ultra/persistent). Do not pass small values like 30-120s."
                    ),
                },
                "background": {
                    "type": "boolean",
                    "description": "Run asynchronously in the background and return a jobId immediately (default: false).",
                },
                "request_id": {
                    "type": "string",
                    "description": "Optional idempotency key for background jobs.",
                },
            },
            "required": ["cwd"],
            "additionalProperties": False,
        },
    },
    {
        "name": "codex_job_status",
        "description": (
            "Check progress or collect results of background jobs started with "
            "`background: true`. Pass `job_id` for a single job, or omit `job_id` (with "
            "`include_results: true`) to wait on and inspect all active jobs in one call, plus `activeSessions`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "Specific jobId to inspect (omit to wait on and list all background jobs).",
                },
                "wait_seconds": {
                    "type": "number",
                    "description": (
                        "Seconds (0-120) to wait for completion before returning early if done. "
                        "Keep below your MCP host's call timeout (~20s on 30s hosts, 30-45s on "
                        "60s hosts, or 90-120s on 180s+ hosts for heavy runs)."
                    ),
                },
                "include_results": {
                    "type": "boolean",
                    "description": "When listing all jobs without job_id, include full results (default: false).",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "codex_job_cancel",
        "description": (
            "Cancel a running or queued background job by job_id (or all active background jobs "
            "with all: true, optionally filtered by provider) and terminate its process tree."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "The jobId to cancel (omit when using all: true).",
                },
                "all": {
                    "type": "boolean",
                    "description": "Cancel all queued/starting/running background jobs in one call.",
                },
                "provider": {
                    "type": "string",
                    "description": "Optional provider ID filter when all is true.",
                },
            },
            "additionalProperties": False,
        },
    },
]


TOOL_ALLOWED_ARGS: dict[str, frozenset[str]] = {
    t["name"]: frozenset(t["inputSchema"].get("properties", {}).keys())
    for t in TOOLS
}


def _send_raw(payload: Any) -> None:
    line = json.dumps(payload, ensure_ascii=False) + "\n"
    with protocol_state.SEND_LOCK:
        sys.stdout.write(line)
        sys.stdout.flush()


def _send(obj: dict[str, Any]) -> None:
    _send_raw(obj)


def _dispatch_tool(
    name: str, args: dict[str, Any], cancel_event: threading.Event, *, task_ttl_ms: int | None = None,
) -> tuple[dict[str, Any], bool]:
    allowed = TOOL_ALLOWED_ARGS.get(name)
    if allowed is None:
        raise KeyError(f"Unknown tool: {name}")
    unknown = sorted(set(args) - allowed)
    if unknown:
        raise ValueError(f"Unknown argument(s) for '{name}': {', '.join(unknown)}")
    if name == "codex_list_providers":
        return PROVIDERS.describe(), False
    if name == "codex_job_status":
        return tool_job_status(args, cancel_event=cancel_event, session_store=_session_store()), False
    if name == "codex_job_cancel":
        return tool_job_cancel(args), False
    method = _PROVIDER_TOOL_METHODS[name]
    provider = PROVIDERS.get(args.get("provider", "codex"))
    tool_args = {key: value for key, value in args.items() if key != "provider"}
    tool = getattr(provider, method)
    if method in ("quota_status", "list_models"):
        return tool(tool_args), False
    options: dict[str, Any] = {"cancel_event": cancel_event}
    if method == "run_exec":
        options["session_store"] = _session_store()
    if task_ttl_ms is not None:
        return tool(tool_args, task_ttl_ms=task_ttl_ms, **options), False
    res = tool(tool_args, **options)
    is_err = (not tool_args.get("background")) and (
        res.get("timedOut") or res.get("cancelled") or res.get("exitCode", 0) != 0
    )
    return res, bool(is_err)


def _call_tool_result(data: dict[str, Any], is_error: bool) -> dict[str, Any]:
    return {
        "isError": is_error,
        "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}],
    }


class _TaskToolUnsupported(Exception):
    pass


def _create_mcp_task(params: dict[str, Any], cancel_event: threading.Event) -> dict[str, Any] | None:
    if protocol_state.NEGOTIATED_PROTOCOL_VERSION != MCP_TASKS_PROTOCOL_VERSION:
        raise ValueError("Task-augmented tool calls require protocolVersion 2025-11-25.")
    task = params["task"]
    if not isinstance(task, dict):
        raise ValueError("'task' must be an object.")
    ttl = task.get("ttl", int(job_state.FINISHED_JOB_TTL_SECONDS * 1000))
    if isinstance(ttl, float) and ttl.is_integer():
        ttl = int(ttl)
    if not isinstance(ttl, int) or isinstance(ttl, bool) or ttl <= 0:
        raise ValueError("'task.ttl' must be a positive integer in milliseconds.")
    ttl = min(3_600_000, max(60_000, ttl))
    name = params.get("name")
    if not isinstance(name, str):
        raise ValueError("Tool name must be a string.")
    if name not in _MCP_TASK_TOOLS:
        raise _TaskToolUnsupported(f"Tool '{name}' does not support task-augmented calls.")
    args = params.get("arguments", {})
    if not isinstance(args, dict):
        raise ValueError("'arguments' must be an object.")
    result, _ = _dispatch_tool(name, args, cancel_event, task_ttl_ms=ttl)
    # If the request was cancelled before enqueue there is no task to acknowledge.
    return result if "task" in result else None


def _handle_mcp_task_method(method: str, params: dict[str, Any]) -> dict[str, Any]:
    if method == "tasks/list":
        return _list_mcp_tasks(params)
    task_id = params.get("taskId")
    if method == "tasks/cancel":
        return _cancel_job(task_id, mcp_task=True)
    with job_state.JOBS_LOCK:
        return _serialize_mcp_task(_get_mcp_task_unlocked(task_id))


def _mcp_task_result(job: dict[str, Any]) -> dict[str, Any]:
    data = job["result"]
    if data is None:
        data = {"error": {
            "code": job.get("errorType", "RuntimeError"),
            "message": job["error"] or f"{job.get('providerName', 'Codex')} job returned no result.",
        }}
    result = _call_tool_result(data, job["status"] != "completed")
    result["_meta"] = {"io.modelcontextprotocol/related-task": {"taskId": job["jobId"]}}
    return result


def _clear_cancel_event(msg_id: Any, cancel_event: threading.Event) -> None:
    with protocol_state.CANCEL_LOCK:
        if protocol_state.CANCEL_EVENTS.get(msg_id) is cancel_event:
            protocol_state.CANCEL_EVENTS.pop(msg_id, None)
            protocol_state.REQUEST_FUTURES.pop(msg_id, None)


def _flush_task_replies(job: dict[str, Any]) -> None:
    replies = jobs._take_task_replies(job)
    if replies is not None:
        _emit_task_replies(job, *replies)


def _emit_task_replies(
    job: dict[str, Any], notification: dict[str, Any] | None, waiters: list[TaskWaiter],
) -> None:
    protocol_state._send_mcp_task_status(notification)
    if not waiters:
        return
    result = _mcp_task_result(job)
    for msg_id, emit, cancel_event in waiters:
        try:
            if not cancel_event.is_set():
                emit({"jsonrpc": "2.0", "id": msg_id, "result": result})
        except (OSError, ValueError):
            pass  # The peer may have closed its output stream.
        finally:
            _clear_cancel_event(msg_id, cancel_event)


jobs.task_reply_listener = _emit_task_replies


def _handle_request(
    msg: dict[str, Any],
    cancel_event: threading.Event,
    send_fn: Any = None,
) -> None:
    global NEGOTIATED_PROTOCOL_VERSION, INITIALIZED_SESSION
    emit = send_fn or protocol_state._send
    method = msg.get("method")
    has_id = "id" in msg
    msg_id = msg.get("id")
    params = msg.get("params")
    deferred = False
    try:
        if method == "initialize" and protocol_state.INITIALIZED_SESSION:
            if has_id:
                emit({"jsonrpc": "2.0", "id": msg_id, "error": {
                    "code": -32600, "message": "Connection is already initialized.",
                }})
            return
        if params is None:
            params = {}
        if not isinstance(params, dict):
            if has_id:
                emit({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32602, "message": "params must be an object"}})
            return
        if method == "initialize":
            req_ver = params.get("protocolVersion")
            negotiated_ver = (
                req_ver
                if isinstance(req_ver, str) and req_ver in SUPPORTED_PROTOCOL_VERSIONS
                else PROTOCOL_VERSION
            )
            if has_id:
                capabilities: dict[str, Any] = {"tools": {}}
                if negotiated_ver == MCP_TASKS_PROTOCOL_VERSION:
                    capabilities["tasks"] = {"list": {}, "cancel": {}, "requests": {"tools": {"call": {}}}}
                emit({
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "protocolVersion": negotiated_ver,
                        "capabilities": capabilities,
                        "serverInfo": SERVER_INFO,
                    },
                })
                NEGOTIATED_PROTOCOL_VERSION = negotiated_ver
                INITIALIZED_SESSION = True
            return

        if method == "ping":
            if has_id:
                emit({"jsonrpc": "2.0", "id": msg_id, "result": {}})
            return

        if method == "tools/list":
            if has_id:
                tools = TOOLS
                if protocol_state.NEGOTIATED_PROTOCOL_VERSION == MCP_TASKS_PROTOCOL_VERSION:
                    tools = [
                        {**tool, "execution": {"taskSupport": "optional"}}
                        if tool["name"] in _MCP_TASK_TOOLS else tool.copy()
                        for tool in TOOLS
                    ]
                emit({"jsonrpc": "2.0", "id": msg_id, "result": {"tools": tools}})
            return

        if method == "resources/list":
            if has_id:
                emit({"jsonrpc": "2.0", "id": msg_id, "result": {"resources": []}})
            return

        if method == "resources/templates/list":
            if has_id:
                emit({"jsonrpc": "2.0", "id": msg_id, "result": {"resourceTemplates": []}})
            return

        if method == "prompts/list":
            if has_id:
                emit({"jsonrpc": "2.0", "id": msg_id, "result": {"prompts": []}})
            return

        creates_task = method == "tools/call" and "task" in params
        if creates_task or (method in _MCP_TASK_METHODS and protocol_state.NEGOTIATED_PROTOCOL_VERSION == MCP_TASKS_PROTOCOL_VERSION):
            if not has_id:
                return
            try:
                if creates_task:
                    result = _create_mcp_task(params, cancel_event)
                elif method == "tasks/result":
                    with job_state.JOBS_LOCK:
                        job = _get_mcp_task_unlocked(params.get("taskId"))
                        if cancel_event.is_set():
                            return
                        if not job["doneEvent"].is_set() and job["status"] not in _TERMINAL_JOB_STATUSES:
                            job["resultWaiters"].append((msg_id, emit, cancel_event))
                            deferred = True
                            return
                    result = _mcp_task_result(job)
                else:
                    result = _handle_mcp_task_method(method, params)
            except _TaskToolUnsupported as exc:
                emit({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": str(exc)}})
            except ValueError as exc:
                emit({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32602, "message": str(exc)}})
            except Exception as exc:
                emit({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32603, "message": str(exc)}})
            else:
                if result is None or (method == "tasks/result" and cancel_event.is_set()):
                    return
                try:
                    emit({"jsonrpc": "2.0", "id": msg_id, "result": result})
                except OSError:
                    if not creates_task:
                        raise
                    with job_state.JOBS_LOCK:
                        job = job_state.JOBS.get(result["task"]["taskId"])
                        if job is not None and not job["taskAnnounced"]:
                            job["taskUnpublished"] = True
                else:
                    if not creates_task:
                        return
                    with job_state.JOBS_LOCK:
                        job = job_state.JOBS.get(result["task"]["taskId"])
                        notification = None
                        if job is not None:
                            job.pop("taskUnpublished", None)
                            job["taskAnnounced"] = True
                            notification = _take_mcp_task_notification_unlocked(job)
                    protocol_state._send_mcp_task_status(notification)
            return

        if method == "tools/call":
            if not has_id:
                return
            name = params.get("name")
            if "arguments" not in params:
                args: Any = {}
            else:
                args = params.get("arguments")
            if not isinstance(name, str):
                emit({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32602, "message": "Tool name must be a string"}})
                return
            if not isinstance(args, dict):
                emit({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32602, "message": "'arguments' must be an object"}})
                return
            t0 = time.monotonic()
            try:
                data, is_err = _dispatch_tool(name, args, cancel_event)
                _log_event(
                    "tool_call",
                    tool=name,
                    durationMs=round((time.monotonic() - t0) * 1000, 1),
                    isError=is_err,
                )
                emit({
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": _call_tool_result(data, is_err),
                })
            except KeyError:
                _log_event(
                    "tool_call",
                    tool=name,
                    durationMs=round((time.monotonic() - t0) * 1000, 1),
                    isError=True,
                    errorType="UnknownTool",
                )
                emit({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": f"Unknown tool: {name}"}})
            except Exception as exc:
                _log_event(
                    "tool_call",
                    tool=name,
                    durationMs=round((time.monotonic() - t0) * 1000, 1),
                    isError=True,
                    errorType=type(exc).__name__,
                )
                err_payload = {"error": {"code": type(exc).__name__, "message": str(exc)}}
                emit({
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": _call_tool_result(err_payload, True),
                })
            return

        if has_id:
            emit({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": f"Method not found: {method}"}})
    finally:
        if has_id and not deferred:
            _clear_cancel_event(msg_id, cancel_event)


def _is_valid_jsonrpc_id(val: Any) -> bool:
    """Return True if val is a valid hashable JSON-RPC 2.0 request id (str or non-bool int)."""
    return isinstance(val, (str, int)) and not isinstance(val, bool)


def _validate_envelope_error(msg: Any) -> dict[str, Any] | None:
    """Return a JSON-RPC 2.0 error response if msg is not a valid request/notification envelope."""
    if not isinstance(msg, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request: expected JSON object"}}
    has_id = "id" in msg
    msg_id = msg.get("id")
    if has_id and not _is_valid_jsonrpc_id(msg_id):
        return {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "Invalid Request: 'id' must be a string or integer"},
        }
    reply_id = msg_id if has_id else None
    if msg.get("jsonrpc") != "2.0":
        return {
            "jsonrpc": "2.0",
            "id": reply_id,
            "error": {"code": -32600, "message": "Invalid Request: 'jsonrpc' must be '2.0'"},
        }
    method = msg.get("method")
    if not isinstance(method, str) or not method:
        return {
            "jsonrpc": "2.0",
            "id": reply_id,
            "error": {"code": -32600, "message": "Invalid Request: 'method' must be a non-empty string"},
        }
    return None


def _cancel_inflight_request(msg: dict[str, Any]) -> None:
    params = msg.get("params") or {}
    if isinstance(params, dict) and "requestId" in params:
        target_id = params["requestId"]
        if _is_valid_jsonrpc_id(target_id):
            with protocol_state.CANCEL_LOCK:
                ev = protocol_state.CANCEL_EVENTS.get(target_id)
                fut = protocol_state.REQUEST_FUTURES.get(target_id)
                if ev is not None:
                    ev.set()
                if fut is not None and fut.cancel():
                    if protocol_state.CANCEL_EVENTS.get(target_id) is ev:
                        protocol_state.CANCEL_EVENTS.pop(target_id, None)
                    protocol_state.REQUEST_FUTURES.pop(target_id, None)
            if ev is not None:
                with job_state.JOBS_LOCK:
                    for job in job_state.JOBS.values():
                        waiters = job.get("resultWaiters")
                        if waiters:
                            waiters[:] = [waiter for waiter in waiters if waiter[2] is not ev]
                if fut is None:
                    _clear_cancel_event(target_id, ev)


def _handle_batch(items: list[Any]) -> None:
    batch_responses: list[dict[str, Any]] = []
    for item in items:
        err_obj = _validate_envelope_error(item)
        if err_obj is not None:
            batch_responses.append(err_obj)
            continue
        has_id = "id" in item
        method = item["method"]
        if not has_id and method == "notifications/cancelled":
            _cancel_inflight_request(item)
            continue
        if not has_id and method == "notifications/initialized":
            continue
        if not has_id:
            continue
        item_id = item.get("id")
        cancel_event = threading.Event()
        with protocol_state.CANCEL_LOCK:
            protocol_state.CANCEL_EVENTS[item_id] = cancel_event
        try:
            _handle_request(item, cancel_event, send_fn=batch_responses.append)
        finally:
            _clear_cancel_event(item_id, cancel_event)
    if batch_responses:
        _send_raw(batch_responses)


def main() -> None:
    global NEGOTIATED_PROTOCOL_VERSION, INITIALIZED_SESSION
    NEGOTIATED_PROTOCOL_VERSION = PROTOCOL_VERSION
    INITIALIZED_SESSION = False
    job_state.SHUTDOWN_EVENT.clear()
    with job_state.JOBS_LOCK:
        job_state.ISSUED_TASK_CURSORS.clear()
    _configure_stdio()
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=16)
    control_executor = concurrent.futures.ThreadPoolExecutor(max_workers=4)
    try:
        for raw in sys.stdin:
            raw = raw.strip()
            if not raw:
                continue
            try:
                msg = json.loads(raw)
            except (json.JSONDecodeError, ValueError) as exc:
                protocol_state._send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}})
                continue

            if isinstance(msg, list):
                if len(msg) == 0 or protocol_state.NEGOTIATED_PROTOCOL_VERSION != "2025-03-26":
                    protocol_state._send({
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32600, "message": "Invalid Request: batch requires non-empty array under protocolVersion 2025-03-26"},
                    })
                    continue
                executor.submit(_handle_batch, msg)
                continue

            err_obj = _validate_envelope_error(msg)
            if err_obj is not None:
                protocol_state._send(err_obj)
                continue

            has_id = "id" in msg
            method = msg["method"]
            msg_id = msg.get("id")

            if not has_id and method == "notifications/cancelled":
                _cancel_inflight_request(msg)
                continue

            if not has_id and method == "notifications/initialized":
                continue

            if not has_id:
                continue

            cancel_event = threading.Event()
            with protocol_state.CANCEL_LOCK:
                protocol_state.CANCEL_EVENTS[msg_id] = cancel_event

            if method in (
                "initialize",
                "ping",
                "tools/list",
                "resources/list",
                "resources/templates/list",
                "prompts/list",
                "tasks/get",
                "tasks/result",
                "tasks/list",
            ):
                _handle_request(msg, cancel_event)
            elif method == "tasks/cancel" or (
                method == "tools/call"
                and isinstance(msg.get("params"), dict)
                and msg["params"].get("name") == "codex_job_cancel"
            ):
                fut = control_executor.submit(_handle_request, msg, cancel_event)
                with protocol_state.CANCEL_LOCK:
                    if protocol_state.CANCEL_EVENTS.get(msg_id) is cancel_event:
                        protocol_state.REQUEST_FUTURES[msg_id] = fut
            else:
                fut = executor.submit(_handle_request, msg, cancel_event)
                with protocol_state.CANCEL_LOCK:
                    if protocol_state.CANCEL_EVENTS.get(msg_id) is cancel_event:
                        protocol_state.REQUEST_FUTURES[msg_id] = fut
    finally:
        job_state.SHUTDOWN_EVENT.set()
        with protocol_state.CANCEL_LOCK:
            # Parked results have no future. They receive the terminal result during shutdown.
            for msg_id, fut in list(protocol_state.REQUEST_FUTURES.items()):
                protocol_state.CANCEL_EVENTS[msg_id].set()
                if fut.cancel():
                    protocol_state.CANCEL_EVENTS.pop(msg_id, None)
                    protocol_state.REQUEST_FUTURES.pop(msg_id, None)
        with job_state.JOBS_LOCK:
            retained_jobs = list(job_state.JOBS.values())
            for job in retained_jobs:
                if job["status"] not in _TERMINAL_JOB_STATUSES:
                    _cancel_job_unlocked(job)
        for job in retained_jobs:
            _publish_job_completion(job)

        deadline = time.monotonic() + 5.0
        for job in retained_jobs:
            job["doneEvent"].wait(timeout=max(0.0, deadline - time.monotonic()))
        for provider in PROVIDERS.list_providers():
            provider.close()
        control_executor.shutdown(wait=False)
        executor.shutdown(wait=False)
