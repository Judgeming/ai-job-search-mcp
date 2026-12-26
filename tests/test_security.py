from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import pytest

from ai_job_search_mcp.models import (
    ApplicationSlug,
    ArchiveStatus,
    SecurityError,
    TrackerStatus,
    ValidationError,
    WorkspaceConfig,
    parse_archive_status,
    parse_tracker_status,
)
from ai_job_search_mcp.security import (
    assert_not_denied,
    assert_write_allowed,
    resolve_jailed_path,
    sanitize_csv_field,
    validate_extra_flags,
)
from ai_job_search_mcp.tools.workspace import list_workspace_files, read_workspace_file


def test_application_slug_normalization() -> None:
    assert ApplicationSlug.from_parts("Novo Nordisk A/S", "ML Engineer!") == "novo_nordisk_as_ml_engineer"
    assert ApplicationSlug.from_raw("  Acme -- Staff___Dev  ") == "acme_staff_dev"
    assert ApplicationSlug.from_raw("Café Co", ) == "café_co"
    with pytest.raises(ValidationError):
        ApplicationSlug.from_raw("!!! ---")


def test_status_enums_are_strict_and_distinct() -> None:
    assert parse_tracker_status("no response") is TrackerStatus.NO_RESPONSE
    assert parse_tracker_status("Offer Declined") is TrackerStatus.OFFER_DECLINED
    assert parse_archive_status("in_progress") is ArchiveStatus.IN_PROGRESS
    with pytest.raises(ValidationError):
        parse_archive_status("applied")
    with pytest.raises(ValidationError):
        parse_tracker_status("interview_only")


def test_path_jail_blocks_traversal_and_null_byte(mock_workspace: Path) -> None:
    with pytest.raises(SecurityError):
        resolve_jailed_path(mock_workspace, "../outside.txt")
    with pytest.raises(SecurityError):
        resolve_jailed_path(mock_workspace, "cv/../../outside.txt")
    with pytest.raises(SecurityError):
        resolve_jailed_path(mock_workspace, "cv/main.tex\x00.txt")


def test_denylist_blocks_env_and_home_secrets(mock_workspace: Path) -> None:
    for bad in (".env", ".env.local", "cv/.ENV.production"):
        with pytest.raises(SecurityError):
            resolve_jailed_path(mock_workspace, bad)

    for dirname in (".ssh", ".aws", ".gnupg"):
        with pytest.raises(SecurityError):
            assert_not_denied(Path.home() / dirname / "id_rsa")


