from __future__ import annotations

from pathlib import Path
import pytest

from ai_job_search_mcp.models import SecurityError, WorkspaceConfig
from ai_job_search_mcp.runner import SubprocessResult
from ai_job_search_mcp.tools import latex
from tests.conftest import make_minimal_pdf_bytes


def test_write_application_tex_normalizes_slug_and_protects_examples(
    workspace_config: WorkspaceConfig,
) -> None:
    res = latex.write_application_tex(
        workspace_config, "cv", "Acme Corp / Senior Dev!", "\\documentclass{article}\n"
    )
    assert res["path"] == "cv/main_acme_corp_senior_dev.tex"
    assert (workspace_config.root / res["path"]).is_file()

    cov = latex.write_application_tex(
        workspace_config, "cover_letter", "Acme Corp", "\\documentclass{cover}\n"
    )
    assert cov["path"] == "cover_letters/cover_acme_corp.tex"

    with pytest.raises(SecurityError):
        latex.write_application_tex(workspace_config, "cv", "example", "overwrite")
    with pytest.raises(SecurityError):
        latex.write_application_tex(workspace_config, "cover_letter", "example", "overwrite")


def test_compile_and_verify_pdf_renders_png_and_handles_layout_skip(
    workspace_config: WorkspaceConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tex = latex.write_application_tex(
        workspace_config, "cv", "Acme Dev", "\\documentclass{article}\n"
    )
    tex_file = workspace_config.root / tex["path"]
    pdf_file = tex_file.with_suffix(".pdf")
    aux_file = tex_file.with_suffix(".aux")
    log_file = tex_file.with_suffix(".log")

    captured_argv: list[list[str]] = []

    def fake_compile(argv: list[str], cwd: Path, timeout: float = 120.0, **kwargs) -> SubprocessResult:
        captured_argv.append(argv)
        pdf_file.write_bytes(make_minimal_pdf_bytes("Alice Python 2022-2026", pages=2))
        aux_file.write_text("aux", encoding="utf-8")
        log_file.write_text("log", encoding="utf-8")
        return SubprocessResult(argv=argv, returncode=0, stdout="Output written", stderr="")

    monkeypatch.setattr(latex, "find_executable", lambda name: name)
    monkeypatch.setattr(latex, "run_subprocess", fake_compile)
    monkeypatch.setenv("MOCK_VERIFY_LAYOUT_MODE", "skip")

    report, images = latex.compile_and_verify_pdf(workspace_config, "cv", tex["path"])
    assert report["ok"] is True
    assert "-no-shell-escape" in captured_argv[0]
    assert captured_argv[0][0] == "lualatex"
    assert report["page_count"] == 2
    assert report["verify_pdf"]["passed"] is True
    assert report["verify_layout"]["verdict"] == "skipped"
    assert "Alice Python 2022-2026" in report["ats_text"]
    assert len(images) == 2
    assert images[0].startswith(b"\x89PNG\r\n\x1a\n")
    assert not aux_file.exists()
    assert not log_file.exists()
    assert "main_acme_dev.aux" in report["cleaned_aux_files"]


def test_compile_failure_returns_log_tail_without_images(
    workspace_config: WorkspaceConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tex = latex.write_application_tex(
        workspace_config, "cover_letter", "Beta", "\\broken\n"
    )
    tex_file = workspace_config.root / tex["path"]
    log_file = tex_file.with_suffix(".log")

    def fake_fail(argv: list[str], cwd: Path, timeout: float = 120.0, **kwargs) -> SubprocessResult:
        log_file.write_text("! Undefined control sequence.\nl.1 \\broken\n", encoding="utf-8")
        return SubprocessResult(argv=argv, returncode=1, stdout="", stderr="compile error")

    monkeypatch.setattr(latex, "find_executable", lambda name: name)
    monkeypatch.setattr(latex, "run_subprocess", fake_fail)

    report, images = latex.compile_and_verify_pdf(workspace_config, "cover_letter", tex["path"])
    assert report["ok"] is False
    assert images == []
    assert "Undefined control sequence" in report["log_tail"]


def test_compile_blocks_wrong_folder(workspace_config: WorkspaceConfig) -> None:
    tex = latex.write_application_tex(workspace_config, "cv", "Wrong Folder", "x")
    with pytest.raises(SecurityError):
        latex.compile_and_verify_pdf(workspace_config, "cover_letter", tex["path"])
