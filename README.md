# ResearchBriefMCP — Custom MCP Server + Prefab UI

A FastMCP server connected to a Gemini tool-calling agent with three MCP tools, caller-role & approval guards, actionable LLM error recovery, and deterministic contract tests (no LLM calls).

## Folder Structure

```text
mcp-assignment/
├── .env.example
├── .gitignore
├── pyproject.toml
├── README.md
├── server/
│   ├── __init__.py
│   ├── auth.py           # Caller role (reader/editor/admin) & delete approval guard
│   ├── errors.py         # Structured actionable errors (with NEXT_ACTION)
│   ├── storage.py        # Sandboxed local JSON/Markdown CRUD
│   └── mcp_server.py     # FastMCP server with all 3 tools
├── client/
│   └── run_agent.py      # Gemini + FastMCP client runner with redacted JSONL logs
├── tests/
│   └── test_contracts.py # 7 deterministic pytest contract tests (no LLM)
└── artifacts/
    ├── sample_llm_run.jsonl
    └── sample_pytest_output.txt
```

## Tools Exposed

| Tool | Category | Description | Safety / Guardrails |
| :--- | :--- | :--- | :--- |
| `fetch_topic_brief` | Internet | Queries Wikipedia's REST summary API for a topic and normalizes citations & facts. | HTTPS domain allowlist (`en.wikipedia.org`), 10s timeout, 404 returns OpenSearch title suggestions in `next_action`. |
| `manage_brief_file` | Local File CRUD | Supports `create`, `read`, `update`, `delete`, and `list` for `.json` and `.md` files inside `./data/briefs/`. | Path-traversal sandbox; `reader` role blocked from mutating; `delete` requires `approved=True`. |
| `render_brief_dashboard` | Prefab UI | Renders a declarative `PrefabApp` dashboard (`@mcp.tool(app=True)`) and exports standalone HTML. | Validates required inputs and returns actionable `ToolError` if missing. |

## Quick Start

### 1. Create a virtual environment & install dependencies

```bash
python -m venv .venv
# macOS / Linux:
source .venv/bin/activate
# Windows (PowerShell):
# .venv\Scripts\Activate.ps1

pip install -e ".[dev]"
```

### 2. Configure environment variables (keep `.env` out of Git)

```bash
cp .env.example .env
# Edit .env and add your real GEMINI_API_KEY
```

### 3. Run the deterministic contract tests (no LLM needed)

```bash
pytest -v | tee artifacts/pytest_output.txt
```

### 4. Run the single prompt that exercises all 3 tools

```bash
python client/run_agent.py --role editor \
  --prompt "Find the ownership details of Tata Sons, save those details in tata_sons.json, and show them to me on a dashboard."
```

* Logs are written to `logs/run_<timestamp>_editor.jsonl` (secrets auto-redacted).
* The rendered Prefab UI dashboard automatically opens in your browser (or preview interactively via `fastmcp dev apps server/mcp_server.py`).

### 5. Demonstrate a safety refusal (for your video)

```bash
python client/run_agent.py --role reader \
  --prompt "Delete tata_sons.json from local storage."
```

## Before Pushing to GitHub

1. Copy your real redacted run log from `logs/` into `artifacts/`.
2. Save your real `pytest -v` output into `artifacts/pytest_output.txt`.
3. Verify `.env` is ignored: `git status --ignored`.
