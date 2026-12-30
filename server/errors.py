"""Actionable error builders so the LLM always knows what to do next."""

from __future__ import annotations

from typing import Any


def build_error_payload(
    *,
    error_code: str,
    message: str,
    next_action: str,
    retryable: bool = True,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return a structured error response with an explicit recovery instruction."""
    payload: dict[str, Any] = {
        "ok": False,
        "error_code": error_code,
        "message": message,
        "next_action": next_action,
        "retryable": retryable,
    }
    if details:
        payload["details"] = details
    return payload


def format_error_for_llm(payload: dict[str, Any]) -> str:
    """Format a structured error dict into a clear single-string tool error."""
    code = payload.get("error_code", "TOOL_ERROR")
    msg = payload.get("message", "An unexpected error occurred.")
    nxt = payload.get("next_action", "Inspect the arguments and ask the user how to proceed.")
    return f"[{code}] {msg} NEXT_ACTION: {nxt}"
