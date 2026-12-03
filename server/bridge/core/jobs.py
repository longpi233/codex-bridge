"""Background job scheduling, cancellation, retention, and MCP Task state."""

from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .._compat import LegacyState, legacy_value
from .arguments import _as_bool, _as_float
from .encoding import _format_epoch_local, _log_event
from .git_utils import _apply_workspace_change_check, _git_fingerprint
from .sessions import (
    _acquire_session_lock_ref,
    _check_resume_binding,
    _read_session_store,
    _release_session_lock_ref,
    _resume_session,
    _session_file_lock,
    _session_key,
    _split_session_key,
    session_state,
)


MAX_CONCURRENT_JOBS = 4
MAX_QUEUED_JOBS = 20
MAX_RETAINED_FINISHED_JOBS = 50
MAX_RETAINED_MCP_TASKS = 50
FINISHED_JOB_TTL_SECONDS = 1800.0
MCP_TASK_PAGE_SIZE = 20

_TERMINAL_JOB_STATUSES = ("completed", "failed", "timed_out", "cancelled")

SHUTDOWN_EVENT = threading.Event()
JOBS_LOCK = threading.Lock()
JOBS: dict[str, dict[str, Any]] = {}
REQUEST_ID_TO_JOB: dict[str, str] = {}
JOB_CREATED_SEQ = 0
ISSUED_TASK_CURSORS: dict[str, tuple[int, float]] = {}
JOB_SEMAPHORE = threading.Semaphore(MAX_CONCURRENT_JOBS)
job_state = LegacyState(globals())

TaskWaiter = tuple[Any, Callable[[dict[str, Any]], None], threading.Event]
TaskReplyListener = Callable[[dict[str, Any], dict[str, Any] | None, list[TaskWaiter]], None]
task_reply_listener: TaskReplyListener | None = None


def _cancelled_result(timeout_seconds: int) -> dict[str, Any]:
    return {
        "exitCode": -2, "cancelled": True, "timedOut": False,
        "timeoutSeconds": timeout_seconds, "response": "",
    }


def _serialize_mcp_task(job: dict[str, Any]) -> dict[str, Any]:
    job_status = job["status"]
    state = job_status if job_status in _TERMINAL_JOB_STATUSES else "working"
    provider_name = job.get("providerName", "Codex")
    message = {
        "working": f"{provider_name} job is in progress.",
        "completed": f"{provider_name} job completed.",
        "failed": f"{provider_name} job failed.",
        "timed_out": f"{provider_name} job timed out.",
        "cancelled": f"{provider_name} job was cancelled.",
    }[state]
    if state == "failed":
        if job["error"]:
            message = job["error"]
        elif job["result"] is not None:
            message = f"{provider_name} exited with code {job['result']['exitCode']}."
    task = {
        "taskId": job["jobId"],
        "status": "failed" if state == "timed_out" else state,
        "statusMessage": message,
        "createdAt": job["createdAtIso"],
        "lastUpdatedAt": job["lastUpdatedAtIso"],
        "ttl": job["taskTtlMs"],
    }
    if state == "working":
        task["pollInterval"] = 5000
    return task


def _finish_job_unlocked(job: dict[str, Any], status: str) -> None:
    if job["status"] in _TERMINAL_JOB_STATUSES:
        return
    now = time.time()
    job["status"] = status
    job["finishedAt"] = now
    if job.get("isMcpTask"):
        job["lastUpdatedAtIso"] = datetime.fromtimestamp(now, timezone.utc).isoformat()


def _cancel_job_unlocked(job: dict[str, Any]) -> None:
    if job["status"] in _TERMINAL_JOB_STATUSES:
        return
    if event := job.get("cancelEvent"):
        event.set()
    with job["progressLock"]:
        session_id = job["sessionId"]
    job["result"] = {
        **job["meta"],
        **_cancelled_result(job["timeoutSeconds"]),
        "sessionId": session_id,
    }
    _finish_job_unlocked(job, "cancelled")


def _take_mcp_task_notification_unlocked(job: dict[str, Any]) -> dict[str, Any] | None:
    # A short job can finish before the creation response has been written.
    if (job.get("taskAnnounced") and not job.get("taskStatusNotified")
            and job["status"] in _TERMINAL_JOB_STATUSES):
        job["taskStatusNotified"] = True
        return _serialize_mcp_task(job)
    return None


