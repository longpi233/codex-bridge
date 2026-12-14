"""Shell entry points for provider discovery, quota, models, execution, and review."""

from __future__ import annotations

import argparse
import json
import os
import platform
import signal
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from .. import CLIENT_INFO
from ..core.encoding import _configure_stdio, _decode_bytes
from ..core.sessions import (
    VALID_SANDBOXES,
    _max_sandbox_cap,
    _prune_session_store,
    _session_store,
    _session_store_stats,
)
from ..providers.codex import VALID_REASONING_EFFORTS, _codex_home, codex_state
from ..providers.registry import PROVIDERS
from .mcp_stdio import SUPPORTED_PROTOCOL_VERSIONS, TOOLS


class _CliArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ValueError(message)


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = _CliArgumentParser(prog=f"{Path(sys.argv[0]).name} cli")
    subcommands = parser.add_subparsers(dest="command", required=True)
    subcommands.add_parser("providers", help="List registered CLI providers")
    doctor = subcommands.add_parser("doctor", help="Inspect Python, providers, sandbox cap, and session store without running models")
    doctor.add_argument("--json", dest="as_json", action="store_true", help="Output JSON (default)")
    sessions = subcommands.add_parser("sessions", help="Inspect or prune persisted CLI session bindings")
    sessions.add_argument("--prune", action="store_true", help="Prune persisted sessions by count or age")
    sessions.add_argument("--keep", type=int, help="Keep at most N most recently used sessions when pruning")
    sessions.add_argument("--max-age-days", type=float, help="Remove sessions older than this many days when pruning")
    sessions.add_argument("--dry-run", action="store_true", help="Report what --prune would remove without modifying sessions.json")
    quota = subcommands.add_parser("quota", help="Show provider quota and reset times")
    models = subcommands.add_parser("models", help="List provider models")
    models.add_argument("--include-hidden", action="store_true")

    execute = subcommands.add_parser("exec", help="Run a prompt through a local CLI")
    source = execute.add_mutually_exclusive_group(required=True)
    source.add_argument("--prompt")
    source.add_argument("--prompt-file", type=Path)
    source.add_argument("--prompt-stdin", action="store_true")
    execute.add_argument("--cwd")
    execute.add_argument("--sandbox", choices=VALID_SANDBOXES, help="Defaults to read-only or the session binding")
    execute.add_argument("--session-id")
    execute.add_argument("--ephemeral", action="store_true", help="Disable session persistence (Codex and Claude Code)")
    execute.add_argument("--image", dest="images", action="append")
    execute.add_argument("--no-skip-git-repo-check", dest="skip_git_repo_check", action="store_false")

    review = subcommands.add_parser("review", help="Run a read-only code review")
    review.add_argument("--cwd", required=True)
    diff = review.add_mutually_exclusive_group()
    diff.add_argument("--uncommitted", action="store_true", default=None)
    diff.add_argument("--no-uncommitted", dest="uncommitted", action="store_false")
    review.add_argument("--base")
    review.add_argument("--commit")
    focus = review.add_mutually_exclusive_group()
    focus.add_argument("--focus")
    focus.add_argument("--focus-file", type=Path)

    for command in (quota, models, execute, review):
        command.add_argument("--provider", default="codex", help="Provider ID (default: codex). See 'cli providers'.")

    for command in (execute, review):
        command.add_argument("--model")
        command.add_argument(
            "--reasoning-effort",
            help="Reasoning effort (e.g., low, medium, high, xhigh, max, ultra, persistent, or model-supported efforts).",
        )
        command.add_argument("--profile")
        command.add_argument(
            "--timeout-seconds", type=int,
            help="Positive values are clamped to 180-3600 seconds (300-3600 for high or above). Use 0 for no hard limit.",
        )
        command.add_argument("--raw", action="store_true", help="Print only the response on success")

    return parser


