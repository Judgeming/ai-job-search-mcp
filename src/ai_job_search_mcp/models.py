from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
import re
import unicodedata
from typing import Any


class SecurityError(Exception):
    """Raised when a path, flag, or HTTP configuration violates security policy."""


class ValidationError(Exception):
    """Raised when caller input or workspace configuration is invalid."""


class ToolExecutionError(Exception):
    """Raised when an upstream script or external executable fails to run."""


class ApplicationSlug(str):
    """Canonical `<company>_<role>` identifier matching upstream `documents/README.md`."""

    @classmethod
    def from_raw(cls, raw: str) -> ApplicationSlug:
        normalized = unicodedata.normalize("NFC", raw or "").lower().replace(" ", "_")
        kept = "".join(ch for ch in normalized if ch.isalnum() or ch == "_")
        collapsed = re.sub(r"_+", "_", kept).strip("_")
        if not collapsed:
            raise ValidationError(
                "Application slug must contain at least one letter or digit."
            )
        return cls(collapsed)

    @classmethod
    def from_parts(cls, company: str, role: str) -> ApplicationSlug:
        if not (company or "").strip() or not (role or "").strip():
            raise ValidationError("Both company and role are required to derive an application slug.")
        return cls.from_raw(f"{company} {role}")


class DocumentKind(str, Enum):
    CV = "cv"
    COVER_LETTER = "cover_letter"


@dataclass(frozen=True)
class DocumentSpec:
    kind: DocumentKind
    folder: str
    prefix: str
    engine: str
    default_pages: int
    default_ascii_dates: bool
    protected_names: frozenset[str]


DOCUMENT_SPECS: dict[DocumentKind, DocumentSpec] = {
    DocumentKind.CV: DocumentSpec(
        kind=DocumentKind.CV,
        folder="cv",
        prefix="main_",
        engine="lualatex",
        default_pages=2,
        default_ascii_dates=True,
        protected_names=frozenset({"main_example.tex"}),
    ),
    DocumentKind.COVER_LETTER: DocumentSpec(
        kind=DocumentKind.COVER_LETTER,
        folder="cover_letters",
        prefix="cover_",
        engine="xelatex",
        default_pages=1,
        default_ascii_dates=False,
        protected_names=frozenset({"cover_example.tex"}),
    ),
}


def parse_document_kind(raw: str) -> DocumentKind:
    value = (raw or "").strip().lower()
    try:
        return DocumentKind(value)
    except ValueError as exc:
        allowed = ", ".join(k.value for k in DocumentKind)
        raise ValidationError(f"Unknown document kind {raw!r}. Expected one of: {allowed}.") from exc


class TrackerStatus(str, Enum):
    DRAFTED = "drafted"
    APPLIED = "applied"
    INTERVIEW = "interview"
    OFFER = "offer"
    HIRED = "hired"
    REJECTED = "rejected"
    NO_RESPONSE = "no_response"
    OFFER_DECLINED = "offer_declined"
    WITHDRAWN = "withdrawn"


FINAL_TRACKER_STATUSES: frozenset[TrackerStatus] = frozenset(
    {
        TrackerStatus.HIRED,
        TrackerStatus.REJECTED,
        TrackerStatus.NO_RESPONSE,
        TrackerStatus.OFFER_DECLINED,
        TrackerStatus.WITHDRAWN,
    }
)


def parse_tracker_status(raw: str) -> TrackerStatus:
    normalized = "_".join((raw or "").strip().casefold().split())
    try:
        return TrackerStatus(normalized)
    except ValueError as exc:
        allowed = ", ".join(s.value for s in TrackerStatus)
        raise ValidationError(
            f"Unknown tracker status {raw!r}. Expected one of: {allowed}."
        ) from exc


class ArchiveStatus(str, Enum):
    IN_PROGRESS = "in_progress"
    HIRED = "hired"
    OFFER_DECLINED = "offer_declined"
    REJECTED = "rejected"
    NO_RESPONSE = "no_response"
    INTERVIEW_ONLY = "interview_only"


