"""Hardened Git inspection commands for reviews and worktree fingerprints."""

from __future__ import annotations

import hashlib
import os
import subprocess
from typing import Any

from .encoding import _decode_bytes


GIT_DIFF_OPTIONS = ("--no-ext-diff", "--no-textconv", "--no-color", "--ignore-submodules=dirty")


def _review_git(cwd: str) -> tuple[list[str], dict[str, str]]:
    base = [
        "git", "--no-pager", "--no-optional-locks",
        "-c", "core.fsmonitor=false", "-c", "core.hooksPath=",
        "-c", "diff.external=", "-c", "core.attributesfile=", "-c", "core.autocrlf=false",
        "-C", cwd,
    ]
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1"}
    # GIT_CONFIG redirects only the config command. Read the same config as diff/status.
    env.pop("GIT_CONFIG", None)
    # Worktree inspection can invoke a clean/process filter even with --no-textconv.
    # Disable the configured drivers before inspecting any worktree paths.
    filters = _run_git(
        base, env, "config", "--null", "--name-only", "--get-regexp",
        r"^filter\..*\.(clean|smudge|process|required)$",
    )
    diagnostics = filters.stderr.lower()
    if filters.returncode not in (0, 1) or b"error:" in diagnostics or b"fatal:" in diagnostics:
        raise ValueError(_decode_bytes(filters.stderr).strip() or "Could not read Git filter configuration.")
    for key in sorted(set(filters.stdout.decode("utf-8").split("\0")) - {""}):
        if "=" in key:
            raise ValueError("Git filter key contains '=' and cannot be overridden safely.")
        value = "false" if key.endswith(".required") else ""
        base.extend(["-c", f"{key}={value}"])
    return base, env


def _run_git(base: list[str], env: dict[str, str], *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [*base, *args], env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=3,
    )


def _git_fingerprint(cwd: str | None) -> dict[str, Any] | None:
    if not cwd or not os.path.isdir(cwd):
        return None
    try:
        base, env = _review_git(cwd)
        head = _run_git(base, env, "rev-parse", "HEAD")
        if head.returncode != 0:
            return None
        status = _run_git(base, env, "status", "--porcelain", "-z", "-uall", "--ignore-submodules=dirty")
        if status.returncode != 0:
            return None
        diff = _run_git(base, env, "diff", *GIT_DIFF_OPTIONS)
        if diff.returncode != 0:
            return None
        cached_diff = _run_git(base, env, "diff", "--cached", *GIT_DIFF_OPTIONS)
        if cached_diff.returncode != 0:
            return None

        h = hashlib.sha256()
        h.update(status.stdout)
        h.update(b"\x00")
        h.update(diff.stdout)
        h.update(b"\x00")
        h.update(cached_diff.stdout)

        untracked_paths: list[bytes] = []
        raw_entries = status.stdout.split(b"\x00")
        idx = 0
        while idx < len(raw_entries):
            entry = raw_entries[idx]
            idx += 1
            if not entry:
                continue
            if entry.startswith(b"?? "):
                untracked_paths.append(entry[3:])
            elif len(entry) >= 2 and entry[0:1] in (b"R", b"C"):
                # Skip rename/copy second path token
                idx += 1

        real_cwd = os.path.realpath(cwd)
        for rel_b in sorted(untracked_paths)[:512]:
            rel = _decode_bytes(rel_b)
            h.update(b"\x01")
            h.update(rel_b)
            full_path = os.path.join(cwd, rel)
            try:
                real_full = os.path.realpath(full_path)
                if os.path.commonpath([real_cwd, real_full]) != real_cwd:
                    h.update(b":outside")
                    continue
                if os.path.islink(full_path):
                    h.update(b":symlink")
                    continue
                st = os.stat(full_path)
                if not os.path.isfile(full_path):
                    h.update(b":nonfile")
                    continue
                h.update(f":{st.st_size}:".encode("ascii"))
                if st.st_size <= 1_048_576:
                    with open(full_path, "rb") as uf:
                        h.update(uf.read())
                else:
                    h.update(f"{st.st_mtime_ns}".encode("ascii"))
            except OSError:
                h.update(b":missing")

        return {
            "head": _decode_bytes(head.stdout).strip(),
            "statusHash": h.hexdigest(),
        }
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
