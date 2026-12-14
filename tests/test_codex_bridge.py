import argparse
import base64
import importlib.util
import io
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER_PATH = os.path.join(REPO_ROOT, "server", "codex_mcp_server.py")

spec = importlib.util.spec_from_file_location("codex_mcp_server", SERVER_PATH)
mod = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(mod)


def _make_fake_codex(tmpdir: str, name: str, script_body: str) -> str:
    py_path = os.path.join(tmpdir, f"{name}.py")
    with open(py_path, "w", encoding="utf-8") as f:
        f.write(script_body)
    if os.name == "nt":
        cmd_path = os.path.join(tmpdir, f"{name}.cmd")
        with open(cmd_path, "w", encoding="utf-8") as f:
            f.write(f'@echo off\r\n"{sys.executable}" "{py_path}" %*\r\n')
        return cmd_path
    sh_path = os.path.join(tmpdir, f"{name}.sh")
    with open(sh_path, "w", encoding="utf-8") as f:
        f.write(f'#!/bin/sh\nexec "{sys.executable}" "{py_path}" "$@"\n')
    os.chmod(sh_path, 0o755)
    return sh_path


def test_unit_fixes():
    # 1. UTF-8 and locale/GBK decoding
    utf8_bytes = "Error: 找不到路径 (os error 3)".encode("utf-8")
    assert mod._decode_bytes(utf8_bytes) == "Error: 找不到路径 (os error 3)"

    gbk_bytes = "Error: 系统找不到指定的路径。 (os error 3)".encode("gbk")
    decoded = mod._decode_bytes(gbk_bytes)
    assert isinstance(decoded, str) and len(decoded) > 0
    is_gbk_host = False
    if os.name == "nt":
        try:
            import ctypes
            is_gbk_host = ctypes.windll.kernel32.GetACP() in (936, 54936)
        except Exception:
            pass
    else:
        import locale
        pref = (locale.getpreferredencoding(False) or "").lower()
        is_gbk_host = any(k in pref for k in ("gbk", "936", "gb18030"))
    if is_gbk_host:
        assert "系统找不到指定的路径" in decoded, f"Bad decode: {decoded!r}"
        assert "\ufffd" not in decoded

    # 2. Missing cwd validation
    missing_dir = os.path.join(tempfile.gettempdir(), "definitely_does_not_exist_99999")
    try:
        mod.tool_exec({"prompt": "hi", "cwd": missing_dir})
        raise AssertionError("Expected ValueError for nonexistent cwd")
    except ValueError as exc:
        assert "does not exist" in str(exc)

    # 3. Strict boolean validation
    try:
        mod.tool_exec({"prompt": "hi", "background": "false"})
        raise AssertionError("Expected ValueError for string 'false'")
    except ValueError as exc:
        assert "boolean" in str(exc)

    # 4. Missing rate-limit windows & Pro/unlimited/API-key normalization
    rec = mod._compute_recommendation(None, None, None)
    assert rec["tier"] == "unknown", rec

    rec_blocked = mod._compute_recommendation(False, None, None)
    assert rec_blocked["tier"] == "exhausted" and rec_blocked["allowDelegation"] is False, rec_blocked

    rec_unlim = mod._compute_recommendation(True, None, None, credits={"unlimited": True})
    assert rec_unlim["tier"] == "unlimited" and rec_unlim["allowDelegation"] is True, rec_unlim

    rec_api = mod._compute_recommendation(True, None, None, account={"type": "apiKey"})
    assert rec_api["tier"] == "api_payg" and rec_api["allowDelegation"] is True, rec_api

    # Pro plan reporting only a 7d weekly window inside `primary` (no 5h limit)
    now_ts = time.time()
    p_norm, s_norm = mod._classify_windows(
        {"usedPercent": 60, "windowDurationMins": 10080, "resetsAt": now_ts + 3 * 3600},
        None,
    )
    assert p_norm is None and s_norm is not None and s_norm["windowDurationMins"] == 10080, (p_norm, s_norm)
    rec_pro_burn = mod._compute_recommendation(True, p_norm, s_norm)
    assert rec_pro_burn["tier"] == "use_it_or_lose_it", rec_pro_burn

    _, s_abund = mod._classify_windows(
        {"usedPercent": 20, "windowDurationMins": 10080, "resetsAt": now_ts + 5 * 86400},
        None,
    )
    rec_pro_abund = mod._compute_recommendation(True, None, s_abund)
    assert rec_pro_abund["tier"] == "abundant", rec_pro_abund
    assert "no 5h window limit" in rec_pro_abund["guidance"]
    assert "None" not in rec_pro_abund["guidance"]

    _, s_mod = mod._classify_windows(
        {"usedPercent": 70, "windowDurationMins": 10080, "resetsAt": now_ts + 30 * 3600},
        None,
    )
    rec_pro_mod = mod._compute_recommendation(True, None, s_mod)
    assert rec_pro_mod["tier"] == "moderate_surplus", rec_pro_mod
    assert "None" not in rec_pro_mod["guidance"]

    # tool_quota_status live path succeeds without fallback when credits.unlimited is True
    orig_call_batch = mod.APP_SERVER.call_batch
    try:
        mod.APP_SERVER.call_batch = lambda reqs, timeout=15.0: [
            {"result": {"account": {"type": "chatgpt", "planType": "pro"}}},
            {"result": {"ordinaryUsageAllowed": True, "rateLimits": {"primary": None, "secondary": None, "credits": {"hasCredits": True, "unlimited": True}}}},
        ]
        q_unlim = mod.tool_quota_status({})
        assert q_unlim["source"] == "codex-app-server-live"
        assert q_unlim["recommendation"]["tier"] == "unlimited", q_unlim
    finally:
        mod.APP_SERVER.call_batch = orig_call_batch

    # 5. Session binding mismatch check on resume
    with mod.SESSIONS_LOCK:
        mod.SESSION_BINDINGS["sess-test-1"] = {"cwd": os.path.abspath("."), "sandbox": "workspace-write"}
    try:
        mod.tool_exec({"prompt": "hi", "session_id": "sess-test-1", "sandbox": "read-only"})
        raise AssertionError("Expected refusal for read-only resume on workspace-write session")
    except ValueError as exc:
        assert "workspace-write" in str(exc)

    # 6. Review mutually exclusive target check & empty target check
    try:
        mod.tool_review({"cwd": os.path.dirname(SERVER_PATH), "uncommitted": True, "base": "main"})
        raise AssertionError("Expected ValueError for uncommitted=True + base")
    except ValueError as exc:
        assert "cannot be combined" in str(exc)

    try:
        mod.tool_review({"cwd": os.path.dirname(SERVER_PATH), "uncommitted": False})
        raise AssertionError("Expected ValueError for uncommitted=False with no base/commit/focus")
    except ValueError as exc:
        assert "Must specify at least one" in str(exc)

    # 7. _WinJobObject.close() idempotent & safe when called concurrently
    job_obj = mod._WinJobObject()
    close_errors = []

    def _closer():
        try:
            job_obj.close()
        except Exception as exc:
            close_errors.append(exc)

    threads = [threading.Thread(target=_closer) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=2.0)
    job_obj.close()
    assert not close_errors, f"Concurrent close errors: {close_errors}"
    assert job_obj.handle is None

    # 8. _git_fingerprint disables hooks/fsmonitor and detects unstaged, staged, and untracked changes
    orig_subproc_run = mod.subprocess.run
    try:
        with tempfile.TemporaryDirectory() as fp_dir:
            untracked_file = os.path.join(fp_dir, "untracked.txt")
            with open(untracked_file, "wb") as uf:
                uf.write(b"v1")
            diff_payload = [b"diff --git a/a.py b/a.py\n-x = 1\n+x = 2\n"]
            cached_payload = [b""]
            status_payload = [b" M a.py\x00?? untracked.txt\x00"]
            fail_diff = [False]

            def fake_git_run(cmd, **kwargs):
                prefix = [
                    "git", "--no-pager", "--no-optional-locks", "-c", "core.fsmonitor=false",
                    "-c", "core.hooksPath=", "-c", "diff.external=", "-c", "core.attributesfile=",
                    "-c", "core.autocrlf=false", "-C", fp_dir,
                ]
                assert cmd[:len(prefix)] == prefix, cmd
                assert kwargs["env"]["GIT_TERMINAL_PROMPT"] == "0"
                assert kwargs["env"]["GIT_CONFIG_NOSYSTEM"] == "1"
                args = cmd[len(prefix):]
                if args[0] == "config":
                    return subprocess.CompletedProcess(cmd, 0, b"filter.sample.clean\0filter.sample.required\0", b"")
                assert args[:4] == ["-c", "filter.sample.clean=", "-c", "filter.sample.required=false"], cmd
                returncode = 0
                if args[4] == "rev-parse":
                    stdout = b"deadbeef\n"
                elif args[4] == "status":
                    stdout = status_payload[0]
                else:
                    assert args[4] == "diff" and {"--no-ext-diff", "--no-textconv"} <= set(args), cmd
                    stdout = cached_payload[0] if "--cached" in args else diff_payload[0]
                    returncode = int(fail_diff[0])
                return subprocess.CompletedProcess(cmd, returncode, stdout, b"")

            mod.subprocess.run = fake_git_run
            fp1 = mod._git_fingerprint(fp_dir)
            diff_payload[0] = b"diff --git a/a.py b/a.py\n-x = 1\n+x = 3\n"
            fp2 = mod._git_fingerprint(fp_dir)
            assert fp1 is not None and fp2 is not None and fp1 != fp2, (fp1, fp2)

            cached_payload[0] = b"diff --git a/b.py b/b.py\n+staged = 1\n"
            fp3 = mod._git_fingerprint(fp_dir)
            assert fp3 is not None and fp3 != fp2

            with open(untracked_file, "wb") as uf:
                uf.write(b"v2-modified")
            fp4 = mod._git_fingerprint(fp_dir)
            assert fp4 is not None and fp4 != fp3

            fail_diff[0] = True
            assert mod._git_fingerprint(fp_dir) is None
    finally:
        mod.subprocess.run = orig_subproc_run

    # 9. _AppServerClient real _read_stdout EOF does not clear a restarted process's _pending
    orig_popen = mod.subprocess.Popen
    orig_resolve = mod._resolve_codex_command
    try:
        eof_gate = threading.Event()
        init_sent = threading.Event()

        class FakeStdin:
            def write(self, data):
                if b'"initialize"' in data:
                    init_sent.set()

            def flush(self):
                pass

            def close(self):
                pass

        class FakeStdout:
            def __init__(self):
                self._step = 0

            def readline(self):
                if self._step == 0:
                    self._step += 1
                    init_sent.wait(timeout=2.0)
                    return b'{"jsonrpc": "2.0", "id": 1, "result": {}}\n'
                eof_gate.wait(timeout=2.0)
                return b""

        class FakeStderr:
            def readline(self):
                return b""

        class FakeAppProc:
            def __init__(self, *args, **kwargs):
                self.stdin = FakeStdin()
                self.stdout = FakeStdout()
                self.stderr = FakeStderr()
                self._handle = None
                self._dead = False

            def poll(self):
                return 0 if self._dead else None

            def terminate(self):
                self._dead = True
                eof_gate.set()

            def kill(self):
                self._dead = True
                eof_gate.set()

            def wait(self, timeout=None):
                self._dead = True
                return 0

        mod._resolve_codex_command = lambda: ("fake-codex", {})
        mod.subprocess.Popen = FakeAppProc
        client = mod._AppServerClient()
        with client._lock:
            client._start_unlocked(timeout=5.0)
        new_ev = threading.Event()
        new_box = []
        with client._pending_lock:
            client._proc = object()  # simulate restarted process
            client._pending[999] = (new_ev, new_box)
        eof_gate.set()
        time.sleep(0.15)
        assert not new_ev.is_set() and 999 in client._pending and new_box == []
    finally:
        mod.subprocess.Popen = orig_popen
        mod._resolve_codex_command = orig_resolve

    # 10. _validate_images and _validate_profile
    try:
        mod._validate_images("not-a-list")
        raise AssertionError("Expected ValueError for non-list images")
    except ValueError as exc:
        assert "array" in str(exc)

    missing_img = os.path.join(tempfile.gettempdir(), "definitely_missing_image_99999.png")
    try:
        mod._validate_images([missing_img])
        raise AssertionError("Expected ValueError for missing image")
    except ValueError as exc:
        assert "does not exist" in str(exc)

    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
        tmp_img = tf.name
    try:
        assert mod._validate_images([tmp_img]) == [os.path.abspath(tmp_img)]
    finally:
        try:
            os.remove(tmp_img)
        except OSError:
            pass

    try:
        mod._validate_profile("   ")
        raise AssertionError("Expected ValueError for empty profile")
    except ValueError as exc:
        assert "non-empty" in str(exc)

    try:
        mod._validate_profile("-bad")
        raise AssertionError("Expected ValueError for leading-dash profile")
    except ValueError as exc:
        assert "must not start with" in str(exc)

    assert mod._validate_profile("  fast-sol  ") == "fast-sol"

    # 11. SESSION_BINDINGS pruning & activeSessions in tool_job_status({})
    orig_max_sessions = mod.MAX_RETAINED_SESSIONS
    with mod.SESSIONS_LOCK:
        saved_bindings = dict(mod.SESSION_BINDINGS)
        saved_locks = dict(mod.SESSION_RUN_LOCKS)
    try:
        mod.MAX_RETAINED_SESSIONS = 3
        with mod.SESSIONS_LOCK:
            mod.SESSION_BINDINGS.clear()
            mod.SESSION_RUN_LOCKS.clear()
            for i in range(5):
                sid = f"prune-sess-{i}"
                mod.SESSION_BINDINGS[sid] = {
                    "cwd": REPO_ROOT,
                    "sandbox": "read-only",
                    "model": "gpt-6.2-sol",
                    "lastUsedAt": 1700000000.0 + i,
                }
                mod.SESSION_RUN_LOCKS[sid] = threading.Lock()
            mod._prune_sessions_unlocked()
            assert len(mod.SESSION_BINDINGS) == 3
            assert "prune-sess-0" not in mod.SESSION_BINDINGS
            assert "prune-sess-4" in mod.SESSION_BINDINGS
        status_all = mod.tool_job_status({})
        assert "activeSessions" in status_all
        assert [s["sessionId"] for s in status_all["activeSessions"]] == [
            "prune-sess-4",
            "prune-sess-3",
            "prune-sess-2",
        ]
    finally:
        mod.MAX_RETAINED_SESSIONS = orig_max_sessions
        with mod.SESSIONS_LOCK:
            mod.SESSION_BINDINGS.clear()
            mod.SESSION_BINDINGS.update(saved_bindings)
            mod.SESSION_RUN_LOCKS.clear()
            mod.SESSION_RUN_LOCKS.update(saved_locks)

    # 12. _terminate_process_tree POSIX killpg path test (mocked safely on any OS)
    orig_os_name = mod.os.name
    orig_killpg = getattr(mod.os, "killpg", None)
    orig_sigterm = getattr(mod.signal, "SIGTERM", 15)
    orig_sigkill = getattr(mod.signal, "SIGKILL", 9)
    try:
        killpg_calls = []

        class FakePosixProc:
            def __init__(self):
                self.pid = 42424
                self._alive = True
                self.returncode = None

            def poll(self):
                return None if self._alive else 0

            def wait(self, timeout=None):
                if self._alive:
                    raise subprocess.TimeoutExpired("fake", timeout or 1.0)
                self.returncode = 0
                return self.returncode

            def terminate(self):
                self._alive = False

            def kill(self):
                self._alive = False

        fake_posix_proc = FakePosixProc()

        def fake_killpg(pgid, sig):
            assert fake_posix_proc.returncode is None, "signalled the group after reaping the leader"
            killpg_calls.append((pgid, sig))
            if sig == orig_sigkill:
                fake_posix_proc._alive = False

        mod.os.name = "posix"
        mod.os.killpg = fake_killpg
        mod.signal.SIGTERM = orig_sigterm
        mod.signal.SIGKILL = orig_sigkill
        with patch.object(mod.time, "monotonic", side_effect=(0.0, 0.0, 2.0)), patch.object(mod.time, "sleep"):
            mod._terminate_process_tree(fake_posix_proc, None)
        assert killpg_calls == [(42424, orig_sigterm), (42424, 0), (42424, orig_sigkill)], killpg_calls
        assert fake_posix_proc.returncode == 0

        # Surviving grandchild after leader has already exited still gets SIGTERM -> SIGKILL
        exited_leader = FakePosixProc()
        exited_leader._alive = False
        grandchild_alive = True
        gc_calls = []

        def fake_gc_killpg(pgid, sig):
            nonlocal grandchild_alive
            assert exited_leader.returncode is None, "signalled the group after reaping the leader"
            gc_calls.append((pgid, sig))
            if sig == 0 and not grandchild_alive:
                raise ProcessLookupError()
            if sig == orig_sigkill:
                grandchild_alive = False

        mod.os.killpg = fake_gc_killpg
        with patch.object(mod.time, "monotonic", side_effect=(0.0, 0.0, 2.0)), patch.object(mod.time, "sleep"):
            mod._terminate_process_tree(exited_leader, None)
        assert gc_calls == [(42424, orig_sigterm), (42424, 0), (42424, orig_sigkill)], gc_calls
        assert not grandchild_alive and exited_leader.returncode == 0

        # Already-reaped process must never signal a potentially recycled PGID
        reaped_proc = FakePosixProc()
        reaped_proc._alive = False
        reaped_proc.returncode = 0
        reaped_calls = []
        mod.os.killpg = lambda pgid, sig: reaped_calls.append((pgid, sig))
        mod._terminate_process_tree(reaped_proc, None)
        assert reaped_calls == [], reaped_calls
    finally:
        mod.os.name = orig_os_name
        if orig_killpg is None:
            if hasattr(mod.os, "killpg"):
                delattr(mod.os, "killpg")
        else:
            mod.os.killpg = orig_killpg
        if hasattr(mod.signal, "SIGTERM"):
            mod.signal.SIGTERM = orig_sigterm
        if hasattr(mod.signal, "SIGKILL"):
            mod.signal.SIGKILL = orig_sigkill

    # 13. _resolve_timeout_seconds defaults (900/1800), 0=no-limit, floors (180/300), cap (3600)
    assert mod._resolve_timeout_seconds(None, None) == 900
    assert mod._resolve_timeout_seconds(None, "medium") == 900
    assert mod._resolve_timeout_seconds(None, "high") == 1800
    assert mod._resolve_timeout_seconds(None, "xhigh") == 1800
    assert mod._resolve_timeout_seconds(0, "xhigh") == 0
    assert mod._resolve_timeout_seconds(30, "low") == 180
    assert mod._resolve_timeout_seconds(60, "xhigh") == 300
    assert mod._resolve_timeout_seconds(9999, "low") == 3600

    # 14. background: true defaults ephemeral=False (resumable), sync defaults ephemeral=True
    with tempfile.TemporaryDirectory() as bg_dir:
        fc_bg = _make_fake_codex(
            bg_dir,
            "fake_bg_ephem",
            """import json, sys
args = sys.argv[1:]
if "review" not in args:
    _ = sys.stdin.read()
out_idx = args.index("-o") + 1
with open(args[out_idx], "w", encoding="utf-8") as of:
    of.write("BG_OK")
print(json.dumps({"type": "thread.started", "thread_id": "sess-bg-1"}))
""",
        )
        old_cb = os.environ.get("CODEX_BIN")
        os.environ["CODEX_BIN"] = fc_bg
        try:
            sync_res = mod.tool_exec({"prompt": "sync check", "cwd": bg_dir})
            assert sync_res["resumable"] is False
            assert sync_res.get("usageUnavailable") is True and "usage" not in sync_res, sync_res

            bg_res = mod.tool_exec({"prompt": "bg check", "cwd": bg_dir, "background": True})
            assert bg_res["resumable"] is True
            assert "30-45" in bg_res.get("note", "") and "90-120" in bg_res.get("note", ""), bg_res
            done_bg = mod.tool_job_status({"job_id": bg_res["jobId"], "wait_seconds": 120})
            assert done_bg["status"] == "completed" and "toolCallsCount" in done_bg

            # Verify wait_seconds=120 works on listing too
            all_st = mod.tool_job_status({"wait_seconds": 120})
            assert "totalJobs" in all_st
        finally:
            if old_cb is None:
                os.environ.pop("CODEX_BIN", None)
            else:
                os.environ["CODEX_BIN"] = old_cb

    # 15. Timeout preserves full agentMessages + activityLog + resumable hint without log hunting
    with tempfile.TemporaryDirectory() as to_dir:
        fc_to = _make_fake_codex(
            to_dir,
            "fake_to",
            """import json, sys, time
args = sys.argv[1:]
_ = sys.stdin.read()
print(json.dumps({"type": "thread.started", "thread_id": "sess-to-1"}), flush=True)
print(json.dumps({"type": "item.completed", "item": {"type": "command_execution", "command": "rg foo src/", "exit_code": 0, "aggregated_output": "src/a.py:10:foo"}}), flush=True)
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Partial finding 1: checked src/a.py."}}), flush=True)
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Partial finding 2: checking src/b.py next."}}), flush=True)
time.sleep(10.0)
""",
        )
        old_cb = os.environ.get("CODEX_BIN")
        os.environ["CODEX_BIN"] = fc_to
        try:
            to_res = mod._run_codex_exec(
                [fc_to, "exec", "-C", to_dir, "-s", "read-only"],
                prompt="audit",
                timeout_seconds=3,
                session_meta={"cwd": to_dir, "sandbox": "read-only", "model": "gpt-6.2-astra"},
            )
            assert to_res["timedOut"] is True and to_res["exitCode"] == -1, to_res
            assert "Partial finding 1" in to_res["response"] and "Partial finding 2" in to_res["response"], to_res
            assert len(to_res.get("agentMessages", [])) == 2, to_res
            assert to_res.get("activityLog") and to_res["activityLog"][0]["command"] == "rg foo src/", to_res
            assert "sess-to-1" in to_res.get("warning", ""), to_res
        finally:
            if old_cb is None:
                os.environ.pop("CODEX_BIN", None)
            else:
                os.environ["CODEX_BIN"] = old_cb

    # 16. _default_model, _filter_stderr_noise, and CODEX_BIN npm env injection
    old_def_model = os.environ.pop("CODEX_DEFAULT_MODEL", None)
    try:
        assert mod._default_model() is None
        os.environ["CODEX_DEFAULT_MODEL"] = " gpt-6.2-sol "
        assert mod._default_model() == "gpt-6.2-sol"
    finally:
        if old_def_model is None:
            os.environ.pop("CODEX_DEFAULT_MODEL", None)
        else:
            os.environ["CODEX_DEFAULT_MODEL"] = old_def_model

    filtered_err = mod._filter_stderr_noise(
        "WARNING: failed to clean up stale arg0 temp dirs: 拒绝访问。 (os error 5)\n"
        "WARNING: proceeding, even though we could not create PATH aliases: 拒绝访问。\n"
        "ERROR: real failure happened"
    )
    assert filtered_err == "ERROR: real failure happened", filtered_err

    with tempfile.TemporaryDirectory() as npm_tmp:
        pkg_root = os.path.join(npm_tmp, "node_modules", "@openai", "codex")
        fake_exe = os.path.join(
            pkg_root, "node_modules", "@openai", "codex-win32-x64", "vendor", "x86_64-pc-windows-msvc", "bin", "codex.exe"
        )
        os.makedirs(os.path.dirname(fake_exe), exist_ok=True)
        with open(fake_exe, "wb") as f:
            f.write(b"")
        old_cb = os.environ.get("CODEX_BIN")
        old_mgr = os.environ.pop("CODEX_MANAGED_BY_NPM", None)
        old_root = os.environ.pop("CODEX_MANAGED_PACKAGE_ROOT", None)
        os.environ["CODEX_BIN"] = fake_exe
        try:
            resolved_bin, resolved_env = mod._resolve_codex_command()
            assert resolved_bin == fake_exe
            assert resolved_env.get("CODEX_MANAGED_BY_NPM") == "1"
            assert resolved_env.get("CODEX_MANAGED_PACKAGE_ROOT") == os.path.abspath(pkg_root)
        finally:
            if old_cb is None:
                os.environ.pop("CODEX_BIN", None)
            else:
                os.environ["CODEX_BIN"] = old_cb
            if old_mgr is not None:
                os.environ["CODEX_MANAGED_BY_NPM"] = old_mgr
            if old_root is not None:
                os.environ["CODEX_MANAGED_PACKAGE_ROOT"] = old_root

    # 17. Usage non-zero detection, host-agnostic recommendations, email masking, and optional JSONL logging
    assert mod._has_nonzero_usage(None) is False
    assert mod._has_nonzero_usage({}) is False
    assert mod._has_nonzero_usage({"input_tokens": 0, "output_tokens": 0}) is False
    assert mod._has_nonzero_usage({"input_tokens": 120, "output_tokens": 0}) is True

    rec_samples = [
        mod._compute_recommendation(False, None, None),
        mod._compute_recommendation(True, None, None, credits={"unlimited": True}),
        mod._compute_recommendation(True, None, None, account={"type": "apiKey"}),
        mod._compute_recommendation(True, None, None),
        mod._compute_recommendation(True, {"remainingPercent": 80, "minutesUntilReset": 30}, None),
        mod._compute_recommendation(True, {"remainingPercent": 70, "minutesUntilReset": 200}, {"remainingPercent": 60, "minutesUntilReset": 4000}),
        mod._compute_recommendation(True, {"remainingPercent": 40, "minutesUntilReset": 80}, {"remainingPercent": 40, "minutesUntilReset": 2000}),
        mod._compute_recommendation(True, {"remainingPercent": 35, "minutesUntilReset": 240}, {"remainingPercent": 35, "minutesUntilReset": 8000}),
        mod._compute_recommendation(True, {"remainingPercent": 10, "minutesUntilReset": 30}, {"remainingPercent": 50, "minutesUntilReset": 5000}),
        mod._compute_recommendation(True, {"remainingPercent": 10, "minutesUntilReset": 240}, {"remainingPercent": 10, "minutesUntilReset": 5000}),
    ]
    assert len({r["tier"] for r in rec_samples}) == 10, [r["tier"] for r in rec_samples]
    for rec in rec_samples:
        dumped = json.dumps(rec, ensure_ascii=False)
        for forbidden in ("Antigravity", "codex_worker", "invoke_subagent"):
            assert forbidden not in dumped, (rec["tier"], forbidden, dumped)

    old_inc_email = os.environ.pop("CODEX_BRIDGE_INCLUDE_EMAIL", None)
    try:
        masked = mod._mask_account({"type": "chatgpt", "email": "alice@example.com", "planType": "pro"})
        assert masked["email"] == "a***@example.com" and masked["planType"] == "pro", masked
        os.environ["CODEX_BRIDGE_INCLUDE_EMAIL"] = "1"
        unmasked = mod._mask_account({"type": "chatgpt", "email": "alice@example.com"})
        assert unmasked["email"] == "alice@example.com", unmasked
    finally:
        if old_inc_email is None:
            os.environ.pop("CODEX_BRIDGE_INCLUDE_EMAIL", None)
        else:
            os.environ["CODEX_BRIDGE_INCLUDE_EMAIL"] = old_inc_email

    with tempfile.TemporaryDirectory() as log_dir:
        log_file = os.path.join(log_dir, "bridge.jsonl")
        old_log_env = os.environ.pop("CODEX_BRIDGE_LOG_FILE", None)
        try:
            mod._log_event("disabled_check")
            assert not os.path.exists(log_file)
            os.environ["CODEX_BRIDGE_LOG_FILE"] = log_file
            mod._log_event("enabled_check", ok=True)
            with open(log_file, encoding="utf-8") as lf:
                logged = [json.loads(line) for line in lf.read().splitlines() if line.strip()]
            assert len(logged) == 1 and logged[0]["event"] == "enabled_check" and logged[0]["ok"] is True, logged
        finally:
            if old_log_env is None:
                os.environ.pop("CODEX_BRIDGE_LOG_FILE", None)
            else:
                os.environ["CODEX_BRIDGE_LOG_FILE"] = old_log_env

    # 18. JSON-RPC id validation, session lock pinning under pruning, and packer self-overwrite guard
    assert mod._is_valid_jsonrpc_id("abc") is True
    assert mod._is_valid_jsonrpc_id(42) is True
    assert mod._is_valid_jsonrpc_id(True) is False
    assert mod._is_valid_jsonrpc_id([1, 2]) is False
    assert mod._is_valid_jsonrpc_id({"k": "v"}) is False
    assert mod._is_valid_jsonrpc_id(None) is False

    with mod.SESSIONS_LOCK:
        old_bindings = dict(mod.SESSION_BINDINGS)
        old_locks = dict(mod.SESSION_RUN_LOCKS)
        old_refs = dict(mod.SESSION_LOCK_REFS)
        mod.SESSION_BINDINGS.clear()
        mod.SESSION_RUN_LOCKS.clear()
        mod.SESSION_LOCK_REFS.clear()
    try:
        pinned_lock = mod._acquire_session_lock_ref("pinned-sess")
        with mod.SESSIONS_LOCK:
            mod.SESSION_BINDINGS["pinned-sess"] = {"lastUsedAt": 1.0}
            mod.SESSION_BINDINGS["old-unpinned"] = {"lastUsedAt": 2.0}
            mod.SESSION_RUN_LOCKS["old-unpinned"] = threading.Lock()
            for idx in range(mod.MAX_RETAINED_SESSIONS + 5):
                sid = f"newer-{idx}"
                mod.SESSION_BINDINGS[sid] = {"lastUsedAt": 100.0 + idx}
                mod.SESSION_RUN_LOCKS[sid] = threading.Lock()
            mod._prune_sessions_unlocked()
            assert "pinned-sess" in mod.SESSION_BINDINGS and mod.SESSION_RUN_LOCKS.get("pinned-sess") is pinned_lock
            assert "old-unpinned" not in mod.SESSION_BINDINGS
        mod._release_session_lock_ref("pinned-sess")
        assert "pinned-sess" not in mod.SESSION_LOCK_REFS
    finally:
        with mod.SESSIONS_LOCK:
            mod.SESSION_BINDINGS.clear()
            mod.SESSION_BINDINGS.update(old_bindings)
            mod.SESSION_RUN_LOCKS.clear()
            mod.SESSION_RUN_LOCKS.update(old_locks)
            mod.SESSION_LOCK_REFS.clear()
            mod.SESSION_LOCK_REFS.update(old_refs)

    sys.path.insert(0, os.path.join(REPO_ROOT, "scripts"))
    try:
        import pack_claude_plugin
        import zipfile
        for bad_target in ("LICENSE", "README.md"):
            try:
                pack_claude_plugin.build_plugin_archive(pack_claude_plugin.Path(bad_target))
                raise AssertionError(f"Expected ValueError when --output points to {bad_target}")
            except ValueError:
                pass
        with tempfile.TemporaryDirectory() as pk_tmp:
            out_plugin = pack_claude_plugin.build_plugin_archive(pack_claude_plugin.Path(pk_tmp) / "test.plugin")
            with zipfile.ZipFile(out_plugin, "r") as zf:
                names = zf.namelist()
                assert zf.testzip() is None
            assert "assets/logo.png" not in names and "assets/logo-full.png" not in names, names
            assert ".claude-plugin/icon.png" in names and "server/codex_mcp_server.py" in names, names
            root = Path(REPO_ROOT)
            package_sources = {
                path.relative_to(root).as_posix()
                for path in (root / "server" / "bridge").rglob("*.py")
                if path.is_file() and "__pycache__" not in path.parts
            }
            archived_sources = {name for name in names if name.startswith("server/bridge/")}
            assert package_sources and archived_sources == package_sources, names
            assert len(names) == 9 + len(package_sources), names
    finally:
        sys.path.pop(0)

    # 19. Codex binary / argv resolution & Windows .cmd metacharacter guard (purely offline)
    orig_which = mod.shutil.which
    orig_os_name = mod.os.name
    orig_plat_machine = mod.platform.machine
    old_cb = os.environ.pop("CODEX_BIN", None)
    try:
        with tempfile.TemporaryDirectory() as res_tmp:
            npm_dir = os.path.join(res_tmp, "npm")
            cmd_shim = os.path.join(npm_dir, "codex.cmd")
            node_exe = os.path.join(res_tmp, "node.exe")
            codex_js = os.path.join(npm_dir, "node_modules", "@openai", "codex", "bin", "codex.js")
            os.makedirs(os.path.dirname(codex_js), exist_ok=True)
            for p in (cmd_shim, node_exe, codex_js):
                with open(p, "wb") as f:
                    f.write(b"")

            mod.os.name = "nt"
            mod.platform.machine = lambda: "AMD64"
            mod.shutil.which = lambda name: cmd_shim if name == "codex" else (node_exe if name == "node" else None)

            argv_js, env_js = mod._resolve_codex_argv()
            assert argv_js == [node_exe, codex_js], argv_js
            assert env_js.get("CODEX_MANAGED_BY_NPM") == "1"
            with patch.dict(os.environ, {"CODEX_BIN": cmd_shim}):
                assert mod._resolve_codex_argv()[0] == [node_exe, codex_js]
            ps_shim = os.path.join(npm_dir, "codex.ps1")
            open(ps_shim, "wb").close()
            with patch.dict(os.environ, {"CODEX_BIN": ps_shim}):
                assert mod._resolve_codex_argv()[0] == [node_exe, codex_js]
                os.remove(codex_js)
                assert mod._resolve_codex_argv()[0] == [cmd_shim]
                os.remove(cmd_shim)
                try:
                    mod._resolve_codex_argv()
                except FileNotFoundError as exc:
                    assert "PowerShell" in str(exc)
                else:
                    raise AssertionError("An orphaned Codex .ps1 shim must be rejected")
            open(cmd_shim, "wb").close()

            native_exe = os.path.join(
                npm_dir, "node_modules", "@openai", "codex", "node_modules",
                "@openai", "codex-win32-x64", "vendor", "x86_64-pc-windows-msvc", "codex", "codex.exe",
            )
            os.makedirs(os.path.dirname(native_exe), exist_ok=True)
            with open(native_exe, "wb") as f:
                f.write(b"")
            with patch.dict(os.environ, {"CODEX_BIN": cmd_shim}):
                bin_native, env_native = mod._resolve_codex_command()
                assert mod._resolve_codex_argv()[0] == [native_exe]
            assert bin_native == native_exe and env_native.get("CODEX_MANAGED_BY_NPM") == "1"

            mod._guard_win_batch_argv([cmd_shim, "exec", "-s", "read-only", "safe_token"])
            mod._guard_win_batch_argv(
                [cmd_shim, "exec", "-c", 'model_reasoning_effort="medium"'], codex_config=True,
            )
            for bad_tok in ("a&calc", "foo|bar", "%TEMP%", 'arbitrary="value"', "a\tb"):
                try:
                    mod._guard_win_batch_argv([cmd_shim, "exec", bad_tok])
                    raise AssertionError(f"Expected ValueError for batch metacharacter in {bad_tok!r}")
                except ValueError:
                    pass
    finally:
        mod.shutil.which = orig_which
        mod.os.name = orig_os_name
        mod.platform.machine = orig_plat_machine
        if old_cb is not None:
            os.environ["CODEX_BIN"] = old_cb

    # 20. Upstream app-server clientInfo stays lightweight without inline icons
    assert "icons" not in mod.CLIENT_INFO
    assert mod.CLIENT_INFO["name"] == "codex-bridge"
    assert mod.CLIENT_INFO["version"] == mod.SERVER_INFO["version"]

    print("UNIT FIXES: ALL PASSED")


