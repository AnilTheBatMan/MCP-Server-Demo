"""Custom FastMCP server exposing three tools:
1. fetch_topic_brief      (Internet API lookup with allowlist + recovery hints)
2. manage_brief_file      (Sandboxed local file CRUD with role & approval guards)
3. render_brief_dashboard (Prefab UI interactive dashboard component)
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, urlparse

import httpx
from dotenv import load_dotenv
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from prefab_ui.app import PrefabApp
from prefab_ui.components import (
    Badge,
    Card,
    CardContent,
    CardHeader,
    Column,
    H3,
    Row,
    Separator,
    Small,
    Text,
)

from server.auth import check_file_permission, resolve_role
from server.errors import build_error_payload, format_error_for_llm
from server.storage import (
    create_brief,
    delete_brief,
    get_default_data_dir,
    list_briefs,
    read_brief,
    update_brief,
)

load_dotenv()

ALLOWED_DOMAINS = {"en.wikipedia.org"}
HTTP_TIMEOUT_SECONDS = 10.0
USER_AGENT = "ResearchBriefMCP/0.1 (Educational MCP Assignment)"

mcp = FastMCP(
    name="ResearchBriefMCP",
    instructions=(
        "Use fetch_topic_brief to gather grounded web facts, manage_brief_file to "
        "persist or inspect JSON/Markdown briefs inside the local sandbox, and "
        "render_brief_dashboard to present the results to the user in a Prefab UI."
    ),
)


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", value.strip().lower()).strip("_")
    return slug[:60] or "brief"


def _validate_url_domain(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme == "https" and parsed.netloc in ALLOWED_DOMAINS


def fetch_topic_brief_impl(
    topic: str,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Core implementation of the internet lookup tool (injectable client for tests)."""
    cleaned = topic.strip()
    if not cleaned:
        return build_error_payload(
            error_code="EMPTY_TOPIC",
            message="Topic cannot be empty.",
            next_action="Provide a specific entity or subject name (e.g., 'Tata Sons') and retry.",
        )

    slug = quote(cleaned.replace(" ", "_"), safe="")
    summary_url = f"https://en.wikipedia.org/api/rest_v1/page/summary/{slug}"
    if not _validate_url_domain(summary_url):
        return build_error_payload(
            error_code="DOMAIN_BLOCKED",
            message="Requested URL is outside the allowlisted domains.",
            next_action="Only query topics supported by the allowlisted Wikipedia endpoint.",
            retryable=False,
        )

    owns_client = http_client is None
    client = http_client or httpx.Client(
        timeout=HTTP_TIMEOUT_SECONDS,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        follow_redirects=True,
    )

    try:
        resp = client.get(summary_url)
        if resp.status_code == 404:
            # Fetch close title matches so the model receives an actionable recovery hint.
            suggestions: list[str] = []
            try:
                search_url = (
                    "https://en.wikipedia.org/w/api.php"
                    f"?action=opensearch&search={quote(cleaned)}&limit=5&namespace=0&format=json"
                )
                search_resp = client.get(search_url)
                if search_resp.status_code == 200:
                    payload = search_resp.json()
                    if isinstance(payload, list) and len(payload) > 1 and isinstance(payload[1], list):
                        suggestions = [str(item) for item in payload[1][:5]]
            except Exception:
                suggestions = []

            hint = (
                f"Retry fetch_topic_brief with one of these exact titles: {suggestions}."
                if suggestions
                else "Broaden or simplify the topic name (e.g., 'Tata Sons') and retry fetch_topic_brief."
            )
            return build_error_payload(
                error_code="TOPIC_NOT_FOUND",
                message=f"No Wikipedia summary page found for '{cleaned}'.",
                next_action=hint,
                details={"suggestions": suggestions},
            )

        resp.raise_for_status()
        data = resp.json()
    except httpx.TimeoutException:
        return build_error_payload(
            error_code="UPSTREAM_TIMEOUT",
            message=f"Timed out after {HTTP_TIMEOUT_SECONDS}s while fetching '{cleaned}'.",
            next_action="Wait briefly and retry fetch_topic_brief once, or check local cache via manage_brief_file(action='list').",
        )
    except httpx.HTTPError as exc:
        return build_error_payload(
            error_code="UPSTREAM_HTTP_ERROR",
            message=f"HTTP error while fetching '{cleaned}': {exc}",
            next_action="Verify network connectivity or check existing saved briefs with manage_brief_file(action='list').",
        )
    finally:
        if owns_client:
            client.close()

    extract = str(data.get("extract", "")).strip()
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", extract) if s.strip()]
    canonical_url = (
        data.get("content_urls", {}).get("desktop", {}).get("page")
        or f"https://en.wikipedia.org/wiki/{slug}"
    )

    return {
        "ok": True,
        "topic": cleaned,
        "title": data.get("title", cleaned),
        "description": data.get("description", ""),
        "summary": extract,
        "key_facts": sentences[:5],
        "source_url": canonical_url,
        "fetched_at_utc": datetime.now(timezone.utc).isoformat(),
    }


