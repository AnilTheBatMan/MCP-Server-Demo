"""Permission and approval guards for mutating MCP tools."""

from __future__ import annotations

import os
from typing import Any

from server.errors import build_error_payload

VALID_ROLES = {"reader", "editor", "admin"}
READ_ONLY_ACTIONS = {"read", "list"}
MUTATING_ACTIONS = {"create", "update", "delete"}


def resolve_role(explicit_role: str | None = None) -> str:
    """Resolve caller role from explicit argument or MCP_CALLER_ROLE env var.

    Unknown or missing roles safely fall back to least privilege ('reader').
    """
    raw = explicit_role if explicit_role is not None else os.getenv("MCP_CALLER_ROLE", "reader")
    normalized = str(raw).strip().lower()
    return normalized if normalized in VALID_ROLES else "reader"


def check_file_permission(
    *,
    action: str,
    filename: str,
    role: str,
    approved: bool = False,
) -> dict[str, Any] | None:
    """Validate caller permissions and human-approval rules.

    Returns None when permitted, or an actionable error dict when denied.
    """
    normalized_action = action.strip().lower()
    normalized_role = resolve_role(role)

    if normalized_action in READ_ONLY_ACTIONS:
        return None

    if normalized_action not in MUTATING_ACTIONS:
        return build_error_payload(
            error_code="INVALID_ACTION",
            message=f"Unsupported file action '{action}'.",
            next_action=(
                "Call manage_brief_file with action set to one of: "
                "'create', 'read', 'update', 'delete', or 'list'."
            ),
            retryable=True,
        )

    # Rule 1: Read-only callers are strictly barred from mutating data.
    if normalized_role == "reader":
        return build_error_payload(
            error_code="PERMISSION_DENIED",
            message=(
                f"Caller role 'reader' is read-only and is not permitted to "
                f"run '{normalized_action}' on '{filename or '(unnamed)'}'."
            ),
            next_action=(
                "Do not retry this write operation as 'reader'. Inform the user that "
                "write permissions are required and ask them to re-run with "
                "MCP_CALLER_ROLE=editor (or admin), or switch to action='read'/'list'."
            ),
            retryable=False,
            details={"role": normalized_role, "action": normalized_action, "filename": filename},
        )

    # Rule 2: Destructive deletes require explicit human approval even for editors.
    if normalized_action == "delete" and not approved:
        return build_error_payload(
            error_code="APPROVAL_REQUIRED",
            message=(
                f"Deleting '{filename}' is a destructive operation and requires "
                "explicit user approval before execution."
            ),
            next_action=(
                f"Ask the user to confirm deletion of '{filename}'. Only after they "
                f"explicitly approve, call manage_brief_file(action='delete', "
                f"filename='{filename}', approved=True)."
            ),
            retryable=True,
            details={"role": normalized_role, "action": normalized_action, "filename": filename},
        )

    return None