def test_provider_registry_and_facade():
    from bridge.core import jobs
    from bridge.providers.base import BaseProvider, ProviderCapabilities
    from bridge.providers.codex import CodexProvider
    from bridge.providers.registry import ProviderRegistry

    class ExampleProvider(BaseProvider):
        id = "example"
        display_name = "Example"
        capabilities = ProviderCapabilities(exec=True)

        def is_available(self):
            return True

        def quota_status(self, args):
            raise NotImplementedError

        def list_models(self, args):
            raise NotImplementedError

        def run_exec(self, args, cancel_event=None, *, task_ttl_ms=None, session_store=None):
            return {"response": args["prompt"]}

        def run_review(self, args, cancel_event=None, *, task_ttl_ms=None):
            raise NotImplementedError

    try:
        BaseProvider()
        raise AssertionError("BaseProvider should be abstract")
    except TypeError:
        pass

    registry = ProviderRegistry()
    codex = registry.get()
    assert isinstance(codex, CodexProvider)
    assert codex is registry.get("codex")
    assert codex.capabilities == ProviderCapabilities(
        quota_status=True, list_models=True, exec=True, review=True, resume=True, images=True,
    )
    example = ExampleProvider()
    registry.register(example)
    assert [provider.id for provider in registry.list_providers()][:5] == [
        "codex", "claude", "antigravity", "cursor", "grok",
    ]
    assert registry.list_providers()[-1] is example
    assert registry.get("example").run_exec({"prompt": "example"}) == {"response": "example"}
    try:
        registry.register(ExampleProvider())
        raise AssertionError("Duplicate providers should be rejected")
    except ValueError:
        pass
    try:
        registry.get("missing")
        raise AssertionError("Unregistered provider should raise ValueError")
    except ValueError as exc:
        assert "Available providers: codex, claude, antigravity, cursor, grok" in str(exc)

    with patch.object(mod, "_resolve_codex_argv", return_value=(["fake-codex"], {})):
        assert codex.is_available()
    with patch.object(mod, "_resolve_codex_argv", side_effect=FileNotFoundError):
        assert not codex.is_available()
    cancel_event = threading.Event()
    with patch.object(mod, "tool_exec", return_value={"task": {"taskId": "example"}}) as run:
        result, is_error = mod._dispatch_tool("codex_exec", {"prompt": "example"}, cancel_event, task_ttl_ms=60_000)
        assert result == {"task": {"taskId": "example"}} and not is_error
        from bridge.core.sessions import _session_store
        run.assert_called_once_with(
            {"prompt": "example"}, cancel_event=cancel_event, task_ttl_ms=60_000, session_store=_session_store(),
        )

    done = threading.Event()
    done.set()
    records = {"finished": {"status": "completed", "doneEvent": done, "finishedAt": time.time()}}
    with (
        patch.object(mod, "JOBS", records),
        patch.object(mod, "FINISHED_JOB_TTL_SECONDS", -1),
        jobs.JOBS_LOCK,
    ):
        jobs._prune_finished_jobs_unlocked()
        assert not records

    import_probe = """
import importlib.util
import sys
from pathlib import Path

path = Path(sys.argv[1])
assert str(path.parent) not in sys.path
spec = importlib.util.spec_from_file_location("codex_mcp_server", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
from bridge.core import sessions
from bridge.protocol import mcp_stdio

assert "codex_mcp_server" not in sys.modules
assert module.SESSION_BINDINGS is sessions.SESSION_BINDINGS
assert module.SERVER_INFO is mcp_stdio.SERVER_INFO
assert module.SERVER_INFO["icons"][0]["sizes"] == ["96x96"]
assert module.os is sys.modules["os"]
assert "_handle_request" in dir(module) and "tool_exec" in module.__all__
"""
    with tempfile.TemporaryDirectory() as cwd:
        subprocess.run([sys.executable, "-I", "-c", import_probe, SERVER_PATH], cwd=cwd, check=True, timeout=10)
    print("PROVIDER REGISTRY AND FACADE: ALL PASSED")


