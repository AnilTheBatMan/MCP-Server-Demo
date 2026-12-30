"""Sandboxed local file CRUD operations (JSON & Markdown)."""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from server.errors import build_error_payload

ALLOWED_EXTENSIONS = {".json", ".md"}
FILENAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")


def get_default_data_dir() -> Path:
    """Return the configured sandbox directory for local brief files."""
    raw = os.getenv("MCP_DATA_DIR", "./data/briefs")
    path = Path(raw).resolve()
    path.mkdir(parents=True, exist_ok=True)
    return path


def _resolve_safe_path(root: Path, filename: str) -> tuple[Path | None, dict[str, Any] | None]:
    """Validate filename and guarantee the target stays inside the sandbox root."""
    root_resolved = root.resolve()
    root_resolved.mkdir(parents=True, exist_ok=True)

    cleaned = filename.strip()
    if not cleaned:
        return None, build_error_payload(
            error_code="MISSING_FILENAME",
            message="Filename is required for this operation.",
            next_action=(
                "Provide a simple filename ending in .json or .md "
                "(for example, 'tata_sons.json') and retry."
            ),
        )

    if "/" in cleaned or "\\" in cleaned or ".." in cleaned:
        return None, build_error_payload(
            error_code="INVALID_FILENAME",
            message=f"Unsafe filename '{cleaned}': path separators and '..' are forbidden.",
            next_action=(
                "Strip any directory path and pass only a plain filename like "
                "'tata_sons.json' inside the sandbox."
            ),
        )

    if not FILENAME_PATTERN.match(cleaned):
        return None, build_error_payload(
            error_code="INVALID_FILENAME",
            message=f"Filename '{cleaned}' contains unsupported characters.",
            next_action=(
                "Use only letters, numbers, dots, underscores, and hyphens "
                "(e.g., 'tata_sons.json')."
            ),
        )

    suffix = Path(cleaned).suffix.lower()
    if suffix not in ALLOWED_EXTENSIONS:
        return None, build_error_payload(
            error_code="UNSUPPORTED_EXTENSION",
            message=f"Extension '{suffix or '(none)'}' is not allowed.",
            next_action=(
                f"Rename '{cleaned}' to end with .json or .md "
                f"(for example, '{Path(cleaned).stem}.json') and retry."
            ),
        )

    target = (root_resolved / cleaned).resolve()
    if not target.is_relative_to(root_resolved):
        return None, build_error_payload(
            error_code="SANDBOX_VIOLATION",
            message=f"Resolved path for '{cleaned}' escapes the sandbox directory.",
            next_action="Provide a plain filename without symlinks or path traversal.",
            retryable=False,
        )

    return target, None


def _normalize_content(path: Path, content: str) -> tuple[str | None, dict[str, Any] | None]:
    """Validate JSON syntax when writing .json files; pass Markdown through cleanly."""
    if not isinstance(content, str) or not content.strip():
        return None, build_error_payload(
            error_code="EMPTY_CONTENT",
            message="Content cannot be empty for create or update operations.",
            next_action=(
                "Pass non-empty content (e.g., JSON output from fetch_topic_brief) "
                "and call manage_brief_file again."
            ),
        )

    if path.suffix.lower() == ".json":
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError as exc:
            return None, build_error_payload(
                error_code="INVALID_JSON",
                message=f"Invalid JSON content for '{path.name}': {exc.msg} (line {exc.lineno}).",
                next_action=(
                    "Serialize the data as valid JSON with json.dumps(...) or save it "
                    "to a .md filename instead, then retry."
                ),
            )
        return json.dumps(parsed, indent=2, ensure_ascii=False) + "\n", None

    return content.rstrip() + "\n", None


