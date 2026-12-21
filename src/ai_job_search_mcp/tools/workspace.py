from __future__ import annotations

from pathlib import Path
from typing import Any

from pypdf import PdfReader

from ..models import SecurityError, ValidationError, WorkspaceConfig
from ..security import (
    assert_write_allowed,
    atomic_write_text,
    resolve_jailed_path,
    workspace_relative_posix,
)
from .postings import run_posting_guard

SKIP_DIRS = frozenset({".git", ".venv", "__pycache__", "node_modules", ".pytest_cache"})


def _is_denied_entry(name: str) -> bool:
    lowered = name.lower()
    return lowered == ".env" or lowered.startswith(".env.")


def list_workspace_files(
    config: WorkspaceConfig,
    directory: str = ".",
    max_entries: int = 200,
) -> dict[str, Any]:
    target = resolve_jailed_path(config.root, directory, must_exist=True)
    if not target.is_dir():
        raise ValidationError(f"Path is not a directory: {directory!r}")

    entries: list[dict[str, Any]] = []
    truncated = False
    for child in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
        if child.name in SKIP_DIRS or _is_denied_entry(child.name):
            continue
        if len(entries) >= max_entries:
            truncated = True
            break
        rel = workspace_relative_posix(config.root, child)
        entries.append(
            {
                "path": rel,
                "kind": "dir" if child.is_dir() else "file",
                "bytes": None if child.is_dir() else child.stat().st_size,
            }
        )

    return {
        "directory": workspace_relative_posix(config.root, target),
        "count": len(entries),
        "truncated": truncated,
        "entries": entries,
    }


def read_workspace_file(
    config: WorkspaceConfig,
    path: str,
    max_chars: int = 100_000,
) -> dict[str, Any]:
    resolved = resolve_jailed_path(config.root, path, must_exist=True)
    if not resolved.is_file():
        raise ValidationError(f"Path is not a file: {path!r}")

    rel = workspace_relative_posix(config.root, resolved)
    rel_lower = rel.lower()

    if rel_lower.startswith("documents/postings/"):
        guard_result = run_posting_guard(config, infile=resolved, mode="text")
        payload = guard_result.to_dict()
        payload["path"] = rel
        payload["guarded"] = True
        if len(payload["cleaned_text"]) > max_chars:
            payload["cleaned_text"] = payload["cleaned_text"][:max_chars]
            payload["truncated"] = True
        else:
            payload["truncated"] = False
        return payload

    if resolved.suffix.lower() == ".pdf":
        if not rel_lower.startswith("documents/"):
            raise SecurityError(
                "PDF text extraction via read_workspace_file is scoped to documents/."
            )
        reader = PdfReader(str(resolved))
        extracted = "\n".join((page.extract_text() or "") for page in reader.pages)
        truncated = len(extracted) > max_chars
        return {
            "path": rel,
            "format": "pdf",
            "pages": len(reader.pages),
            "content": extracted[:max_chars],
            "truncated": truncated,
        }

    text = resolved.read_text(encoding="utf-8", errors="replace")
    truncated = len(text) > max_chars
    return {
        "path": rel,
        "format": "text",
        "content": text[:max_chars],
        "truncated": truncated,
    }


def write_workspace_file(
    config: WorkspaceConfig,
    path: str,
    content: str,
) -> dict[str, Any]:
    target = assert_write_allowed(config, path)
    atomic_write_text(target, content)
    rel = workspace_relative_posix(config.root, target)
    return {
        "path": rel,
        "bytes": target.stat().st_size,
        "written": True,
    }
