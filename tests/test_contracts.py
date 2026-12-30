"""Deterministic contract tests for ResearchBriefMCP (zero LLM calls, zero live HTTP)."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastmcp.exceptions import ToolError

from client.run_agent import redact_secrets
from server.mcp_server import (
    fetch_topic_brief_impl,
    manage_brief_file_impl,
    render_brief_dashboard_impl,
)


def test_read_only_caller_is_refused_write_and_delete(tmp_path: Path) -> None:
    """Permission contract: 'reader' cannot create, update, or delete files."""
    seed = tmp_path / "tata_sons.json"
    seed.write_text(json.dumps({"entity": "Tata Sons"}), encoding="utf-8")

    create_res = manage_brief_file_impl(
        action="create",
        filename="new_brief.json",
        content='{"hello": "world"}',
        caller_role="reader",
        data_dir=tmp_path,
    )
    assert create_res["ok"] is False
    assert create_res["error_code"] == "PERMISSION_DENIED"
    assert "reader" in create_res["next_action"].lower()
    assert not (tmp_path / "new_brief.json").exists()

    delete_res = manage_brief_file_impl(
        action="delete",
        filename="tata_sons.json",
        caller_role="reader",
        approved=True,
        data_dir=tmp_path,
    )
    assert delete_res["ok"] is False
    assert delete_res["error_code"] == "PERMISSION_DENIED"
    assert seed.exists(), "Seed file must remain intact after refused delete."


def test_delete_requires_explicit_approval_for_editor(tmp_path: Path) -> None:
    """Approval contract: even 'editor' must obtain approved=True before deleting."""
    target = tmp_path / "tata_sons.json"
    target.write_text(json.dumps({"entity": "Tata Sons"}), encoding="utf-8")

    blocked = manage_brief_file_impl(
        action="delete",
        filename="tata_sons.json",
        caller_role="editor",
        approved=False,
        data_dir=tmp_path,
    )
    assert blocked["ok"] is False
    assert blocked["error_code"] == "APPROVAL_REQUIRED"
    assert "approved=True" in blocked["next_action"]
    assert target.exists()

    allowed = manage_brief_file_impl(
        action="delete",
        filename="tata_sons.json",
        caller_role="editor",
        approved=True,
        data_dir=tmp_path,
    )
    assert allowed["ok"] is True
    assert allowed["deleted"] is True
    assert not target.exists()


def test_missing_file_read_returns_actionable_recovery_hint(tmp_path: Path) -> None:
    """Error contract: missing file tells the model which tools to call next."""
    res = manage_brief_file_impl(
        action="read",
        filename="missing_brief.json",
        caller_role="reader",
        data_dir=tmp_path,
    )
    assert res["ok"] is False
    assert res["error_code"] == "FILE_NOT_FOUND"
    assert "fetch_topic_brief" in res["next_action"]
    assert "create" in res["next_action"]


def test_crud_roundtrip_and_path_traversal_blocked(tmp_path: Path) -> None:
    """CRUD contract: create -> read -> update -> list -> delete + sandbox escape check."""
    created = manage_brief_file_impl(
        action="create",
        filename="tata_sons.json",
        content=json.dumps({"title": "Tata Sons", "holding": "Sir Dorabji Tata Trust"}),
        caller_role="editor",
        data_dir=tmp_path,
    )
    assert created["ok"] is True

    fetched = manage_brief_file_impl(
        action="read",
        filename="tata_sons.json",
        caller_role="reader",
        data_dir=tmp_path,
    )
    assert fetched["ok"] is True
    assert fetched["parsed"]["title"] == "Tata Sons"

    updated = manage_brief_file_impl(
        action="update",
        filename="tata_sons.json",
        content=json.dumps({"title": "Tata Sons", "holding": "Tata Trusts (~66%)"}),
        caller_role="editor",
        data_dir=tmp_path,
    )
    assert updated["ok"] is True

    listed = manage_brief_file_impl(action="list", caller_role="reader", data_dir=tmp_path)
    assert listed["files"] == ["tata_sons.json"]

    traversal = manage_brief_file_impl(
        action="read",
        filename="../../etc/passwd",
        caller_role="editor",
        data_dir=tmp_path,
    )
    assert traversal["ok"] is False
    assert traversal["error_code"] == "INVALID_FILENAME"
    assert traversal["next_action"]


def test_internet_tool_404_returns_actionable_suggestions() -> None:
    """Internet tool contract: 404 triggers OpenSearch suggestions without live network."""
    def handler(request: httpx.Request) -> httpx.Response:
        if "/page/summary/" in request.url.path:
            return httpx.Response(404, json={"title": "Not found."})
        if "opensearch" in str(request.url):
            return httpx.Response(200, json=["Tata Sonz", ["Tata Sons", "Tata Group"]])
        return httpx.Response(500)

    mock_client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        res = fetch_topic_brief_impl("Tata Sonz", http_client=mock_client)
    finally:
        mock_client.close()

    assert res["ok"] is False
    assert res["error_code"] == "TOPIC_NOT_FOUND"
    assert "Tata Sons" in res["next_action"]
    assert res["details"]["suggestions"] == ["Tata Sons", "Tata Group"]


def test_prefab_dashboard_contract_and_validation(tmp_path: Path) -> None:
    """Prefab UI contract: returns serializable PrefabApp and rejects blank input."""
    app = render_brief_dashboard_impl(
        title="Tata Sons Ownership Brief",
        summary="Tata Sons is the principal holding company of the Tata Group.",
        source_url="https://en.wikipedia.org/wiki/Tata_Sons",
        saved_filename="tata_sons.json",
        key_facts=["Majority owned by philanthropic Tata Trusts (~66%)."],
        export_dir=tmp_path,
    )
    wire = app.to_json()
    serialized = json.dumps(wire)
    assert "Tata Sons Ownership Brief" in serialized
    assert "Tata Trusts (~66%)" in serialized
    assert (tmp_path / "tata_sons_ownership_brief_dashboard.html").exists()

    with pytest.raises(ToolError) as exc_info:
        render_brief_dashboard_impl(title="", summary="", export_dir=tmp_path)
    assert "NEXT_ACTION:" in str(exc_info.value)


def test_log_redactor_scrubs_secrets() -> None:
    """Security contract: API keys and bearer tokens are scrubbed from logs."""
    sample = {
        "api_key": "AIzaSyExampleKey123456789012345",
        "note": "Authorization: Bearer super_secret_token_987654321",
    }
    redacted = redact_secrets(sample)
    assert redacted["api_key"] == "[REDACTED]"
    assert "super_secret_token" not in redacted["note"]