def list_briefs(root: Path) -> dict[str, Any]:
    """List all allowed brief files in the sandbox directory."""
    root_resolved = root.resolve()
    root_resolved.mkdir(parents=True, exist_ok=True)
    files = sorted(
        p.name
        for p in root_resolved.iterdir()
        if p.is_file() and p.suffix.lower() in ALLOWED_EXTENSIONS
    )
    return {
        "ok": True,
        "action": "list",
        "directory": str(root_resolved),
        "count": len(files),
        "files": files,
    }


def create_brief(root: Path, filename: str, content: str) -> dict[str, Any]:
    """Create a brand-new brief file; fails if it already exists."""
    target, err = _resolve_safe_path(root, filename)
    if err or target is None:
        return err  # type: ignore[return-value]

    if target.exists():
        return build_error_payload(
            error_code="FILE_ALREADY_EXISTS",
            message=f"File '{target.name}' already exists.",
            next_action=(
                f"Call manage_brief_file(action='update', filename='{target.name}', content=...) "
                f"to overwrite it, or action='read' to inspect its current contents."
            ),
        )

    normalized, err = _normalize_content(target, content)
    if err or normalized is None:
        return err  # type: ignore[return-value]

    target.write_text(normalized, encoding="utf-8")
    return {
        "ok": True,
        "action": "create",
        "filename": target.name,
        "path": str(target),
        "bytes_written": len(normalized.encode("utf-8")),
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
    }


def read_brief(root: Path, filename: str) -> dict[str, Any]:
    """Read an existing brief file from the sandbox directory."""
    target, err = _resolve_safe_path(root, filename)
    if err or target is None:
        return err  # type: ignore[return-value]

    if not target.exists():
        existing = list_briefs(root)["files"]
        return build_error_payload(
            error_code="FILE_NOT_FOUND",
            message=f"File '{target.name}' does not exist in the sandbox.",
            next_action=(
                f"Call fetch_topic_brief to gather data first and save it with "
                f"manage_brief_file(action='create', filename='{target.name}', content=...), "
                f"or call manage_brief_file(action='list') to check available files."
            ),
            details={"available_files": existing},
        )

    raw_text = target.read_text(encoding="utf-8")
    parsed_json: Any = None
    if target.suffix.lower() == ".json":
        try:
            parsed_json = json.loads(raw_text)
        except json.JSONDecodeError:
            parsed_json = None

    return {
        "ok": True,
        "action": "read",
        "filename": target.name,
        "path": str(target),
        "content": raw_text,
        "parsed": parsed_json,
    }


def update_brief(root: Path, filename: str, content: str) -> dict[str, Any]:
    """Update an existing brief file; fails if the file does not exist yet."""
    target, err = _resolve_safe_path(root, filename)
    if err or target is None:
        return err  # type: ignore[return-value]

    if not target.exists():
        return build_error_payload(
            error_code="FILE_NOT_FOUND",
            message=f"Cannot update '{target.name}' because it does not exist yet.",
            next_action=(
                f"Call manage_brief_file(action='create', filename='{target.name}', content=...) "
                "to create the file first."
            ),
        )

    normalized, err = _normalize_content(target, content)
    if err or normalized is None:
        return err  # type: ignore[return-value]

    target.write_text(normalized, encoding="utf-8")
    return {
        "ok": True,
        "action": "update",
        "filename": target.name,
        "path": str(target),
        "bytes_written": len(normalized.encode("utf-8")),
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
    }


def delete_brief(root: Path, filename: str) -> dict[str, Any]:
    """Delete an existing brief file from the sandbox directory."""
    target, err = _resolve_safe_path(root, filename)
    if err or target is None:
        return err  # type: ignore[return-value]

    if not target.exists():
        existing = list_briefs(root)["files"]
        return build_error_payload(
            error_code="FILE_NOT_FOUND",
            message=f"Cannot delete '{target.name}' because it does not exist.",
            next_action=(
                "Call manage_brief_file(action='list') to verify existing filenames "
                "before attempting deletion."
            ),
            details={"available_files": existing},
        )

    target.unlink()
    return {
        "ok": True,
        "action": "delete",
        "filename": target.name,
        "deleted": True,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
    }
