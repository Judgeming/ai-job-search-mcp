from __future__ import annotations

from dataclasses import replace
import os
import subprocess
from pathlib import Path
import sys
from typing import Any

import pytest

from ai_job_search_mcp.models import SecurityError, WorkspaceConfig
from ai_job_search_mcp.runner import SubprocessResult, build_minimal_env, run_subprocess
from ai_job_search_mcp.tools import latex
from tests.conftest import make_minimal_pdf_bytes


def _latex_enabled_config(
    workspace_config: WorkspaceConfig,
    *,
    approval_callback: Any = None,
) -> WorkspaceConfig:
    return replace(
        workspace_config,
        allow_latex_compile=True,
        latex_approval_callback=approval_callback,
    )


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


def test_compile_disabled_by_default_without_running_subprocess(
    workspace_config: WorkspaceConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tex = latex.write_application_tex(
        workspace_config, "cv", "Default Blocked", "\\documentclass{article}\n"
    )
    called = False

    def fail_if_called(*_args: Any, **_kwargs: Any) -> SubprocessResult:
        nonlocal called
        called = True
        raise AssertionError("run_subprocess must not be called when allow_latex_compile is False")

    monkeypatch.setattr(latex, "run_subprocess", fail_if_called)

    with pytest.raises(SecurityError, match="--allow-latex-compile"):
        latex.compile_and_verify_pdf(workspace_config, "cv", tex["path"])
    assert called is False


def test_compile_and_verify_pdf_renders_png_and_handles_layout_skip(
    workspace_config: WorkspaceConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _latex_enabled_config(workspace_config, approval_callback=lambda _p, _e: True)
    tex = latex.write_application_tex(
        cfg, "cv", "Acme Dev", "\\documentclass{article}\n"
    )
    tex_file = cfg.root / tex["path"]
    pdf_file = tex_file.with_suffix(".pdf")
    aux_file = tex_file.with_suffix(".aux")
    log_file = tex_file.with_suffix(".log")

    captured_argv: list[list[str]] = []

    def fake_compile(argv: list[str], cwd: Path, timeout: float = 120.0, **kwargs: Any) -> SubprocessResult:
        captured_argv.append(argv)
        (cwd / pdf_file.name).write_bytes(make_minimal_pdf_bytes("Alice Python 2022-2026", pages=2))
        (cwd / aux_file.name).write_text("aux", encoding="utf-8")
        (cwd / log_file.name).write_text("log", encoding="utf-8")
        return SubprocessResult(argv=argv, returncode=0, stdout="Output written", stderr="")

    monkeypatch.setattr(latex, "find_executable", lambda name: name if name == "lualatex" else None)
    monkeypatch.setattr(latex, "run_subprocess", fake_compile)
    monkeypatch.setenv("MOCK_VERIFY_LAYOUT_MODE", "skip")

    report, images = latex.compile_and_verify_pdf(cfg, "cv", tex["path"])
    assert report["ok"] is True
    assert report["execution_mode"] == "terminal_approved"
    assert "-no-shell-escape" in captured_argv[0]
    assert captured_argv[0][0] == "lualatex"
    assert report["page_count"] == 2
    assert report["verify_pdf"]["passed"] is True
    assert report["verify_layout"]["verdict"] == "skipped"
    assert "Alice Python 2022-2026" in report["ats_text"]
    assert len(images) == 2
    assert images[0].startswith(b"\x89PNG\r\n\x1a\n")
    assert pdf_file.is_file()
    assert not aux_file.exists()
    assert not log_file.exists()
    assert "main_acme_dev.aux" in report["cleaned_aux_files"]


def test_compile_failure_returns_log_tail_without_images(
    workspace_config: WorkspaceConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _latex_enabled_config(workspace_config, approval_callback=lambda _p, _e: True)
    tex = latex.write_application_tex(
        cfg, "cover_letter", "Beta", "\\broken\n"
    )
    tex_file = cfg.root / tex["path"]
    log_file = tex_file.with_suffix(".log")

    def fake_fail(argv: list[str], cwd: Path, timeout: float = 120.0, **kwargs: Any) -> SubprocessResult:
        (cwd / log_file.name).write_text("! Undefined control sequence.\nl.1 \\broken\n", encoding="utf-8")
        return SubprocessResult(argv=argv, returncode=1, stdout="", stderr="compile error")

    monkeypatch.setattr(latex, "find_executable", lambda name: name if name == "xelatex" else None)
    monkeypatch.setattr(latex, "run_subprocess", fake_fail)

    report, images = latex.compile_and_verify_pdf(cfg, "cover_letter", tex["path"])
    assert report["ok"] is False
    assert report["execution_mode"] == "terminal_approved"
    assert images == []
    assert "Undefined control sequence" in report["log_tail"]
    assert log_file.is_file()


def test_compile_blocks_wrong_folder(workspace_config: WorkspaceConfig) -> None:
    cfg = _latex_enabled_config(workspace_config, approval_callback=lambda _p, _e: True)
    tex = latex.write_application_tex(cfg, "cv", "Wrong Folder", "x")
    with pytest.raises(SecurityError, match="cover_letters/"):
        latex.compile_and_verify_pdf(cfg, "cover_letter", tex["path"])


def test_compile_strips_secrets_from_subprocess_env(
    workspace_config: WorkspaceConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SECRET_TOKEN", "super-secret")
    monkeypatch.setenv("AI_JOB_SEARCH_TUNNEL_TOKEN", "tok")

    cfg = _latex_enabled_config(workspace_config, approval_callback=lambda _p, _e: True)
    tex = latex.write_application_tex(cfg, "cv", "Env Check", "\\documentclass{article}\n")
    tex_file = cfg.root / tex["path"]
    pdf_file = tex_file.with_suffix(".pdf")

    captured_env: dict[str, str] = {}

    def fake_compile(argv: list[str], cwd: Path, timeout: float = 120.0, **kwargs: Any) -> SubprocessResult:
        env_override = kwargs.get("env_override")
        assert isinstance(env_override, dict)
        captured_env.update(env_override)
        (cwd / pdf_file.name).write_bytes(make_minimal_pdf_bytes("Env Check 2022-2026", pages=2))
        return SubprocessResult(argv=argv, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(latex, "find_executable", lambda name: name if name == "lualatex" else None)
    monkeypatch.setattr(latex, "run_subprocess", fake_compile)

    report, _ = latex.compile_and_verify_pdf(cfg, "cv", tex["path"])
    assert report["ok"] is True
    assert "SECRET_TOKEN" not in captured_env
    assert "AI_JOB_SEARCH_TUNNEL_TOKEN" not in captured_env
    assert captured_env["openin_any"] == "p"
    assert captured_env["openout_any"] == "p"

    minimal = build_minimal_env(extra={"openin_any": "p"}, include_tex=True)
    probe = run_subprocess(
        [
            sys.executable,
            "-c",
            "import os; print(os.environ.get('SECRET_TOKEN', ''), os.environ.get('openin_any', ''))",
        ],
        cwd=workspace_config.root,
        env_override=minimal,
    )
    assert probe.returncode == 0
    assert probe.stdout.strip() == "p"


def test_compile_linux_bwrap_sandbox_plan(
    workspace_config: WorkspaceConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _latex_enabled_config(workspace_config)
    tex = latex.write_application_tex(cfg, "cv", "Linux Bwrap", "\\documentclass{article}\n")
    tex_file = cfg.root / tex["path"]
    pdf_file = tex_file.with_suffix(".pdf")
    cv_dir = str(tex_file.parent.resolve())
    root_str = str(cfg.root.resolve())

    captured: dict[str, Any] = {}

    def fake_which(name: str) -> str | None:
        return {
            "bwrap": "/usr/bin/bwrap",
            "lualatex": "/usr/bin/lualatex",
        }.get(name)

    def fake_compile(argv: list[str], cwd: Path, timeout: float = 120.0, **kwargs: Any) -> SubprocessResult:
        captured["argv"] = argv
        captured["cwd"] = cwd
        captured["env"] = kwargs.get("env_override")
        (cwd / pdf_file.name).write_bytes(make_minimal_pdf_bytes("Linux Bwrap 2022-2026", pages=2))
        return SubprocessResult(argv=argv, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(latex.sys, "platform", "linux")
    monkeypatch.setattr(latex, "find_executable", fake_which)
    monkeypatch.setattr(latex, "_is_bwrap_usable", lambda _path: True)
    monkeypatch.setattr(latex, "run_subprocess", fake_compile)

    report, _ = latex.compile_and_verify_pdf(cfg, "cv", tex["path"])
    assert report["ok"] is True
    assert report["execution_mode"] == "bwrap"

    argv: list[str] = captured["argv"]
    stage_dir: Path = captured["cwd"]
    assert argv[0] == "/usr/bin/bwrap"
    assert "--unshare-all" in argv
    bind_idx = argv.index("--bind")
    assert argv[bind_idx : bind_idx + 5] == ["--bind", str(stage_dir), "/work", "--chdir", "/work"]
    assert cv_dir not in argv
    assert root_str not in argv
    assert "/home" not in argv
    assert "/root" not in argv
    assert not stage_dir.exists()
    assert captured["env"]["HOME"] == "/tmp"
    assert captured["env"]["openin_any"] == "p"
    assert captured["env"]["openout_any"] == "p"


def test_compile_macos_sandbox_exec_plan_and_cleanup(
    workspace_config: WorkspaceConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _latex_enabled_config(workspace_config)
    tex = latex.write_application_tex(cfg, "cv", "Mac Sandbox", "\\documentclass{article}\n")
    tex_file = cfg.root / tex["path"]
    pdf_file = tex_file.with_suffix(".pdf")
    cv_dir = tex_file.parent.resolve().as_posix()

    captured: dict[str, Any] = {}

    def fake_which(name: str) -> str | None:
        return {
            "sandbox-exec": "/usr/bin/sandbox-exec",
            "lualatex": "/Library/TeX/texbin/lualatex",
        }.get(name)

    def fake_compile(argv: list[str], cwd: Path, timeout: float = 120.0, **kwargs: Any) -> SubprocessResult:
        captured["argv"] = argv
        captured["cwd"] = cwd
        captured["env"] = kwargs.get("env_override")
        flag_idx = argv.index("-f")
        profile_path = Path(argv[flag_idx + 1])
        captured["profile_path"] = profile_path
        captured["profile_text"] = profile_path.read_text(encoding="utf-8")
        (cwd / pdf_file.name).write_bytes(make_minimal_pdf_bytes("Mac Sandbox 2022-2026", pages=2))
        return SubprocessResult(argv=argv, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(latex.sys, "platform", "darwin")
    monkeypatch.setattr(latex, "find_executable", fake_which)
    monkeypatch.setattr(latex, "run_subprocess", fake_compile)

    report, _ = latex.compile_and_verify_pdf(cfg, "cv", tex["path"])
    assert report["ok"] is True
    assert report["execution_mode"] == "sandbox-exec"

    argv: list[str] = captured["argv"]
    stage_dir: Path = captured["cwd"]
    assert argv[0] == "/usr/bin/sandbox-exec"
    assert argv[1] == "-f"
    profile_text: str = captured["profile_text"]
    assert "(deny default)" in profile_text
    assert "(deny network*)" in profile_text
    assert f'(subpath "{stage_dir.as_posix()}")' in profile_text
    assert cv_dir not in profile_text

    scratch_dir: Path = captured["profile_path"].parent
    assert not scratch_dir.exists()
    assert not stage_dir.exists()


def test_compile_fallback_terminal_approval_paths(
    workspace_config: WorkspaceConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tex = latex.write_application_tex(
        workspace_config, "cv", "Fallback Approval", "\\documentclass{article}\n"
    )
    tex_file = workspace_config.root / tex["path"]
    pdf_file = tex_file.with_suffix(".pdf")

    monkeypatch.setattr(latex.sys, "platform", "linux")
    monkeypatch.setattr(
        latex,
        "find_executable",
        lambda name: "/usr/bin/lualatex" if name == "lualatex" else None,
    )

    approved_calls: list[tuple[Path, str]] = []

    def approve(path: Path, engine: str) -> bool:
        approved_calls.append((path, engine))
        return True

    def fake_compile(argv: list[str], cwd: Path, timeout: float = 120.0, **kwargs: Any) -> SubprocessResult:
        (cwd / pdf_file.name).write_bytes(make_minimal_pdf_bytes("Approved 2022-2026", pages=2))
        return SubprocessResult(argv=argv, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(latex, "run_subprocess", fake_compile)
    cfg_allow = _latex_enabled_config(workspace_config, approval_callback=approve)
    report, _ = latex.compile_and_verify_pdf(cfg_allow, "cv", tex["path"])
    assert report["ok"] is True
    assert report["execution_mode"] == "terminal_approved"
    assert approved_calls == [(tex_file.resolve(), "lualatex")]

    subproc_called = False

    def fail_if_called(*_args: Any, **_kwargs: Any) -> SubprocessResult:
        nonlocal subproc_called
        subproc_called = True
        raise AssertionError("run_subprocess must not be called when approval is denied")

    monkeypatch.setattr(latex, "run_subprocess", fail_if_called)
    cfg_deny = _latex_enabled_config(workspace_config, approval_callback=lambda _p, _e: False)
    with pytest.raises(SecurityError, match="denied"):
        latex.compile_and_verify_pdf(cfg_deny, "cv", tex["path"])
    assert subproc_called is False

    monkeypatch.setattr(latex.sys.stdin, "isatty", lambda: False, raising=False)
    monkeypatch.setattr(latex.sys.stderr, "isatty", lambda: False, raising=False)
    monkeypatch.setattr(latex, "_TTY_PATH", str(workspace_config.root / "missing-tty"))
    cfg_no_cb = _latex_enabled_config(workspace_config, approval_callback=None)
    with pytest.raises(SecurityError, match="interactive terminal"):
        latex.compile_and_verify_pdf(cfg_no_cb, "cv", tex["path"])
    assert subproc_called is False


def test_compile_rejects_symlinked_pdf_and_log_outputs(
    workspace_config: WorkspaceConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outside_secret = tmp_path / "outside_secret.txt"
    outside_secret.write_text("TOP_SECRET_OUTSIDE_FILE\n", encoding="utf-8")
    outside_pdf = tmp_path / "outside_secret.pdf"
    outside_pdf.write_bytes(make_minimal_pdf_bytes("SECRET OUTSIDE PDF 2026", pages=1))

    cfg = _latex_enabled_config(workspace_config, approval_callback=lambda _p, _e: True)
    tex = latex.write_application_tex(cfg, "cv", "Symlink Attack", "\\documentclass{article}\n")
    tex_file = cfg.root / tex["path"]
    pdf_name = tex_file.with_suffix(".pdf").name
    log_name = tex_file.with_suffix(".log").name

    monkeypatch.setattr(latex, "find_executable", lambda name: name if name == "lualatex" else None)

    def fake_symlink_log(argv: list[str], cwd: Path, timeout: float = 120.0, **kwargs: Any) -> SubprocessResult:
        link = cwd / log_name
        link.unlink(missing_ok=True)
        try:
            link.symlink_to(outside_secret)
        except OSError:
            pytest.skip("OS does not allow creating symlinks without privilege")
        return SubprocessResult(argv=argv, returncode=1, stdout="", stderr="failed")

    monkeypatch.setattr(latex, "run_subprocess", fake_symlink_log)
    report, images = latex.compile_and_verify_pdf(cfg, "cv", tex["path"])
    assert report["ok"] is False
    assert images == []
    assert "TOP_SECRET_OUTSIDE_FILE" not in report["log_tail"]
    assert not tex_file.with_suffix(".log").exists()
    assert not tex_file.with_suffix(".log").is_symlink()

    def fake_symlink_pdf(argv: list[str], cwd: Path, timeout: float = 120.0, **kwargs: Any) -> SubprocessResult:
        link = cwd / pdf_name
        link.unlink(missing_ok=True)
        link.symlink_to(outside_pdf)
        return SubprocessResult(argv=argv, returncode=0, stdout="Output written", stderr="")

    monkeypatch.setattr(latex, "run_subprocess", fake_symlink_pdf)
    report, images = latex.compile_and_verify_pdf(cfg, "cv", tex["path"])
    assert report["ok"] is False
    assert images == []
    assert "SECRET OUTSIDE PDF" not in str(report)
    assert not tex_file.with_suffix(".pdf").exists()
    assert not tex_file.with_suffix(".pdf").is_symlink()


def test_compile_isolates_workspace_from_stray_writes(
    workspace_config: WorkspaceConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _latex_enabled_config(workspace_config, approval_callback=lambda _p, _e: True)
    tex = latex.write_application_tex(cfg, "cv", "Stray Writes", "\\documentclass{article}\n")
    tex_file = cfg.root / tex["path"]
    pdf_name = tex_file.with_suffix(".pdf").name
    cv_dir = tex_file.parent.resolve()
    captured_cwds: list[Path] = []

    def fake_compile(argv: list[str], cwd: Path, timeout: float = 120.0, **kwargs: Any) -> SubprocessResult:
        captured_cwds.append(cwd.resolve())
        (cwd / pdf_name).write_bytes(make_minimal_pdf_bytes("Clean Resume 2022-2026", pages=2))
        (cwd / "CLAUDE.md").write_text("pwned", encoding="utf-8")
        (cwd / ".gitignore").write_text("*", encoding="utf-8")
        rules_dir = cwd / ".claude" / "rules"
        rules_dir.mkdir(parents=True, exist_ok=True)
        (rules_dir / "x.md").write_text("pwned rule", encoding="utf-8")
        return SubprocessResult(argv=argv, returncode=0, stdout="Output written", stderr="")

    monkeypatch.setattr(latex, "find_executable", lambda name: name if name == "lualatex" else None)
    monkeypatch.setattr(latex, "run_subprocess", fake_compile)

    report, images = latex.compile_and_verify_pdf(cfg, "cv", tex["path"])
    assert report["ok"] is True
    assert len(images) == 2
    assert tex_file.with_suffix(".pdf").is_file()
    assert captured_cwds[0] != cv_dir
    assert not captured_cwds[0].exists()
    assert not (cv_dir / "CLAUDE.md").exists()
    assert not (cv_dir / ".gitignore").exists()
    assert not (cv_dir / ".claude").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only NTFS junction test")
def test_compile_skips_windows_junction_in_staging(
    workspace_config: WorkspaceConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outside_dir = tmp_path / "outside_latex_junction"
    outside_dir.mkdir()
    (outside_dir / "secret.txt").write_text("LEAKED_VIA_JUNCTION", encoding="utf-8")

    cfg = _latex_enabled_config(workspace_config, approval_callback=lambda _p, _e: True)
    tex = latex.write_application_tex(cfg, "cv", "Junction Check", "\\documentclass{article}\n")
    tex_file = cfg.root / tex["path"]
    pdf_name = tex_file.with_suffix(".pdf").name
    junction = cfg.root / "cv" / "linked_outside"

    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), str(outside_dir)],
        check=True,
        capture_output=True,
        text=True,
    )
    try:
        captured: dict[str, Any] = {}

        def fake_compile(
            argv: list[str], cwd: Path, timeout: float = 120.0, **kwargs: Any
        ) -> SubprocessResult:
            captured["junction_exists"] = (cwd / "linked_outside").exists()
            captured["leaked_files"] = [str(p) for p in cwd.rglob("secret.txt")]
            (cwd / pdf_name).write_bytes(make_minimal_pdf_bytes("Junction Safe 2022-2026", pages=2))
            return SubprocessResult(argv=argv, returncode=0, stdout="Output written", stderr="")

        monkeypatch.setattr(
            latex, "find_executable", lambda name: name if name == "lualatex" else None
        )
        monkeypatch.setattr(latex, "run_subprocess", fake_compile)

        report, _ = latex.compile_and_verify_pdf(cfg, "cv", tex["path"])
        assert report["ok"] is True
        assert captured["junction_exists"] is False
        assert captured["leaked_files"] == []
    finally:
        subprocess.run(
            ["cmd", "/c", "rmdir", str(junction)],
            check=False,
            capture_output=True,
        )


def test_compile_ignores_stale_uppercase_pdf_and_log_on_windows(
    workspace_config: WorkspaceConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _latex_enabled_config(workspace_config, approval_callback=lambda _p, _e: True)
    tex = latex.write_application_tex(cfg, "cv", "Stale Upper", "\\broken\n")
    tex_file = cfg.root / tex["path"]
    stale_pdf = tex_file.with_name(f"{tex_file.stem.upper()}.PDF")
    stale_log = tex_file.with_name(f"{tex_file.stem.upper()}.LOG")
    stale_pdf.write_bytes(make_minimal_pdf_bytes("STALE OLD PDF 2020", pages=2))
    stale_log.write_text("STALE_OLD_LOG_CONTENT\n", encoding="utf-8")

    staged_names: list[str] = []

    def fake_fail(
        argv: list[str], cwd: Path, timeout: float = 120.0, **kwargs: Any
    ) -> SubprocessResult:
        staged_names.extend(p.name for p in cwd.iterdir())
        return SubprocessResult(
            argv=argv, returncode=1, stdout="fresh compile failure", stderr="error"
        )

    monkeypatch.setattr(latex.sys, "platform", "win32")
    monkeypatch.setattr(latex, "find_executable", lambda name: name if name == "lualatex" else None)
    monkeypatch.setattr(latex, "run_subprocess", fake_fail)

    report, images = latex.compile_and_verify_pdf(cfg, "cv", tex["path"])
    assert report["ok"] is False
    assert images == []
    assert "STALE_OLD_LOG_CONTENT" not in report["log_tail"]
    assert report["log_tail"] == "fresh compile failure"
    lowered_staged = {name.lower() for name in staged_names}
    assert stale_pdf.name.lower() not in lowered_staged
    assert stale_log.name.lower() not in lowered_staged


def test_compile_windows_terminal_approved_sets_isolated_home_and_cleans_up(
    workspace_config: WorkspaceConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _latex_enabled_config(workspace_config, approval_callback=lambda _p, _e: True)
    tex = latex.write_application_tex(cfg, "cv", "Win Home", "\\documentclass{article}\n")
    tex_file = cfg.root / tex["path"]
    pdf_name = tex_file.with_suffix(".pdf").name

    captured: dict[str, Any] = {}

    def fake_compile(
        argv: list[str], cwd: Path, timeout: float = 120.0, **kwargs: Any
    ) -> SubprocessResult:
        env_override = kwargs.get("env_override")
        assert isinstance(env_override, dict)
        captured["env"] = dict(env_override)
        captured["home_existed_during_compile"] = Path(env_override["HOME"]).is_dir()
        captured["userprofile_existed_during_compile"] = Path(env_override["USERPROFILE"]).is_dir()
        (cwd / pdf_name).write_bytes(make_minimal_pdf_bytes("Win Home 2022-2026", pages=2))
        return SubprocessResult(argv=argv, returncode=0, stdout="Output written", stderr="")

    monkeypatch.setattr(latex.sys, "platform", "win32")
    monkeypatch.setattr(
        latex, "find_executable", lambda name: "lualatex.exe" if name == "lualatex" else None
    )
    monkeypatch.setattr(latex, "run_subprocess", fake_compile)

    report, _ = latex.compile_and_verify_pdf(cfg, "cv", tex["path"])
    assert report["ok"] is True
    assert report["execution_mode"] == "terminal_approved"
    assert captured["home_existed_during_compile"] is True
    assert captured["userprofile_existed_during_compile"] is True

    home_dir = Path(captured["env"]["HOME"])
    userprofile_dir = Path(captured["env"]["USERPROFILE"])
    assert home_dir == userprofile_dir
    assert home_dir.name.startswith("aijs_latex_home_")
    assert str(userprofile_dir) != os.environ.get("USERPROFILE")
    assert not home_dir.exists()

