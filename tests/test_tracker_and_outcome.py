from __future__ import annotations

import csv
import io
import pytest

from ai_job_search_mcp.models import ValidationError, WorkspaceConfig
from ai_job_search_mcp.tools.tracker import (
    append_outcome,
    generate_html_report,
    tracker_list,
    tracker_upsert,
)


def test_tracker_preserves_columns_migrates_deadline_and_sanitizes(
    workspace_config: WorkspaceConfig,
) -> None:
    tracker_path = workspace_config.root / "job_search_tracker.csv"
    tracker_path.write_text(
        "date,company,sector,role,role_type,channel,status,contact_person,fit_rating,notes,cv_file,cover_letter_file,source,custom_col\n"
        "2026-05-01,Acme,SaaS,Backend Engineer,FT,portal,no response,,75,old note,a.tex,b.tex,https://acme.example,keep_me\n",
        encoding="utf-8",
    )

    listed = tracker_list(workspace_config, status="no_response")
    assert listed["count"] == 1
    assert listed["rows"][0]["custom_col"] == "keep_me"

    res = tracker_upsert(
        workspace_config,
        company="Acme",
        role="Backend Engineer",
        status="applied",
        append_note='reapplied, "fresh"\nround 2',
        deadline="2026-06-30",
    )
    assert res["header_migrated"] is True
    assert res["action"] == "appended_alongside_final"
    assert "custom_col" in res["columns"]
    assert "deadline" in res["columns"]
    assert "," not in res["row"]["notes"]
    assert '"' not in res["row"]["notes"]
    assert "\n" not in res["row"]["notes"]

    raw_rows = list(csv.DictReader(io.StringIO(tracker_path.read_text(encoding="utf-8"))))
    assert len(raw_rows) == 2
    assert raw_rows[0]["custom_col"] == "keep_me"
    assert raw_rows[0]["status"] == "no response"
    assert raw_rows[1]["status"] == "applied"
    assert raw_rows[1]["deadline"] == "2026-06-30"

    updated = tracker_upsert(
        workspace_config,
        company="Acme",
        role="Backend Engineer",
        status="interview",
        append_note="screen booked",
    )
    assert updated["action"] == "updated_open"
    assert updated["total"] == 2
    assert "screen booked" in updated["row"]["notes"]


def test_append_outcome_idempotent_and_distinct_enum(
    workspace_config: WorkspaceConfig,
) -> None:
    with pytest.raises(ValidationError):
        append_outcome(workspace_config, "Acme", "SWE", "applied", "wrong enum")

    first = append_outcome(
        workspace_config,
        company="Acme A/S",
        role="ML Engineer",
        status="in_progress",
        note="Recruiter reached out",
        stage_checked="Phone screen",
        entry_date="2026-07-01",
    )
    assert first["created"] is True
    assert first["path"] == "documents/applications/acme_as_ml_engineer/outcome.md"

    dup = append_outcome(
        workspace_config,
        company="Acme A/S",
        role="ML Engineer",
        status="in_progress",
        note="Recruiter reached out",
        stage_checked="Phone screen",
        entry_date="2026-07-01",
    )
    assert dup["note_appended"] is False

    final = append_outcome(
        workspace_config,
        company="Acme A/S",
        role="ML Engineer",
        status="rejected",
        note="Feedback: strong SQL, less Rust",
        date_resolved="2026-07-10",
        entry_date="2026-07-10",
    )
    assert final["status"] == "rejected"

    content = (workspace_config.root / first["path"]).read_text(encoding="utf-8")
    assert "**Status:** rejected" in content
    assert "**Date resolved:** 2026-07-10" in content
    assert "- [x] Phone screen (2026-07-01)" in content
    assert content.count("Recruiter reached out") == 1
    assert "strong SQL, less Rust" in content


def test_generate_html_report(workspace_config: WorkspaceConfig) -> None:
    tracker_upsert(workspace_config, company="Acme", role="Dev", status="applied")
    rep = generate_html_report(workspace_config)
    assert rep["output_path"] == "reports/application-dashboard.html"
    assert (workspace_config.root / rep["output_path"]).is_file()
    assert "rows=1" in (workspace_config.root / rep["output_path"]).read_text(encoding="utf-8")

    with pytest.raises(ValidationError):
        generate_html_report(workspace_config, out_path="reports/bad.txt")
