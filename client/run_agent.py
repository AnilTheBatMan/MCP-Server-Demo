"""Agent runner that connects Gemini to our FastMCP server, logs every step to JSONL,
scrubs secrets before writing logs, and opens rendered Prefab dashboards in the browser.

Usage:
    # Full 3-tool workflow (Internet -> File CRUD -> Prefab UI):
    python client/run_agent.py --role editor \
        --prompt "Find the ownership details of Tata Sons, save those details in tata_sons.json, and show them to me on a dashboard."

    # Permission failure demo (read-only caller blocked from deleting):
    python client/run_agent.py --role reader \
        --prompt "Delete tata_sons.json from local storage."
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import time
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from fastmcp import Client
from google import genai
from google.genai import types
from prefab_ui.app import PrefabApp

from server.mcp_server import mcp

load_dotenv()

SECRET_PATTERNS = [
    re.compile(r"AIza[0-9A-Za-z\-_]{20,}"),
    re.compile(r"sk-[A-Za-z0-9\-_]{20,}"),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{12,}"),
    re.compile(r"(?i)(api[_-]?key\s*[:=]\s*['\"]?)[A-Za-z0-9._\-]{12,}"),
]


def redact_secrets(value: Any) -> Any:
    """Recursively scrub API keys and tokens before writing logs to disk."""
    if isinstance(value, str):
        redacted = value
        for pattern in SECRET_PATTERNS:
            redacted = pattern.sub("[REDACTED]", redacted)
        return redacted
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            if any(tok in str(k).lower() for tok in ("api_key", "secret", "token", "password")):
                cleaned[k] = "[REDACTED]"
            else:
                cleaned[k] = redact_secrets(v)
        return cleaned
    if isinstance(value, list):
        return [redact_secrets(item) for item in value]
    return value


def _write_log_event(log_path: Path, event: dict[str, Any]) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    safe_event = redact_secrets(
        {"timestamp_utc": datetime.now(timezone.utc).isoformat(), **event}
    )
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(safe_event, ensure_ascii=False) + "\n")


def _clean_schema_for_gemini(schema: dict[str, Any]) -> dict[str, Any]:
    """Strip JSON Schema keys not accepted by Gemini FunctionDeclaration."""
    disallowed = {"additionalProperties", "$schema", "title", "default"}
    cleaned: dict[str, Any] = {}
    for key, val in schema.items():
        if key in disallowed:
            continue
        if key == "properties" and isinstance(val, dict):
            # Keys inside "properties" are parameter names (e.g. a parameter named "title"),
            # so preserve them and only clean each property's schema dict.
            cleaned[key] = {
                prop_name: _clean_schema_for_gemini(prop_schema)
                if isinstance(prop_schema, dict)
                else prop_schema
                for prop_name, prop_schema in val.items()
            }
            continue
        if key == "anyOf" and isinstance(val, list):
            # Collapse Optional[T] (anyOf: [T, null]) into T for cleaner declarations.
            non_null = [v for v in val if isinstance(v, dict) and v.get("type") != "null"]
            if non_null:
                cleaned.update(_clean_schema_for_gemini(non_null[0]))
            continue
        if isinstance(val, dict):
            cleaned[key] = _clean_schema_for_gemini(val)
        elif isinstance(val, list):
            cleaned[key] = [
                _clean_schema_for_gemini(item) if isinstance(item, dict) else item
                for item in val
            ]
        else:
            cleaned[key] = val
    return cleaned


def _extract_mcp_result(result: Any) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Normalize FastMCP CallToolResult into (model_payload, prefab_wire_json)."""
    prefab_wire: dict[str, Any] | None = None

    structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict) and "$prefab" in structured:
        prefab_wire = structured
        return (
            {
                "ok": True,
                "rendered_ui": True,
                "title": structured.get("title") or structured.get("state", {}).get("title"),
                "message": "Prefab dashboard rendered successfully.",
            },
            prefab_wire,
        )

    data = getattr(result, "data", None)
    if isinstance(data, dict):
        return data, None

    text_blocks = [
        getattr(block, "text", "")
        for block in getattr(result, "content", [])
        if getattr(block, "text", None)
    ]
    joined = "\n".join(text_blocks).strip()
    try:
        parsed = json.loads(joined)
        if isinstance(parsed, dict):
            return parsed, None
    except json.JSONDecodeError:
        pass

    return {"ok": not getattr(result, "is_error", False), "output": joined}, None


