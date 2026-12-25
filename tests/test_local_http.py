from __future__ import annotations

from pathlib import Path
import sys
from typing import Any

import pytest
from starlette.testclient import TestClient

from ai_job_search_mcp import cli
from ai_job_search_mcp.config import discover_workspace_root, resolve_workspace_root
from ai_job_search_mcp.http_app import create_http_app
from ai_job_search_mcp.models import SecurityError, ValidationError, WorkspaceConfig

INIT_PAYLOAD = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "pytest", "version": "1.0"},
    },
}

MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
}


def _make_valid_workspace(path: Path) -> Path:
    (path / "tools").mkdir(parents=True, exist_ok=True)
    (path / "tools" / "posting_guard.py").write_text("# stub\n", encoding="utf-8")
    (path / ".claude").mkdir(parents=True, exist_ok=True)
    return path


def test_discover_and_resolve_workspace_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AI_JOB_SEARCH_ROOT", raising=False)
    parent = tmp_path / "projects"
    repo_dir = parent / "ai-job-search-mcp"
    repo_dir.mkdir(parents=True)
    fake_home = tmp_path / "home"
    fake_home.mkdir()

    sibling = _make_valid_workspace(parent / "ai-job-search")
    found = discover_workspace_root(cwd=repo_dir, package_root=repo_dir, home=fake_home)
    assert found == sibling.resolve()
    assert (
        resolve_workspace_root(cwd=repo_dir, package_root=repo_dir, home=fake_home)
        == sibling.resolve()
    )

    sibling.rename(parent / "my-job-checkout")
    renamed = (parent / "my-job-checkout").resolve()
    assert discover_workspace_root(cwd=repo_dir, package_root=repo_dir, home=fake_home) == renamed

    child = _make_valid_workspace(repo_dir / "ai-job-search")
    assert discover_workspace_root(cwd=repo_dir, package_root=repo_dir, home=fake_home) == child.resolve()

    explicit = _make_valid_workspace(tmp_path / "explicit-ws")
    assert (
        resolve_workspace_root(explicit, cwd=repo_dir, package_root=repo_dir, home=fake_home)
        == explicit.resolve()
    )

    bad_root = tmp_path / "not-a-workspace"
    bad_root.mkdir()
    with pytest.raises(ValidationError):
        resolve_workspace_root(bad_root, cwd=repo_dir, package_root=repo_dir, home=fake_home)


