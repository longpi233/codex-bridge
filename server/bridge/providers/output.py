"""Normalize CLI text, JSON documents, and newline-delimited events."""

from __future__ import annotations

import json
from typing import Any

from ..core.encoding import _decode_bytes
from .common import RunProgress, _has_nonzero_usage


def first_text(data: dict[str, Any], *keys: str) -> str | None:
    return next((data[key] for key in keys if isinstance(data.get(key), str)), None)


class CLIOutput:
    def __init__(self, mode: str, progress: RunProgress) -> None:
        self.mode = mode
        self.progress = progress
        self.buffer = bytearray()
        self.response: str | None = None
        self.error: str | None = None
        self.usage: dict[str, Any] | None = None
        self.seen = False

    def feed(self, raw: bytes) -> None:
        if self.mode == "jsonl":
            try:
                event = json.loads(_decode_bytes(raw).strip().lstrip("\ufeff"))
            except (ValueError, RecursionError):
                return
            if isinstance(event, dict):
                self.seen = True
                self.progress.touch()
                self.event(event)
        else:
            self.progress.touch()
            self.buffer.extend(raw)

    def event(self, event: dict[str, Any]) -> None:
        event_type = event.get("type") or event.get("event")
        nested = event.get("result")
        data = nested if event_type == "result" and isinstance(nested, dict) else event
        self.record_session(data)
        self.record_usage(data)

        if event_type == "assistant":
            self.assistant(event)
        elif event_type in ("tool_call", "tool_use") and event.get("subtype") != "started":
            tool = event.get("tool_call")
            name = next(iter(tool), None) if isinstance(tool, dict) else first_text(event, "name", "tool")
            self.progress.action({"type": "tool_use", "name": name})
        elif event_type not in ("user", "system", "init", "tool_result"):
            text = first_text(data, "result", "response", "output", "text", "message")
            if text is not None:
                self.response = text
        if data.get("is_error") is True or data.get("status") in ("ERROR", "error", "failed") or event_type == "error":
            error = data.get("error")
            if isinstance(error, dict):
                error = error.get("message")
            if not error and isinstance(data.get("errors"), list):
                error = "\n".join(item for item in data["errors"] if isinstance(item, str))
            self.error = error if isinstance(error, str) and error else (
                self.response or first_text(data, "message") or "The provider reported an error."
            )

    def record_session(self, data: dict[str, Any]) -> None:
        session_id = first_text(data, "session_id", "conversation_id", "sessionId", "thread_id")
        if session_id and not session_id.startswith("-") and all(
            not ch.isspace() and ch.isprintable() for ch in session_id
        ):
            self.progress.session(session_id)

    def record_usage(self, data: dict[str, Any]) -> None:
        if _has_nonzero_usage(data.get("usage")):
            self.usage = data["usage"]

    def assistant(self, event: dict[str, Any]) -> None:
        message = event.get("message")
        data = message if isinstance(message, dict) else event
        self.record_usage(data)
        content = data.get("content")
        if isinstance(content, list):
            parts = []
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use":
                    self.progress.action({"type": "tool_use", "name": first_text(block, "name")})
                elif block.get("type") == "text" and isinstance(block.get("text"), str):
                    parts.append(block["text"])
            text = "".join(parts)
        else:
            text = first_text(data, "content", "text", "message")
        if text:
            self.progress.message(text)

    def finish(self, *, succeeded: bool) -> str:
        if self.mode == "text":
            return _decode_bytes(bytes(self.buffer)).strip()
        if self.mode == "json":
            raw = _decode_bytes(bytes(self.buffer)).strip().lstrip("\ufeff")
            try:
                data = json.loads(raw)
            except (ValueError, RecursionError):
                if succeeded:
                    self.error = "The provider did not emit valid JSON."
                return ""
            if isinstance(data, dict):
                self.event(data)
            if self.response is None:
                self.response = data if isinstance(data, str) else raw
        elif succeeded and not self.seen:
            self.error = "The provider did not emit any valid JSON stream events."
        return self.response if self.response is not None else "\n\n".join(self.progress.messages)
