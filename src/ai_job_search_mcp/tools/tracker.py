from __future__ import annotations

import csv
import datetime
import io
from pathlib import Path
import re
from typing import Any

from ..models import (
    ApplicationSlug,
    ArchiveStatus,
    FINAL_TRACKER_STATUSES,
    ToolExecutionError,
    TrackerStatus,
    ValidationError,
    WorkspaceConfig,
    parse_archive_status,
    parse_tracker_status,
)
from ..runner import run_target_python
from ..security import (
    assert_write_allowed,
    atomic_write_text,
    resolve_jailed_path,
    sanitize_csv_field,
    workspace_relative_posix,
)

TRACKER_FILENAME = "job_search_tracker.csv"
STANDARD_COLUMNS: tuple[str, ...] = (
    "date",
    "company",
    "sector",
    "role",
    "role_type",
    "channel",
    "status",
    "contact_person",
    "fit_rating",
    "notes",
    "cv_file",
    "cover_letter_file",
    "source",
    "deadline",
)
STANDARD_STAGES: tuple[str, ...] = (
    "Phone screen",
    "Technical interview",
    "Case interview",
    "Final round",
    "Offer received",
)


def _load_tracker(tracker_path: Path) -> tuple[list[str], list[dict[str, str]]]:
    if not tracker_path.is_file():
        return list(STANDARD_COLUMNS), []
    try:
        content = tracker_path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValidationError(
            f"{TRACKER_FILENAME} is not valid UTF-8 text. Re-save it as CSV UTF-8."
        ) from exc
    reader = csv.DictReader(io.StringIO(content, newline=""))
    if not reader.fieldnames:
        return list(STANDARD_COLUMNS), []
    columns = list(reader.fieldnames)
    rows: list[dict[str, str]] = []
    for raw_row in reader:
        cleaned: dict[str, str] = {}
        for col in columns:
            val = raw_row.get(col)
            cleaned[col] = "" if val is None else str(val)
        rows.append(cleaned)
    return columns, rows


