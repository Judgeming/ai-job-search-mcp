from __future__ import annotations

import json
from pathlib import Path
import pytest

from ai_job_search_mcp.models import PROMPT_COMMANDS, WorkspaceConfig
from ai_job_search_mcp.runner import SubprocessResult
from ai_job_search_mcp.server import create_mcp_server
from ai_job_search_mcp.tools import portals

EXPECTED_TOOLS = {
    "get_workflow_spec",
    "get_candidate_profile",
    "list_portals",
    "run_portal_search",
    "run_portal_search_batch",
    "run_portal_detail",
    "scrape_state_store",
    "fetch_and_guard_posting",
    "guard_posting_text",
    "rank_candidates",
    "rank_sweep",
    "rank_apply",
    "write_application_tex",
    "compile_and_verify_pdf",
    "tracker_list",
    "tracker_upsert",
    "append_outcome",
    "generate_html_report",
    "list_workspace_files",
    "read_workspace_file",
    "write_workspace_file",
}


async def test_mcp_server_registers_tools_resources_and_prompts(
    workspace_config: WorkspaceConfig,
) -> None:
    mcp = create_mcp_server(workspace_config)

    tools = await mcp.list_tools()
    tool_names = {t.name for t in tools}
    assert EXPECTED_TOOLS == tool_names

    prompts = await mcp.list_prompts()
    assert {p.name for p in prompts} == set(PROMPT_COMMANDS)

    resources = await mcp.list_resources()
    templates = await mcp.list_resource_templates()
    assert any(str(r.uri) == "profile://claude-md" for r in resources)
    template_uris = {t.uri_template for t in templates}
    assert "workflow://{command}" in template_uris
    assert "profile://skill/{filename}" in template_uris


async def test_mcp_server_call_tool_round_trip(
    workspace_config: WorkspaceConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mcp = create_mcp_server(workspace_config)

    spec_res = await mcp.call_tool("get_workflow_spec", {"command": "apply"})
    spec_text = spec_res.content[0].text
    spec_data = json.loads(spec_text)
    assert spec_data["command"] == "apply"
    assert "Apply workflow spec" in spec_data["content"]

    scrape_spec_res = await mcp.call_tool("get_workflow_spec", {"command": "scrape"})
    scrape_spec_data = json.loads(scrape_spec_res.content[0].text)
    assert scrape_spec_data["command"] == "scrape"
    assert "search-queries.md" in scrape_spec_data["sibling_contents"]
    assert "# Queries" in scrape_spec_data["sibling_contents"]["search-queries.md"]

    scrape_prompt = await mcp.get_prompt("scrape", {})
    prompt_text = "\n".join(m.content.text for m in scrape_prompt.messages)
    assert "search-queries.md" in prompt_text
    assert "list_portals()" in prompt_text
    assert "run_portal_search_batch" in prompt_text

    scrape_resource = await mcp.read_resource("workflow://scrape")
    resource_text = "\n".join(str(item.content) for item in scrape_resource)
    assert "Scrape spec." in resource_text
    assert "search-queries.md" in resource_text
    assert "# Queries" in resource_text

    def fake_run(argv: list[str], cwd: Path, timeout: float = 60.0, **kwargs) -> SubprocessResult:
        query_val = argv[argv.index("--query") + 1] if "--query" in argv else ""
        payload = {
            "results": [
                {
                    "company": "Acme",
                    "title": f"{query_val} Engineer",
                    "url": f"https://jobs.example/{query_val}",
                }
            ]
        }
        return SubprocessResult(argv=argv, returncode=0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(portals, "find_executable", lambda name: "bun")
    monkeypatch.setattr(portals, "run_subprocess", fake_run)

    batch_res = await mcp.call_tool(
        "run_portal_search_batch",
        {
            "searches": [
                {"portal": "mock-search", "query": "python"},
                {"portal": "mock-search", "query": "backend"},
            ],
            "dedup": True,
        },
    )
    batch_data = json.loads(batch_res.content[0].text)
    assert batch_data["total_searches"] == 2
    assert batch_data["succeeded"] == 2
    assert batch_data["failed"] == 0
    assert len(batch_data["results"]) == 2
    assert {r["matched_query"] for r in batch_data["results"]} == {"python", "backend"}

    tracker_res = await mcp.call_tool("tracker_list", {})
    tracker_data = json.loads(tracker_res.content[0].text)
    assert tracker_data["exists"] is False
    assert "deadline" in tracker_data["columns"]


def test_mcp_server_stdio_subprocess_round_trip(workspace_config: WorkspaceConfig) -> None:
    import subprocess
    import sys

    proc = subprocess.Popen(
        [sys.executable, "-m", "ai_job_search_mcp", "--stdio", "--root", str(workspace_config.root)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    assert proc.stdin is not None
    assert proc.stdout is not None
    assert proc.stderr is not None

    def _send(payload: dict[str, object]) -> None:
        proc.stdin.write(json.dumps(payload) + "\n")
        proc.stdin.flush()

    def _recv() -> dict[str, object]:
        line = proc.stdout.readline()
        assert line, f"Unexpected EOF from stdio server. stderr={proc.stderr.read()!r}"
        return json.loads(line)

    try:
        _send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest-stdio", "version": "1.0"},
                },
            }
        )
        init_resp = _recv()
        assert init_resp["id"] == 1
        assert init_resp["result"]["serverInfo"]["name"] == "ai-job-search-mcp"

        _send({"jsonrpc": "2.0", "method": "notifications/initialized"})

        _send({"jsonrpc": "2.0", "id": 2, "method": "ping", "params": {}})
        ping_resp = _recv()
        assert ping_resp["id"] == 2
        assert ping_resp["result"] == {}

        _send({"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}})
        tools_resp = _recv()
        assert tools_resp["id"] == 3
        tool_names = {tool["name"] for tool in tools_resp["result"]["tools"]}
        assert tool_names == EXPECTED_TOOLS

        _send(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "tracker_list", "arguments": {}},
            }
        )
        call_resp = _recv()
        assert call_resp["id"] == 4
        tracker_payload = json.loads(call_resp["result"]["content"][0]["text"])
        assert tracker_payload["exists"] is False
        assert "deadline" in tracker_payload["columns"]

        proc.stdin.close()
        stderr_out = proc.stderr.read()
        rc = proc.wait(timeout=15)
        assert rc == 0, stderr_out
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)

