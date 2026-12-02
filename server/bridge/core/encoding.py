"""Console and subprocess encoding, logging, and account redaction."""

from __future__ import annotations

import ctypes
import json
import locale
import os
import sys
import threading
from datetime import datetime, timezone
from typing import Any


LOG_LOCK = threading.Lock()


def _configure_stdio() -> None:
    for stream_name in ("stdin", "stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _log_event(event: str, **fields: Any) -> None:
    """Append a structured JSONL diagnostic entry to CODEX_BRIDGE_LOG_FILE if enabled."""
    log_path = os.environ.get("CODEX_BRIDGE_LOG_FILE", "").strip()
    if not log_path:
        return
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "event": event,
        **fields,
    }
    try:
        line = json.dumps(record, ensure_ascii=False, default=str) + "\n"
        parent = os.path.dirname(os.path.abspath(log_path))
        with LOG_LOCK:
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(line)
    except Exception:
        pass


def _mask_account(acc: Any) -> Any:
    """Mask account.email by default unless CODEX_BRIDGE_INCLUDE_EMAIL=1."""
    if not isinstance(acc, dict) or os.environ.get("CODEX_BRIDGE_INCLUDE_EMAIL") == "1":
        return acc
    email = acc.get("email")
    if not isinstance(email, str) or not email.strip():
        return acc
    masked_acc = dict(acc)
    cleaned = email.strip()
    if "@" in cleaned:
        local, domain = cleaned.split("@", 1)
        masked_acc["email"] = f"{local[0]}***@{domain}" if local else f"***@{domain}"
    else:
        masked_acc["email"] = "***"
    return masked_acc


def _decode_bytes(raw: bytes) -> str:
    """Decode subprocess bytes cleanly: strict UTF-8 first, then Windows ACP / OS locale."""
    if not raw:
        return ""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    candidates: list[str] = []
    if os.name == "nt":
        try:
            acp = ctypes.windll.kernel32.GetACP()
            if acp:
                candidates.append(f"cp{acp}")
        except Exception:
            pass
        candidates.append("mbcs")
    pref = locale.getpreferredencoding(False)
    if pref:
        candidates.append(pref)
    for enc in candidates:
        if enc.lower().replace("-", "") == "utf8":
            continue
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def _format_epoch_local(ts: Any) -> str | None:
    if not isinstance(ts, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().isoformat()
    except (OSError, OverflowError, ValueError):
        return None