def _task_expired(job: dict[str, Any], now: float) -> bool:
    return now >= job["startedAt"] + job["taskTtlMs"] / 1000.0


def _prune_finished_jobs_unlocked() -> None:
    now = time.time()
    jobs = job_state.JOBS
    request_ids = job_state.REQUEST_ID_TO_JOB
    retention_limit = job_state.MAX_RETAINED_FINISHED_JOBS
    ttl = job_state.FINISHED_JOB_TTL_SECONDS
    to_delete: list[str] = []
    finished: list[tuple[float, str]] = []
    for jid, job in jobs.items():
        if job["status"] in _TERMINAL_JOB_STATUSES and job["doneEvent"].is_set():
            if job.get("isMcpTask"):
                # Deduplicated creation replies may still be in flight after a write failure.
                if _task_expired(job, now) or (job.get("taskUnpublished") and not job.get("requestId")):
                    to_delete.append(jid)
                continue
            fin = job["finishedAt"] or now
            if now - fin > ttl:
                to_delete.append(jid)
            else:
                finished.append((fin, jid))
    if len(finished) > retention_limit:
        finished.sort()
        for _, jid in finished[: len(finished) - retention_limit]:
            to_delete.append(jid)
    for jid in to_delete:
        job = jobs.pop(jid, None)
        if job and job.get("requestId") and request_ids.get(job["requestId"]) == jid:
            request_ids.pop(job["requestId"], None)