def test_refuses_non_loopback_hosts(
    workspace_config: WorkspaceConfig,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for host in ("0.0.0.0", "192.168.1.10", "example.com"):
        with pytest.raises(SecurityError):
            create_http_app(workspace_config, host=host)

    rc = cli.main(["--root", str(workspace_config.root), "--host", "0.0.0.0"])
    assert rc == 1
    assert "non-loopback" in capsys.readouterr().err


def test_local_streamable_http_healthz_mcp_and_dns_rebinding(
    workspace_config: WorkspaceConfig,
) -> None:
    app = create_http_app(workspace_config, host="127.0.0.1")

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        health = client.get("/healthz")
        assert health.status_code == 200
        assert health.json() == {"status": "ok"}

        ok_ip = client.post(
            "/mcp",
            json=INIT_PAYLOAD,
            headers={**MCP_HEADERS, "Host": "127.0.0.1:8765"},
        )
        assert ok_ip.status_code == 200
        assert "ai-job-search-mcp" in ok_ip.text

        ok_localhost = client.post(
            "/mcp",
            json=INIT_PAYLOAD,
            headers={**MCP_HEADERS, "Host": "localhost:8765"},
        )
        assert ok_localhost.status_code == 200
        assert "ai-job-search-mcp" in ok_localhost.text

        blocked = client.post(
            "/mcp",
            json=INIT_PAYLOAD,
            headers={**MCP_HEADERS, "Host": "evil.example.com"},
        )
        assert blocked.status_code == 421


def test_cli_check_and_run(
    workspace_config: WorkspaceConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for env_key in (
        "AI_JOB_SEARCH_STDIO",
        "AI_JOB_SEARCH_LOCAL_ONLY",
        "AI_JOB_SEARCH_PUBLIC_URL",
        "AI_JOB_SEARCH_TUNNEL_NAME",
        "AI_JOB_SEARCH_TUNNEL_TOKEN",
        "AI_JOB_SEARCH_TUNNEL_TOKEN_FILE",
        "AI_JOB_SEARCH_STATE_DIR",
    ):
        monkeypatch.delenv(env_key, raising=False)

    seen_check_kwargs: list[dict[str, Any]] = []

    def _ok_deps(**kwargs: Any) -> list[tuple[str, bool, bool, str]]:
        seen_check_kwargs.append(kwargs)
        return [("python", True, True, sys.executable)]

    monkeypatch.setattr(cli, "check_dependencies", _ok_deps)
    rc_ok = cli.main(["--root", str(workspace_config.root), "--check"])
    assert rc_ok == 0
    assert seen_check_kwargs[-1]["cloudflared_required"] is True
    assert str(workspace_config.root) in capsys.readouterr().out

    rc_local_check = cli.main(["--root", str(workspace_config.root), "--local-only", "--check"])
    assert rc_local_check == 0
    assert seen_check_kwargs[-1]["cloudflared_required"] is False
    capsys.readouterr()

    rc_stdio_check = cli.main(["--root", str(workspace_config.root), "--stdio", "--check"])
    assert rc_stdio_check == 0
    assert seen_check_kwargs[-1]["cloudflared_required"] is False
    capsys.readouterr()

    stdio_calls: list[str] = []

    class _FakeMCPServer:
        def run(self, *, transport: str) -> None:
            stdio_calls.append(transport)

    monkeypatch.setattr(cli, "create_mcp_server", lambda _cfg: _FakeMCPServer())
    rc_stdio = cli.main(["--root", str(workspace_config.root), "--stdio"])
    assert rc_stdio == 0
    assert stdio_calls == ["stdio"]
    assert capsys.readouterr().out == ""

    monkeypatch.setattr(cli, "check_dependencies", lambda **_kw: [("bun", True, False, "not found")])
    rc_missing = cli.main(["--root", str(workspace_config.root), "--check"])
    assert rc_missing == 1
    assert "MISSING" in capsys.readouterr().out

    captured: dict[str, Any] = {}

    def _fake_run(app: Any, *, host: str, port: int, log_level: str) -> None:
        captured["app"] = app
        captured["host"] = host
        captured["port"] = port
        captured["log_level"] = log_level

    monkeypatch.setattr(cli.uvicorn, "run", _fake_run)
    rc_local = cli.main(
        ["--root", str(workspace_config.root), "--local-only", "--host", "localhost", "--port", "9876"]
    )
    assert rc_local == 0
    assert captured["host"] == "localhost"
    assert captured["port"] == 9876
    out = capsys.readouterr().out
    assert "http://localhost:9876/mcp" in out
    assert "http://localhost:9876/healthz" in out

    from ai_job_search_mcp.exposure import PublicOrigin

    stopped: list[bool] = []

    class _FakeTunnel:
        def __init__(self, origin: PublicOrigin) -> None:
            self.public_origin = origin

        def __enter__(self) -> _FakeTunnel:
            return self

        def __exit__(self, *_args: object) -> None:
            stopped.append(True)

    quick_origin = PublicOrigin.parse("https://quick-demo.trycloudflare.com")
    monkeypatch.setattr(cli, "start_quick_tunnel", lambda *_a, **_kw: _FakeTunnel(quick_origin))
    rc_quick = cli.main(["--root", str(workspace_config.root), "--port", "8765"])
    assert rc_quick == 0
    assert stopped == [True]
    quick_out = capsys.readouterr().out
    assert "https://quick-demo.trycloudflare.com/mcp" in quick_out
    assert "OAuth Approval Code:" in quick_out

    rc_named = cli.main(
        [
            "--root",
            str(workspace_config.root),
            "--public-url",
            "https://mcp.confibay.com",
            "--state-dir",
            str(tmp_path),
        ]
    )
    assert rc_named == 0
    named_out = capsys.readouterr().out
    assert "https://mcp.confibay.com/mcp" in named_out
    assert "OAuth State File:" in named_out
    assert (tmp_path / "oauth_mcp.confibay.com.json").is_file()


def test_cli_allow_latex_compile_flag() -> None:
    parser = cli.build_parser()
    assert parser.parse_args([]).allow_latex_compile is False
    assert parser.parse_args(["--allow-latex-compile"]).allow_latex_compile is True
