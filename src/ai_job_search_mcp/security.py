from __future__ import annotations

from collections.abc import Sequence
import os
from pathlib import Path, PureWindowsPath
import re
import tempfile

from .models import SecurityError, ValidationError, WorkspaceConfig

DENIED_HOME_DIRS: tuple[str, ...] = (".ssh", ".aws", ".gnupg")
DENIED_PATH_SEGMENTS: frozenset[str] = frozenset({".git"})
DENIED_SENSITIVE_FILES: frozenset[str] = frozenset(
    {".mcp.json", ".npmrc", ".pypirc", ".netrc"}
)
DENIED_CLAUDE_SETTINGS_FILES: frozenset[str] = frozenset(
    {"settings.json", "settings.local.json"}
)
_UNC_PREFIXES: tuple[str, ...] = ("\\\\", "//", "/\\", "\\/")

PROTECTED_FRAMEWORK_PREFIXES: tuple[str, ...] = (
    ".claude",
    ".agents",
    ".github",
    "tools",
    "node_modules",
)
PROTECTED_NESTED_DIRS: frozenset[str] = frozenset(
    {".claude", ".agents", ".github"}
)
PROTECTED_FRAMEWORK_FILES: frozenset[str] = frozenset(
    {
        "agents.md",
        "agents.override.md",
        "claude.local.md",
        "gemini.md",
        ".gitignore",
        ".gitattributes",
        ".gitmodules",
        ".mcp.json",
        ".npmrc",
        "bunfig.toml",
        "salary_lookup.py",
    }
)
STRUCTURED_STATE_FILES: frozenset[str] = frozenset(
    {"job_search_tracker.csv", "job_scraper/seen_jobs.json"}
)
ALLOWED_USER_DATA_WRITE_PREFIXES: tuple[str, ...] = (
    "cv",
    "cover_letters",
    "documents/applications",
    "company_research",
    "upskill",
    "reports",
    "gmail_sync",
)

FLAG_NAME_RE = re.compile(r"^[a-z][a-z0-9-]*$")
PORTAL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


def _is_env_name(name: str) -> bool:
    lowered = name.lower()
    return lowered == ".env" or lowered.startswith(".env.")


def _assert_not_unc_or_device_path(raw: str) -> None:
    if raw.startswith(_UNC_PREFIXES) or PureWindowsPath(raw).drive.startswith("\\\\"):
        raise SecurityError(f"UNC and device paths are denied: {raw!r}")


def _assert_not_drive_relative_or_ads(raw: str) -> None:
    win = PureWindowsPath(raw)
    if win.drive and not win.root:
        raise SecurityError(f"Drive-relative paths are denied: {raw!r}")
    if win.drive and not (
        len(win.drive) == 2
        and win.drive[0].isascii()
        and win.drive[0].isalpha()
        and win.drive[1] == ":"
    ):
        raise SecurityError(f"Invalid drive syntax in path: {raw!r}")
    non_drive_parts = win.parts[1:] if win.drive else win.parts
    if any(":" in part for part in non_drive_parts):
        raise SecurityError(f"Alternate Data Stream / colon paths are denied: {raw!r}")


def _assert_no_trailing_dot_or_space(parts: Sequence[str], raw: str) -> None:
    for part in parts:
        if not part or part in (".", ".."):
            continue
        if part.endswith((".", " ")):
            raise SecurityError(
                f"Path segments ending in a dot or space are denied: {raw!r}"
            )


def is_denied_entry_name(name: str) -> bool:
    lowered = name.lower()
    return (
        _is_env_name(lowered)
        or lowered in DENIED_PATH_SEGMENTS
        or lowered in DENIED_SENSITIVE_FILES
    )


def is_denied_path_parts(parts: Sequence[str]) -> bool:
    lowered_parts = tuple(part.lower() for part in parts)
    for idx, segment in enumerate(lowered_parts):
        if is_denied_entry_name(segment):
            return True
        if segment == ".claude" and idx + 1 < len(lowered_parts):
            if any(
                sub in DENIED_CLAUDE_SETTINGS_FILES
                for sub in lowered_parts[idx + 1 :]
            ):
                return True
    return False