def _launch_background_job(
    kind: str,
    run: Callable[[dict[str, Any]], dict[str, Any]],
    request_data: dict[str, Any],
    timeout_seconds: int,
    meta: dict[str, Any],
    request_id: str | None = None,
    session_id: str | None = None,
    start_fingerprint: dict[str, Any] | None = None,
    cwd: str | None = None,
    cancel_event: threading.Event | None = None,
    resume_check: tuple[str, str | None, str | None, str] | None = None,
    task_ttl_ms: int | None = None,
    *,
    provider_name: str,
    session_store: Path | None = None,
) -> dict[str, Any]:
    """Schedule a provider callback using request data for deduplication."""
    global JOB_CREATED_SEQ
    req_fingerprint = hashlib.sha256(
        json.dumps(
            {
                "kind": kind,
                **request_data,
                "timeoutSeconds": timeout_seconds,
                "meta": meta,
                **({"resumeSandbox": resume_check[2]} if session_store is not None and resume_check else {}),
                **({"taskTtlMs": task_ttl_ms} if task_ttl_ms is not None else {}),
            },
            sort_keys=True,
            default=str,
        ).encode("utf-8")
    ).hexdigest()

    session_key = _session_key(meta.get("provider", "codex"), session_id) if session_id else None
    with job_state.JOBS_LOCK:
        _prune_finished_jobs_unlocked()
        jobs = job_state.JOBS
        request_ids = job_state.REQUEST_ID_TO_JOB
        if job_state.SHUTDOWN_EVENT.is_set():
            raise RuntimeError("Server is shutting down; refusing new background job.")
        if cancel_event is not None and cancel_event.is_set():
            return {
                "status": "cancelled",
                "cancelled": True,
                "kind": kind,
                "timeoutSeconds": timeout_seconds,
                **meta,
            }
        if request_id and request_id in request_ids:
            existing_id = request_ids[request_id]
            existing = jobs.get(existing_id)
            if existing is not None and not (
                existing.get("isMcpTask") and _task_expired(existing, time.time())
            ):
                if existing.get("requestFingerprint") != req_fingerprint:
                    raise ValueError(
                        f"request_id '{request_id}' was already used for a different request "
                        f"(existing jobId: {existing_id}). Use a new request_id for a different task."
                    )
                if task_ttl_ms is not None:
                    return {"task": _serialize_mcp_task(existing)}
                return {
                    **_serialize_job(existing, include_result=(existing["status"] != "running")),
                    "deduplicated": True,
                }
        if task_ttl_ms is not None:
            now = time.time()
            task_limit = job_state.MAX_RETAINED_MCP_TASKS
            retained_tasks = sum(
                1 for job in jobs.values() if job.get("isMcpTask")
                and not _task_expired(job, now)
            )
            if retained_tasks >= task_limit:
                raise RuntimeError(f"MCP task retention limit reached ({task_limit}).")
        active_count = sum(1 for job in jobs.values() if not job["doneEvent"].is_set())
        queue_limit = job_state.MAX_QUEUED_JOBS
        if active_count >= queue_limit:
            raise RuntimeError(
                f"Too many active/queued background jobs ({active_count}/{queue_limit}). "
                "Wait for or cancel existing jobs before submitting more."
            )

        job_id = uuid.uuid4().hex
        if task_ttl_ms is None:
            job_id = job_id[:12]
        done_event = threading.Event()
        now_ts = time.time()
        JOB_CREATED_SEQ += 1
        job_record: dict[str, Any] = {
            "jobId": job_id,
            "requestId": request_id,
            "requestFingerprint": req_fingerprint,
            "kind": kind,
            "providerName": provider_name,
            "status": "queued",
            "startedAt": now_ts,
            "createdSeq": JOB_CREATED_SEQ,
            "timeoutSeconds": timeout_seconds,
            "lastActivityAt": now_ts,
            "finishedAt": None,
            "meta": meta,
            "sessionId": session_id,
            "agentMessagesCount": 0,
            "toolCallsCount": 0,
            "lastMessagePreview": None,
            "result": None,
            "error": None,
            "doneEvent": done_event,
            "cancelEvent": threading.Event(),
            "runningEvent": threading.Event(),
            "progressLock": threading.Lock(),
        }
        task_result = None
        if task_ttl_ms is not None:
            created_at = datetime.fromtimestamp(now_ts, timezone.utc).isoformat()
            job_record.update(
                isMcpTask=True, taskTtlMs=task_ttl_ms, createdAtIso=created_at,
                lastUpdatedAtIso=created_at, taskAnnounced=False,
                resultWaiters=[],
            )
            task_result = {"task": _serialize_mcp_task(job_record)}
        jobs[job_id] = job_record
        if request_id:
            request_ids[request_id] = job_id
        _log_event("job_queued", jobId=job_id, kind=kind, sessionId=session_id)

        # Pin before releasing the admission lock so pruning cannot evict a queued session.
        pinned_lock = _acquire_session_lock_ref(session_key) if session_key else None

    def _worker() -> None:
        acquired = False
        try:
            with _resume_session(
                session_key, session_store, job_record["cancelEvent"], pinned_lock=pinned_lock,
            ) as locked:
                if not locked or job_record["cancelEvent"].is_set():
                    with job_state.JOBS_LOCK:
                        _cancel_job_unlocked(job_record)
                    return

                while not job_state.JOB_SEMAPHORE.acquire(timeout=0.5):
                    with job_state.JOBS_LOCK:
                        if job_record["status"] in ("cancelling", "cancelled") or job_record["cancelEvent"].is_set():
                            _cancel_job_unlocked(job_record)
                            return
                acquired = True
                with job_state.JOBS_LOCK:
                    if job_record["status"] in ("cancelling", "cancelled") or job_record["cancelEvent"].is_set():
                        _cancel_job_unlocked(job_record)
                        return
                    job_record["status"] = "starting"

                if session_store is None and session_key is not None and resume_check is not None:
                    _, requested_cwd, requested_sandbox, built_sandbox = resume_check
                    _check_resume_binding(
                        session_key, requested_cwd, requested_sandbox, meta.get("cwd"), built_sandbox,
                    )
                res = run(job_record)

            res = {**meta, **res}
            if kind == "review":
                _apply_workspace_change_check(
                    res,
                    start_fingerprint,
                    cwd,
                    fingerprint_fn=legacy_value("_git_fingerprint", _git_fingerprint),
                    background=True,
                )

            with job_state.JOBS_LOCK:
                if job_record["status"] in _TERMINAL_JOB_STATUSES:
                    return
                if job_record["status"] == "cancelling" or res.get("cancelled"):
                    status = "cancelled"
                    res.update(exitCode=-2, cancelled=True, timedOut=False)
                elif res.get("timedOut"):
                    status = "timed_out"
                elif res.get("exitCode", 0) != 0:
                    status = "failed"
                else:
                    status = "completed"
                job_record["meta"] = {key: res[key] for key in meta}
                job_record["result"] = res
                _finish_job_unlocked(job_record, status)
        except Exception as exc:
            with job_state.JOBS_LOCK:
                if job_record["status"] not in _TERMINAL_JOB_STATUSES:
                    if job_record["status"] == "cancelling":
                        _cancel_job_unlocked(job_record)
                    else:
                        job_record["error"] = str(exc)
                        job_record["errorType"] = type(exc).__name__
                        _finish_job_unlocked(job_record, "failed")
        finally:
            if session_key and pinned_lock is not None:
                _release_session_lock_ref(session_key)
            if acquired:
                job_state.JOB_SEMAPHORE.release()
            _publish_job_completion(job_record, worker_done=True)

    try:
        threading.Thread(target=_worker, daemon=True).start()
    except Exception as exc:
        if session_key and pinned_lock is not None:
            _release_session_lock_ref(session_key)
        with job_state.JOBS_LOCK:
            if job_record["status"] not in _TERMINAL_JOB_STATUSES:
                job_record["error"] = str(exc)
                job_record["errorType"] = type(exc).__name__
                _finish_job_unlocked(job_record, "failed")
            task_result = {"task": _serialize_mcp_task(job_record)} if task_result is not None else None
        _publish_job_completion(job_record, worker_done=True)
        if task_result is None:
            with job_state.JOBS_LOCK:
                return _serialize_job(job_record)
    if task_result is not None:
        return task_result
    return {
        "jobId": job_id,
        "requestId": request_id,
        "status": "queued",
        "kind": kind,
        "timeoutSeconds": timeout_seconds,
        **meta,
        "note": (
            "Job queued/started in background. Poll codex_job_status(job_id=..., "
            "wait_seconds=20 on 30s hosts, 30-45 on 60s hosts, or 90-120 on 180s+ hosts) "
            "or omit job_id with include_results=true to monitor multiple jobs."
        ),
    }