def parse_archive_status(raw: str) -> ArchiveStatus:
    normalized = "_".join((raw or "").strip().casefold().split())
    try:
        return ArchiveStatus(normalized)
    except ValueError as exc:
        allowed = ", ".join(s.value for s in ArchiveStatus)
        raise ValidationError(
            f"Unknown archive status {raw!r}. Expected one of: {allowed}. "
            "(Note: outcome.md uses ArchiveStatus, distinct from tracker CSV status.)"
        ) from exc


class GuardOutcome(str, Enum):
    CLEAN = "clean"
    ALARM = "alarm"
    REFUSED = "refused"
    ERROR = "error"


@dataclass(frozen=True)
class PostingGuardResult:
    outcome: GuardOutcome
    verdict: str
    alarm: bool
    findings: dict[str, Any]
    cleaned_text: str
    exit_code: int

    def counts(self) -> dict[str, Any]:
        invisible_chars = self.findings.get("invisible_chars")
        invisible_total = (
            sum(int(v) for v in invisible_chars.values() if isinstance(v, (int, float)))
            if isinstance(invisible_chars, dict)
            else 0
        )
        return {
            "hidden_blocks": len(self.findings.get("hidden_blocks") or []),
            "instruction_like": len(self.findings.get("instruction_like") or []),
            "invisible_chars_total": invisible_total,
            "invisible_flagged": int(self.findings.get("invisible_flagged") or 0),
            "invisible_text": len(self.findings.get("invisible_text") or []),
            "hidden_urls": len(self.findings.get("hidden_urls") or []),
            "homoglyph_runs": len(self.findings.get("homoglyph_runs") or []),
            "visible_url_count": int(self.findings.get("visible_url_count") or 0),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome.value,
            "verdict": self.verdict,
            "alarm": self.alarm,
            "findings": self.findings,
            "counts": self.counts(),
            "cleaned_text": self.cleaned_text,
            "exit_code": self.exit_code,
        }


class LayoutVerdict(str, Enum):
    CLEAN = "clean"
    PROBLEMS = "problems"
    SKIPPED = "skipped"
    ERROR = "error"


@dataclass(frozen=True)
class PortalSearchSpec:
    portal: str
    query: str | None = None
    location: str | None = None
    jobage: int | None = None
    page: int | None = None
    limit: int | None = None
    extra_flags: dict[str, str | bool | list[str]] | None = None


@dataclass(frozen=True)
class WorkflowTarget:
    path: str
    sibling_dir: str | None = None
    auto_include_siblings: bool = False


WORKFLOW_REGISTRY: dict[str, WorkflowTarget] = {
    "setup": WorkflowTarget(".claude/commands/setup.md"),
    "expand": WorkflowTarget(".claude/commands/expand.md"),
    "scrape": WorkflowTarget(
        ".claude/skills/job-scraper/SKILL.md",
        ".claude/skills/job-scraper",
        auto_include_siblings=True,
    ),
    "rank": WorkflowTarget(".claude/commands/rank.md"),
    "apply": WorkflowTarget(".claude/commands/apply.md"),
    "interview": WorkflowTarget(".claude/commands/interview.md"),
    "outcome": WorkflowTarget(".claude/commands/outcome.md"),
    "upskill": WorkflowTarget(".claude/skills/upskill/SKILL.md", ".claude/skills/upskill"),
    "html-report": WorkflowTarget(".claude/commands/html-report.md"),
    "gmail-sync": WorkflowTarget(".claude/commands/gmail-sync.md"),
    "notion-sync": WorkflowTarget(".claude/commands/notion-sync.md"),
    "add-portal": WorkflowTarget(".claude/commands/add-portal.md"),
    "add-template": WorkflowTarget(".claude/commands/add-template.md"),
    "reset": WorkflowTarget(".claude/commands/reset.md"),
    "job-application-assistant": WorkflowTarget(
        ".claude/skills/job-application-assistant/SKILL.md",
        ".claude/skills/job-application-assistant",
    ),
}

PROMPT_COMMANDS: tuple[str, ...] = (
    "scrape",
    "rank",
    "apply",
    "interview",
    "outcome",
    "upskill",
    "html-report",
)


@dataclass(frozen=True)
class WorkspaceConfig:
    root: Path
    python_executable: Path
    allow_framework_edits: bool = False
    allow_profile_edits: bool = False
    allow_latex_compile: bool = False
    latex_approval_callback: Callable[[Path, str], bool] | None = None