def manage_brief_file_impl(
    *,
    action: Literal["create", "read", "update", "delete", "list"],
    filename: str = "",
    content: str = "",
    caller_role: str | None = None,
    approved: bool = False,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """Core implementation of sandboxed local file CRUD with permission checks."""
    effective_role = resolve_role(caller_role)
    denial = check_file_permission(
        action=action,
        filename=filename,
        role=effective_role,
        approved=approved,
    )
    if denial is not None:
        return denial

    root = data_dir if data_dir is not None else get_default_data_dir()
    normalized_action = action.strip().lower()

    if normalized_action == "list":
        return list_briefs(root)
    if normalized_action == "create":
        return create_brief(root, filename, content)
    if normalized_action == "read":
        return read_brief(root, filename)
    if normalized_action == "update":
        return update_brief(root, filename, content)
    if normalized_action == "delete":
        return delete_brief(root, filename)

    return build_error_payload(
        error_code="INVALID_ACTION",
        message=f"Unsupported action '{action}'.",
        next_action="Use one of: 'create', 'read', 'update', 'delete', or 'list'.",
    )


def render_brief_dashboard_impl(
    *,
    title: str,
    summary: str,
    source_url: str = "",
    saved_filename: str = "",
    key_facts: list[str] | None = None,
    export_dir: Path | None = None,
) -> PrefabApp:
    """Build a PrefabApp dashboard and optionally export standalone HTML for browser preview."""
    clean_title = title.strip()
    clean_summary = summary.strip()
    if not clean_title or not clean_summary:
        err = build_error_payload(
            error_code="INVALID_DASHBOARD_INPUT",
            message="Both 'title' and 'summary' are required to render the dashboard.",
            next_action=(
                "Call fetch_topic_brief or manage_brief_file(action='read', ...) first, "
                "then pass non-empty 'title' and 'summary' to render_brief_dashboard."
            ),
        )
        raise ToolError(format_error_for_llm(err))

    facts = [f.strip() for f in (key_facts or []) if f and f.strip()]
    rendered_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    with PrefabApp(
        title=f"{clean_title} — Brief Dashboard",
        state={
            "title": clean_title,
            "summary": clean_summary,
            "source_url": source_url,
            "saved_filename": saved_filename,
            "fact_count": len(facts),
            "rendered_at": rendered_at,
        },
        css_class="max-w-3xl mx-auto p-6",
    ) as app:
        with Column(gap=4):
            with Row(gap=2):
                Badge("MCP + Prefab UI")
                if saved_filename:
                    Badge(f"Saved: {saved_filename}")
                Badge(f"Rendered: {rendered_at}")

            with Card():
                with CardHeader():
                    H3(clean_title)
                    if source_url:
                        Small(f"Source: {source_url}")
                with CardContent():
                    with Column(gap=3):
                        Text(clean_summary)
                        if facts:
                            Separator()
                            Small("Key Highlights")
                            for idx, fact in enumerate(facts, start=1):
                                Text(f"{idx}. {fact}")

    # Export a standalone HTML file so CLI/browser workflows can open it immediately.
    ui_dir = export_dir if export_dir is not None else Path(os.getenv("MCP_UI_DIR", "./data/ui"))
    ui_dir.mkdir(parents=True, exist_ok=True)
    html_path = (ui_dir / f"{_slugify(clean_title)}_dashboard.html").resolve()
    html_path.write_text(app.html(), encoding="utf-8")

    return app


# ---------------------------------------------------------------------------
# MCP Tool Registrations
# ---------------------------------------------------------------------------


@mcp.tool()
def fetch_topic_brief(topic: str) -> dict[str, Any]:
    """Fetch a structured brief for a topic from Wikipedia's public REST API.

    Args:
        topic: Subject or organization to research (e.g., "Tata Sons").
    """
    return fetch_topic_brief_impl(topic)


@mcp.tool()
def manage_brief_file(
    action: Literal["create", "read", "update", "delete", "list"],
    filename: str = "",
    content: str = "",
    caller_role: str | None = None,
    approved: bool = False,
) -> dict[str, Any]:
    """Perform sandboxed CRUD operations on local .json or .md brief files.

    Safety rules:
    - Callers with role='reader' are refused create, update, and delete.
    - Deleting a file requires approved=True after explicit user confirmation.

    Args:
        action: One of 'create', 'read', 'update', 'delete', or 'list'.
        filename: Plain filename inside the sandbox (e.g., 'tata_sons.json').
        content: Text or JSON string to write for 'create' and 'update'.
        caller_role: Optional role override ('reader', 'editor', 'admin'); defaults to MCP_CALLER_ROLE.
        approved: Must be True for 'delete' after explicit user confirmation.
    """
    return manage_brief_file_impl(
        action=action,
        filename=filename,
        content=content,
        caller_role=caller_role,
        approved=approved,
    )


@mcp.tool(app=True)
def render_brief_dashboard(
    title: str,
    summary: str,
    source_url: str = "",
    saved_filename: str = "",
    key_facts: list[str] | None = None,
) -> PrefabApp:
    """Render a research brief as an interactive Prefab UI dashboard.

    Args:
        title: Dashboard heading (e.g., 'Tata Sons Ownership Brief').
        summary: Concise executive summary to display.
        source_url: Original reference URL for attribution.
        saved_filename: Local file where the brief was persisted (e.g., 'tata_sons.json').
        key_facts: Optional list of 2-5 bullet highlights.
    """
    return render_brief_dashboard_impl(
        title=title,
        summary=summary,
        source_url=source_url,
        saved_filename=saved_filename,
        key_facts=key_facts,
    )


if __name__ == "__main__":
    mcp.run()