def _is_same_or_under_dir_by_identity(candidate: Path, base: Path) -> bool:
    resolved_base = base.resolve()
    try:
        if candidate.resolve().is_relative_to(resolved_base):
            return True
    except (OSError, ValueError):
        pass

    probe = candidate
    while not probe.exists():
        parent = probe.parent
        if parent == probe:
            return False
        probe = parent
    for ancestor in (probe, *probe.parents):
        try:
            if os.path.samefile(ancestor, resolved_base):
                return True
        except OSError:
            return False
    return False


def assert_not_denied(path: Path) -> None:
    raw_str = str(path)
    if "\x00" in raw_str:
        raise SecurityError("Path contains a null byte.")
    _assert_not_unc_or_device_path(raw_str)
    _assert_not_drive_relative_or_ads(raw_str)

    if is_denied_path_parts(path.parts):
        raise SecurityError(f"Access to sensitive path {path} is denied.")

    try:
        resolved = path.expanduser().resolve()
    except (OSError, RuntimeError) as exc:
        raise SecurityError(f"Cannot resolve path {path}: {exc}") from exc

    if is_denied_path_parts(resolved.parts):
        raise SecurityError(f"Access to sensitive path {resolved} is denied.")

    home = Path.home().resolve()
    for dirname in DENIED_HOME_DIRS:
        denied_root = home / dirname
        if _is_same_or_under_dir_by_identity(resolved, denied_root):
            raise SecurityError(f"Access to {denied_root} is denied.")


def resolve_jailed_path(
    root: Path,
    rel_or_abs: str | Path,
    *,
    must_exist: bool = False,
) -> Path:
    raw = str(rel_or_abs)
    if "\x00" in raw:
        raise SecurityError("Path contains a null byte.")
    if not raw.strip():
        raise ValidationError("Path must not be empty.")
    _assert_not_unc_or_device_path(raw)
    _assert_not_drive_relative_or_ads(raw)

    root_resolved = root.expanduser().resolve()
    raw_parts = [p for p in re.split(r"[/\\]", raw) if p]
    root_parts = [p for p in re.split(r"[/\\]", str(root_resolved)) if p]
    if os.name == "nt":
        matches_root_prefix = len(raw_parts) >= len(root_parts) and [
            p.lower() for p in raw_parts[: len(root_parts)]
        ] == [p.lower() for p in root_parts]
    else:
        matches_root_prefix = (
            len(raw_parts) >= len(root_parts) and raw_parts[: len(root_parts)] == root_parts
        )
    check_raw_parts = raw_parts[len(root_parts) :] if matches_root_prefix else raw_parts
    _assert_no_trailing_dot_or_space(check_raw_parts, raw)

    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = root_resolved / candidate

    assert_not_denied(candidate)

    try:
        resolved = candidate.resolve()
    except (OSError, RuntimeError) as exc:
        raise SecurityError(f"Cannot resolve path {rel_or_abs!r}: {exc}") from exc

    assert_not_denied(resolved)

    if not _is_same_or_under_dir_by_identity(resolved, root_resolved):
        raise SecurityError(f"Path escapes target workspace root: {rel_or_abs!r}")

    rel_posix = workspace_relative_posix(root_resolved, resolved)
    _assert_no_trailing_dot_or_space(rel_posix.split("/"), raw)

    if candidate.is_symlink():
        target = candidate.resolve()
        if not _is_same_or_under_dir_by_identity(target, root_resolved):
            raise SecurityError(f"Symlink escapes target workspace root: {rel_or_abs!r}")

    if must_exist and not resolved.exists():
        raise ValidationError(f"Path does not exist: {rel_or_abs!r}")

    return resolved


def workspace_relative_posix(root: Path, resolved: Path) -> str:
    root_resolved = root.expanduser().resolve()
    try:
        return resolved.relative_to(root_resolved).as_posix()
    except ValueError as exc:
        raise SecurityError(f"Path escapes target workspace root: {resolved}") from exc


def _is_outcome_file(rel_lower: str) -> bool:
    parts = rel_lower.split("/")
    return (
        len(parts) == 4
        and parts[0] == "documents"
        and parts[1] == "applications"
        and parts[3] == "outcome.md"
    )