def test_audit_hardening():
    # 1. CLI token validation & writable-sandbox cwd requirement
    with tempfile.TemporaryDirectory() as tmpdir:
        fc = _make_fake_codex(
            tmpdir,
            "fake_hardening",
            """import json, sys, time
args = sys.argv[1:]
_ = sys.stdin.read()
out_idx = args.index("-o") + 1
with open(args[out_idx], "w", encoding="utf-8") as of:
    of.write("OK")
print(json.dumps({"type": "thread.started", "thread_id": "sess-harden-1"}))
""",
        )
        old_cb = os.environ.get("CODEX_BIN")
        os.environ["CODEX_BIN"] = fc
        try:
            for field, val in (("session_id", "-bad"), ("model", "--bad"), ("profile", "bad\nline")):
                try:
                    mod.tool_exec({"prompt": "hi", field: val})
                    raise AssertionError(f"Expected ValueError for {field}={val!r}")
                except ValueError:
                    pass
            for field, val in (("base", "-main"), ("commit", "bad ref")):
                try:
                    mod.tool_review({"cwd": tmpdir, field: val})
                    raise AssertionError(f"Expected ValueError for review {field}={val!r}")
                except ValueError:
                    pass

            try:
                mod.tool_exec({"prompt": "edit", "sandbox": "workspace-write"})
                raise AssertionError("Expected ValueError for workspace-write without cwd")
            except ValueError as exc:
                assert "cwd" in str(exc)

            # Unknown argument rejection (additionalProperties: false)
            try:
                mod._dispatch_tool("codex_exec", {"prompt": "hi", "backround": True}, threading.Event())
                raise AssertionError("Expected ValueError for unknown argument")
            except ValueError as exc:
                assert "Unknown argument" in str(exc)

            # Failed/ephemeral resume must not leak SESSION_RUN_LOCKS
            with mod.SESSIONS_LOCK:
                before_locks = len(mod.SESSION_RUN_LOCKS)
            try:
                mod.tool_exec({"prompt": "ephem", "session_id": "ephem-noleak-1", "ephemeral": True})
                raise AssertionError("Expected ValueError for ephemeral resume")
            except ValueError as exc:
                assert "ephemeral" in str(exc)
            with patch.object(mod, "_run_codex_exec", side_effect=OSError("spawn failed")):
                try:
                    mod.tool_exec({"prompt": "resume", "session_id": "ephem-noleak-1"})
                    raise AssertionError("Expected OSError for failed resume")
                except OSError as exc:
                    assert str(exc) == "spawn failed"
            with mod.SESSIONS_LOCK:
                assert "ephem-noleak-1" not in mod.SESSION_RUN_LOCKS
                assert len(mod.SESSION_RUN_LOCKS) == before_locks

            # Request ID conflict check
            j_ok = mod.tool_exec({"prompt": "task-A", "cwd": tmpdir, "background": True, "request_id": "req-conflict-1"})
            try:
                mod.tool_exec({"prompt": "task-B", "cwd": tmpdir, "background": True, "request_id": "req-conflict-1"})
                raise AssertionError("Expected ValueError for conflicting request_id reuse")
            except ValueError as exc:
                assert "different request" in str(exc)
            mod.tool_job_status({"job_id": j_ok["jobId"], "wait_seconds": 10})
        finally:
            if old_cb is None:
                os.environ.pop("CODEX_BIN", None)
            else:
                os.environ["CODEX_BIN"] = old_cb

    # 2. Late tool_job_cancel preserves already-published terminal status
    ev_late = threading.Event()
    with mod.JOBS_LOCK:
        mod.JOBS["late-done-1"] = {
            "jobId": "late-done-1",
            "requestId": None,
            "kind": "exec",
            "status": "completed",
            "startedAt": time.time() - 1.0,
            "lastActivityAt": time.time(),
            "finishedAt": time.time(),
            "meta": {"model": None},
            "sessionId": None,
            "agentMessagesCount": 0,
            "toolCallsCount": 0,
            "lastMessagePreview": None,
            "result": {"exitCode": 0, "response": "DONE"},
            "error": None,
            "proc": None,
            "jobObj": None,
            "doneEvent": ev_late,
            "progressLock": threading.Lock(),
        }

    def _finish_soon():
        time.sleep(0.1)
        ev_late.set()

    threading.Thread(target=_finish_soon, daemon=True).start()
    try:
        late_res = mod.tool_job_cancel({"job_id": "late-done-1"})
        assert late_res["status"] == "completed", late_res
    finally:
        with mod.JOBS_LOCK:
            mod.JOBS.pop("late-done-1", None)

    # 3. Newly created persistent background session holds mutex until Turn 1 finishes
    with tempfile.TemporaryDirectory() as race_dir:
        order_log = os.path.join(race_dir, "order.log")
        fc_race = _make_fake_codex(
            race_dir,
            "fake_session_race",
            f"""import json, sys, time
args = sys.argv[1:]
_ = sys.stdin.read()
is_resume = "resume" in args
if not is_resume:
    print(json.dumps({{"type": "thread.started", "thread_id": "sess-live-own-1"}}), flush=True)
    with open({order_log!r}, "a", encoding="utf-8") as lf:
        lf.write("turn1_start\\n")
    time.sleep(0.8)
    with open({order_log!r}, "a", encoding="utf-8") as lf:
        lf.write("turn1_end\\n")
else:
    with open({order_log!r}, "a", encoding="utf-8") as lf:
        lf.write("turn2_start\\n")
out_idx = args.index("-o") + 1
with open(args[out_idx], "w", encoding="utf-8") as of:
    of.write("RACE_OK")
""",
        )
        old_cb = os.environ.get("CODEX_BIN")
        os.environ["CODEX_BIN"] = fc_race
        try:
            j1 = mod.tool_exec({"prompt": "turn1", "cwd": race_dir, "background": True})
            deadline = time.monotonic() + 5.0
            seen_sid = None
            while time.monotonic() < deadline:
                st = mod.tool_job_status({"job_id": j1["jobId"]})
                if st.get("sessionId"):
                    seen_sid = st["sessionId"]
                    break
                time.sleep(0.05)
            assert seen_sid == "sess-live-own-1", st
            j2 = mod.tool_exec({"prompt": "turn2", "session_id": seen_sid, "background": True})
            r1 = mod.tool_job_status({"job_id": j1["jobId"], "wait_seconds": 10})
            r2 = mod.tool_job_status({"job_id": j2["jobId"], "wait_seconds": 10})
            assert r1["status"] == "completed" and r2["status"] == "completed", (r1, r2)
            with open(order_log, encoding="utf-8") as lf:
                events = [ln.strip() for ln in lf if ln.strip()]
            assert events == ["turn1_start", "turn1_end", "turn2_start"], events
        finally:
            if old_cb is None:
                os.environ.pop("CODEX_BIN", None)
            else:
                os.environ["CODEX_BIN"] = old_cb

    # 4. Quota missing/empty/expired fallback & model pagination truncation
    assert mod._format_window({}) is None
    assert mod._format_window({"usedPercent": True}) is None

    orig_call_batch = mod.APP_SERVER.call_batch
    old_ch = os.environ.get("CODEX_HOME")
    with tempfile.TemporaryDirectory() as fake_home:
        os.environ["CODEX_HOME"] = fake_home
        try:
            mod.APP_SERVER.call_batch = lambda reqs, timeout=15.0: [
                {"result": {"account": {"type": "chatgpt"}}},
                {"result": {"ordinaryUsageAllowed": True, "rateLimits": {"primary": {}, "secondary": None}}},
            ]
            q_miss = mod.tool_quota_status({})
            assert q_miss["recommendation"]["tier"] == "unknown", q_miss

            # Expired fallback window must NOT produce use_it_or_lose_it
            sess_dir = os.path.join(fake_home, "sessions")
            os.makedirs(sess_dir, exist_ok=True)
            old_epoch = int(time.time()) - 3600
            with open(os.path.join(sess_dir, "old.jsonl"), "w", encoding="utf-8") as sf:
                sf.write(json.dumps({
                    "timestamp": "2026-01-01T00:00:00Z",
                    "payload": {
                        "rate_limits": {
                            "primary": {"usedPercent": 10, "windowDurationMins": 300, "resetsAt": old_epoch},
                            "secondary": {"usedPercent": 20, "windowDurationMins": 10080, "resetsAt": old_epoch},
                        }
                    },
                }) + "\n")

            def _boom(reqs, timeout=15.0):
                raise RuntimeError("offline")

            mod.APP_SERVER.call_batch = _boom
            q_exp = mod.tool_quota_status({})
            assert q_exp["source"] == "session-fallback"
            assert q_exp["recommendation"]["tier"] == "unknown", q_exp
            assert q_exp["staleMinutes"] and q_exp["staleMinutes"] > 60, q_exp

            # Repeated nextCursor truncates cleanly with warning
            mod.APP_SERVER.call_batch = lambda reqs, timeout=15.0: [
                {"result": {"data": [{"id": "m1", "hidden": False}], "nextCursor": "same-cur"}}
            ]
            m_res = mod.tool_list_models({})
            assert m_res.get("truncated") is True and "warning" in m_res, m_res
        finally:
            mod.APP_SERVER.call_batch = orig_call_batch
            if old_ch is None:
                os.environ.pop("CODEX_HOME", None)
            else:
                os.environ["CODEX_HOME"] = old_ch

    print("AUDIT HARDENING: ALL PASSED")


def test_stderr_tail_and_queued_cancel():
    with tempfile.TemporaryDirectory() as tmpdir:
        fake_cmd = _make_fake_codex(
            tmpdir,
            "fake_codex_extra",
            """import json, sys, time
args = sys.argv[1:]
prompt = sys.stdin.read()
if "STDERR_OVERFLOW" in prompt:
    sys.stderr.write("HEADER_NOISE\\n" + ("X" * 75000) + "\\nTAIL_SENTINEL_ERROR\\n")
    sys.stderr.flush()
    sys.exit(2)
time.sleep(2.5)
out_idx = args.index("-o") + 1
with open(args[out_idx], "w", encoding="utf-8") as of:
    of.write("DONE")
print(json.dumps({"type": "thread.started", "thread_id": "fake-slot-1"}))
""",
        )

        old_codex_bin = os.environ.get("CODEX_BIN")
        os.environ["CODEX_BIN"] = fake_cmd
        try:
            # Rolling stderr tail retention (>70 KB)
            res = mod.tool_exec({"prompt": "STDERR_OVERFLOW", "cwd": tmpdir})
            assert res["exitCode"] == 2, res
            assert "TAIL_SENTINEL_ERROR" in res.get("stderr", ""), res.get("stderr", "")[:200]
            assert "HEADER_NOISE" not in res.get("stderr", "")

            # Occupy all MAX_CONCURRENT_JOBS slots, queue one more, and cancel it immediately (< 1s)
            slot_jobs = []
            for i in range(mod.MAX_CONCURRENT_JOBS):
                j = mod.tool_exec({"prompt": f"hold-{i}", "cwd": tmpdir, "background": True})
                slot_jobs.append(j["jobId"])

            # Wait briefly so slot workers acquire JOB_SEMAPHORE
            time.sleep(0.2)
            queued = mod.tool_exec({"prompt": "queued-target", "cwd": tmpdir, "background": True})
            t0 = time.monotonic()
            cancelled = mod.tool_job_cancel({"job_id": queued["jobId"]})
            cancel_elapsed = time.monotonic() - t0
            assert cancelled["status"] == "cancelled", cancelled
            assert cancel_elapsed < 1.0, f"Queued cancel took too long: {cancel_elapsed:.2f}s"

            for jid in slot_jobs:
                mod.tool_job_cancel({"job_id": jid})
        finally:
            if old_codex_bin is None:
                os.environ.pop("CODEX_BIN", None)
            else:
                os.environ["CODEX_BIN"] = old_codex_bin

    print("STDERR TAIL & QUEUED CANCEL: ALL PASSED")


def test_profile_and_images_flag_placement():
    with tempfile.TemporaryDirectory() as tmpdir:
        img_path = os.path.join(tmpdir, "screen.png")
        with open(img_path, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n")

        args_log = os.path.join(tmpdir, "argv_log.jsonl")
        fake_cmd = _make_fake_codex(
            tmpdir,
            "fake_codex_flags",
            f"""import json, sys
args = sys.argv[1:]
with open({args_log!r}, "a", encoding="utf-8") as lf:
    lf.write(json.dumps(args) + "\\n")
if "review" not in args:
    _ = sys.stdin.read()
out_idx = args.index("-o") + 1
with open(args[out_idx], "w", encoding="utf-8") as of:
    of.write("FLAGS_OK")
print(json.dumps({{"type": "thread.started", "thread_id": "sess-flags-1"}}))
""",
        )

        old_codex_bin = os.environ.get("CODEX_BIN")
        os.environ["CODEX_BIN"] = fake_cmd
        try:
            # 1. exec with profile + images (model omitted -> -m omitted)
            r1 = mod.tool_exec({
                "prompt": "inspect screenshot",
                "cwd": tmpdir,
                "profile": "custom-prof",
                "images": [img_path],
                "ephemeral": False,
            })
            assert r1["exitCode"] == 0 and r1["profile"] == "custom-prof" and r1["imagesCount"] == 1
            assert r1["model"] is None

            # 2. resume with profile + images (-p before resume, -i after resume)
            r2 = mod.tool_exec({
                "prompt": "follow up",
                "session_id": r1["sessionId"],
                "profile": "custom-prof",
                "images": [img_path],
            })
            assert r2["exitCode"] == 0 and r2["resumed"] is True

            # 3. review with profile (-p before review, -m omitted)
            r3 = mod.tool_review({
                "cwd": tmpdir,
                "profile": "rev-prof",
                "uncommitted": True,
            })
            assert r3["exitCode"] == 0 and r3["profile"] == "rev-prof" and r3["model"] is None

            with open(args_log, encoding="utf-8") as lf:
                calls = [json.loads(line) for line in lf if line.strip()]
            assert len(calls) == 3, calls

            c1, c2, c3 = calls
            assert "-p" in c1 and c1[c1.index("-p") + 1] == "custom-prof", c1
            assert "-i" in c1 and c1[c1.index("-i") + 1] == os.path.abspath(img_path), c1
            assert "-m" not in c1, c1

            idx_res = c2.index("resume")
            assert "-p" in c2[:idx_res] and c2[c2.index("-p") + 1] == "custom-prof", c2
            assert "-i" in c2[idx_res:] and c2[c2.index("-i") + 1] == os.path.abspath(img_path), c2
            assert "-m" not in c2, c2

            idx_rev = c3.index("review")
            assert "-p" in c3[:idx_rev] and c3[c3.index("-p") + 1] == "rev-prof", c3
            assert "-m" not in c3, c3
        finally:
            if old_codex_bin is None:
                os.environ.pop("CODEX_BIN", None)
            else:
                os.environ["CODEX_BIN"] = old_codex_bin

    print("PROFILE & IMAGES FLAG PLACEMENT: ALL PASSED")


def test_mcp_concurrency_cancel_and_idempotency():
    with tempfile.TemporaryDirectory() as tmpdir:
        fake_cmd = _make_fake_codex(
            tmpdir,
            "fake_codex",
            """import json, sys, time
args = sys.argv[1:]
if "review" in args:
    idx_rev = args.index("review")
    assert "-C" in args[:idx_rev] and "-s" in args[:idx_rev] and "--color" in args[:idx_rev], args
    out_idx = args.index("-o") + 1
    with open(args[out_idx], "w", encoding="utf-8") as of:
        of.write("FAKE_REVIEW_OK")
    print(json.dumps({"type": "thread.started", "thread_id": "fake-rev-1"}))
    sys.exit(0)
_ = sys.stdin.read()
time.sleep(3.0)
out_idx = args.index("-o") + 1
with open(args[out_idx], "w", encoding="utf-8") as of:
    of.write("FAKE_EXEC_OK")
print(json.dumps({"type": "thread.started", "thread_id": "01da9e2d-0e21-44c9-95ee-0714b2a05439"}))
""",
        )

        env = os.environ.copy()
        env["CODEX_BIN"] = fake_cmd
        env["PYTHONINTMAXSTRDIGITS"] = "4300"

        proc = subprocess.Popen(
            [sys.executable, "-u", SERVER_PATH],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        assert proc.stdin and proc.stdout

        responses = {}
        raw_messages = []
        resp_lock = threading.Lock()

        def reader():
            while True:
                raw = proc.stdout.readline()
                if not raw:
                    break
                msg = json.loads(raw.decode("utf-8"))
                with resp_lock:
                    raw_messages.append(msg)
                    if isinstance(msg, dict) and "id" in msg:
                        responses[msg["id"]] = msg

        threading.Thread(target=reader, daemon=True).start()

        def send(obj):
            proc.stdin.write((json.dumps(obj) + "\n").encode("utf-8"))
            proc.stdin.flush()

        def wait_id(mid, timeout=10.0):
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                with resp_lock:
                    if mid in responses:
                        return responses.pop(mid)
                time.sleep(0.02)
            raise TimeoutError(f"Timeout waiting for id={mid}")

        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
        init_res = wait_id(1)["result"]
        server_info = init_res["serverInfo"]
        assert server_info["name"] == "codex-bridge"
        assert server_info["title"] == "Codex GPT Bridge"
        icons = server_info.get("icons")
        assert isinstance(icons, list) and len(icons) >= 1, server_info
        icon0 = icons[0]
        assert icon0["mimeType"] == "image/png", icon0
        assert icon0["sizes"] == ["96x96"], icon0
        assert icon0["src"].startswith("data:image/png;base64,"), icon0
        raw_icon = base64.b64decode(icon0["src"].split(",", 1)[1])
        assert 0 < len(raw_icon) < 10_000, len(raw_icon)
        assert len(json.dumps(server_info, separators=(",", ":"))) < 16_000
        assert init_res["protocolVersion"] == "2025-06-18", init_res

        send({"jsonrpc": "2.0", "id": 103, "method": "initialize", "params": {"protocolVersion": "2099-01-01"}})
        assert wait_id(103)["error"]["code"] == -32600

        send({"jsonrpc": "2.0", "id": 101, "method": "resources/list", "params": {}})
        assert wait_id(101)["result"] == {"resources": []}
        send({"jsonrpc": "2.0", "id": 105, "method": "resources/templates/list", "params": {}})
        assert wait_id(105)["result"] == {"resourceTemplates": []}
        send({"jsonrpc": "2.0", "id": 102, "method": "prompts/list", "params": {}})
        assert wait_id(102)["result"] == {"prompts": []}

        send({"jsonrpc": "2.0", "id": 106, "method": "tools/call", "params": {"name": "codex_job_cancel", "arguments": {"job_id": "__probe_missing_job__"}}})
        r_missing = wait_id(106, timeout=3.0)["result"]
        assert r_missing["isError"] is True, r_missing
        err_obj = json.loads(r_missing["content"][0]["text"])
        assert err_obj["error"]["code"] == "ValueError" and "__probe_missing_job__" in err_obj["error"]["message"], err_obj

        # Malformed envelopes must return JSON-RPC errors without crashing or leaking CANCEL_EVENTS
        send({"jsonrpc": "2.0", "id": [1, 2], "method": "ping", "params": {}})
        err_bad_id = wait_id(None, timeout=2.0)["error"]
        assert err_bad_id["code"] == -32600, err_bad_id
        send({"jsonrpc": "2.0", "id": None, "method": "ping", "params": {}})
        err_null_id = wait_id(None, timeout=2.0)["error"]
        assert err_null_id["code"] == -32600, err_null_id
        proc.stdin.write(('{"jsonrpc":"2.0","id":' + ("9" * 5000) + ',"method":"ping"}\n').encode("utf-8"))
        proc.stdin.flush()
        err_huge_id = wait_id(None, timeout=2.0)["error"]
        assert err_huge_id["code"] == -32700, err_huge_id
        send({"jsonrpc": "2.0", "id": 109, "method": "ping", "params": [1]})
        err_bad_params = wait_id(109, timeout=2.0)["error"]
        assert err_bad_params["code"] == -32602, err_bad_params
        send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": [99]}})
        send({"jsonrpc": "2.0", "id": 107, "method": "tools/call", "params": {"name": "codex_quota_status", "arguments": ["bad"]}})
        err_bad_args = wait_id(107, timeout=2.0)["error"]
        assert err_bad_args["code"] == -32602, err_bad_args
        send({"jsonrpc": "2.0", "id": 110, "method": "tools/call", "params": {"name": "codex_quota_status", "arguments": None}})
        err_null_args = wait_id(110, timeout=2.0)["error"]
        assert err_null_args["code"] == -32602, err_null_args
        send({"jsonrpc": "2.0", "id": 108, "method": "ping", "params": {}})
        assert wait_id(108, timeout=2.0)["result"] == {}

        # Strict jsonrpc "2.0" / empty-object / ID-bearing notification / batch rejection checks
        send({"id": 111, "method": "ping", "params": {}})
        assert wait_id(111, timeout=2.0)["error"]["code"] == -32600
        send({"jsonrpc": "1.0", "id": 112, "method": "ping", "params": {}})
        assert wait_id(112, timeout=2.0)["error"]["code"] == -32600
        send({})
        assert wait_id(None, timeout=2.0)["error"]["code"] == -32600
        send({"jsonrpc": "2.0", "id": 113, "method": "notifications/cancelled", "params": {"requestId": 4}})
        assert wait_id(113, timeout=2.0)["error"]["code"] == -32601
        send([{"jsonrpc": "2.0", "id": 114, "method": "ping"}])
        assert wait_id(None, timeout=2.0)["error"]["code"] == -32600
        send({"jsonrpc": "2.0", "id": 115, "method": "tools/call", "params": {"name": "codex_exec", "arguments": {"prompt": "hi", "badKey": 1}}})
        r_unknown = wait_id(115, timeout=2.0)["result"]
        assert r_unknown["isError"] is True and "Unknown argument" in r_unknown["content"][0]["text"], r_unknown

        send({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "codex_exec", "arguments": {"prompt": "slow", "background": True, "request_id": "req-1"}}})
        send({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "codex_exec", "arguments": {"prompt": "slow", "background": True, "request_id": "req-1"}}})
        r2 = json.loads(wait_id(2)["result"]["content"][0]["text"])
        r3 = json.loads(wait_id(3)["result"]["content"][0]["text"])
        assert r2["jobId"] == r3["jobId"] and (bool(r2.get("deduplicated")) != bool(r3.get("deduplicated"))), (r2, r3)

        send({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "codex_job_status", "arguments": {"job_id": r2["jobId"], "wait_seconds": 20}}})
        time.sleep(0.15)
        t_ping = time.monotonic()
        send({"jsonrpc": "2.0", "id": 5, "method": "ping", "params": {}})
        wait_id(5, timeout=1.0)
        ping_ms = (time.monotonic() - t_ping) * 1000
        assert ping_ms < 500, f"ping blocked by wait! {ping_ms}ms"

        t_cancel_wait = time.monotonic()
        send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 4}})
        r4 = wait_id(4, timeout=2.0)
        assert (time.monotonic() - t_cancel_wait) < 1.5
        assert json.loads(r4["result"]["content"][0]["text"])["status"] in ("starting", "running", "queued", "completed")

        send({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "codex_job_cancel", "arguments": {"job_id": r2["jobId"]}}})
        r6 = json.loads(wait_id(6, timeout=8.0)["result"]["content"][0]["text"])
        assert r6["status"] == "cancelled", r6

        send({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "codex_review", "arguments": {"cwd": tmpdir, "uncommitted": True}}})
        r7_raw = wait_id(7, timeout=5.0)
        assert r7_raw["result"]["isError"] is False, r7_raw
        r7 = json.loads(r7_raw["result"]["content"][0]["text"])
        assert r7["response"] == "FAKE_REVIEW_OK" and r7["reviewMode"] == "cli-review", r7

        proc.terminate()
        proc.wait(timeout=3)

        # Dedicated MCP 2025-03-26 JSON-RPC batch test
        batch_proc = subprocess.Popen(
            [sys.executable, "-u", SERVER_PATH],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        assert batch_proc.stdin and batch_proc.stdout
        batch_input = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps([
                {"jsonrpc": "2.0", "id": 2, "method": "ping"},
                {"jsonrpc": "2.0", "id": 5, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
                {"jsonrpc": "2.0", "id": 3, "method": "ping"},
            ]),
            json.dumps([{"jsonrpc": "2.0", "method": "notifications/initialized"}]),
            json.dumps({"jsonrpc": "2.0", "id": 4, "method": "ping"}),
        ]) + "\n"
        out_bytes, _ = batch_proc.communicate(batch_input.encode("utf-8"), timeout=10)
        out_lines = [json.loads(ln) for ln in out_bytes.decode("utf-8").splitlines() if ln.strip()]
        assert len(out_lines) == 3, out_lines
        assert out_lines[0]["result"]["protocolVersion"] == "2025-03-26"
        assert isinstance(out_lines[1], list) and [x["id"] for x in out_lines[1]] == [2, 5, 3], out_lines[1]
        assert out_lines[1][1]["error"]["code"] == -32600
        assert out_lines[2]["id"] == 4 and out_lines[2]["result"] == {}, out_lines[2]

        print(f"MCP CONCURRENCY/CANCEL/REVIEW: ALL PASSED (ping={ping_ms:.1f}ms during 20s wait)")


