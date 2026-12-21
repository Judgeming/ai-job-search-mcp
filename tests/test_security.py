from __future__ import annotations

from pathlib import Path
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

    prof_cfg = WorkspaceConfig(
        root=workspace_config.root,
        python_executable=workspace_config.python_executable,
        allow_profile_edits=True,
    )
    assert_write_allowed(prof_cfg, "CLAUDE.md")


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
