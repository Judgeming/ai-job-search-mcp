from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import tempfile
from typing import Any
from urllib.parse import urlsplit

from ..models import (
    ApplicationSlug,
    GuardOutcome,
    PostingGuardResult,
    ValidationError,
    WorkspaceConfig,
)
from ..runner import run_target_python
from ..security import assert_write_allowed, atomic_write_text

FINDINGS_MARKER = "--- findings ---"
TEXT_MARKER = "--- text ---"
_FINDINGS_MARKER_RE = re.compile(r"(?:^|\r?\n)--- findings ---(?:\r?\n|$)")
_TEXT_MARKER_RE = re.compile(r"(?:^|\r?\n)--- text ---(?:\r?\n|$)")
HTTP_STATUS_RE = re.compile(r"^HTTP\s+(\d{3})\b", re.MULTILINE)


def _parse_guard_output(stdout: str, stderr: str, exit_code: int) -> PostingGuardResult:
    if exit_code == 2:
        verdict = (stderr or stdout or "posting_guard: error").strip().splitlines()[0]
        return PostingGuardResult(
            outcome=GuardOutcome.ERROR,
            verdict=verdict,
            alarm=False,
            findings={"error": (stderr or stdout).strip()},
            cleaned_text="",
            exit_code=exit_code,
        )

    verdict = ""
    findings: dict[str, Any] = {}
    cleaned_text = ""

    findings_match = _FINDINGS_MARKER_RE.search(stdout)
    if findings_match is not None:
        before = stdout[: findings_match.start()]
        after = stdout[findings_match.end() :]
        verdict = before.strip().splitlines()[0] if before.strip() else ""
        text_match = _TEXT_MARKER_RE.search(after)
        if text_match is not None:
            findings_raw = after[: text_match.start()]
            text_raw = after[text_match.end() :]
            cleaned_text = text_raw.strip()
        else:
            findings_raw = after
        findings_raw = findings_raw.strip()
        if findings_raw:
            try:
                parsed = json.loads(findings_raw)
                if isinstance(parsed, dict):
                    findings = parsed
            except json.JSONDecodeError:
                findings = {"raw_findings": findings_raw}
    else:
        verdict = stdout.strip().splitlines()[0] if stdout.strip() else "posting_guard: unknown"

    alarm = "⚠" in verdict
    if exit_code == 1:
        outcome = GuardOutcome.ALARM if alarm else GuardOutcome.REFUSED
    elif alarm:
        outcome = GuardOutcome.ALARM
    elif exit_code == 0:
        outcome = GuardOutcome.CLEAN
    else:
        outcome = GuardOutcome.ERROR

    return PostingGuardResult(
        outcome=outcome,
        verdict=verdict,
        alarm=alarm,
        findings=findings,
        cleaned_text=cleaned_text,
        exit_code=exit_code,
    )


def run_posting_guard(
    config: WorkspaceConfig,
    *,
    infile: Path | None = None,
    raw_text: str | None = None,
    mode: str = "auto",
) -> PostingGuardResult:
    if (infile is None) == (raw_text is None):
        raise ValidationError("Pass exactly one of infile or raw_text to run_posting_guard.")
    if mode not in ("auto", "html", "text"):
        raise ValidationError(f"Unsupported posting_guard mode: {mode!r}")

    temp_dir: Path | None = None
    target_in = infile
    try:
        if raw_text is not None:
            temp_dir = Path(tempfile.mkdtemp(prefix="aijs_guard_"))
            target_in = temp_dir / "input.txt"
            target_in.write_text(raw_text, encoding="utf-8")

        args = ["--in", str(target_in), "--json"]
        if mode == "html":
            args.append("--html")
        elif mode == "text":
            args.append("--text")

        proc = run_target_python(config, "tools/posting_guard.py", args, timeout=30.0)
        if proc.timed_out:
            return PostingGuardResult(
                outcome=GuardOutcome.ERROR,
                verdict="posting_guard: timed out",
                alarm=False,
                findings={"error": proc.stderr},
                cleaned_text="",
                exit_code=proc.returncode,
            )
        return _parse_guard_output(proc.stdout, proc.stderr, proc.returncode)
    finally:
        if temp_dir is not None:
            shutil.rmtree(temp_dir, ignore_errors=True)


def archive_cleaned_posting(
    config: WorkspaceConfig,
    company: str,
    role: str,
    guard_result: PostingGuardResult,
) -> dict[str, Any]:
    slug = ApplicationSlug.from_parts(company, role)
    rel_path = f"documents/applications/{slug}/job_posting.md"
    target = assert_write_allowed(config, rel_path)

    if target.exists():
        return {"archived": "existing_kept", "path": rel_path, "slug": str(slug)}
    if not guard_result.cleaned_text.strip():
        return {"archived": "skipped_empty", "path": rel_path, "slug": str(slug)}

    counts = guard_result.counts()
    counts_lines = "\n".join(f"- {k}: {v}" for k, v in counts.items())
    body = (
        f"{guard_result.cleaned_text.rstrip()}\n\n"
        "## posting_guard\n"
        f"{guard_result.verdict}\n"
        f"{counts_lines}\n"
    )
    atomic_write_text(target, body)
    return {"archived": "written", "path": rel_path, "slug": str(slug)}


def fetch_and_guard_posting(
    config: WorkspaceConfig,
    url: str,
    archive_company: str | None = None,
    archive_role: str | None = None,
) -> dict[str, Any]:
    parsed = urlsplit((url or "").strip())
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValidationError(f"Only valid http(s) URLs are supported, got {url!r}.")

    scratch_dir = Path(tempfile.mkdtemp(prefix="aijs_fetch_"))
    raw_html = scratch_dir / "page.html"
    try:
        fetch_proc = run_target_python(
            config,
            "tools/fetch_page.py",
            [url.strip(), "--out", str(raw_html)],
            timeout=65.0,
        )
        if fetch_proc.returncode == 1:
            return {
                "url": url.strip(),
                "status": "robots_refused",
                "http_status": None,
                "message": (fetch_proc.stdout or fetch_proc.stderr).strip(),
                "hint": "robots.txt refused this path. Search for the employer's own careers page or paste the posting text into guard_posting_text.",
            }
        if fetch_proc.returncode != 0 or not raw_html.is_file():
            return {
                "url": url.strip(),
                "status": "fetch_error",
                "http_status": None,
                "message": (fetch_proc.stderr or fetch_proc.stdout).strip(),
            }

        http_match = HTTP_STATUS_RE.search(fetch_proc.stdout)
        http_status = int(http_match.group(1)) if http_match else None

        guard_result = run_posting_guard(config, infile=raw_html, mode="html")
        payload = guard_result.to_dict()
        payload["url"] = url.strip()
        payload["status"] = guard_result.outcome.value
        payload["http_status"] = http_status

        if archive_company and archive_role:
            payload["archive"] = archive_cleaned_posting(
                config, archive_company, archive_role, guard_result
            )
        return payload
    finally:
        shutil.rmtree(scratch_dir, ignore_errors=True)


def guard_posting_text(
    config: WorkspaceConfig,
    raw_text: str,
    archive_company: str | None = None,
    archive_role: str | None = None,
) -> dict[str, Any]:
    guard_result = run_posting_guard(config, raw_text=raw_text, mode="text")
    payload = guard_result.to_dict()
    payload["status"] = guard_result.outcome.value
    if archive_company and archive_role:
        payload["archive"] = archive_cleaned_posting(
            config, archive_company, archive_role, guard_result
        )
    return payload