def test_mcp_protocol_versions():
    for requested, expected in (
        ({}, "2024-11-05"), ({"protocolVersion": "2099-01-01"}, "2024-11-05"),
        *[({"protocolVersion": older}, older) for older in mod.SUPPORTED_PROTOCOL_VERSIONS
          if older != "2025-11-25"],
    ):
        methods = [
            ("initialize", requested),
            ("tools/list", {}),
            ("tools/call", {"name": "codex_exec", "arguments": {"prompt": "bad"}, "task": {}}),
            ("tasks/list", {}),
        ]
        requests = [
            {"jsonrpc": "2.0", "id": i, "method": method, "params": params}
            for i, (method, params) in enumerate(methods)
        ]
        with subprocess.Popen(
            [sys.executable, "-u", SERVER_PATH], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        ) as proc:
            for request in requests:
                proc.stdin.write((json.dumps(request) + "\n").encode())
            proc.stdin.flush()
            responses = {}
            for _ in requests:
                response = json.loads(proc.stdout.readline())
                responses[response["id"]] = response
            proc.stdin.close()
            assert proc.wait(timeout=5) == 0
        init = responses[0]["result"]
        assert init["protocolVersion"] == expected and init["capabilities"] == {"tools": {}}, init
        assert responses[1]["result"]["tools"] == mod.TOOLS
        assert responses[2]["error"]["code"] == -32602
        assert responses[3]["error"]["code"] == -32601
    print("MCP PROTOCOL NEGOTIATION: ALL PASSED")