def test_unc_and_device_paths_rejected_before_resolve(
    mock_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unc_paths = (
        r"\\host\share\x",
        "//host/share/x",
        r"/\host/share/x",
        r"\/host/share/x",
        r"\\?\C:\Windows\win.ini",
    )
    orig_resolve = Path.resolve

    def guarded_resolve(self: Path, strict: bool = False) -> Path:
        raw = str(self)
        if raw.startswith(("\\\\", "//", "/\\", "\\/")) or "host" in raw or "win.ini" in raw:
            raise AssertionError(f"Path.resolve() was called on UNC/device path: {raw!r}")
        return orig_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", guarded_resolve)

    for bad in unc_paths:
        with pytest.raises(SecurityError):
            resolve_jailed_path(mock_workspace, bad)
        with pytest.raises(SecurityError):
            assert_not_denied(Path(bad))


def test_sensitive_reads_blocked_and_hidden_from_listing(
    workspace_config: WorkspaceConfig,
) -> None:
    root = workspace_config.root
    sensitive_files = (
        ".git/config",
        "sub/.git/HEAD",
        ".mcp.json",
        "cv/.mcp.json",
        ".npmrc",
        ".pypirc",
        ".netrc",
        ".claude/settings.local.json",
        ".claude/settings.json",
    )
    for rel in sensitive_files:
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("secret=1\n", encoding="utf-8")

    for rel in sensitive_files:
        with pytest.raises(SecurityError):
            resolve_jailed_path(root, rel)
        with pytest.raises(SecurityError):
            read_workspace_file(workspace_config, rel)

    for allowed in (
        ".claude/commands/apply.md",
        ".claude/skills/job-scraper/SKILL.md",
        ".agents/skills/mock-search/SKILL.md",
        ".agents/skills/mock-search/cli/src/cli.ts",
        "CLAUDE.md",
    ):
        res = read_workspace_file(workspace_config, allowed)
        assert res["path"] == allowed

    root_listing = {e["path"] for e in list_workspace_files(workspace_config, ".")["entries"]}
    for hidden in (".git", ".mcp.json", ".npmrc", ".pypirc", ".netrc"):
        assert hidden not in root_listing

    claude_listing = {
        e["path"] for e in list_workspace_files(workspace_config, ".claude")["entries"]
    }
    assert ".claude/settings.local.json" not in claude_listing
    assert ".claude/settings.json" not in claude_listing
    assert ".claude/commands" in claude_listing


def test_symlink_escape_is_blocked(mock_workspace: Path, tmp_path: Path) -> None:
    outside = tmp_path / "secret.txt"
    outside.write_text("top-secret", encoding="utf-8")
    link = mock_workspace / "cv" / "escape.txt"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("OS does not allow creating symlinks without privilege")
    with pytest.raises(SecurityError):
        resolve_jailed_path(mock_workspace, "cv/escape.txt")


def test_protected_framework_and_profile_write_guards(
    workspace_config: WorkspaceConfig,
) -> None:
    for path in (
        ".claude/commands/apply.md",
        ".agents/skills/mock-search/SKILL.md",
        ".github/workflows/ci.yml",
        "tools/posting_guard.py",
        "salary_lookup.py",
        "cv/bunfig.toml",
        "cv/.npmrc",
        "cv/CLAUDE.md",
        "cv/AGENTS.md",
        "reports/GEMINI.md",
        "cv/.claude/rules/x.md",
        "cv/.agents/skills/x.md",
        "cv/.github/workflows/x.yml",
        "cv/.gitignore",
        "cv/.gitattributes",
        "cv/.gitmodules",
        "documents/applications/acme/.gitignore",
        "cv/.git/config",
        "cv/.hidden/notes.md",
    ):
        with pytest.raises(SecurityError):
            assert_write_allowed(workspace_config, path)

    with pytest.raises(SecurityError):
        assert_write_allowed(workspace_config, "CLAUDE.md")

    with pytest.raises(SecurityError):
        assert_write_allowed(workspace_config, "job_search_tracker.csv")
    with pytest.raises(SecurityError):
        assert_write_allowed(workspace_config, "job_scraper/seen_jobs.json")
    with pytest.raises(SecurityError):
        assert_write_allowed(workspace_config, "documents/applications/acme_dev/outcome.md")

    assert_write_allowed(workspace_config, "documents/applications/acme_dev/notes.md")
    assert_write_allowed(workspace_config, "cv/main_acme_dev.tex")
    assert_write_allowed(workspace_config, "company_research/acme.md")

    fw_cfg = WorkspaceConfig(
        root=workspace_config.root,
        python_executable=workspace_config.python_executable,
        allow_framework_edits=True,
    )
    assert_write_allowed(fw_cfg, "tools/custom.py")
    with pytest.raises(SecurityError):
        assert_write_allowed(fw_cfg, "job_search_tracker.csv")
    with pytest.raises(SecurityError):
        assert_write_allowed(fw_cfg, "cv/.git/config")

    prof_cfg = WorkspaceConfig(
        root=workspace_config.root,
        python_executable=workspace_config.python_executable,
        allow_profile_edits=True,
    )
    assert_write_allowed(prof_cfg, "CLAUDE.md")
    with pytest.raises(SecurityError):
        assert_write_allowed(prof_cfg, "cv/CLAUDE.md")


def test_validate_extra_flags() -> None:
    argv = validate_extra_flags({"remote": "remote", "no-description": True, "dry": False, "facet": ["a=1", "b=2"]})
    assert argv == ["--remote", "remote", "--no-description", "--facet", "a=1", "--facet", "b=2"]

    with pytest.raises(SecurityError):
        validate_extra_flags({"format": "table"})
    with pytest.raises(SecurityError):
        validate_extra_flags({"--format": "plain"})
    with pytest.raises(SecurityError):
        validate_extra_flags({"bad;flag": "x"})
    with pytest.raises(SecurityError):
        validate_extra_flags({"region": "eu\x00bad"})


def test_sanitize_csv_field() -> None:
    assert sanitize_csv_field('rejected, "no feedback"\nnext line') == "rejected - no feedback next line"
    assert sanitize_csv_field(None) == ""


def test_trailing_dot_or_space_path_segments_rejected(
    workspace_config: WorkspaceConfig,
) -> None:
    bad_paths = (
        "cv/CLAUDE.md.",
        "cv/CLAUDE.md ",
        "cv/AGENTS.md.",
        "cv/AGENTS.md ",
        "cv/CLAUDE.md..",
        "cv/.claude /rules/x.md",
        "cv/.claude./rules/x.md",
        "cv/notes.md.",
        "cv/notes.md ",
        r"cv\CLAUDE.md.",
        ".env.",
        ".env ",
    )
    for bad in bad_paths:
        with pytest.raises(SecurityError):
            resolve_jailed_path(workspace_config.root, bad)
        with pytest.raises(SecurityError):
            assert_write_allowed(workspace_config, bad)

    assert resolve_jailed_path(workspace_config.root, ".") == workspace_config.root.resolve()
    assert_write_allowed(workspace_config, "./cv/v1.2_resume.tex")
    assert_write_allowed(workspace_config, "cv/my resume.tex")


def test_claude_local_and_agents_override_blocked(
    workspace_config: WorkspaceConfig,
) -> None:
    blocked = (
        "CLAUDE.local.md",
        "cv/CLAUDE.local.md",
        "cv/claude.local.MD",
        "AGENTS.override.md",
        "cv/AGENTS.override.md",
        "reports/AGENTS.override.md",
    )
    for path in blocked:
        with pytest.raises(SecurityError):
            assert_write_allowed(workspace_config, path)

    prof_cfg = WorkspaceConfig(
        root=workspace_config.root,
        python_executable=workspace_config.python_executable,
        allow_profile_edits=True,
    )
    for path in ("CLAUDE.local.md", "cv/CLAUDE.local.md", "AGENTS.override.md"):
        with pytest.raises(SecurityError):
            assert_write_allowed(prof_cfg, path)


def test_ads_and_drive_relative_paths_rejected(
    workspace_config: WorkspaceConfig,
) -> None:
    bad_paths = (
        "CLAUDE.md::$DATA",
        "cv/CLAUDE.local.md::$DATA",
        ".env::$DATA",
        ".env:stream",
        ".git::$DATA",
        "cv/foo.tex:hidden",
        "E:cv/foo.tex",
        "C:Windows/win.ini",
        "C:",
    )
    for bad in bad_paths:
        with pytest.raises(SecurityError):
            resolve_jailed_path(workspace_config.root, bad)
        with pytest.raises(SecurityError):
            assert_not_denied(Path(bad))
        with pytest.raises(SecurityError):
            assert_write_allowed(workspace_config, bad)

    valid_abs = workspace_config.root.resolve() / "cv" / "main.tex"
    assert resolve_jailed_path(workspace_config.root, str(valid_abs)) == valid_abs
    assert assert_write_allowed(workspace_config, str(valid_abs)) == valid_abs


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only NTFS junction test")
def test_windows_junction_escape_is_blocked(
    mock_workspace: Path,
    tmp_path: Path,
) -> None:
    outside_dir = tmp_path / "outside_junction_target"
    outside_dir.mkdir()
    (outside_dir / "secret.txt").write_text("top-secret", encoding="utf-8")
    junction = mock_workspace / "cv" / "escape_junction"
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), str(outside_dir)],
        check=True,
        capture_output=True,
        text=True,
    )
    try:
        with pytest.raises(SecurityError):
            resolve_jailed_path(mock_workspace, "cv/escape_junction")
        with pytest.raises(SecurityError):
            resolve_jailed_path(mock_workspace, "cv/escape_junction/secret.txt")
    finally:
        subprocess.run(
            ["cmd", "/c", "rmdir", str(junction)],
            check=False,
            capture_output=True,
        )