async def run_agent(
    *,
    prompt: str,
    role: str,
    model: str,
    open_browser: bool = True,
    max_turns: int = 8,
) -> Path:
    """Run the multi-turn LLM + MCP tool loop and return the JSONL log file path."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError(
            "GEMINI_API_KEY is not set. Copy .env.example to .env and add your key."
        )

    # Set role in environment so the server enforces the active caller role.
    os.environ["MCP_CALLER_ROLE"] = role

    log_dir = Path(os.getenv("MCP_LOG_DIR", "./logs"))
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    log_path = log_dir / f"run_{timestamp}_{role}.jsonl"

    _write_log_event(
        log_path,
        {"event": "session_start", "model": model, "caller_role": role, "prompt": prompt},
    )

    llm_client = genai.Client(api_key=api_key)

    async with Client(mcp) as mcp_client:
        tools = await mcp_client.list_tools()
        declarations = [
            types.FunctionDeclaration(
                name=tool.name,
                description=tool.description or "",
                parameters=_clean_schema_for_gemini(tool.input_schema),
            )
            for tool in tools
        ]
        gemini_tools = [types.Tool(function_declarations=declarations)]

        system_instruction = (
            f"You are an agent connected to ResearchBriefMCP. Active caller role: '{role}'. "
            "Use the available MCP tools to fulfill the user's request end-to-end. "
            "Whenever a tool returns ok=false, read its 'next_action' field carefully and "
            "follow that guidance. Never fabricate tool results."
        )

        contents: list[types.Content] = [
            types.Content(role="user", parts=[types.Part.from_text(text=prompt)])
        ]

        print(f"\n[Agent] Role={role} | Model={model}")
        print(f"[Agent] Prompt: {prompt}")
        print(f"[Agent] Logging to: {log_path}\n")

        for turn in range(1, max_turns + 1):
            response = llm_client.models.generate_content(
                model=model,
                contents=contents,
                config=types.GenerateContentConfig(
                    system_instruction=system_instruction,
                    tools=gemini_tools,
                    temperature=0.2,
                ),
            )

            candidate = response.candidates[0]
            contents.append(candidate.content)

            function_calls = [
                part.function_call
                for part in (candidate.content.parts or [])
                if part.function_call is not None
            ]

            if not function_calls:
                final_text = response.text or ""
                print(f"[Assistant]\n{final_text}\n")
                _write_log_event(
                    log_path,
                    {"event": "assistant_final", "turn": turn, "text": final_text},
                )
                break

            tool_response_parts: list[types.Part] = []
            for fc in function_calls:
                tool_name = fc.name
                tool_args = dict(fc.args or {})
                # Enforce the active CLI role on manage_brief_file so the model cannot escalate itself.
                if tool_name == "manage_brief_file":
                    tool_args["caller_role"] = role

                print(f"[Tool Call #{turn}] {tool_name}({json.dumps(tool_args, ensure_ascii=False)})")
                started = time.perf_counter()
                raw_result = await mcp_client.call_tool(
                    tool_name, tool_args, raise_on_error=False
                )
                elapsed_ms = round((time.perf_counter() - started) * 1000, 1)

                payload, prefab_wire = _extract_mcp_result(raw_result)
                print(
                    f"[Tool Result #{turn}] ({elapsed_ms} ms) "
                    f"ok={payload.get('ok')} | {str(payload)[:220]}"
                )

                _write_log_event(
                    log_path,
                    {
                        "event": "tool_call",
                        "turn": turn,
                        "tool": tool_name,
                        "arguments": tool_args,
                        "elapsed_ms": elapsed_ms,
                        "is_error": getattr(raw_result, "is_error", False) or payload.get("ok") is False,
                        "result": payload,
                    },
                )

                if prefab_wire is not None:
                    ui_dir = Path(os.getenv("MCP_UI_DIR", "./data/ui"))
                    ui_dir.mkdir(parents=True, exist_ok=True)
                    html_file = (ui_dir / f"dashboard_{timestamp}.html").resolve()
                    html_file.write_text(PrefabApp.from_json(prefab_wire).html(), encoding="utf-8")
                    print(f"[Prefab UI] Exported dashboard to: {html_file}")
                    _write_log_event(
                        log_path,
                        {"event": "prefab_ui_exported", "html_path": str(html_file)},
                    )
                    if open_browser:
                        webbrowser.open(html_file.as_uri())

                tool_response_parts.append(
                    types.Part.from_function_response(name=tool_name, response=payload)
                )

            contents.append(types.Content(role="user", parts=tool_response_parts))

    return log_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the MCP Assignment Agent.")
    parser.add_argument(
        "--prompt",
        required=True,
        help="Single user prompt to execute against the MCP server.",
    )
    parser.add_argument(
        "--role",
        default=os.getenv("MCP_CALLER_ROLE", "editor"),
        choices=["reader", "editor", "admin"],
        help="Caller permission role enforced by the server.",
    )
    parser.add_argument(
        "--model",
        default=os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite"),
        help="Gemini model name.",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Skip automatically opening the exported Prefab HTML dashboard.",
    )
    args = parser.parse_args()

    asyncio.run(
        run_agent(
            prompt=args.prompt,
            role=args.role,
            model=args.model,
            open_browser=not args.no_browser,
        )
    )


if __name__ == "__main__":
    main()
