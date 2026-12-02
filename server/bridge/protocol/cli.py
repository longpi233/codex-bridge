"""Shell entry points for provider discovery, quota, models, execution, and review."""

from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
from pathlib import Path
from typing import Any

from ..core.encoding import _configure_stdio
from ..core.sessions import VALID_SANDBOXES, _session_store
from ..providers.codex import VALID_REASONING_EFFORTS
from ..providers.registry import PROVIDERS


class _CliArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ValueError(message)


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = _CliArgumentParser(prog=f"{Path(sys.argv[0]).name} cli")
    subcommands = parser.add_subparsers(dest="command", required=True)
    subcommands.add_parser("providers", help="List registered CLI providers")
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
        command.add_argument("--reasoning-effort", choices=VALID_REASONING_EFFORTS)
        command.add_argument("--profile")
        command.add_argument(
            "--timeout-seconds", type=int,
            help="Positive values are clamped to 180-3600 seconds (300-3600 for high or above). Use 0 for no hard limit.",
        )
        command.add_argument("--raw", action="store_true", help="Print only the response on success")

    return parser


def _cli_main(argv: list[str]) -> int:
    default_provider = provider = PROVIDERS.get()
    try:
        _configure_stdio()
        options = vars(_build_cli_parser().parse_args(argv))
        command = options.pop("command")
        if command == "providers":
            print(json.dumps(PROVIDERS.describe(), ensure_ascii=False, indent=2))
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