def _serialize_job(job: dict[str, Any], include_result: bool = True) -> dict[str, Any]:
    now = time.time()
    end = job["finishedAt"] or now
    status = job["status"]
    if status == "starting" and job["runningEvent"].is_set():
        status = "running"
    with job["progressLock"]:
        session_id = job["sessionId"]
        message_count = job["agentMessagesCount"]
        tool_count = job.get("toolCallsCount", 0)
        last_activity = job.get("lastActivityAt") or job["startedAt"]
        preview = job["lastMessagePreview"]
    out: dict[str, Any] = {
        "jobId": job["jobId"],
        "kind": job["kind"],
        "status": status,
        "elapsedSeconds": round(end - job["startedAt"], 1),
        "sessionId": session_id,
        "agentMessagesCount": message_count,
        "toolCallsCount": tool_count,
        **job["meta"],
    }
    if job.get("requestId"):
        out["requestId"] = job["requestId"]
    if status in ("queued", "starting", "running", "cancelling"):
        out["idleSeconds"] = round(max(0.0, now - last_activity), 1)
        if preview:
            out["lastMessagePreview"] = preview
    if job["status"] in ("failed", "timed_out"):
        out["failed"] = True
    if job["error"]:
        out["error"] = job["error"]
    if include_result and job["result"] is not None:
        out["result"] = job["result"]
    return out