def test_mcp_standard_tasks_wire():
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        fake_cmd = _make_fake_codex(
            tmpdir, "fake_mcp_task",
            """import os, sys, time
from pathlib import Path

args = sys.argv[1:]
is_review = "review" in args
if is_review:
    assert "--uncommitted" in args, args
    prompt = "review"
else:
    prompt = sys.stdin.read()
if prompt.startswith("gate-"):
    root = Path(os.environ["CODEX_TASK_TEST_DIR"])
    (root / (prompt + ".started")).touch()
    deadline = time.monotonic() + 45
    while not (root / (prompt + ".release")).exists():
        if time.monotonic() >= deadline:
            sys.exit(8)
        time.sleep(0.02)
if prompt == "check-default-ephemeral":
    assert "--ephemeral" in args, args
elif prompt in ("check-background", "check-explicit-persistence"):
    assert "--ephemeral" not in args, args
if prompt == "fail":
    sys.exit(7)
Path(args[args.index("-o") + 1]).write_text(f"done: {prompt}", encoding="utf-8")
""",
        )
        fake_claude = _make_fake_codex(
            tmpdir, "fake_claude_task", """
import json, sys
prompt = sys.stdin.read()
assert ("--no-session-persistence" in sys.argv) == (prompt == "check-default-ephemeral"), sys.argv
print(json.dumps({"type": "result", "result": "done: " + prompt}))
""",
        )
        env = {
            **os.environ, "CODEX_BIN": fake_cmd, "CLAUDE_BIN": fake_claude,
            "CODEX_TASK_TEST_DIR": tmpdir, "CODEX_HOME": str(root / "home"),
        }
        task_driver = '''import runpy, sys
entry = runpy.run_path(sys.argv[1])["main"]
scope = entry.__globals__
resolve = scope["_resolve_timeout_seconds"]
run = scope["_run_codex_exec"]
scope["_resolve_timeout_seconds"] = lambda value, effort: 1 if value == 1 else resolve(value, effort)
def run_or_fail(*args, **kwargs):
    if kwargs.get("prompt") == "worker-exception":
        raise OSError("mock spawn error")
    return run(*args, **kwargs)
scope["_run_codex_exec"] = run_or_fail
entry()
'''
        with subprocess.Popen(
            [sys.executable, "-u", "-c", task_driver, SERVER_PATH], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env=env,
        ) as proc:
            assert proc.stdin and proc.stdout and proc.stderr
            messages = []
            changed = threading.Condition()
            next_id = 0

            def reader():
                for raw in proc.stdout:
                    msg = json.loads(raw.decode("utf-8"))
                    with changed:
                        messages.append(msg)
                        changed.notify_all()

            thread = threading.Thread(target=reader, daemon=True)
            thread.start()

            def send(message):
                proc.stdin.write((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode("utf-8"))
                proc.stdin.flush()

            def begin(method, params=None):
                nonlocal next_id
                next_id += 1
                send({"id": next_id, "method": method, "params": params or {}})
                return next_id

            def find_response(mid):
                return next((msg for msg in messages if msg.get("id") == mid), None)

            def receive(mid, timeout=10):
                with changed:
                    assert changed.wait_for(lambda: find_response(mid), timeout), f"Missing response {mid}"
                    return find_response(mid)

            def pending(mid, timeout=0.2):
                with changed:
                    assert not changed.wait_for(lambda: find_response(mid), timeout), find_response(mid)

            def call(method, params=None):
                return receive(begin(method, params))

            def tool(name, arguments, **params):
                return call("tools/call", {"name": name, "arguments": arguments, **params})

            def payload(result, is_error=False):
                assert result["isError"] is is_error, result
                content, = result["content"]
                assert content["type"] == "text", content
                return json.loads(content["text"])

            def task_result(mid, task_id, is_error=False):
                result = receive(mid)["result"]
                assert result["_meta"] == {"io.modelcontextprotocol/related-task": {"taskId": task_id}}
                return payload(result, is_error)

            task_ids = []

            def start_task(name, arguments, task, ttl):
                response = tool(name, arguments, task=task)
                created = response["result"]["task"]
                assert set(response["result"]) == {"task"}
                task_id = created["taskId"]
                assert len(task_id) == 32 and all(ch in "0123456789abcdef" for ch in task_id)
                assert task_id not in task_ids
                task_ids.append(task_id)
                assert created["status"] == "working" and created["statusMessage"]
                assert created["pollInterval"] == 5000 and created["ttl"] == ttl
                assert created["createdAt"] == created["lastUpdatedAt"]
                assert datetime.fromisoformat(created["createdAt"]).utcoffset().total_seconds() == 0
                return response["id"], created

            def terminal(creation_id, created, status):
                task_id = created["taskId"]
                result = call("tasks/get", {"taskId": task_id})["result"]
                assert result["status"] == status and "pollInterval" not in result, result
                assert result["createdAt"] == created["createdAt"] and result["ttl"] == created["ttl"]
                assert datetime.fromisoformat(result["lastUpdatedAt"]) >= datetime.fromisoformat(created["createdAt"])
                notice = {"jsonrpc": "2.0", "method": "notifications/tasks/status", "params": result}
                with changed:
                    assert changed.wait_for(lambda: notice in messages, 5), result
                    assert messages.index(find_response(creation_id)) < messages.index(notice)
                return result

            def wait_for_child(name):
                deadline = time.monotonic() + 5
                while not (root / (name + ".started")).exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                assert (root / (name + ".started")).exists(), name

            try:
                latest = "2025-11-25"
                init = call("initialize", {"protocolVersion": latest})["result"]
                assert init["protocolVersion"] == latest
                assert init["capabilities"] == {
                    "tools": {}, "tasks": {"list": {}, "cancel": {}, "requests": {"tools": {"call": {}}}},
                }
                modern_tools = call("tools/list")["result"]["tools"]
                assert len(modern_tools) == 7
                for tool_info in modern_tools:
                    if tool_info["name"] in {"codex_exec", "codex_review"}:
                        assert tool_info["execution"] == {"taskSupport": "optional"}
                    else:
                        assert "execution" not in tool_info
                assert call("initialize", {"protocolVersion": "2025-03-26"})["error"]["code"] == -32600
                send({"method": "notifications/initialized"})
                assert call("tasks/list")["result"] == {"tasks": []}

                for task in (None, [], {"ttl": True}, {"ttl": False}, {"ttl": 0}, {"ttl": -1},
                             {"ttl": None}, {"ttl": 60000.5}, {"ttl": "60000"}):
                    assert tool("codex_exec", {"prompt": "bad"}, task=task)["error"]["code"] == -32602
                for name in ("codex_list_providers", "codex_quota_status", "codex_list_models",
                             "codex_job_status", "codex_job_cancel",
                             "missing"):
                    assert tool(name, {}, task={})["error"]["code"] == -32601
                for arguments in ({"prompt": "bad", "task_ttl_ms": 1}, {"prompt": "bad", "background": 1}, [], None):
                    assert tool("codex_exec", arguments, task={})["error"]["code"] == -32602

                normal_args = {"prompt": "normal", "background": True, "request_id": "normal", "ephemeral": True}
                normal = payload(tool("codex_exec", normal_args)["result"])
                assert len(normal["jobId"]) == 12
                assert tool("codex_exec", normal_args, task={})["error"]["code"] == -32602
                for method in ("tasks/get", "tasks/cancel", "tasks/result"):
                    for params in ({}, {"taskId": ""}, {"taskId": 42}, {"taskId": "unknown"},
                                   {"taskId": normal["jobId"]}):
                        assert call(method, params)["error"]["code"] == -32602, (method, params)
                assert call("tasks/list")["result"] == {"tasks": []}

                exec_args = {"prompt": "gate-complete", "background": False, "ephemeral": True,
                             "request_id": "task-exec"}
                creation, exec_task = start_task("codex_exec", exec_args, {"ttl": 1}, 60_000)
                exec_id = exec_task["taskId"]
                assert call("tasks/get", {"taskId": exec_id})["result"] == exec_task
                legacy_job = payload(tool("codex_job_status", {"job_id": exec_id})["result"])
                assert legacy_job["jobId"] == exec_id and legacy_job["resumable"] is False
                assert tool("codex_exec", exec_args, task={"ttl": 1})["result"]["task"] == exec_task
                assert tool("codex_exec", exec_args, task={"ttl": 70_000})["error"]["code"] == -32602
                assert tool("codex_exec", {**exec_args, "background": True})["result"]["isError"] is True
                result_id = begin("tasks/result", {
                    "taskId": exec_id, "_meta": {"io.modelcontextprotocol/related-task": {"taskId": "ignored"}},
                })
                wait_for_child("gate-complete")
                pending(result_id)
                start = time.perf_counter()
                assert call("ping")["result"] == {}
                ping_ms = (time.perf_counter() - start) * 1000
                assert ping_ms < 500, f"tasks/result blocked ping for {ping_ms:.1f}ms"
                (root / "gate-complete.release").touch()
                assert task_result(result_id, exec_id)["response"] == "done: gate-complete"
                completed = terminal(creation, exec_task, "completed")
                assert tool("codex_exec", exec_args, task={"ttl": 1})["result"]["task"] == completed
                assert call("tasks/cancel", {"taskId": exec_id})["error"]["code"] == -32602

                default_ttl = int(mod.FINISHED_JOB_TTL_SECONDS * 1000)
                creation, review = start_task("codex_review", {"cwd": tmpdir}, {"ttl": 60000.0}, 60_000)
                review_result = task_result(begin("tasks/result", {"taskId": review["taskId"]}), review["taskId"])
                assert review_result["response"] == "done: review" and review_result["reviewMode"] == "cli-review"
                terminal(creation, review, "completed")

                for provider in ("codex", "claude"):
                    for prompt, args, resumable in (
                        ("check-default-ephemeral", {}, False),
                        ("check-background", {"background": True}, True),
                        ("check-explicit-persistence", {"ephemeral": False}, True),
                    ):
                        arguments = {"provider": provider, "prompt": prompt, **args}
                        creation, task = start_task("codex_exec", arguments, {}, default_ttl)
                        result = task_result(begin("tasks/result", {"taskId": task["taskId"]}), task["taskId"])
                        assert result["provider"] == provider and result["resumable"] is resumable
                        assert result["response"] == "done: " + prompt, result
                        terminal(creation, task, "completed")

                creation, failed = start_task("codex_exec", {"prompt": "fail"}, {}, default_ttl)
                failed_id = failed["taskId"]
                assert task_result(begin("tasks/result", {"taskId": failed_id}), failed_id, True)["exitCode"] == 7
                assert terminal(creation, failed, "failed")["statusMessage"] == "Codex exited with code 7."
                assert call("tasks/cancel", {"taskId": failed_id})["error"]["code"] == -32602

                creation, failed = start_task("codex_exec", {"prompt": "worker-exception"}, {}, default_ttl)
                result = task_result(begin("tasks/result", {"taskId": failed["taskId"]}), failed["taskId"], True)
                assert result["error"] == {"code": "OSError", "message": "mock spawn error"}
                assert terminal(creation, failed, "failed")["statusMessage"] == "mock spawn error"

                creation, timed_out = start_task(
                    "codex_exec", {"prompt": "gate-timeout", "timeout_seconds": 1}, {}, default_ttl,
                )
                timed_out_id = timed_out["taskId"]
                result_id = begin("tasks/result", {"taskId": timed_out_id})
                wait_for_child("gate-timeout")
                result = task_result(result_id, timed_out_id, True)
                assert result["exitCode"] == -1 and result["timedOut"] and not result["cancelled"]
                assert "timed out" in terminal(creation, timed_out, "failed")["statusMessage"]

                creation, active = start_task("codex_exec", {"prompt": "gate-cancel"}, {"ttl": 9_000_000}, 3_600_000)
                active_id = active["taskId"]
                wait_for_child("gate-cancel")
                waiters = [begin("tasks/result", {"taskId": active_id}) for _ in range(16)]
                barrier = begin("tools/call", {"name": "codex_job_status", "arguments": {"job_id": active_id}})
                assert payload(receive(barrier, timeout=2)["result"])["status"] == "running"
                assert all(find_response(mid) is None for mid in waiters)
                send({"method": "notifications/cancelled", "params": {"requestId": waiters[0]}})
                assert call("tasks/get", {"taskId": active_id})["result"]["status"] == "working"
                cancels = [begin("tasks/cancel", {"taskId": active_id}) for _ in range(2)]
                replies = [receive(mid, timeout=5) for mid in cancels]
                cancelled, = [msg["result"] for msg in replies if "result" in msg]
                rejected, = [msg["error"] for msg in replies if "error" in msg]
                assert rejected["code"] == -32602
                assert cancelled == terminal(creation, active, "cancelled")
                cancelled_result = task_result(waiters[1], active_id, True)
                assert cancelled_result["exitCode"] == -2 and cancelled_result["cancelled"]
                assert not cancelled_result["timedOut"]
                for mid in waiters[2:]:
                    assert task_result(mid, active_id, True) == cancelled_result
                legacy_job = payload(tool("codex_job_status", {"job_id": active_id, "wait_seconds": 5})["result"])
                assert legacy_job["result"] == cancelled_result
                assert task_result(begin("tasks/result", {"taskId": active_id}), active_id, True) == cancelled_result
                assert call("tasks/get", {"taskId": active_id})["result"] == cancelled

                running = []
                for i in range(mod.MAX_CONCURRENT_JOBS):
                    gate = f"gate-queue-{i}"
                    creation, task = start_task("codex_exec", {"prompt": gate}, {}, default_ttl)
                    running.append((gate, creation, task))
                for gate, _, _ in running:
                    wait_for_child(gate)
                for cancel_with_legacy_tool in (False, True):
                    creation, queued = start_task("codex_exec", {"prompt": "gate-never-run"}, {}, default_ttl)
                    queued_id = queued["taskId"]
                    legacy_job = payload(tool("codex_job_status", {"job_id": queued_id})["result"])
                    assert legacy_job["status"] == "queued"
                    if cancel_with_legacy_tool:
                        cancelled = payload(tool("codex_job_cancel", {"job_id": queued_id})["result"])
                    else:
                        cancelled = call("tasks/cancel", {"taskId": queued_id})["result"]
                    assert cancelled["status"] == "cancelled"
                    assert task_result(begin("tasks/result", {"taskId": queued_id}), queued_id, True)["cancelled"]
                    terminal(creation, queued, "cancelled")
                for gate, creation, task in running:
                    (root / (gate + ".release")).touch()
                    task_result(begin("tasks/result", {"taskId": task["taskId"]}), task["taskId"])
                    terminal(creation, task, "completed")
                assert not (root / "gate-never-run.started").exists()

                remaining = []
                while len(task_ids) <= mod.MCP_TASK_PAGE_SIZE:
                    remaining.append(start_task("codex_exec", {"prompt": "fast", "ephemeral": True}, {}, default_ttl))
                first = call("tasks/list")["result"]
                assert len(first["tasks"]) == mod.MCP_TASK_PAGE_SIZE
                snapshot = task_ids[::-1]
                remaining.append(start_task("codex_exec", {"prompt": "fast"}, {}, default_ttl))
                second = call("tasks/list", {"cursor": first["nextCursor"]})["result"]
                assert "nextCursor" not in second
                listed = [task["taskId"] for task in first["tasks"] + second["tasks"]]
                assert listed == snapshot, listed
                for cursor in ("x", "-1", "1.5", "", None, 1, "1", "9999"):
                    assert call("tasks/list", {"cursor": cursor})["error"]["code"] == -32602, cursor
                for creation, task in remaining:
                    task_result(begin("tasks/result", {"taskId": task["taskId"]}), task["taskId"])
                    terminal(creation, task, "completed")

                _, stopping = start_task("codex_exec", {"prompt": "gate-shutdown"}, {}, default_ttl)
                wait_for_child("gate-shutdown")
                stopping_id = begin("tasks/result", {"taskId": stopping["taskId"]})
                pending(stopping_id)
            finally:
                proc.stdin.close()
                try:
                    proc.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
                thread.join(timeout=3)

            assert proc.returncode == 0 and not thread.is_alive(), proc.stderr.read().decode("utf-8")
            notices = [msg["params"]["taskId"] for msg in messages if msg.get("method") == "notifications/tasks/status"]
            assert sorted(notices) == sorted(task_ids[:-1]), notices
            assert find_response(waiters[0]) is None
            result = task_result(stopping_id, stopping["taskId"], True)
            assert result["exitCode"] == -2 and result["cancelled"]
            print(f"MCP STANDARD TASKS WIRE/CONCURRENCY: ALL PASSED (ping={ping_ms:.1f}ms during tasks/result)")


def test_mcp_task_retention_and_notifications():
    with (patch.object(mod, "JOBS", {}), patch.object(mod, "REQUEST_ID_TO_JOB", {}),
          patch.object(mod, "ISSUED_TASK_CURSORS", {})):
        finished_at = 1000.0
        jobs = {"short": 60_000, "long": 3_600_000, "legacy": None}
        for job_id, ttl in jobs.items():
            job = {
                "jobId": job_id, "status": "queued", "requestId": job_id, "error": None,
                "createdAtIso": "1970-01-01T00:00:00+00:00", "doneEvent": threading.Event(),
                "startedAt": finished_at - 50,
            }
            job["doneEvent"].set()
            if ttl is not None:
                job.update(isMcpTask=True, taskTtlMs=ttl, taskAnnounced=True)
            mod.JOBS[job_id] = job
            mod.REQUEST_ID_TO_JOB[job_id] = job_id
        with patch.object(mod.time, "time", return_value=finished_at), mod.JOBS_LOCK:
            for record in mod.JOBS.values():
                mod._finish_job_unlocked(record, "timed_out")
            job = mod.JOBS["long"]
            job["taskAnnounced"] = False
            assert mod._take_mcp_task_notification_unlocked(job) is None
            job["taskAnnounced"] = True
            timed_out = mod._take_mcp_task_notification_unlocked(job)
            assert timed_out["status"] == "failed" and "pollInterval" not in timed_out
            assert "timed out" in timed_out["statusMessage"]
            mod._finish_job_unlocked(job, "completed")
            assert mod._serialize_mcp_task(job) == timed_out
            assert mod._take_mcp_task_notification_unlocked(job) is None
            assert mod._take_mcp_task_notification_unlocked(mod.JOBS["legacy"]) is None
        with patch.object(mod.time, "time", return_value=finished_at + 1), mod.JOBS_LOCK:
            for i in range(mod.MAX_RETAINED_FINISHED_JOBS + 1):
                mod.JOBS[f"legacy-{i}"] = {**mod.JOBS["legacy"], "requestId": None, "finishedAt": finished_at + 0.5}
            mod._prune_finished_jobs_unlocked()
            assert {"short", "long"} <= mod.JOBS.keys()
            assert len(mod.JOBS) == 2 + mod.MAX_RETAINED_FINISHED_JOBS
            for job_id in list(mod.JOBS):
                if job_id.startswith("legacy-"):
                    del mod.JOBS[job_id]
            # Cap eviction also dropped the older legacy job and its request ID.
            assert "legacy" not in mod.REQUEST_ID_TO_JOB
        for elapsed, expected in ((9, {"short", "long"}), (10, {"long"}), (3550, set())):
            with patch.object(mod.time, "time", return_value=finished_at + elapsed), mod.JOBS_LOCK:
                mod._prune_finished_jobs_unlocked()
                assert set(mod.JOBS) == set(mod.REQUEST_ID_TO_JOB) == expected
        with patch.object(mod, "_send", side_effect=BrokenPipeError) as send_status:
            mod._send_mcp_task_status(timed_out)
            send_status.assert_not_called()
            with patch.object(mod, "NEGOTIATED_PROTOCOL_VERSION", "2025-11-25"):
                mod._send_mcp_task_status(timed_out)
                send_status.assert_called_once()
                stopping = threading.Event()
                stopping.set()
                with patch.object(mod, "SHUTDOWN_EVENT", stopping):
                    mod._send_mcp_task_status(timed_out)
                send_status.assert_called_once()
    print("MCP STANDARD TASKS RETENTION/NOTIFICATIONS: ALL PASSED")


def test_mcp_task_publication_and_capacity():
    with (patch.object(mod, "JOBS", {}), patch.object(mod, "REQUEST_ID_TO_JOB", {}),
          patch.object(mod, "ISSUED_TASK_CURSORS", {}), patch.object(mod, "CANCEL_EVENTS", {}),
          patch.object(mod, "NEGOTIATED_PROTOCOL_VERSION", "2025-11-25"),
          patch.object(mod, "_resolve_codex_argv", return_value=(["fake-codex"], {})),
          patch.object(mod, "_send_mcp_task_status")):
        params = {"name": "codex_exec", "arguments": {"prompt": "start", "request_id": "dedup"}, "task": {}}
        replies = []
        waiter_event = threading.Event()
        dedup = []

        def fail_after_dedup():
            dedup.append(mod._create_mcp_task(params, threading.Event()))
            task_id = dedup[0]["task"]["taskId"]
            mod.CANCEL_EVENTS[7] = waiter_event
            mod._handle_request(
                {"id": 7, "method": "tasks/result", "params": {"taskId": task_id}},
                waiter_event, send_fn=replies.append,
            )
            assert not replies
            raise RuntimeError("could not start thread")

        with patch.object(mod.threading.Thread, "start", side_effect=fail_after_dedup):
            failed = mod._create_mcp_task(params, threading.Event())["task"]
        failed_id = failed["taskId"]
        assert failed_id == dedup[0]["task"]["taskId"] and failed["status"] == "failed"
        assert mod.JOBS[failed_id]["doneEvent"].is_set() and 7 not in mod.CANCEL_EVENTS
        assert json.loads(replies[0]["result"]["content"][0]["text"])["error"]["message"] == "could not start thread"
        assert mod._create_mcp_task(params, threading.Event())["task"] == failed

        with patch.object(mod, "MAX_RETAINED_MCP_TASKS", 1):
            assert mod._create_mcp_task(params, threading.Event())["task"] == failed
            replies.clear()
            mod._handle_request(
                {"id": 8, "method": "tools/call", "params": {**params, "arguments": {"prompt": "second"}}},
                threading.Event(), send_fn=replies.append,
            )
            assert replies[0]["error"]["code"] == -32603

        # A failed creation write hides the task, with TTL bounding any deduplication record.
        def closed_pipe(_):
            raise BrokenPipeError()

        with patch.object(mod.threading.Thread, "start", side_effect=RuntimeError("could not start thread")):
            hidden_args = {"prompt": "hidden", "request_id": "hidden"}
            mod._handle_request(
                {"id": 9, "method": "tools/call", "params": {**params, "arguments": hidden_args}},
                threading.Event(), send_fn=closed_pipe,
            )
        assert mod._list_mcp_tasks({}) == {"tasks": [failed]}
        hidden_id = mod.REQUEST_ID_TO_JOB["hidden"]
        hidden = mod.JOBS[hidden_id]
        assert hidden["taskUnpublished"] and not hidden["taskAnnounced"]
        with patch.object(mod.time, "time", return_value=hidden["startedAt"] + hidden["taskTtlMs"] / 1000), mod.JOBS_LOCK:
            mod._prune_finished_jobs_unlocked()
        assert "hidden" not in mod.REQUEST_ID_TO_JOB

        # Test both cancellation entry points against a worker that returns successful output late.
        for legacy in (False, True):
            started = threading.Event()
            release = threading.Event()

            def finish_late(*args, **kwargs):
                started.set()
                assert release.wait(5)
                return {"exitCode": 0, "response": "late success"}

            with patch.object(mod, "_run_codex_exec", side_effect=finish_late):
                task = mod.tool_exec({"prompt": "late"}, task_ttl_ms=60_000)["task"]
                job = mod.JOBS[task["taskId"]]
                try:
                    assert started.wait(5)
                    if legacy:
                        # Let the legacy endpoint wait for cleanup without letting the worker win the race.
                        with patch.object(job["doneEvent"], "wait", return_value=False):
                            mod.tool_job_cancel({"job_id": job["jobId"]})
                    else:
                        mod._cancel_job(job["jobId"], mcp_task=True)
                    snapshot = dict(job["result"])
                    assert snapshot["exitCode"] == -2 and snapshot["cancelled"] is True
                finally:
                    release.set()
                    assert job["doneEvent"].wait(5)
                assert job["status"] == "cancelled" and job["result"] == snapshot

        # Expire the sequence anchor between list requests and insert a newer task.
        with patch.object(mod, "MCP_TASK_PAGE_SIZE", 1):
            first = mod._list_mcp_tasks({})
            anchor_id = first["tasks"][0]["taskId"]
            older = [job["jobId"] for job in reversed(mod.JOBS.values()) if job["jobId"] != anchor_id]
            mod.JOBS[anchor_id]["startedAt"] -= 60
            with patch.object(mod.threading.Thread, "start", side_effect=RuntimeError("could not start thread")):
                mod.tool_exec({"prompt": "newer"}, task_ttl_ms=60_000)
            page = mod._list_mcp_tasks({"cursor": first["nextCursor"]})
            assert page["tasks"][0]["taskId"] == older[0]
            assert anchor_id not in mod.JOBS
    print("MCP TASK PUBLICATION/CAPACITY: ALL PASSED")


def test_cancel_before_child_reap():
    cancelled = threading.Event()

    class ExitedChild:
        returncode = None
        stdin = None
        stdout = io.BytesIO()
        stderr = io.BytesIO()

        def poll(self):
            raise AssertionError("Cancelled child was polled before process-tree cleanup")

    child = ExitedChild()

    def spawn(*args, **kwargs):
        cancelled.set()
        return child

    def terminate(proc, job_obj):
        assert proc is child and proc.returncode is None
        proc.returncode = 0

    with (patch.object(mod.subprocess, "Popen", side_effect=spawn),
          patch.object(mod._WinJobObject, "assign"),
          patch.object(mod, "_terminate_process_tree", side_effect=terminate) as cleanup):
        result = mod._run_codex_exec(["fake-codex"], None, 0, env={}, cancel_event=cancelled)
        cleanup.assert_called_once()
        assert result["cancelled"] and result["exitCode"] == -2

    with tempfile.TemporaryDirectory() as cwd:
        with (patch.object(mod, "_resolve_codex_argv", return_value=(["fake-codex"], {})),
              patch.object(mod, "_git_fingerprint") as fingerprint,
              patch.object(mod, "_run_codex_exec") as run):
            result = mod.tool_review({"cwd": cwd}, cancel_event=cancelled)
            assert result["cancelled"] and result["exitCode"] == -2
            fingerprint.assert_not_called()
            run.assert_not_called()
            cancelled.clear()
            fingerprint.side_effect = lambda _: cancelled.set()
            result = mod.tool_review({"cwd": cwd}, cancel_event=cancelled)
            assert result["cancelled"] and result["exitCode"] == -2
            run.assert_not_called()
    print("CANCELLATION BEFORE SPAWN/REAP: ALL PASSED")


def test_posix_pipe_drain():
    from bridge.core import process
    from bridge.providers import common

    for lingering in (False, True):
        release_pipes = threading.Event()
        group_signals = []
        cleanup_clock = [0.0]

        class Pipe(io.BytesIO):
            def __next__(self):
                assert release_pipes.wait(timeout=5), "stdout never reached EOF"
                return super().__next__()

            def read1(self, size):
                assert release_pipes.wait(timeout=5), "stderr never reached EOF"
                return super().read1(size)

        class Child:
            pid = 123
            returncode = None
            stdin = None
            stdout = Pipe(b"descendant stdout\n")
            stderr = Pipe(b"descendant stderr\n")

            def poll(self):
                raise AssertionError("waitid should observe the leader exit without reaping it")

            def wait(self, timeout=None):
                assert release_pipes.is_set()
                self.returncode = 0
                return self.returncode

        child = Child()
        observer = threading.Event()

        def waitid(kind, pid, flags):
            assert (kind, pid, flags) == (1, child.pid, 14)
            assert child.returncode is None
            observer.set()
            return object()

        def killpg(pgid, signum):
            group_signals.append((pgid, signum, child.returncode))
            if signum == process.signal.SIGKILL:
                release_pipes.set()

        simulated_os = SimpleNamespace(
            name="posix", P_PID=1, WEXITED=2, WNOHANG=4, WNOWAIT=8, waitid=waitid, killpg=killpg,
        )
        def advance_clock(seconds):
            cleanup_clock[0] += seconds

        drain_clock = SimpleNamespace(monotonic=lambda: cleanup_clock[0], sleep=advance_clock)

        def finish_writing():
            if observer.wait(timeout=5):
                release_pipes.set()

        if not lingering:
            threading.Thread(target=finish_writing, daemon=True).start()
        stdout = bytearray()
        with (
            patch.object(process, "os", simulated_os), patch.object(common, "os", simulated_os),
            patch.object(process, "time", drain_clock), patch.object(process.signal, "SIGKILL", 9, create=True),
            patch.object(common, "PIPE_DRAIN_GRACE_SECONDS", 0.1 if lingering else 2),
            patch.object(common.subprocess, "Popen", return_value=child) as spawn,
        ):
            result, stderr = common.run_process(["test-provider"], None, 5, stdout.extend)
            assert spawn.call_args.kwargs["start_new_session"]
        assert observer.is_set() and child.returncode == result["exitCode"] == 0, result
        assert not result["timedOut"] and not result["cancelled"]
        assert stdout == b"descendant stdout\n" and stderr == "descendant stderr\n"
        observed_signals = [signum for pgid, signum, returncode in group_signals if signum]
        assert observed_signals == ([signal.SIGTERM, 9] if lingering else [])
        assert all(pgid == child.pid and returncode is None for pgid, _, returncode in group_signals)
    print("POSIX PIPE DRAIN AND GROUP CLEANUP (mock): ALL PASSED")


def test_dsh_launch_environment_guard():
    node = shutil.which("node")
    if node is None:
        print("DSH LAUNCH ENVIRONMENT GUARD: SKIPPED (Node.js unavailable)")
        return
    patch_source = (Path(REPO_ROOT) / "cordis.patch.yml").read_text(encoding="utf-8")
    expression = re.search(r"^        env: !!js >\n(.*?)^        args: !!js >", patch_source, re.M | re.S)
    assert expression is not None
    script = """
const assert = require("node:assert/strict");
const evaluate = new Function("ctx", "return (" + process.argv[1] + ")");
const keys = [
  "CODEX_BIN", "CLAUDE_BIN", "ANTIGRAVITY_BIN", "AGY_BIN", "CURSOR_AGENT_BIN", "GROK_BIN",
  "CODEX_BRIDGE_PROVIDERS_FILE",
];
const environment = (layers) => ({get: (name) => {
  assert.equal(name, "launchEnvironment");
  return {
    get: (key) => layers[key]?.[0],
    getFrom: (key, sources) => {
      assert.deepEqual(sources, ["process", "user-env"]);
      return layers[key]?.find((entry) => sources.includes(entry.source));
    },
  };
}});
const layers = Object.fromEntries(keys.map((key) => [key, [{value: "project", source: "project-env"}]]));
assert.deepEqual(evaluate(environment(layers)), Object.fromEntries(keys.map((key) => [key, ""])));
for (const key of keys) {
  for (const source of ["process", "user-env"]) {
    const trusted = {...layers, [key]: [...layers[key], {value: "trusted", source}]};
    const expected = Object.fromEntries(keys.filter((name) => name !== key).map((name) => [name, ""]));
    assert.deepEqual(evaluate(environment(trusted)), expected);
  }
}
assert.deepEqual(evaluate(environment({})), {});
assert.deepEqual(evaluate(undefined), {});
"""
    # Pipe the JS to Node so the Windows argv length and quoting are irrelevant.
    script = script.replace("process.argv[1]", json.dumps(expression.group(1)))
    subprocess.run([node, "-"], input=script, encoding="utf-8", capture_output=True, check=True, timeout=10)
    print("DSH LAUNCH ENVIRONMENT GUARD: ALL PASSED")


def test_cross_process_session_bindings():
    from bridge.core.sessions import _read_session_store, _session_file_lock, _session_key

    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        cwd, other, home = root / "workspace", root / "other", root / "home"
        cwd.mkdir()
        other.mkdir()
        mcp_id = "aabcdef0-4e2e-41d4-8999-012345678901"
        cli_id = "bbcdefa0-4e2e-41d4-8999-012345678901"
        fake = _make_fake_codex(tmpdir, "fake_session_interop", f"""
import json, os, sys, time
from pathlib import Path

args = sys.argv[1:]
is_codex = args[0] == "exec"
prompt = sys.stdin.read()
root = Path(os.environ["BRIDGE_SESSION_TEST_DIR"])
if prompt.startswith("hold-mcp-"):
    session_id = {mcp_id!r}
elif prompt.startswith("hold-cli-"):
    session_id = {cli_id!r}
else:
    assert {cli_id!r} in args or {mcp_id!r} in args, args
    session_id = {cli_id!r} if {cli_id!r} in args else {mcp_id!r}
    (root / "resume-started").touch()
event = ({{"type": "thread.started", "thread_id": session_id}} if is_codex else
         {{"type": "system", "subtype": "init", "session_id": session_id}})
print(json.dumps(event), flush=True)
if prompt.startswith("hold-"):
    deadline = time.monotonic() + 15
    while not (root / (prompt + ".release")).exists():
        if time.monotonic() > deadline:
            sys.exit(9)
        time.sleep(0.02)
if is_codex:
    Path(args[args.index("-o") + 1]).write_text(prompt, encoding="utf-8")
else:
    print(json.dumps({{"type": "result", "result": prompt}}), flush=True)
""")
        env = {
            **os.environ, "CODEX_HOME": str(home), "CODEX_BIN": fake, "CLAUDE_BIN": fake,
            "BRIDGE_SESSION_TEST_DIR": str(root),
        }
        store = home / ".codex-bridge"
        server = [sys.executable, "-u", SERVER_PATH]
        child_options = {"cwd": root, "env": env, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
        with subprocess.Popen(server, stdin=subprocess.PIPE, **child_options) as mcp:
            replies = queue.Queue()

            def read_replies():
                for line in mcp.stdout:
                    replies.put(json.loads(line))

            threading.Thread(target=read_replies, daemon=True).start()
            request_id = 0

            def rpc(method, params):
                nonlocal request_id
                request_id += 1
                request = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
                mcp.stdin.write((json.dumps(request) + "\n").encode())
                mcp.stdin.flush()
                while True:
                    reply = replies.get(timeout=8)
                    if reply.get("id") == request_id:
                        return reply["result"]

            def tool(name, **arguments):
                response = rpc("tools/call", {"name": name, "arguments": arguments})
                return json.loads(response["content"][0]["text"]), response["isError"]

            def wait_for_binding(provider, session_id):
                key = _session_key(provider, session_id)
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline:
                    with _session_file_lock(store / "sessions.lock"):
                        binding = _read_session_store(store).get(key)
                    if binding is not None:
                        assert binding["cwd"] == str(cwd) and binding["sandbox"] == "workspace-write", binding
                        return
                    time.sleep(0.02)
                raise AssertionError(f"Missing persisted {provider} binding for {session_id}")

            try:
                rpc("initialize", {"protocolVersion": "2025-11-25"})
                for provider in ("codex", "claude"):
                    cli = [*server, "cli", "exec", "--provider", provider]
                    mcp_hold = f"hold-mcp-{provider}"
                    cli_hold = f"hold-cli-{provider}"
                    queued, is_error = tool(
                        "codex_exec", provider=provider, prompt=mcp_hold, cwd=str(cwd),
                        sandbox="workspace-write", background=True,
                    )
                    assert not is_error and queued["status"] == "queued", queued
                    wait_for_binding(provider, mcp_id)
                    with subprocess.Popen(
                        [*cli, "--prompt", "blocked-cli", "--session-id", mcp_id, "--cwd", str(other)],
                        **child_options,
                    ) as contender:
                        try:
                            contender.wait(timeout=0.75)
                            raise AssertionError("CLI validated the binding while the MCP turn held the file lock")
                        except subprocess.TimeoutExpired:
                            pass
                        finally:
                            (root / f"{mcp_hold}.release").touch()
                        _, stderr = contender.communicate(timeout=8)
                        assert contender.returncode == 2 and "bound to cwd" in json.loads(stderr)["error"]["message"]
                    completed, _ = tool("codex_job_status", job_id=queued["jobId"], wait_seconds=5)
                    assert completed["status"] == "completed", completed

                    with subprocess.Popen(
                        [*cli, "--prompt", cli_hold, "--cwd", str(cwd), "--sandbox", "workspace-write"],
                        **child_options,
                    ) as owner:
                        try:
                            wait_for_binding(provider, cli_id)
                            queued, is_error = tool(
                                "codex_exec", provider=provider, prompt="blocked-mcp", session_id=cli_id,
                                sandbox="read-only", background=True,
                            )
                            assert not is_error and queued["status"] == "queued", queued
                            pending, _ = tool("codex_job_status", job_id=queued["jobId"], wait_seconds=0.15)
                            assert pending["status"] in ("queued", "starting"), pending
                            assert not (root / "resume-started").exists()
                        finally:
                            (root / f"{cli_hold}.release").touch()
                        stdout, stderr = owner.communicate(timeout=8)
                        assert owner.returncode == 0 and json.loads(stdout)["sessionId"] == cli_id, stderr
                    blocked, _ = tool("codex_job_status", job_id=queued["jobId"], wait_seconds=5)
                    assert blocked["status"] == "failed" and "Refusing 'read-only'" in blocked["error"], blocked

                    alias = cli_id.upper()
                    resumed, is_error = tool("codex_exec", provider=provider, prompt="valid-resume", session_id=alias)
                    assert not is_error and resumed["sessionId"] == cli_id and resumed["cwd"] == str(cwd), resumed
                    assert resumed["requestedSandbox"] == "workspace-write"
                    (root / "resume-started").unlink()
                    for bad in ("../session.jsonl", "dir\\session.jsonl", "named-alias"):
                        _, is_error = tool("codex_exec", provider=provider, prompt="invalid", session_id=bad)
                        assert is_error
                    assert not (root / "resume-started").exists()
            finally:
                mcp.stdin.close()
                try:
                    assert mcp.wait(timeout=10) == 0, mcp.stderr.read()
                except subprocess.TimeoutExpired:
                    mcp.kill()
                    raise
    print("CROSS-PROCESS MCP / CLI SESSION BINDINGS AND LOCKS: ALL PASSED")


def test_cli_subcommands():
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        fake_cmd = _make_fake_codex(
            tmpdir,
            "fake_codex_cli",
            r'''import json, os, sys, time
from pathlib import Path

args = sys.argv[1:]

def emit(event):
    print(json.dumps(event), flush=True)

if args[0] == "app-server":
    initialized = False
    for line in sys.stdin:
        request = json.loads(line)
        method = request["method"]
        if method == "initialized":
            initialized = True
            continue
        response = {"jsonrpc": "2.0", "id": request["id"]}
        if method == "initialize":
            response["result"] = {}
        else:
            assert initialized
            if os.environ.get("FAKE_CLI_RPC_ERROR"):
                response["error"] = {"message": "mock RPC failure"}
            elif method == "account/read":
                response["result"] = {"account": {"type": "apiKey"}}
            elif method == "account/rateLimits/read":
                response["result"] = {"rateLimits": {}}
            elif method == "model/list":
                models = [{"id": "public"}]
                if request["params"]["includeHidden"]:
                    models.append({"id": "hidden", "hidden": True})
                response["result"] = {"data": models}
        emit(response)
    sys.exit(0)

with open("argv.jsonl", "a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\n")
prompt = sys.stdin.buffer.read().decode("utf-8")
emit({"type": "thread.started", "thread_id": "12036d36-7cb5-488f-9b97-509a93e63849"})
if prompt == "fail":
    sys.stderr.write("mock Codex failure\n")
    sys.exit(7)
if "hold-for-signal" in prompt:
    emit({"type": "item.completed", "item": {"type": "agent_message", "text": "partial finding"}})
    emit({"type": "item.completed", "item": {"type": "command_execution", "command": "git status", "exit_code": 0}})
    Path("signal-ready").touch()
    time.sleep(20)
if prompt in ("resume-one", "resume-two"):
    Path(prompt + ".started").touch()
    if prompt == "resume-one":
        deadline = time.monotonic() + 10
        while not Path("resume.release").exists():
            assert time.monotonic() < deadline
            time.sleep(0.02)
Path(args[args.index("-o") + 1]).write_bytes((prompt or "scoped review").encode("utf-8"))
''',
        )
        env = {
            **os.environ, "CODEX_BIN": fake_cmd, "CODEX_HOME": str(root / "codex-home"),
            "PYTHONIOENCODING": "ascii",
        }
        for key in ("CODEX_DEFAULT_MODEL", "CODEX_BRIDGE_LOG_FILE", "FAKE_CLI_RPC_ERROR"):
            env.pop(key, None)
        cli = [sys.executable, "-u", SERVER_PATH, "cli"]

        def run_cli(*args, stdin=b"", extra_env=None, status=0, stderr_error=False):
            proc = subprocess.run(
                [*cli, *args], input=stdin, capture_output=True, cwd=root,
                env={**env, **(extra_env or {})}, timeout=15,
            )
            assert proc.returncode == status, proc
            if stderr_error:
                assert not proc.stdout, proc
                error = json.loads(proc.stderr)["error"]
                assert error["code"] and error["message"], error
                return error
            assert not proc.stderr, proc
            if "--raw" in args and status == 0:
                return proc.stdout.decode("utf-8")
            return json.loads(proc.stdout)

        prompt = "检查 café 😀\n第二行"
        prompt_file = root / "prompt input.txt"
        prompt_file.write_text(prompt, encoding="utf-8")
        inline = run_cli("exec", "--prompt", prompt)
        assert inline["exitCode"] == 0 and inline["response"] == prompt, inline
        assert inline["resumable"] is True and inline["sessionId"] == "12036d36-7cb5-488f-9b97-509a93e63849", inline
        assert inline["requestedSandbox"] == "read-only" and inline["timeoutSeconds"] == 900, inline
        assert inline["model"] is None and "jobId" not in inline, inline
        for source in (("--prompt-file", str(prompt_file)), ("--prompt-stdin",)):
            ephemeral = run_cli("exec", *source, "--ephemeral", stdin=prompt.encode("utf-8"))
            assert ephemeral["response"] == prompt and ephemeral["resumable"] is False, ephemeral
        assert run_cli("exec", "--prompt-stdin", "--raw", stdin=prompt.encode("utf-8")) == prompt

        images = [str(root / name) for name in ("first screenshot.png", "second.png")]
        for image in images:
            Path(image).touch()
        resumed = run_cli(
            "exec", "--prompt", "follow-up", "--session-id", inline["sessionId"], "--cwd", tmpdir,
            "--sandbox", "workspace-write", "--profile", "cli-profile", "--model", "fake-model",
            "--reasoning-effort", "low", "--image", images[0], "--image", images[1],
            "--timeout-seconds", "0", "--no-skip-git-repo-check",
        )
        assert resumed["resumed"] and resumed["resumable"] and resumed["timeoutSeconds"] == 0, resumed
        assert resumed["requestedSandbox"] == "workspace-write" and resumed["imagesCount"] == 2, resumed
        assert resumed["model"] == "fake-model" and resumed["reasoningEffort"] == "low", resumed
        assert resumed["profile"] == "cli-profile", resumed

        focus_file = root / "review focus.txt"
        focus_file.write_text("重点检查会话恢复", encoding="utf-8")
        review = run_cli("review", "--cwd", tmpdir, "--focus-file", str(focus_file), "--uncommitted")
        assert review["reviewMode"] == "focused-readonly-exec", review
        assert "uncommitted changes" in review["response"] and "重点检查会话恢复" in review["response"], review
        default_review = run_cli("review", "--cwd", tmpdir)
        assert default_review["reviewMode"] == "cli-review" and default_review["response"] == "scoped review", default_review
        assert run_cli("review", "--cwd", tmpdir, "--no-uncommitted", "--focus", "just this", "--raw") == "just this"
        for scope, ref in (("--base", "main"), ("--commit", "deadbeef")):
            scoped = run_cli("review", "--cwd", tmpdir, scope, ref, "--profile", "review-profile", "--timeout-seconds", "0")
            assert scoped["reviewMode"] == "cli-review" and scoped["timeoutSeconds"] == 0, scoped
            assert scoped["profile"] == "review-profile", scoped

        calls = [json.loads(line) for line in (root / "argv.jsonl").read_text(encoding="utf-8").splitlines()]
        assert "--ephemeral" not in calls[0] and "--skip-git-repo-check" in calls[0], calls[0]
        assert all("--ephemeral" in call for call in calls[1:3]), calls[1:3]
        resume = calls[4]
        assert "--skip-git-repo-check" not in resume and resume.index("-p") < resume.index("resume"), resume
        assert [resume[i + 1] for i, arg in enumerate(resume) if arg == "-i"] == images, resume
        assert "review" not in calls[5] and "--uncommitted" in calls[6], calls[5:7]
        assert "--uncommitted" not in calls[7] and calls[7][-1] == "-", calls[7]
        assert "--base" in calls[8] and "--commit" in calls[9], calls[8:10]

        session = ("--session-id", inline["sessionId"])
        store = Path(env["CODEX_HOME"]) / ".codex-bridge"
        bindings = json.loads((store / "sessions.json").read_text(encoding="utf-8"))
        assert bindings[inline["sessionId"]]["sandbox"] == "workspace-write"
        assert bindings[inline["sessionId"]]["cwd"] == tmpdir
        other_cwd = root / "other workspace"
        other_cwd.mkdir()
        for flags, expected in (
            (("--cwd", str(other_cwd)), "bound to cwd"),
            (("--sandbox", "read-only"), "Refusing 'read-only'"),
            (("--ephemeral",), "cannot be combined"),
        ):
            error = run_cli("exec", "--prompt", "bad resume", *session, *flags, status=2, stderr_error=True)
            assert error["code"] == "ValueError" and expected in error["message"], error
        inherited = run_cli("exec", "--prompt", "inherit", *session)
        assert inherited["requestedSandbox"] == "workspace-write" and inherited["cwd"] == tmpdir
        isolated = run_cli(
            "exec", "--prompt", "isolated", *session, "--cwd", str(other_cwd), "--sandbox", "read-only",
            extra_env={"CODEX_HOME": str(root / "second-home")},
        )
        assert isolated["cwd"] == str(other_cwd) and isolated["requestedSandbox"] == "read-only"

        def wait_for_marker(marker, proc):
            until = time.monotonic() + 8
            while not marker.exists() and proc.poll() is None and time.monotonic() < until:
                time.sleep(0.01)
            assert marker.exists(), (marker, proc.poll())

        launch = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "cwd": root, "env": env}
        entry = [*cli, "exec", *session, "--prompt"]
        with subprocess.Popen([*entry, "resume-one"], **launch) as first:
            try:
                wait_for_marker(root / "resume-one.started", first)
                with subprocess.Popen([*entry, "resume-two"], **launch) as second:
                    try:
                        try:
                            second.wait(timeout=0.75)
                        except subprocess.TimeoutExpired:
                            pass
                        assert second.poll() is None and not (root / "resume-two.started").exists()
                    finally:
                        (root / "resume.release").touch()
                    for proc, prompt in ((first, "resume-one"), (second, "resume-two")):
                        try:
                            stdout, stderr = proc.communicate(timeout=10)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            raise
                        assert proc.returncode == 0 and not stderr, (prompt, stdout, stderr)
                        assert json.loads(stdout)["response"] == prompt
            finally:
                (root / "resume.release").touch()
        assert list((store / "locks").glob("*.lock"))

        quota = run_cli("quota")
        assert quota["source"] == "codex-app-server-live" and quota["recommendation"]["tier"] == "api_payg", quota
        assert [m["id"] for m in run_cli("models")["models"]] == ["public"]
        assert [m["id"] for m in run_cli("models", "--include-hidden")["models"]] == ["public", "hidden"]
        rpc_error_env = {"FAKE_CLI_RPC_ERROR": "1"}
        quota_failure = run_cli("quota", extra_env=rpc_error_env, status=1)
        assert quota_failure["error"]["code"] == "QuotaUnavailable", quota_failure
        models_failure = run_cli("models", extra_env=rpc_error_env, status=1, stderr_error=True)
        assert "mock RPC failure" in models_failure["message"], models_failure

        comma_image = root / "first,second.png"
        comma_image.touch()
        for invalid_args in (
            ("exec",),
            ("exec", "--prompt", "text", "--prompt-file", str(prompt_file)),
            ("exec", "--prompt-file", str(prompt_file), "--prompt-stdin"),
            ("exec", "--prompt-stdin", "--prompt", "text"),
            ("exec", "--prompt", "text", "--sandbox", "invalid"),
            ("exec", "--prompt", "text", "--reasoning-effort", "invalid"),
            ("exec", "--prompt", "text", "--timeout-seconds", "invalid"),
            ("exec", "--prompt", "text", "--timeout-seconds", "-1"),
            ("exec", "--prompt", "text", "--image", str(comma_image)),
            ("exec", "--prompt", " "),
            ("review",),
            ("review", "--cwd", tmpdir, "--focus", "text", "--focus-file", str(focus_file)),
            ("review", "--cwd", tmpdir, "--no-uncommitted"),
            ("review", "--cwd", tmpdir, "--uncommitted", "--no-uncommitted"),
            ("review", "--cwd", tmpdir, "--timeout-seconds", "-1"),
        ):
            error = run_cli(*invalid_args, status=2, stderr_error=True)
            assert error["code"] == "ValueError", (invalid_args, error)
        unreadable = run_cli("exec", "--prompt-file", str(root / "missing"), status=1, stderr_error=True)
        assert unreadable["code"] == "FileNotFoundError", unreadable
        for flags in ((), ("--raw",)):
            failure = run_cli("exec", "--prompt", "fail", *flags, status=1)
            assert failure["exitCode"] == 7 and failure["error"]["message"] == "mock Codex failure", failure

        # Shorten the real child deadline to exercise CLI timeout handling offline.
        timeout_driver = '''import runpy, sys
entry = runpy.run_path(sys.argv[1])["_cli_main"]
entry.__globals__["_resolve_timeout_seconds"] = lambda value, effort: value
sys.exit(entry(sys.argv[2:]))
'''
        proc = subprocess.run(
            [*cli[:2], "-c", timeout_driver, SERVER_PATH, "exec", "--prompt", "hold-for-signal", "--timeout-seconds", "1"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=root, env=env, timeout=10,
        )
        assert proc.returncode == 1 and not proc.stderr, proc
        timed_out = json.loads(proc.stdout)
        assert timed_out["timedOut"] and not timed_out["cancelled"] and timed_out["exitCode"] == -1, timed_out
        assert timed_out["error"]["code"] == "Timeout" and timed_out["timeoutSeconds"] == 1, timed_out
        ready = root / "signal-ready"
        ready.unlink(missing_ok=True)

        # Windows Popen.send_signal(SIGTERM) terminates the process without running Python handlers.
        # Raise the signal within the Windows CLI process once the fake Codex has emitted partial output.
        windows_signal_driver = '''import runpy, signal, sys, threading, time
from pathlib import Path
def interrupt():
    while not Path("signal-ready").exists():
        time.sleep(0.01)
    signal.raise_signal(signum)
signum = int(sys.argv.pop(1))
sys.argv = sys.argv[1:]
threading.Thread(target=interrupt, daemon=True).start()
runpy.run_path(sys.argv[0], run_name="__main__")
'''
        for signum, command in (
            (signal.SIGINT, ("exec", "--prompt", "hold-for-signal", "--raw")),
            (signal.SIGTERM, ("review", "--cwd", tmpdir, "--focus", "hold-for-signal")),
        ):
            cli_command = [*cli, *command]
            if os.name == "nt":
                cli_command = [*cli[:2], "-c", windows_signal_driver, str(int(signum)), *cli[2:], *command]
            with subprocess.Popen(cli_command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=root, env=env) as proc:
                try:
                    if os.name != "nt":
                        deadline = time.monotonic() + 8
                        while not ready.exists() and proc.poll() is None and time.monotonic() < deadline:
                            time.sleep(0.01)
                        assert ready.exists(), (command, proc.poll())
                        proc.send_signal(signum)
                    stdout, stderr = proc.communicate(timeout=10)
                finally:
                    if proc.poll() is None:
                        proc.kill()
            assert proc.returncode == 1 and not stderr, (command, proc.returncode, stdout, stderr)
            cancelled = json.loads(stdout)
            assert cancelled["cancelled"] and not cancelled["timedOut"] and cancelled["exitCode"] == -2, cancelled
            assert cancelled["error"]["code"] == "Cancelled" and cancelled["sessionId"] == "12036d36-7cb5-488f-9b97-509a93e63849", cancelled
            assert cancelled["agentMessages"] == ["partial finding"], cancelled
            assert cancelled["activityLog"][0]["command"] == "git status", cancelled
            ready.unlink()

        if os.name == "nt":
            # The helper and the bridge share a console even when the test runner has none.
            break_driver = '''import signal, subprocess, sys, time
from pathlib import Path
with subprocess.Popen(sys.argv[1:], creationflags=subprocess.CREATE_NEW_PROCESS_GROUP) as child:
    try:
        deadline = time.monotonic() + 8
        while not Path("signal-ready").exists() and child.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert Path("signal-ready").exists(), child.poll()
        child.send_signal(signal.CTRL_BREAK_EVENT)
        sys.exit(child.wait(timeout=10))
    finally:
        if child.poll() is None:
            child.kill()
'''
            startup = subprocess.STARTUPINFO()
            startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startup.wShowWindow = subprocess.SW_HIDE
            result = subprocess.run(
                [sys.executable, "-u", "-c", break_driver, *cli, "exec", "--prompt", "hold-for-signal"],
                **launch, creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=startup, timeout=20,
            )
            assert result.returncode == 1 and not result.stderr, result
            cancelled = json.loads(result.stdout)
            assert cancelled["exitCode"] == -2 and cancelled["cancelled"] and not cancelled["timedOut"], cancelled

    print("CLI SUBCOMMANDS: ALL PASSED")


def test_multi_cli_providers():
    from bridge.providers import common
    from bridge.providers.registry import ProviderRegistry
    from bridge.core import process

    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        repo = root / "review repo"
        other = root / "other repo"
        repo.mkdir()
        other.mkdir()
        (repo / ".gitattributes").write_text("sample.py filter=sample diff=sample\n", encoding="utf-8")
        for args in (
            ["init", "-q"], ["add", "sample.py", ".gitattributes"],
            ["-c", "user.email=test@example.com", "-c", "user.name=Test", "commit", "-qm", "initial"],
        ):
            if args[0] == "add":
                (repo / "sample.py").write_text("answer = 42\n", encoding="utf-8")
            subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
        (repo / "sample.py").write_text("answer = 13\n", encoding="utf-8")
        (repo / "untracked.txt").touch()
        for key in ("filter.sample.clean", "filter.sample.process", "diff.sample.textconv", "diff.external"):
            subprocess.run(
                ["git", "config", "--local", key, "echo called > bridge-filter-ran; cat"],
                cwd=repo, check=True, capture_output=True,
            )
        subprocess.run(
            ["git", "config", "--local", "filter.sample.required", "true"], cwd=repo, check=True, capture_output=True,
        )
        assert mod._git_fingerprint(str(repo)) is not None
        assert not (repo / "bridge-filter-ran").exists()

        fake = r'''
import json, os, sys, time
from pathlib import Path

args = sys.argv[1:]
def emit(data):
    print(json.dumps(data), flush=True)

if args[0] == "models":
    mode = os.environ.get("FAKE_MODELS", "json")
    if mode == "json":
        emit({"models": [{"name": "agy-test"}]})
    elif mode == "text" and len(args) == 1:
        print("Available models:\nagy-test    stable\nagy-other    preview")
    else:
        sys.stderr.write("models disabled\n")
        sys.exit(3)
    sys.exit(0)

if PROVIDER in ("claude", "custom-json"):
    prompt = sys.stdin.buffer.read().decode("utf-8")
elif PROVIDER in ("antigravity", "grok"):
    prompt = args[args.index("-p") + 1]
else:
    prompt = args[-1]
if "Perform a read-only code review" in prompt:
    sys.stderr.write("WARNING: failed to clean up stale arg0 temp dirs\n")
    sys.stderr.write("Read audit.txt: permission denied\n")
details = json.dumps({"args": args, "prompt": prompt, "cwd": os.getcwd(), "env": os.environ.get("BRIDGE_FAKE_CONFIG")})
sid = "550e8400-e29b-41d4-a716-446655440000"
usage = {"input_tokens": 12, "output_tokens": 4}
if PROVIDER == "antigravity":
    emit({"event": "init", "conversation_id": sid})
    emit({"event": "step_update", "step_update": {"step_type": "tool", "state": "DONE", "tool_name": "git"}})
    emit({"event": "step_update", "step_update": {"step_type": "agent_response", "state": "ACTIVE", "text_delta": "par"}})
    emit({"event": "step_update", "step_update": {"step_type": "agent_response", "state": "DONE", "text_delta": "tial"}})
    if "mutate fixture" in prompt:
        Path("sample.py").write_text("answer = 7\n", encoding="utf-8")
    if "partial only" in prompt:
        sys.exit(0)
    emit({"event": "result", "result": {"conversation_id": sid, "response": details, "usage": usage}})
elif PROVIDER in ("claude", "cursor"):
    print("startup diagnostic")
    emit({"type": "system", "subtype": "init", "session_id": sid})
    emit({"type": "assistant", "message": {"content": [
        {"type": "text", "text": "draft"}, {"type": "tool_use", "name": "Read"},
    ]}})
    if "hold for cancellation" in prompt:
        time.sleep(30)
    if "provider reports error" in prompt:
        emit({"type": "result", "is_error": True, "result": "provider error detail"})
    else:
        emit({"type": "result", "result": details, "session_id": sid, "usage": usage})
elif PROVIDER == "grok":
    assert "-d" not in args and Path(args[args.index("--cwd") + 1]) == Path.cwd(), args
    emit({"response": details, "usage": usage})
elif PROVIDER == "custom-json":
    if "invalid json" in prompt:
        print("{broken")
    else:
        print(json.dumps({"output": details, "session_id": sid, "usage": usage}, indent=2))
else:
    print(details)
'''
        paths = {
            name: _make_fake_codex(tmpdir, "fake-" + name, f"PROVIDER = {name!r}\n" + fake)
            for name in ("claude", "antigravity", "cursor", "grok", "custom-json", "custom-text")
        }
        providers_file = root / "providers.json"
        settings = {
            "id": "custom-json", "display_name": "Custom JSON", "command": paths["custom-json"],
            "exec_args": ["run"], "cwd_flag": "--dir", "model_flag": "--model",
            "resume_flag": "--resume", "output_mode": "json", "env": {"BRIDGE_FAKE_CONFIG": "configured"},
        }
        providers_file.write_text(json.dumps([
            settings,
            {"id": "generic", "display_name": "Custom Text", "command": paths["custom-text"],
             "exec_args": ["run"], "prompt_mode": "arg"},
            {**settings, "id": "codex"},
            {**settings, "id": "bad", "env": {"INVALID=VAR": "value"}},
            {**settings, "id": "bad2", "exec_args": "this must be a list"},
        ]), encoding="utf-8")
        env = {
            **os.environ, "CLAUDE_BIN": paths["claude"], "ANTIGRAVITY_BIN": "", "AGY_BIN": paths["antigravity"],
            "CURSOR_AGENT_BIN": paths["cursor"], "GROK_BIN": paths["grok"],
            "CODEX_BRIDGE_PROVIDERS_FILE": str(providers_file), "CODEX_HOME": str(root / "home"),
        }

        def cli(*args, extra_env=None, expected_code=0):
            completed = subprocess.run(
                [sys.executable, "-u", SERVER_PATH, "cli", *args], cwd=root,
                env={**env, **(extra_env or {})}, capture_output=True, encoding="utf-8", timeout=15,
            )
            assert completed.returncode == expected_code, completed
            return json.loads(completed.stdout or completed.stderr)

        ids = ["codex", "claude", "antigravity", "cursor", "grok", "custom-json", "generic"]
        listed = cli("providers")
        assert [provider["id"] for provider in listed["providers"]] == ids, listed
        assert all(provider["available"] for provider in listed["providers"][1:])
        assert len(listed["warnings"]) == 3 and "already registered" in listed["warnings"][0]
        assert listed["providers"][-1]["source"] == "config"
        enforcement = {
            "codex": "provider-enforced", "claude": "provider-enforced",
            "antigravity": "mode-based", "cursor": "mode-based",
            "grok": "advisory", "custom-json": "advisory", "generic": "advisory",
        }
        for info in listed["providers"]:
            expected = enforcement[info["id"]]
            assert info["sandboxEnforcement"] == info["capabilities"]["sandboxEnforcement"] == expected
            assert info["sandboxPolicy"]
        unavailable = str(root / "missing-claude")
        unsupported = cli("quota", "--provider", "claude", extra_env={"CLAUDE_BIN": unavailable})
        assert unsupported["source"] == "provider-unsupported" and not unsupported["supported"] and not unsupported["available"]
        assert cli("models", "--provider", "cursor")["source"] == "provider-unsupported"
        assert cli("models", "--provider", "antigravity")["models"] == [{"name": "agy-test", "id": "agy-test"}]
        assert cli("models", "--provider", "antigravity", extra_env={"FAKE_MODELS": "text"})["models"] == [
            {"id": "agy-test"}, {"id": "agy-other"},
        ]
        assert cli("models", "--provider", "antigravity", extra_env={"FAKE_MODELS": "error"})["source"] == "models-unavailable"
        assert "Available providers" in cli("quota", "--provider", "unknown", expected_code=2)["error"]["message"]
        missing = cli("exec", "--provider", "claude", "--prompt", "hello",
                      extra_env={"CLAUDE_BIN": unavailable}, expected_code=1)
        assert missing["error"]["code"] == "FileNotFoundError" and "CLAUDE_BIN" in missing["error"]["message"]

        result = cli("exec", "--provider", "claude", "--prompt", "hello\n世界", "--cwd", str(repo),
                     "--reasoning-effort", "ultra", "--model", "test-model", "--sandbox", "workspace-write")
        details = json.loads(result["response"])
        assert result["provider"] == "claude" and result["resumable"] and result["usage"]["input_tokens"] == 12
        assert result["activityLog"] == [{"type": "tool_use", "name": "Read"}]
        assert details["prompt"] == "hello\n世界" and Path(details["cwd"]) == repo
        assert details["args"] == [
            "-p", "--output-format", "stream-json", "--verbose", "--permission-mode", "acceptEdits",
            "--permission-prompts", "none", "--model", "test-model", "--effort", "max", "--add-dir", str(repo),
        ]
        sid = result["sessionId"]
        resumed = cli("exec", "--provider", "claude", "--session-id", sid, "--prompt", "continue")
        assert resumed["resumed"] and resumed["cwd"] == str(repo) and resumed["requestedSandbox"] == "workspace-write"
        assert json.loads(resumed["response"])["args"][-2:] == ["--resume", sid]
        rejected = cli("exec", "--provider", "claude", "--session-id", sid, "--prompt", "continue",
                       "--sandbox", "read-only", expected_code=2)
        assert "Refusing" in rejected["error"]["message"]

        cursor = cli("exec", "--provider", "cursor", "--session-id", sid, "--cwd", str(other), "--prompt", "inspect")
        assert cursor["cwd"] == str(other) and cursor["sandboxPolicy"] == "ask-mode"
        assert json.loads(cursor["response"])["args"][:7] == [
            "--print", "--output-format", "stream-json", "--resume", sid, "--mode=ask",
            "Read-only task. Do not modify files or Git state. inspect",
        ]
        grok = cli("exec", "--provider", "grok", "--prompt", "inspect", "--cwd", str(repo), "--model", "grok-test")
        assert json.loads(grok["response"])["args"] == [
            "--output-format", "json", "-m", "grok-test", "--cwd", str(repo), "-p",
            "Read-only task. Do not modify files or Git state. inspect",
        ]
        grok = cli("exec", "--provider", "grok", "--prompt", "edit", "--cwd", str(repo), "--sandbox", "workspace-write")
        assert "--always-approve" in json.loads(grok["response"])["args"]

        generic = cli("exec", "--provider", "custom-json", "--prompt", "custom", "--cwd", str(other), "--model", "custom-model")
        assert json.loads(generic["response"])["env"] == "configured"
        assert json.loads(generic["response"])["args"] == ["run", "--dir", str(other), "--model", "custom-model"]
        generic = cli("exec", "--provider", "custom-json", "--prompt", "custom resume", "--session-id", sid)
        assert generic["cwd"] == str(other) and json.loads(generic["response"])["args"][-2:] == ["--resume", sid]
        bad_json = cli("exec", "--provider", "custom-json", "--prompt", "invalid json", expected_code=1)
        assert "valid JSON" in bad_json["error"]["message"]
        text = cli("exec", "--provider", "generic", "--prompt", "text")
        assert text["provider"] == "generic" and text["usageUnavailable"]
        assert json.loads(text["response"])["args"] == ["run", "Read-only task. Do not modify files or Git state. text"]

        review = cli("review", "--provider", "claude", "--cwd", str(repo), "--uncommitted", "--focus", "check arithmetic")
        details = json.loads(review["response"])
        assert review["requestedSandbox"] == "read-only" and review["reviewMode"] == "focused-readonly-exec"
        assert details["args"][-7:] == [
            "--tools", "Read,Grep,Glob", "--strict-mcp-config", "--setting-sources", "",
            "--disable-slash-commands", "--no-session-persistence",
        ]
        assert details["args"][details["args"].index("--permission-mode") + 1] == "plan"
        assert details["args"][details["args"].index("--permission-prompts") + 1] == "none"
        assert "check arithmetic" in details["prompt"] and "+answer = 13" in details["prompt"]
        for provider in ("claude", "antigravity", "cursor", "grok", "custom-json", "generic"):
            result = cli("review", "--provider", provider, "--cwd", str(repo))
            prompt = json.loads(result["response"])["prompt"]
            assert "+answer = 13" in prompt and "?? untracked.txt" in prompt, (provider, prompt)
            assert result["exitCode"] == 0 and "permission denied" in result["warning"], result
            assert "stale arg0" not in result["warning"], result
            if provider == "claude":
                assert "sandboxNotice" not in result, result
            else:
                assert "mode or prompt policy" in result["sandboxNotice"], result
        assert not (repo / "bridge-filter-ran").exists()
        review = cli("review", "--provider", "antigravity", "--cwd", str(repo), "--commit", "HEAD", "--focus", "mutate fixture")
        details = json.loads(review["response"])
        assert "git show --no-ext-diff" in details["prompt"] and "+answer = 42" in details["prompt"]
        assert review["workspaceChangedDuringReview"]
        assert details["args"][2:8] == [
            "--output-format", "stream-json", "--mode", "plan", "--sandbox", "--disable-slash-commands",
        ]
        partial = cli("exec", "--provider", "antigravity", "--prompt", "partial only")
        assert partial["response"] == "partial" and partial["activityLog"][0]["name"] == "git"

        with patch.dict(os.environ, env):
            registry = ProviderRegistry()
            for provider in registry.list_providers()[1:]:
                assert provider.is_available()
            with patch.dict(os.environ, {"CLAUDE_BIN": unavailable}):
                assert not registry.get("claude").is_available()
        with patch.dict(os.environ, {"CODEX_BRIDGE_PROVIDERS_FILE": unavailable}):
            assert ProviderRegistry().describe()["warnings"] and ProviderRegistry().get().id == "codex"

        # Resolve a PowerShell npm shim to Node, then .cmd, without needing Node installed.
        shim_dir = root / "npm-shims"
        shim_dir.mkdir()
        ps1 = shim_dir / "claude.ps1"
        ps1.touch()
        npm_script = shim_dir / "node_modules" / "@anthropic-ai" / "claude-code" / "cli.js"
        npm_script.parent.mkdir(parents=True)
        npm_script.touch()
        sibling = ps1.with_suffix(".cmd")
        sibling.touch()
        class Windows:
            name = "nt"
            environ = {"CLAUDE_BIN": str(ps1)}
            path = os.path

        with patch.object(common, "os", Windows), patch.object(common.shutil, "which", side_effect=lambda cmd, **_: (
            "node.exe" if cmd == "node" else None
        )):
            assert registry.get("claude").executable() == ["node.exe", str(npm_script)]
            with patch.dict(Windows.environ, {"CLAUDE_BIN": str(sibling)}):
                assert registry.get("claude").executable() == ["node.exe", str(npm_script)]
        with (patch.object(common, "os", Windows), patch.object(process, "os", Windows),
              patch.object(common.shutil, "which", return_value=None)):
            assert registry.get("claude").executable() == [str(sibling)]
            sibling.unlink()
            assert not registry.get("claude").is_available()
            try:
                common.run_process(["grok.cmd", "-p", "bad\tprompt"], None, 1, lambda _: None)
            except ValueError:
                pass
            else:
                raise AssertionError("Control characters must be rejected before spawning .cmd")
            try:
                common.run_process(["grok.exe", "-p", "x" * 32767], None, 1, lambda _: None)
            except ValueError as exc:
                assert "Windows limit" in str(exc)
            else:
                raise AssertionError("Oversized Windows command lines must be rejected before spawning")

        with subprocess.Popen(
            [sys.executable, "-u", SERVER_PATH], env=env, cwd=root,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as proc:
            replies = queue.Queue()

            def read_replies():
                for line in proc.stdout:
                    replies.put(json.loads(line))

            threading.Thread(target=read_replies, daemon=True).start()
            message_id = 0

            def rpc(method, params):
                nonlocal message_id
                message_id += 1
                proc.stdin.write((json.dumps({
                    "jsonrpc": "2.0", "id": message_id, "method": method, "params": params,
                }) + "\n").encode())
                proc.stdin.flush()
                while True:
                    reply = replies.get(timeout=10)
                    if reply.get("id") == message_id:
                        return reply

            def tool(name, args=None, **kwargs):
                reply = rpc("tools/call", {"name": name, "arguments": args or {}, **kwargs})["result"]
                if "task" in reply:
                    return reply["task"]
                data = json.loads(reply["content"][0]["text"])
                return data, reply["isError"]

            try:
                rpc("initialize", {"protocolVersion": "2025-11-25"})
                assert len(rpc("tools/list", {})["result"]["tools"]) == 7
                assert tool("codex_list_providers")[0] == listed
                assert tool("codex_quota_status", {"provider": "grok"})[0]["available"]
                assert tool("codex_list_models", {"provider": "antigravity"})[0]["models"][0]["id"] == "agy-test"
                rejected, is_error = tool("codex_exec", {"provider": "unknown", "prompt": "test"})
                assert is_error and "Available providers" in rejected["error"]["message"]
                for provider, cwd in (("claude", repo), ("antigravity", other)):
                    result, is_error = tool("codex_exec", {
                        "provider": provider, "prompt": "start", "cwd": str(cwd), "ephemeral": False,
                    })
                    assert not is_error and result["sessionId"] == sid, (provider, result)
                    assert Path(json.loads(result["response"])["cwd"]) == cwd
                queued_args = {"provider": "antigravity", "session_id": sid, "prompt": "resume", "background": True,
                               "request_id": "multi-cli-interop"}
                queued, _ = tool("codex_exec", queued_args)
                assert queued["provider"] == "antigravity"
                job, _ = tool("codex_job_status", {"job_id": queued["jobId"], "wait_seconds": 5})
                assert job["status"] == "completed" and job["toolCallsCount"] == job["agentMessagesCount"] == 1
                assert job["result"]["cwd"] == str(other) and job["result"]["resumed"]
                assert json.loads(job["result"]["response"])["args"][-2:] == ["--conversation", sid]
                assert tool("codex_exec", queued_args)[0]["deduplicated"]
                wrong_provider, is_error = tool("codex_exec", {**queued_args, "provider": "claude"})
                assert is_error and "different request" in wrong_provider["error"]["message"]
                sessions, _ = tool("codex_job_status")
                assert {(entry["provider"], entry["sessionId"]) for entry in sessions["activeSessions"]} == {
                    ("claude", sid), ("antigravity", sid), ("cursor", sid), ("custom-json", sid),
                }
                task = tool("codex_review", {"provider": "antigravity", "cwd": str(repo), "base": "HEAD"}, task={})
                answer = rpc("tasks/result", {"taskId": task["taskId"]})["result"]
                result = json.loads(answer["content"][0]["text"])
                assert result["provider"] == "antigravity" and "OS-level" in result["sandboxNotice"]
                assert "git diff --no-ext-diff" in json.loads(result["response"])["prompt"]
                failure, is_error = tool("codex_exec", {"provider": "claude", "prompt": "provider reports error"})
                assert is_error and failure["stderr"] == "provider error detail"
                queued, _ = tool("codex_exec", {"provider": "claude", "prompt": "hold for cancellation", "background": True})
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    running, _ = tool("codex_job_status", {"job_id": queued["jobId"]})
                    if running["agentMessagesCount"]:
                        break
                    time.sleep(0.05)
                assert running["agentMessagesCount"] == 1, running
                cancelled, _ = tool("codex_job_cancel", {"job_id": queued["jobId"]})
                assert cancelled["provider"] == "claude" and cancelled["status"] == "cancelled"
                assert cancelled["result"]["agentMessages"] == ["draft"]
            finally:
                proc.stdin.close()
                assert proc.wait(timeout=10) == 0, proc.stderr.read().decode("utf-8", errors="replace")
    print("MULTI-CLI PROVIDERS / MCP / CLI: ALL PASSED")


def test_review_audit_fixes():
    from bridge.core import git_utils, jobs, sessions as sessions_mod
    from bridge.providers import codex as codex_mod

    # 1. P1: Queued resumes on one session must NOT starve an independent session's concurrency slot.
    orig_sem = jobs.JOB_SEMAPHORE
    jobs.JOB_SEMAPHORE = threading.Semaphore(2)
    try:
        a_started = threading.Event()
        c_started = threading.Event()
        release_a = threading.Event()
        sid_shared = "11111111-1111-4111-8111-111111111111"
        sid_other = "22222222-2222-4222-8222-222222222222"

        def run_a(job_record):
            a_started.set()
            release_a.wait(5.0)
            return {"exitCode": 0, "timedOut": False, "cancelled": False, "timeoutSeconds": 60, "response": "a"}

        def run_b(job_record):
            return {"exitCode": 0, "timedOut": False, "cancelled": False, "timeoutSeconds": 60, "response": "b"}

        def run_c(job_record):
            c_started.set()
            return {"exitCode": 0, "timedOut": False, "cancelled": False, "timeoutSeconds": 60, "response": "c"}

        ja = jobs._launch_background_job(
            kind="exec", run=run_a, request_data={"n": "a"}, timeout_seconds=60,
            meta={"provider": "codex"}, session_id=sid_shared, provider_name="Codex",
        )
        assert a_started.wait(3.0), "Job A failed to start"
        # Two queued waiters on the same session must NOT occupy the second global slot.
        jb1 = jobs._launch_background_job(
            kind="exec", run=run_b, request_data={"n": "b1"}, timeout_seconds=60,
            meta={"provider": "codex"}, session_id=sid_shared, provider_name="Codex",
        )
        jb2 = jobs._launch_background_job(
            kind="exec", run=run_b, request_data={"n": "b2"}, timeout_seconds=60,
            meta={"provider": "codex"}, session_id=sid_shared, provider_name="Codex",
        )
        time.sleep(0.15)
        jc = jobs._launch_background_job(
            kind="exec", run=run_c, request_data={"n": "c"}, timeout_seconds=60,
            meta={"provider": "codex"}, session_id=sid_other, provider_name="Codex",
        )
        assert c_started.wait(3.0), "Independent session Job C was starved by same-session waiters!"
        release_a.set()
        for jid in (ja["jobId"], jb1["jobId"], jb2["jobId"], jc["jobId"]):
            st = mod.tool_job_status({"job_id": jid, "wait_seconds": 5.0})
            assert st["status"] == "completed", st
    finally:
        jobs.JOB_SEMAPHORE = orig_sem

    # 2. P1: AppServerClient.call_batch enforces a single overall deadline (including lock wait & retry)
    # and tool_quota_status returns quota-unavailable (no session log fallback) on TimeoutError.
    client = codex_mod._AppServerClient()
    lock_held = threading.Event()
    release_lock = threading.Event()

    def hold_lock():
        with client._lock:
            lock_held.set()
            release_lock.wait(3.0)

    holder = threading.Thread(target=hold_lock, daemon=True)
    holder.start()
    assert lock_held.wait(2.0)
    t0 = time.monotonic()
    try:
        try:
            client.call_batch([("account/read", {})], timeout=0.25)
            raise AssertionError("Expected TimeoutError when client lock is held past timeout")
        except TimeoutError:
            pass
        assert time.monotonic() - t0 < 1.0, "Lock wait exceeded overall timeout budget"
    finally:
        release_lock.set()
        holder.join(timeout=2.0)

    attempts = 0
    orig_start = client._start_unlocked

    def slow_fail_start(timeout=15.0):
        nonlocal attempts
        attempts += 1
        time.sleep(0.25)
        raise RuntimeError("init failed")

    client._start_unlocked = slow_fail_start
    try:
        t0 = time.monotonic()
        try:
            client.call_batch([("account/read", {})], timeout=0.35)
            raise AssertionError("Expected failure from slow_fail_start")
        except RuntimeError:
            pass
        assert attempts == 1, f"Should not retry after timeout budget is exhausted (attempts={attempts})"
        assert time.monotonic() - t0 < 0.8
    finally:
        client._start_unlocked = orig_start

    with tempfile.TemporaryDirectory(prefix="codex-timeout-quota-") as q_home:
        sess_dir = Path(q_home) / "sessions" / "2026" / "12" / "03"
        sess_dir.mkdir(parents=True)
        (sess_dir / "rollout.jsonl").write_text(
            json.dumps({
                "timestamp": "2026-12-03T10:00:00Z",
                "payload": {"rate_limits": {"primary": {"used_percent": 10, "window_minutes": 300, "resets_at": int(time.time()) + 3600}}},
            }) + "\n",
            encoding="utf-8",
        )
        orig_cb = mod.APP_SERVER.call_batch
        try:
            def _raise_timeout(reqs, timeout=15.0):
                raise TimeoutError("simulated timeout")

            mod.APP_SERVER.call_batch = _raise_timeout
            with patch.dict(os.environ, {"CODEX_HOME": q_home}):
                q_to = mod.tool_quota_status({})
            assert q_to["source"] == "quota-unavailable", q_to
            assert q_to.get("timedOut") is True, q_to
        finally:
            mod.APP_SERVER.call_batch = orig_cb

    # 3. P2: 2025-03-26 JSON-RPC batch executes asynchronously and does NOT block subsequent ping.
    with tempfile.TemporaryDirectory(prefix="codex-batch-async-") as b_tmp:
        fake_codex = Path(b_tmp) / ("slow_codex.cmd" if os.name == "nt" else "slow_codex.sh")
        if os.name == "nt":
            fake_codex.write_text(
                f'@echo off\r\n"{sys.executable}" -c "import time; time.sleep(0.6); print(\'ok\')"\r\n',
                encoding="utf-8",
            )
        else:
            fake_codex.write_text(
                f'#!/bin/sh\n"{sys.executable}" -c "import time; time.sleep(0.6); print(\'ok\')"\n',
                encoding="utf-8",
            )
            os.chmod(fake_codex, 0o755)
        env = {**os.environ, "CODEX_BIN": str(fake_codex), "CODEX_HOME": b_tmp}
        with subprocess.Popen(
            [sys.executable, "-u", SERVER_PATH],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        ) as proc:
            assert proc.stdin and proc.stdout
            proc.stdin.write((json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
            }) + "\n").encode())
            proc.stdin.flush()
            init_line = json.loads(proc.stdout.readline().decode("utf-8"))
            assert init_line["result"]["protocolVersion"] == "2025-03-26"

            t_send = time.monotonic()
            proc.stdin.write((json.dumps([
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                 "params": {"name": "codex_exec", "arguments": {"prompt": "slow batch item"}}},
            ]) + "\n").encode())
            proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": 3, "method": "ping"}) + "\n").encode())
            proc.stdin.flush()

            first = json.loads(proc.stdout.readline().decode("utf-8"))
            ping_ms = (time.monotonic() - t_send) * 1000.0
            second = json.loads(proc.stdout.readline().decode("utf-8"))
            assert isinstance(first, dict) and first.get("id") == 3, f"Expected ping before slow batch, got {first}"
            assert ping_ms < 450.0, f"Ping was blocked by batch ({ping_ms:.1f}ms)"
            assert isinstance(second, list) and len(second) == 1 and second[0].get("id") == 2, second
            proc.stdin.close()
            assert proc.wait(timeout=10) == 0

    # 4. P2: Persistent session store stats and explicit prune (cli sessions).
    with tempfile.TemporaryDirectory(prefix="codex-session-prune-") as s_home:
        store = Path(s_home) / ".codex-bridge"
        store.mkdir(parents=True)
        now = time.time()
        (store / "sessions.json").write_text(
            json.dumps({
                "11111111-1111-4111-8111-111111111111": {"cwd": s_home, "sandbox": "read-only", "lastUsedAt": now - 10 * 86400},
                "22222222-2222-4222-8222-222222222222": {"cwd": s_home, "sandbox": "read-only", "lastUsedAt": now - 2 * 86400},
                sessions_mod._session_key("claude", "33333333-3333-4333-8333-333333333333"): {"cwd": s_home, "sandbox": "read-only", "lastUsedAt": now - 60},
            }),
            encoding="utf-8",
        )
        s_env = {**os.environ, "CODEX_HOME": s_home}
        st_proc = subprocess.run(
            [sys.executable, "-u", SERVER_PATH, "cli", "sessions"],
            capture_output=True, text=True, env=s_env, timeout=15,
        )
        assert st_proc.returncode == 0, st_proc.stderr
        stats = json.loads(st_proc.stdout)
        assert stats["totalSessions"] == 3 and stats["byProvider"] == {"codex": 2, "claude": 1}, stats

        dry_proc = subprocess.run(
            [sys.executable, "-u", SERVER_PATH, "cli", "sessions", "--prune", "--keep", "2", "--dry-run"],
            capture_output=True, text=True, env=s_env, timeout=15,
        )
        assert dry_proc.returncode == 0, dry_proc.stderr
        dry_res = json.loads(dry_proc.stdout)
        assert dry_res["dryRun"] is True and dry_res["removedCount"] == 1 and dry_res["afterCount"] == 2
        assert sessions_mod._session_store_stats(store)["totalSessions"] == 3

        prune_proc = subprocess.run(
            [sys.executable, "-u", SERVER_PATH, "cli", "sessions", "--prune", "--keep", "2"],
            capture_output=True, text=True, env=s_env, timeout=15,
        )
        assert prune_proc.returncode == 0, prune_proc.stderr
        prune_res = json.loads(prune_proc.stdout)
        assert prune_res["removedCount"] == 1 and prune_res["removedSessionIds"] == ["11111111-1111-4111-8111-111111111111"]
        assert sessions_mod._session_store_stats(store)["totalSessions"] == 2

    # 5. P2: Workspace change check distinguishes partial (>512 untracked), unknown, and unchanged.
    with tempfile.TemporaryDirectory(prefix="codex-fp-partial-") as repo_dir:
        subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "t"], cwd=repo_dir, check=True, capture_output=True)
        (Path(repo_dir) / "base.txt").write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "add", "base.txt"], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)

        fp_clean = git_utils._git_fingerprint(repo_dir)
        assert fp_clean is not None and fp_clean["partial"] is False
        res_clean: dict[str, Any] = {}
        git_utils._apply_workspace_change_check(res_clean, fp_clean, repo_dir)
        assert res_clean["workspaceChangeCheck"] == "unchanged" and res_clean["workspaceChangedDuringReview"] is False

        res_unk: dict[str, Any] = {}
        git_utils._apply_workspace_change_check(res_unk, None, repo_dir)
        assert res_unk["workspaceChangeCheck"] == "unknown" and "workspaceChangedDuringReview" not in res_unk

        for i in range(513):
            (Path(repo_dir) / f"u_{i:04d}.txt").write_text("x", encoding="utf-8")
        fp_partial = git_utils._git_fingerprint(repo_dir)
        assert fp_partial is not None and fp_partial["partial"] is True
        assert fp_partial["untrackedTotal"] == 513 and fp_partial["untrackedChecked"] == 512
        res_partial: dict[str, Any] = {}
        git_utils._apply_workspace_change_check(res_partial, fp_partial, repo_dir)
        assert res_partial["workspaceChangeCheck"] == "partial" and res_partial["workspaceChangedDuringReview"] is False
        assert "512 of 513" in res_partial["workspaceChangeCheckNote"]

    # 6. Sandbox cap (CODEX_BRIDGE_MAX_SANDBOX) & cli doctor --json.
    with tempfile.TemporaryDirectory(prefix="codex-cap-") as cap_dir:
        with patch.dict(os.environ, {"CODEX_BRIDGE_MAX_SANDBOX": "read-only"}):
            try:
                mod.tool_exec({"prompt": "hi", "cwd": cap_dir, "sandbox": "workspace-write"})
                raise AssertionError("Expected ValueError for sandbox exceeding CODEX_BRIDGE_MAX_SANDBOX")
            except ValueError as exc:
                assert "CODEX_BRIDGE_MAX_SANDBOX" in str(exc)

            # Even resuming an already-bound workspace-write session must respect the cap.
            sid_cap = "44444444-4444-4444-8444-444444444444"
            with sessions_mod.SESSIONS_LOCK:
                sessions_mod.SESSION_BINDINGS[sid_cap] = {"cwd": cap_dir, "sandbox": "workspace-write", "lastUsedAt": time.time()}
            try:
                sessions_mod._validate_session_binding(sid_cap, cap_dir, None)
                raise AssertionError("Expected ValueError when resumed session exceeds CODEX_BRIDGE_MAX_SANDBOX")
            except ValueError as exc:
                assert "CODEX_BRIDGE_MAX_SANDBOX" in str(exc)
            finally:
                with sessions_mod.SESSIONS_LOCK:
                    sessions_mod.SESSION_BINDINGS.pop(sid_cap, None)

        doc_proc = subprocess.run(
            [sys.executable, "-u", SERVER_PATH, "cli", "doctor", "--json"],
            capture_output=True, text=True, env={**os.environ, "CODEX_HOME": cap_dir}, timeout=15,
        )
        assert doc_proc.returncode == 0, doc_proc.stderr
        doc = json.loads(doc_proc.stdout)
        assert doc["ok"] is True and doc["python"]["supported"] is True
        assert doc["mcp"]["toolCount"] == 7 and len(doc["providers"]) >= 5

    # 7. Active writable jobs warning & codex_job_cancel(all=True, provider=...)
    w_started = threading.Event()
    c_started_2 = threading.Event()

    def wait_until_cancelled(started_ev):
        def _run(job_record):
            started_ev.set()
            job_record["cancelEvent"].wait(5.0)
            return {
                "exitCode": -2 if job_record["cancelEvent"].is_set() else 0,
                "timedOut": False,
                "cancelled": job_record["cancelEvent"].is_set(),
                "timeoutSeconds": 60,
                "response": "",
            }
        return _run

    jw = jobs._launch_background_job(
        kind="exec", run=wait_until_cancelled(w_started), request_data={"n": "w"},
        timeout_seconds=60, meta={"provider": "codex", "requestedSandbox": "workspace-write", "cwd": os.getcwd()},
        provider_name="Codex",
    )
    jcl = jobs._launch_background_job(
        kind="exec", run=wait_until_cancelled(c_started_2), request_data={"n": "cl"},
        timeout_seconds=60, meta={"provider": "claude", "requestedSandbox": "read-only", "cwd": os.getcwd()},
        provider_name="Claude Code",
    )
    assert w_started.wait(3.0) and c_started_2.wait(3.0)

    listed_jobs = mod.tool_job_status({})
    assert len(listed_jobs.get("activeWritableJobs", [])) == 1, listed_jobs
    assert listed_jobs["activeWritableJobs"][0]["jobId"] == jw["jobId"]
    assert "writable background job" in listed_jobs.get("warning", "")

    # Validation errors on bad combinations
    for bad_args in ({"all": True, "job_id": jw["jobId"]}, {"provider": "claude"}, {}):
        try:
            mod.tool_job_cancel(bad_args)
            raise AssertionError(f"Expected ValueError for {bad_args}")
        except ValueError:
            pass

    # Provider-filtered cancel_all only cancels Claude job, leaving Codex writable job active
    cancel_cl = mod.tool_job_cancel({"all": True, "provider": "claude"})
    assert cancel_cl["cancelledCount"] == 1 and cancel_cl["cancelledJobIds"] == [jcl["jobId"]], cancel_cl
    assert len(mod.tool_job_status({}).get("activeWritableJobs", [])) == 1

    # Unfiltered cancel_all cancels the remaining Codex writable job and clears activeWritableJobs
    cancel_rest = mod.tool_job_cancel({"all": True})
    assert cancel_rest["cancelledCount"] == 1 and cancel_rest["cancelledJobIds"] == [jw["jobId"]], cancel_rest
    after_cancel = mod.tool_job_status({})
    assert "activeWritableJobs" not in after_cancel, after_cancel
    print("REVIEW AUDIT FIXES / DOCTOR: ALL PASSED")