def _doctor_report() -> dict[str, Any]:
    is_wsl = bool(
        os.environ.get("WSL_DISTRO_NAME")
        or os.environ.get("WSL_INTEROP")
        or ("microsoft" in platform.release().lower())
    )
    codex_version: str | None = None
    codex_argv: list[str] | None = None
    codex_error: str | None = None
    try:
        argv, env = codex_state._resolve_codex_argv()
        codex_argv = argv
        proc = subprocess.run(
            [*argv, "--version"],
            capture_output=True,
            timeout=3,
            env=env,
        )
        ver_text = _decode_bytes(proc.stdout or proc.stderr).strip()
        codex_version = ver_text.splitlines()[0] if ver_text else None
    except Exception as exc:
        codex_error = str(exc)

    sandbox_cap: str | None = None
    sandbox_cap_error: str | None = None
    try:
        sandbox_cap = _max_sandbox_cap()
    except ValueError as exc:
        sandbox_cap_error = str(exc)

    providers_info = PROVIDERS.describe()
    return {
        "ok": sys.version_info >= (3, 10) and sandbox_cap_error is None,
        "bridge": CLIENT_INFO,
        "python": {
            "version": platform.python_version(),
            "executable": sys.executable,
            "supported": sys.version_info >= (3, 10),
        },
        "platform": {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "isWsl": is_wsl,
            "cwd": os.getcwd(),
            "codexHome": _codex_home(),
        },
        "codex": {
            "resolvedArgv": codex_argv,
            "version": codex_version,
            "error": codex_error,
        },
        "sandbox": {
            "default": "read-only",
            "maxSandboxCap": sandbox_cap,
            "error": sandbox_cap_error,
        },
        "sessionStore": _session_store_stats(_session_store()),
        "mcp": {
            "supportedProtocolVersions": list(SUPPORTED_PROTOCOL_VERSIONS),
            "toolCount": len(TOOLS),
            "tools": [tool["name"] for tool in TOOLS],
        },
        "providers": providers_info["providers"],
        **({"providerWarnings": providers_info["warnings"]} if "warnings" in providers_info else {}),
    }


def _cli_main(argv: list[str]) -> int:
    default_provider = provider = PROVIDERS.get()
    try:
        _configure_stdio()
        options = vars(_build_cli_parser().parse_args(argv))
        command = options.pop("command")
        if command == "providers":
            print(json.dumps(PROVIDERS.describe(), ensure_ascii=False, indent=2))
            return 0
        if command == "doctor":
            report = _doctor_report()
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0 if report["ok"] else 1
        if command == "sessions":
            store = _session_store()
            if options.pop("prune"):
                result = _prune_session_store(
                    store,
                    keep=options.pop("keep"),
                    max_age_days=options.pop("max_age_days"),
                    dry_run=options.pop("dry_run"),
                )
            else:
                result = _session_store_stats(store)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        provider = PROVIDERS.get(options.pop("provider"))
        raw = options.pop("raw", False)
        error: dict[str, str] | None = None
        if command == "quota":
            result = provider.quota_status({})
            if result.get("source") == "quota-unavailable":
                error = {"code": "QuotaUnavailable", "message": result["warning"]}
        elif command == "models":
            result = provider.list_models(options)
        else:
            if command == "exec":
                prompt_file = options.pop("prompt_file")
                if options.pop("prompt_stdin"):
                    options["prompt"] = sys.stdin.read()
                elif prompt_file is not None:
                    options["prompt"] = prompt_file.read_text(encoding="utf-8")
            else:
                focus_file = options.pop("focus_file")
                if focus_file is not None:
                    options["focus"] = focus_file.read_text(encoding="utf-8")

            cancel_event = threading.Event()

            def cancel_run(signum: int, frame: Any) -> None:
                cancel_event.set()

            for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
                signum = getattr(signal, name, None)
                if signum is not None:
                    signal.signal(signum, cancel_run)

            tool_args = {name: value for name, value in options.items() if value is not None}
            if command == "exec":
                result = provider.run_exec(tool_args, cancel_event=cancel_event, session_store=_session_store())
            else:
                result = provider.run_review(tool_args, cancel_event=cancel_event)
            if result.get("cancelled") or cancel_event.is_set():
                result.update(exitCode=-2, cancelled=True, timedOut=False)
                error = {"code": "Cancelled", "message": f"{provider.display_name} was cancelled."}
            elif result.get("timedOut"):
                error = {"code": "Timeout", "message": f"{provider.display_name} timed out after {result['timeoutSeconds']} seconds."}
            elif result["exitCode"] != 0:
                error = {
                    "code": "CodexFailed" if provider.id == "codex" else "ProviderFailed",
                    "message": result.get("stderr") or f"{provider.display_name} exited with code {result['exitCode']}.",
                }

        if error is not None:
            result["error"] = error
        if raw and error is None:
            sys.stdout.buffer.write(result["response"].encode("utf-8", errors="replace"))
        else:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if error is not None else 0
    except (Exception, KeyboardInterrupt) as exc:
        message = str(exc) or type(exc).__name__
        print(json.dumps({"error": {"code": type(exc).__name__, "message": message}}, ensure_ascii=False), file=sys.stderr)
        return 2 if isinstance(exc, ValueError) else 1
    finally:
        try:
            if provider is not default_provider:
                provider.close()
        finally:
            default_provider.close()
