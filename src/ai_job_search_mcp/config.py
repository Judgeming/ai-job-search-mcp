from __future__ import annotations

import os
from pathlib import Path
import sys

from .models import ValidationError, WorkspaceConfig

ENV_ROOT = "AI_JOB_SEARCH_ROOT"
ENV_PYTHON = "AI_JOB_SEARCH_PYTHON"


def is_valid_workspace_root(path: Path) -> bool:
    try:
        resolved = path.expanduser().resolve()
    except OSError:
        return False
    return (
        resolved.is_dir()
        and (resolved / "tools" / "posting_guard.py").is_file()
        and (resolved / ".claude").is_dir()
    )


def discover_workspace_root(
    *,
    cwd: Path | None = None,
    package_root: Path | None = None,
    home: Path | None = None,
) -> Path | None:
    cwd_resolved = (cwd or Path.cwd()).expanduser().resolve()
    home_resolved = (home or Path.home()).expanduser().resolve()
    pkg_root = (
        package_root.expanduser().resolve()
        if package_root is not None
        else Path(__file__).resolve().parents[2]
    )

    candidates: list[Path] = [cwd_resolved / "ai-job-search"]
    if cwd_resolved.parent != cwd_resolved:
        candidates.append(cwd_resolved.parent / "ai-job-search")
    candidates.append(pkg_root / "ai-job-search")
    if pkg_root.parent != pkg_root:
        candidates.append(pkg_root.parent / "ai-job-search")

    parent = cwd_resolved.parent
    if parent != cwd_resolved and parent != parent.parent and parent != home_resolved:
        try:
            siblings = sorted(parent.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            siblings = []
        for entry in siblings:
            if entry == cwd_resolved:
                continue
            try:
                if entry.is_dir():
                    candidates.append(entry)
            except OSError:
                continue

    candidates.append(home_resolved / "ai-job-search")

    seen: set[str] = set()
    for candidate in candidates:
        try:
            key = os.path.normcase(str(candidate.expanduser().resolve()))
        except OSError:
            continue
        if key in seen:
            continue
        seen.add(key)
        if is_valid_workspace_root(candidate):
            return candidate.expanduser().resolve()
    return None


def resolve_workspace_root(
    cli_root: str | Path | None = None,
    *,
    cwd: Path | None = None,
    package_root: Path | None = None,
    home: Path | None = None,
) -> Path:
    explicit: list[tuple[str, Path]] = []
    if cli_root is not None:
        explicit.append(("--root", Path(cli_root)))
    env_root = os.environ.get(ENV_ROOT)
    if env_root:
        explicit.append((ENV_ROOT, Path(env_root)))

    for source, candidate in explicit:
        if is_valid_workspace_root(candidate):
            return candidate.expanduser().resolve()
        raise ValidationError(
            f"Path from {source} is not a valid ai-job-search workspace: {candidate}. "
            "Expected tools/posting_guard.py and .claude/ inside the directory."
        )

    cwd_resolved = (cwd or Path.cwd()).expanduser().resolve()
    for probe in (cwd_resolved, *cwd_resolved.parents):
        if is_valid_workspace_root(probe):
            return probe

    discovered = discover_workspace_root(
        cwd=cwd_resolved,
        package_root=package_root,
        home=home,
    )
    if discovered is not None:
        return discovered

    raise ValidationError(
        f"Could not locate an ai-job-search workspace. Pass --root <path> or set {ENV_ROOT}."
    )


def resolve_python_executable(cli_python: str | Path | None = None) -> Path:
    if cli_python is not None:
        return Path(cli_python).expanduser().resolve()
    env_python = os.environ.get(ENV_PYTHON)
    if env_python and env_python.strip():
        return Path(env_python).expanduser().resolve()
    return Path(sys.executable)


def build_workspace_config(
    *,
    cli_root: str | Path | None = None,
    cli_python: str | Path | None = None,
    allow_framework_edits: bool = False,
    allow_profile_edits: bool = False,
    allow_latex_compile: bool = False,
) -> WorkspaceConfig:
    root = resolve_workspace_root(cli_root)
    python_executable = resolve_python_executable(cli_python)
    return WorkspaceConfig(
        root=root,
        python_executable=python_executable,
        allow_framework_edits=allow_framework_edits,
        allow_profile_edits=allow_profile_edits,
        allow_latex_compile=allow_latex_compile,
    )