def assert_write_allowed(
    config: WorkspaceConfig,
    rel_or_abs: str | Path,
    *,
    allow_structured: bool = False,
) -> Path:
    resolved = resolve_jailed_path(config.root, rel_or_abs)
    rel = workspace_relative_posix(config.root, resolved)
    rel_lower = rel.lower()
    parts_lower = rel_lower.split("/")
    filename_lower = parts_lower[-1] if parts_lower else ""

    if not rel or rel == ".":
        raise SecurityError("Refusing to write to the workspace root directory itself.")
    if ".git" in parts_lower:
        raise SecurityError("Writes inside .git/ are unconditionally blocked.")

    if not allow_structured and (
        rel_lower in STRUCTURED_STATE_FILES or _is_outcome_file(rel_lower)
    ):
        raise SecurityError(
            f"Direct writes to structured state file {rel!r} are blocked. "
            "Use the dedicated tracker, outcome, scrape, or rank tool instead."
        )

    if rel_lower == "claude.md" and not config.allow_profile_edits:
        raise SecurityError(
            "Writes to CLAUDE.md are blocked unless allow_profile_edits is enabled."
        )

    in_protected_dir = parts_lower[0] in PROTECTED_FRAMEWORK_PREFIXES or any(
        part in PROTECTED_NESTED_DIRS for part in parts_lower
    )
    is_protected_file = filename_lower in PROTECTED_FRAMEWORK_FILES
    is_nested_claude_md = filename_lower == "claude.md" and rel_lower != "claude.md"
    if (
        in_protected_dir or is_protected_file or is_nested_claude_md
    ) and not config.allow_framework_edits:
        raise SecurityError(
            f"Writes to protected framework path {rel!r} are blocked unless "
            "allow_framework_edits is enabled."
        )

    if not config.allow_framework_edits and not allow_structured:
        in_user_data = any(
            rel_lower == prefix or rel_lower.startswith(prefix + "/")
            for prefix in ALLOWED_USER_DATA_WRITE_PREFIXES
        )
        if in_user_data and any(part.startswith(".") for part in parts_lower):
            raise SecurityError(
                f"Writes to hidden paths inside user data ({rel!r}) are blocked."
            )
        allowed = (rel_lower == "claude.md" and config.allow_profile_edits) or in_user_data
        if not allowed:
            raise SecurityError(
                f"Writes outside the user data surface ({rel!r}) are blocked."
            )

    return resolved


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def validate_portal_name(portal: str) -> str:
    cleaned = (portal or "").strip()
    if not PORTAL_NAME_RE.fullmatch(cleaned):
        raise ValidationError(
            f"Invalid portal name {portal!r}. Expected lowercase letters, digits, and hyphens."
        )
    return cleaned


def validate_extra_flags(
    extra_flags: dict[str, str | bool | list[str]] | None,
) -> list[str]:
    if not extra_flags:
        return []
    if not isinstance(extra_flags, dict):
        raise ValidationError("extra_flags must be a JSON object mapping flag names to values.")

    argv: list[str] = []
    for raw_key, value in extra_flags.items():
        if not isinstance(raw_key, str):
            raise ValidationError(f"Flag name must be a string, got {type(raw_key).__name__}.")
        key = raw_key.lstrip("-")
        if key == "format":
            raise SecurityError("Overriding --format in extra_flags is not allowed.")
        if not FLAG_NAME_RE.fullmatch(key):
            raise SecurityError(
                f"Invalid flag name {raw_key!r}. Allowed pattern: ^[a-z][a-z0-9-]*$."
            )
        flag = f"--{key}"
        if isinstance(value, bool):
            if value:
                argv.append(flag)
        elif isinstance(value, str):
            if "\x00" in value:
                raise SecurityError(f"Flag {flag} value contains a null byte.")
            argv.extend([flag, value])
        elif isinstance(value, list):
            for item in value:
                text = str(item)
                if "\x00" in text:
                    raise SecurityError(f"Flag {flag} value contains a null byte.")
                argv.extend([flag, text])
        elif isinstance(value, (int, float)):
            argv.extend([flag, str(value)])
        else:
            raise ValidationError(f"Unsupported value type for flag {flag}: {type(value).__name__}.")
    return argv


def sanitize_csv_field(value: str | int | float | None) -> str:
    """Keep fields compatible with upstream's unquoted CSV readers."""
    if value is None:
        return ""
    text = str(value).replace("\r", " ").replace("\n", " ").replace('"', "")
    text = text.replace(",", " - ")
    return " ".join(text.split())