def tool_job_status(
    args: dict[str, Any], cancel_event: threading.Event | None = None, *, session_store: Path | None = None,
) -> dict[str, Any]:
    """Check status or wait for background Codex job(s)."""
    if not isinstance(args, dict):
        raise ValueError("Arguments must be an object.")
    job_id = args.get("job_id")
    wait_seconds = _as_float(args.get("wait_seconds"), 0.0, "wait_seconds", 0.0, 120.0)
    include_results = _as_bool(args.get("include_results"), False, "include_results")

    if job_id is not None:
        if not isinstance(job_id, str) or not job_id.strip():
            raise ValueError("'job_id' must be a non-empty string.")
        with job_state.JOBS_LOCK:
            job = job_state.JOBS.get(job_id.strip())
        if not job:
            raise ValueError(f"Unknown job_id: {job_id}")
        deadline = time.monotonic() + wait_seconds
        while wait_seconds > 0 and not job["doneEvent"].is_set():
            if cancel_event is not None and cancel_event.is_set():
                break
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            job["doneEvent"].wait(timeout=min(0.5, rem))
        with job_state.JOBS_LOCK:
            return _serialize_job(job, include_result=True)

    deadline = time.monotonic() + wait_seconds
    while wait_seconds > 0:
        if cancel_event is not None and cancel_event.is_set():
            break
        with job_state.JOBS_LOCK:
            active = [j for j in job_state.JOBS.values() if not j["doneEvent"].is_set()]
        if not active:
            break
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        active[0]["doneEvent"].wait(timeout=min(0.5, rem))

    with job_state.JOBS_LOCK:
        _prune_finished_jobs_unlocked()
        all_jobs = list(job_state.JOBS.values())
        jobs_list = [_serialize_job(j, include_result=include_results) for j in all_jobs]
        active_writable = [
            {
                "jobId": j["jobId"],
                "provider": j["meta"].get("provider", "codex"),
                "sandbox": j["meta"].get("requestedSandbox"),
                "cwd": j["meta"].get("cwd"),
                "status": j["status"],
            }
            for j in all_jobs
            if j["status"] not in _TERMINAL_JOB_STATUSES
            and j["meta"].get("requestedSandbox") in ("workspace-write", "danger-full-access")
        ]
    if session_store is None:
        with session_state.SESSIONS_LOCK:
            bindings = session_state.SESSION_BINDINGS.copy()
    else:
        bindings = {}
        if (session_store / "sessions.json").exists():
            with _session_file_lock(session_store / "sessions.lock", cancel_event) as locked:
                if locked:
                    bindings = _read_session_store(session_store)
    if bindings:
        sessions_list = [
            {
                "sessionId": session_id,
                "provider": provider,
                "cwd": info.get("cwd"),
                "sandbox": info.get("sandbox"),
                "model": info.get("model"),
                **(
                    {"lastUsedAt": formatted_ts}
                    if (formatted_ts := _format_epoch_local(info.get("lastUsedAt"))) is not None
                    else {}
                ),
            }
            for sid, info in sorted(
                bindings.items(),
                key=lambda kv: kv[1].get("lastUsedAt", 0.0),
                reverse=True,
            )[:session_state.MAX_RETAINED_SESSIONS]
            for provider, session_id in [_split_session_key(sid)]
        ]
    else:
        sessions_list = []
    out: dict[str, Any] = {"totalJobs": len(jobs_list), "jobs": jobs_list, "activeSessions": sessions_list}
    if active_writable:
        out["activeWritableJobs"] = active_writable
        out["warning"] = (
            f"{len(active_writable)} writable background job(s) are still active; "
            "avoid editing those working directories concurrently or cancel them with codex_job_cancel."
        )
    return out


def _get_mcp_task_unlocked(task_id: Any) -> dict[str, Any]:
    if not isinstance(task_id, str) or not task_id.strip():
        raise ValueError("'taskId' must be a non-empty string.")
    _prune_finished_jobs_unlocked()
    job = job_state.JOBS.get(task_id)
    if not job or not job.get("isMcpTask") or _task_expired(job, time.time()):
        raise ValueError(f"Unknown taskId: {task_id}")
    return job


def _cancel_job(job_id: str, *, mcp_task: bool = False) -> dict[str, Any]:
    with job_state.JOBS_LOCK:
        job = _get_mcp_task_unlocked(job_id) if mcp_task else job_state.JOBS.get(job_id.strip())
        if not job:
            raise ValueError(f"Unknown job_id: {job_id}")
        if not mcp_task and job["doneEvent"].is_set():
            return _serialize_job(job, include_result=True)
        status = job["status"]
        if status in _TERMINAL_JOB_STATUSES:
            if mcp_task:
                raise ValueError(f"Cannot cancel task in terminal status '{_serialize_mcp_task(job)['status']}'.")
        elif not job.get("isMcpTask") and status != "queued":
            job["status"] = "cancelling"
            if event := job.get("cancelEvent"):
                event.set()
        else:
            # The worker owns process teardown, including reaping the POSIX group leader.
            _cancel_job_unlocked(job)
    _publish_job_completion(job)
    if not mcp_task:
        job["doneEvent"].wait(timeout=5.0)
    with job_state.JOBS_LOCK:
        if mcp_task:
            return _serialize_mcp_task(job)
        return _serialize_job(job, include_result=True)