def run_live_codex():
    q = mod.tool_quota_status({})
    assert q["source"] == "codex-app-server-live"
    assert q["recommendation"]["tier"] != "unknown"
    p_rem = (q.get("primary5hWindow") or {}).get("remainingPercent")
    s_rem = (q.get("secondary7dWindow") or {}).get("remainingPercent")
    print("LIVE QUOTA TIER:", q["recommendation"]["tier"], "5h rem:", p_rem, "7d rem:", s_rem)

    m = mod.tool_list_models({"include_hidden": True})
    assert m["source"] == "codex-app-server-live" and len(m["models"]) > 0
    print("LIVE MODELS COUNT (include_hidden=True):", len(m["models"]))

    with tempfile.TemporaryDirectory() as repo:
        subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True, capture_output=True)
        fpath = os.path.join(repo, "app.py")
        with open(fpath, "w", encoding="utf-8") as f:
            f.write("def add(a, b):\n    return a + b\n")
        subprocess.run(["git", "add", "app.py"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
        with open(fpath, "w", encoding="utf-8") as f:
            f.write("def add(a, b):\n    return a - b  # bug\n")

        smoke_roles = q["recommendation"].get("availableModelRoles") or {}
        smoke_model = smoke_roles.get("lightweight") or smoke_roles.get("standard") or q["recommendation"].get("recommendedModel")
        rev_args = {"cwd": repo, "reasoning_effort": "low", "uncommitted": True}
        if smoke_model:
            rev_args["model"] = smoke_model
        rev = mod.tool_review(rev_args)
        print("LIVE REVIEW MODEL:", smoke_model, "EXIT:", rev["exitCode"], "MODE:", rev["reviewMode"], "PREVIEW:", rev["response"][:160].replace("\n", " "))
        assert rev["exitCode"] == 0, rev

    mod.APP_SERVER.close()
    print("LIVE CODEX SMOKE: ALL PASSED")


def test_dynamic_model_routing_and_efforts():
    """Verify dynamic model classification, effort clamping, persistent/future efforts, and resilient quota routing."""
    with mod._MODEL_CACHE_LOCK:
        saved_cache = list(mod._LAST_MODELS_CACHE)
        saved_efforts = set(mod._DISCOVERED_EFFORTS)
        mod._LAST_MODELS_CACHE.clear()
        mod._DISCOVERED_EFFORTS.clear()

    orig_call_batch = mod.APP_SERVER.call_batch
    try:
        # 1. Current Codex catalog (gpt-6.3-astra with persistent + gpt-6.2-sol + prev-gen + terra + luna)
        live_catalog = [
            {
                "id": "gpt-6.3-astra",
                "displayName": "GPT-6.3-Astra",
                "description": "Our most capable and intuitive model.",
                "defaultReasoningEffort": "low",
                "supportedReasoningEfforts": [
                    {"reasoningEffort": e} for e in ("low", "medium", "high", "xhigh", "max", "ultra", "persistent")
                ],
                "hidden": False,
                "isDefault": True,
            },
            {
                "id": "gpt-6.2-sol",
                "displayName": "GPT-6.2-Sol",
                "description": "Fast, go-to model for coding and everyday work.",
                "defaultReasoningEffort": "low",
                "supportedReasoningEfforts": [
                    {"reasoningEffort": e} for e in ("low", "medium", "high", "xhigh", "max", "ultra")
                ],
                "hidden": False,
                "isDefault": False,
            },
            {
                "id": "gpt-6.2-astra",
                "displayName": "GPT-6.2-Astra",
                "description": "Previous generation model for complex coding and professional work.",
                "defaultReasoningEffort": "low",
                "supportedReasoningEfforts": [
                    {"reasoningEffort": e} for e in ("low", "medium", "high", "xhigh", "max", "ultra")
                ],
                "hidden": False,
                "isDefault": False,
            },
            {
                "id": "gpt-6.1-terra",
                "displayName": "GPT-6.1 Terra",
                "description": "Efficient model that excels at visual understanding and computer use.",
                "defaultReasoningEffort": "low",
                "supportedReasoningEfforts": [
                    {"reasoningEffort": e} for e in ("low", "medium", "high", "xhigh", "max", "ultra")
                ],
                "hidden": False,
                "isDefault": False,
            },
            {
                "id": "gpt-6-luna",
                "displayName": "GPT-6-Luna",
                "description": "Fast and affordable model for easier tasks.",
                "defaultReasoningEffort": "medium",
                "supportedReasoningEfforts": [
                    {"reasoningEffort": e} for e in ("low", "medium", "high", "xhigh", "max")
                ],
                "hidden": False,
                "isDefault": False,
            },
        ]

        roles = mod._select_routing_models(live_catalog)
        assert roles["default"] == "gpt-6.3-astra", roles
        assert roles["flagship"] == "gpt-6.3-astra", roles
        assert roles["standard"] == "gpt-6.2-sol", roles
        assert roles["lightweight"] == "gpt-6-luna", roles

        rec_abundant = mod._compute_recommendation(
            True,
            {"remainingPercent": 80, "minutesUntilReset": 200},
            {"remainingPercent": 70, "minutesUntilReset": 4000},
            models=live_catalog,
            model_source="codex-app-server-live",
        )
        assert rec_abundant["tier"] == "abundant"
        assert rec_abundant["recommendedModel"] == "gpt-6.3-astra", rec_abundant
        assert rec_abundant["alternativeModel"] == "gpt-6.2-sol", rec_abundant
        assert "persistent" in rec_abundant["recommendedModelEfforts"], rec_abundant
        assert "gpt-6.3-astra" in rec_abundant["guidance"] and "gpt-6.2-astra" not in rec_abundant["guidance"]

        rec_burn = mod._compute_recommendation(
            True,
            {"remainingPercent": 60, "minutesUntilReset": 30},
            {"remainingPercent": 50, "minutesUntilReset": 3000},
            models=live_catalog,
            model_source="codex-app-server-live",
        )
        assert rec_burn["tier"] == "use_it_or_lose_it"
        assert rec_burn["recommendedModel"] == "gpt-6.3-astra"
        assert "persistent" in rec_burn["suggestedUseCases"][0]

        rec_conserve = mod._compute_recommendation(
            True,
            {"remainingPercent": 10, "minutesUntilReset": 240},
            {"remainingPercent": 10, "minutesUntilReset": 5000},
            models=live_catalog,
            model_source="codex-app-server-live",
        )
        assert rec_conserve["tier"] == "conserve"
        assert rec_conserve["recommendedModel"] == "gpt-6.2-sol"
        assert rec_conserve["alternativeModel"] == "gpt-6-luna"

        # 2. Future catalog (gpt-6.4-astra + gpt-6.3-sol + gpt-6.3-astra upgraded)
        future_catalog = [
            {
                "id": "gpt-6.4-astra",
                "description": "Our most capable flagship model.",
                "isDefault": True,
                "supportedReasoningEfforts": ["low", "medium", "high", "xhigh", "persistent", "galactic"],
            },
            {
                "id": "gpt-6.3-sol",
                "description": "Fast, go-to model for coding and everyday work.",
                "supportedReasoningEfforts": ["low", "medium", "high"],
            },
            {
                "id": "gpt-6.3-astra",
                "description": "Previous generation model.",
                "upgrade": "gpt-6.4-astra",
                "supportedReasoningEfforts": ["low", "medium", "high", "xhigh", "persistent"],
            },
        ]
        future_roles = mod._select_routing_models(future_catalog)
        assert future_roles["flagship"] == "gpt-6.4-astra" and future_roles["standard"] == "gpt-6.3-sol", future_roles

        # 3. Effort clamping when a model only supports a subset
        limited_catalog = [
            {
                "id": "custom-flagship",
                "description": "Most capable coding model.",
                "isDefault": True,
                "supportedReasoningEfforts": ["medium", "high"],
            },
        ]
        rec_clamped = mod._compute_recommendation(
            True,
            {"remainingPercent": 70, "minutesUntilReset": 30},
            {"remainingPercent": 70, "minutesUntilReset": 4000},
            models=limited_catalog,
        )
        assert rec_clamped["recommendedModel"] == "custom-flagship"
        assert rec_clamped["recommendedReasoningEffort"] == "high", rec_clamped
        assert "alternativeModel" not in rec_clamped

        # 4. Empty/unavailable catalog never hardcodes gpt-6.2-* or prints "None"
        rec_empty = mod._compute_recommendation(
            True,
            {"remainingPercent": 80, "minutesUntilReset": 200},
            {"remainingPercent": 80, "minutesUntilReset": 4000},
            models=[],
        )
        assert rec_empty["recommendedModel"] is None
        assert rec_empty["modelSelectionSource"] == "unavailable"
        assert "None" not in rec_empty["guidance"]
        assert "gpt-6.2" not in rec_empty["guidance"]

        # 5. persistent & dynamically discovered efforts + timeout + batch guard
        assert "persistent" in mod.VALID_REASONING_EFFORTS
        assert mod._validate_codex_reasoning_effort("persistent") == "persistent"
        assert mod._resolve_timeout_seconds(None, "persistent") == 1800
        assert mod._resolve_timeout_seconds(60, "persistent") == 300
        if os.name == "nt":
            mod._guard_win_batch_argv(
                [r"C:\fake\codex.cmd", "exec", "-c", 'model_reasoning_effort="persistent"'],
                codex_config=True,
            )

        # Register future effort via live model/list response and verify validation accepts it while rejecting typos
        mod.APP_SERVER.call_batch = lambda reqs, timeout=15.0: [
            {"result": {"data": future_catalog}}
        ]
        listed = mod.tool_list_models({})
        assert listed["models"][0]["id"] == "gpt-6.4-astra" and listed["models"][0]["isDefault"] is True
        assert mod._validate_codex_reasoning_effort("galactic") == "galactic"
        try:
            mod._validate_codex_reasoning_effort("meduim_typo")
            raise AssertionError("Expected ValueError for unknown reasoning_effort typo")
        except ValueError:
            pass

        # 6. tool_quota_status two-phase live path & resilience when model/list fails/times out
        def _quota_and_live_models(reqs, timeout=15.0):
            if reqs[0][0] == "account/read":
                return [
                    {"result": {"account": {"type": "chatgpt", "planType": "plus"}}},
                    {"result": {"ordinaryUsageAllowed": True, "rateLimits": {
                        "primary": {"usedPercent": 20, "windowDurationMins": 300, "resetsAt": time.time() + 3600},
                        "secondary": {"usedPercent": 20, "windowDurationMins": 10080, "resetsAt": time.time() + 86400 * 4},
                    }}},
                ]
            return [{"result": {"data": live_catalog}}]

        mod.APP_SERVER.call_batch = _quota_and_live_models
        q_live = mod.tool_quota_status({})
        assert q_live["source"] == "codex-app-server-live"
        assert q_live["recommendation"]["recommendedModel"] == "gpt-6.3-astra", q_live
        assert q_live["recommendation"]["modelSelectionSource"] == "codex-app-server-live", q_live

        # If model/list times out, quota MUST still succeed using memory/file cache
        def _quota_ok_models_timeout(reqs, timeout=15.0):
            if reqs[0][0] == "account/read":
                return _quota_and_live_models(reqs, timeout)
            raise TimeoutError("model/list slow")

        mod.APP_SERVER.call_batch = _quota_ok_models_timeout
        q_resilient = mod.tool_quota_status({})
        assert q_resilient["source"] == "codex-app-server-live"
        assert q_resilient["recommendation"]["recommendedModel"] == "gpt-6.3-astra", q_resilient
        assert q_resilient["recommendation"]["modelSelectionSource"] == "memory-cache", q_resilient

        # Clear memory cache and verify models_cache.json fallback sorts by priority and parses efforts
        with mod._MODEL_CACHE_LOCK:
            mod._LAST_MODELS_CACHE.clear()
        with tempfile.TemporaryDirectory() as cache_home:
            cache_file = os.path.join(cache_home, "models_cache.json")
            with open(cache_file, "w", encoding="utf-8") as cf:
                json.dump({
                    "models": [
                        {
                            "slug": "gpt-6.2-sol",
                            "display_name": "GPT-6.2-Sol",
                            "description": "Fast, go-to model for coding and everyday work.",
                            "default_reasoning_level": "low",
                            "supported_reasoning_levels": [{"effort": "low"}, {"effort": "medium"}, {"effort": "high"}],
                            "visibility": "list",
                            "priority": 2,
                        },
                        {
                            "slug": "gpt-6.3-astra",
                            "display_name": "GPT-6.3-Astra",
                            "description": "Our most capable and intuitive model.",
                            "default_reasoning_level": "low",
                            "supported_reasoning_levels": [
                                {"effort": "low"}, {"effort": "medium"}, {"effort": "high"}, {"effort": "persistent"}
                            ],
                            "visibility": "list",
                            "priority": 1,
                        },
                    ]
                }, cf)
            with patch.dict(os.environ, {"CODEX_HOME": cache_home}):
                q_cache = mod.tool_quota_status({})
                assert q_cache["source"] == "codex-app-server-live"
                assert q_cache["recommendation"]["recommendedModel"] == "gpt-6.3-astra", q_cache
                assert q_cache["recommendation"]["modelSelectionSource"] == "models_cache.json", q_cache
                assert "persistent" in q_cache["recommendation"]["recommendedModelEfforts"], q_cache
    finally:
        mod.APP_SERVER.call_batch = orig_call_batch
        with mod._MODEL_CACHE_LOCK:
            mod._LAST_MODELS_CACHE[:] = saved_cache
            mod._DISCOVERED_EFFORTS.clear()
            mod._DISCOVERED_EFFORTS.update(saved_efforts)

    print("DYNAMIC MODEL ROUTING & EFFORTS: ALL PASSED")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", help="Also run live Codex CLI smoke tests.")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="codex-bridge-tests-") as test_home:
        with patch.dict(os.environ, {"CODEX_HOME": test_home}):
            test_unit_fixes()
            test_provider_registry_and_facade()
            test_audit_hardening()
            test_stderr_tail_and_queued_cancel()
            test_profile_and_images_flag_placement()
            test_mcp_concurrency_cancel_and_idempotency()
            test_mcp_protocol_versions()
            test_mcp_standard_tasks_wire()
            test_mcp_task_retention_and_notifications()
            test_mcp_task_publication_and_capacity()
            test_cancel_before_child_reap()
            test_posix_pipe_drain()
            test_dsh_launch_environment_guard()
            test_cross_process_session_bindings()
            test_cli_subcommands()
            test_multi_cli_providers()
            test_review_audit_fixes()
            test_dynamic_model_routing_and_efforts()
    if args.live:
        run_live_codex()