def _serialize_tracker(columns: list[str], rows: list[dict[str, str]]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=columns, lineterminator="\n", extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({col: row.get(col, "") for col in columns})
    return buf.getvalue()


def tracker_list(
    config: WorkspaceConfig,
    status: str | None = None,
    company: str | None = None,
) -> dict[str, Any]:
    tracker_path = resolve_jailed_path(config.root, TRACKER_FILENAME)
    columns, rows = _load_tracker(tracker_path)

    status_filter = parse_tracker_status(status) if status else None
    company_filter = company.strip().casefold() if company else None

    filtered: list[dict[str, str]] = []
    for row in rows:
        if status_filter is not None:
            raw_status = row.get("status", "")
            try:
                row_status = parse_tracker_status(raw_status)
            except ValidationError:
                continue
            if row_status is not status_filter:
                continue
        if company_filter is not None:
            if company_filter not in row.get("company", "").casefold():
                continue
        filtered.append(row)

    return {
        "exists": tracker_path.is_file(),
        "columns": columns,
        "count": len(filtered),
        "total": len(rows),
        "rows": filtered,
    }


def _row_is_final(row: dict[str, str]) -> bool:
    raw = row.get("status", "")
    try:
        return parse_tracker_status(raw) in FINAL_TRACKER_STATUSES
    except ValidationError:
        return False


def tracker_upsert(
    config: WorkspaceConfig,
    company: str,
    role: str,
    status: str | None = None,
    date: str | None = None,
    sector: str | None = None,
    role_type: str | None = None,
    channel: str | None = None,
    contact_person: str | None = None,
    fit_rating: str | int | None = None,
    notes: str | None = None,
    append_note: str | None = None,
    cv_file: str | None = None,
    cover_letter_file: str | None = None,
    source: str | None = None,
    deadline: str | None = None,
    extra_columns: dict[str, str] | None = None,
    update_final: bool = False,
) -> dict[str, Any]:
    if not (company or "").strip() or not (role or "").strip():
        raise ValidationError("Both company and role are required for tracker_upsert.")

    parsed_status = parse_tracker_status(status) if status is not None else None
    tracker_path = assert_write_allowed(config, TRACKER_FILENAME, allow_structured=True)
    columns, rows = _load_tracker(tracker_path)

    header_migrated = False
    lower_cols = {c.lower() for c in columns}
    if "deadline" not in lower_cols:
        columns.append("deadline")
        header_migrated = True
        for row in rows:
            row.setdefault("deadline", "")

    if extra_columns:
        for col in extra_columns:
            if col not in columns:
                columns.append(col)
                for row in rows:
                    row.setdefault(col, "")

    target_key = (company.strip().casefold(), role.strip().casefold())
    matching_indices = [
        idx
        for idx, row in enumerate(rows)
        if (row.get("company", "").strip().casefold(), row.get("role", "").strip().casefold())
        == target_key
    ]
    open_indices = [idx for idx in matching_indices if not _row_is_final(rows[idx])]

    updates: dict[str, str] = {}
    for col, val in (
        ("date", date),
        ("sector", sector),
        ("role_type", role_type),
        ("channel", channel),
        ("contact_person", contact_person),
        ("fit_rating", fit_rating),
        ("cv_file", cv_file),
        ("cover_letter_file", cover_letter_file),
        ("source", source),
        ("deadline", deadline),
    ):
        if val is not None:
            updates[col] = sanitize_csv_field(val)
    if parsed_status is not None:
        updates["status"] = parsed_status.value
    if extra_columns:
        for col, val in extra_columns.items():
            updates[col] = sanitize_csv_field(val)

    if open_indices:
        idx = open_indices[-1]
        row = dict(rows[idx])
        action = "updated_open"
    elif matching_indices and update_final:
        idx = matching_indices[-1]
        row = dict(rows[idx])
        action = "updated_final"
    else:
        idx = None
        row = {col: "" for col in columns}
        row["date"] = sanitize_csv_field(date or datetime.date.today().isoformat())
        row["company"] = sanitize_csv_field(company)
        row["role"] = sanitize_csv_field(role)
        row["status"] = (parsed_status or TrackerStatus.DRAFTED).value
        action = "appended_alongside_final" if matching_indices else "appended"

    row.update(updates)
    if notes is not None:
        row["notes"] = sanitize_csv_field(notes)
    if append_note is not None:
        clean_note = sanitize_csv_field(append_note)
        if clean_note:
            existing = sanitize_csv_field(row.get("notes", ""))
            row["notes"] = f"{existing}; {clean_note}" if existing else clean_note

    if idx is None:
        rows.append(row)
    else:
        rows[idx] = row

    atomic_write_text(tracker_path, _serialize_tracker(columns, rows))
    return {
        "action": action,
        "header_migrated": header_migrated,
        "columns": columns,
        "row": row,
        "total": len(rows),
    }


def _new_outcome_template(company: str, role: str, status: ArchiveStatus) -> str:
    stages = "\n".join(f"- [ ] {s}" for s in STANDARD_STAGES)
    return (
        f"# Outcome: {company.strip()} — {role.strip()}\n\n"
        f"**Status:** {status.value}\n\n"
        "## Interview stages reached\n"
        f"{stages}\n\n"
        "## Notes\n"
    )


def _set_header_field(text: str, label: str, value: str, *, after_label: str | None = None) -> str:
    pattern = re.compile(rf"^\*\*{re.escape(label)}:\*\*.*$", re.MULTILINE)
    replacement = f"**{label}:** {value}"
    if pattern.search(text):
        return pattern.sub(replacement, text, count=1)
    if after_label:
        anchor = re.compile(rf"(^\*\*{re.escape(after_label)}:\*\*.*$)", re.MULTILINE)
        if anchor.search(text):
            return anchor.sub(rf"\1\n\n{replacement}", text, count=1)
    return f"{replacement}\n\n{text}"


def _tick_stage(text: str, stage_checked: str, stamp: str) -> str:
    wanted = stage_checked.strip()
    if not wanted:
        return text
    section_re = re.compile(
        r"(^## Interview stages reached[^\n]*\n)(.*?)(?=^## |\Z)",
        re.MULTILINE | re.DOTALL,
    )
    match = section_re.search(text)
    if not match:
        return text
    header, body = match.group(1), match.group(2)
    lines = body.splitlines()
    found = False
    new_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if re.match(r"^- \[[ xX]\] ", stripped) and wanted.casefold() in stripped.casefold():
            found = True
            if stripped.startswith("- [ ] "):
                label = stripped[6:].strip()
                new_lines.append(f"- [x] {label} ({stamp})")
            else:
                new_lines.append(line)
        else:
            new_lines.append(line)
    if not found:
        while new_lines and not new_lines[-1].strip():
            new_lines.pop()
        new_lines.append(f"- [x] {wanted} ({stamp})")
        new_lines.append("")
    updated_body = "\n".join(new_lines)
    if not updated_body.endswith("\n"):
        updated_body += "\n"
    if not updated_body.endswith("\n\n"):
        updated_body += "\n"
    return text[: match.start()] + header + updated_body + text[match.end() :]


def _append_notes_line(text: str, line: str) -> tuple[str, bool]:
    notes_re = re.compile(r"(^## Notes[^\n]*\n)(.*)\Z", re.MULTILINE | re.DOTALL)
    match = notes_re.search(text)
    if not match:
        if line in text.splitlines():
            return text, False
        suffix = "\n" if text.endswith("\n") else "\n\n"
        return f"{text}{suffix}## Notes\n{line}\n", True
    header, body = match.group(1), match.group(2)
    existing_lines = [ln.strip() for ln in body.splitlines()]
    if line.strip() in existing_lines:
        return text, False
    prefix = body if (not body or body.endswith("\n")) else body + "\n"
    return text[: match.start()] + header + prefix + line + "\n", True


def append_outcome(
    config: WorkspaceConfig,
    company: str,
    role: str,
    status: str,
    note: str,
    stage_checked: str | None = None,
    date_resolved: str | None = None,
    entry_date: str | None = None,
) -> dict[str, Any]:
    archive_status = parse_archive_status(status)
    slug = ApplicationSlug.from_parts(company, role)
    rel_path = f"documents/applications/{slug}/outcome.md"
    target = assert_write_allowed(config, rel_path, allow_structured=True)

    today = datetime.date.today().isoformat()
    stamp = (entry_date or today).strip()

    created = not target.is_file()
    if created:
        text = _new_outcome_template(company, role, archive_status)
    else:
        text = target.read_text(encoding="utf-8", errors="replace")

    text = _set_header_field(text, "Status", archive_status.value)
    if archive_status is not ArchiveStatus.IN_PROGRESS:
        resolved_stamp = (date_resolved or stamp).strip()
        text = _set_header_field(text, "Date resolved", resolved_stamp, after_label="Status")

    if stage_checked:
        text = _tick_stage(text, stage_checked, stamp)

    note_clean = " ".join((note or "").strip().splitlines())
    note_appended = False
    if note_clean:
        text, note_appended = _append_notes_line(text, f"- {stamp}: {note_clean}")

    atomic_write_text(target, text)
    return {
        "path": workspace_relative_posix(config.root, target),
        "slug": str(slug),
        "status": archive_status.value,
        "created": created,
        "note_appended": note_appended,
    }


def generate_html_report(
    config: WorkspaceConfig,
    out_path: str | None = None,
) -> dict[str, Any]:
    rel_out = out_path or "reports/application-dashboard.html"
    if not rel_out.lower().endswith(".html"):
        raise ValidationError("Report output path must end in .html.")
    target = assert_write_allowed(config, rel_out)

    proc = run_target_python(
        config,
        "tools/html_report.py",
        ["--root", str(config.root), "--out", str(target)],
        timeout=30.0,
    )
    if proc.returncode != 0:
        raise ToolExecutionError(
            f"tools/html_report.py failed (exit {proc.returncode}): "
            f"{(proc.stderr or proc.stdout).strip()}"
        )
    return {
        "output_path": workspace_relative_posix(config.root, target),
        "summary": proc.stdout.strip(),
        "bytes": target.stat().st_size if target.is_file() else 0,
    }