def _cancel_all_jobs(*, provider: str | None = None) -> dict[str, Any]:
    targets: list[dict[str, Any]] = []
    with job_state.JOBS_LOCK:
        for job in job_state.JOBS.values():
            if job["status"] in _TERMINAL_JOB_STATUSES:
                continue
            if provider is not None and job["meta"].get("provider", "codex") != provider:
                continue
            targets.append(job)
            if not job.get("isMcpTask") and job["status"] != "queued":
                job["status"] = "cancelling"
                if event := job.get("cancelEvent"):
                    event.set()
            else:
                _cancel_job_unlocked(job)
    for job in targets:
        _publish_job_completion(job)
    deadline = time.monotonic() + 5.0
    for job in targets:
        rem = max(0.0, deadline - time.monotonic())
        if rem > 0:
            job["doneEvent"].wait(timeout=rem)
    with job_state.JOBS_LOCK:
        serialized = [_serialize_job(job, include_result=True) for job in targets]
    out: dict[str, Any] = {
        "cancelledCount": len(serialized),
        "cancelledJobIds": [job["jobId"] for job in targets],
        "jobs": serialized,
    }
    if provider is not None:
        out["provider"] = provider
    return out


def tool_job_cancel(args: dict[str, Any]) -> dict[str, Any]:
    """Cancel one background job by job_id, or all active background jobs with all=true."""
    if not isinstance(args, dict):
        raise ValueError("Arguments must be an object.")
    cancel_all = _as_bool(args.get("all"), False, "all")
    job_id = args.get("job_id")
    provider_arg = args.get("provider")
    provider: str | None = None
    if provider_arg is not None:
        if not isinstance(provider_arg, str) or not provider_arg.strip():
            raise ValueError("'provider' must be a non-empty string.")
        provider = provider_arg.strip()

    if cancel_all:
        if job_id is not None:
            raise ValueError("Cannot combine 'all: true' with 'job_id'.")
        return _cancel_all_jobs(provider=provider)
    if provider is not None:
        raise ValueError("'provider' filter requires 'all: true'.")
    if not isinstance(job_id, str) or not job_id.strip():
        raise ValueError("Specify 'job_id' or set 'all: true' to cancel active background jobs.")
    return _cancel_job(job_id)


def _list_mcp_tasks(params: dict[str, Any]) -> dict[str, Any]:
    with job_state.JOBS_LOCK:
        _prune_finished_jobs_unlocked()
        now = time.time()
        cursors = job_state.ISSUED_TASK_CURSORS
        page_size = job_state.MCP_TASK_PAGE_SIZE
        for token, (_, expires) in list(cursors.items()):
            if expires <= now:
                del cursors[token]
        anchor = JOB_CREATED_SEQ + 1
        if "cursor" in params:
            cursor = params["cursor"]
            if not isinstance(cursor, str) or cursor not in cursors:
                raise ValueError("Unknown task cursor.")
            anchor, _ = cursors[cursor]
        jobs = [
            job for job in reversed(job_state.JOBS.values()) if job.get("isMcpTask")
            and not job.get("taskUnpublished") and not _task_expired(job, now)
            and job["createdSeq"] < anchor
        ]
        result = {"tasks": [_serialize_mcp_task(job) for job in jobs[:page_size]]}
        if len(jobs) > page_size:
            anchor = jobs[page_size - 1]["createdSeq"]
            token = next((token for token, (seq, _) in cursors.items() if seq == anchor), None)
            if token is None:
                token = uuid.uuid4().hex
                # Keep the cursor usable even if all tasks on the next page are pruned.
                cursors[token] = (anchor, now + 3600)
            result["nextCursor"] = token
        return result


def _publish_job_completion(job: dict[str, Any], *, worker_done: bool = False) -> None:
    try:
        listener = task_reply_listener
        if listener is not None:
            replies = _take_task_replies(job)
            if replies is not None:
                listener(job, *replies)
    finally:
        if worker_done:
            job["doneEvent"].set()


def _take_task_replies(job: dict[str, Any]) -> tuple[dict[str, Any] | None, list[TaskWaiter]] | None:
    with job_state.JOBS_LOCK:
        if job["status"] not in _TERMINAL_JOB_STATUSES:
            return None
        return _take_mcp_task_notification_unlocked(job), job.pop("resultWaiters", [])
