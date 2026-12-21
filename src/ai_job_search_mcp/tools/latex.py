from __future__ import annotations

import io
from pathlib import Path
from typing import Any

from pypdf import PdfReader
import pypdfium2 as pdfium

from ..models import (
    ApplicationSlug,
    DOCUMENT_SPECS,
    LayoutVerdict,
    SecurityError,
    ToolExecutionError,
    ValidationError,
    WorkspaceConfig,
    parse_document_kind,
)
from ..runner import find_executable, run_subprocess, run_target_python
from ..security import (
    assert_write_allowed,
    atomic_write_text,
    resolve_jailed_path,
    workspace_relative_posix,
)

LATEX_AUX_EXTENSIONS: tuple[str, ...] = (
    ".aux",
    ".log",
    ".out",
    ".fls",
    ".fdb_latexmk",
    ".synctex.gz",
)


def write_application_tex(
    config: WorkspaceConfig,
    kind: str,
    slug: str,
    content: str,
) -> dict[str, Any]:
    doc_kind = parse_document_kind(kind)
    spec = DOCUMENT_SPECS[doc_kind]
    clean_slug = ApplicationSlug.from_raw(slug)
    filename = f"{spec.prefix}{clean_slug}.tex"

    if filename.lower() in {n.lower() for n in spec.protected_names}:
        raise SecurityError(f"Refusing to overwrite protected template file {filename!r}.")
    if filename.lower().endswith((".cls", ".sty")):
        raise SecurityError(f"Refusing to overwrite LaTeX class or style file {filename!r}.")

    rel_path = f"{spec.folder}/{filename}"
    target = assert_write_allowed(config, rel_path)
    atomic_write_text(target, content)
    return {
        "kind": doc_kind.value,
        "slug": str(clean_slug),
        "path": workspace_relative_posix(config.root, target),
        "bytes": target.stat().st_size,
    }


def _render_pdf_pages_png(
    pdf_path: Path,
    dpi: int = 150,
    max_pages: int = 5,
) -> list[bytes]:
    if dpi < 72 or dpi > 300:
        raise ValidationError("render_dpi must be between 72 and 300.")
    scale = dpi / 72.0
    images: list[bytes] = []
    doc = pdfium.PdfDocument(str(pdf_path))
    try:
        total = min(len(doc), max(1, max_pages))
        for idx in range(total):
            page = doc[idx]
            try:
                bitmap = page.render(scale=scale)
                try:
                    pil_image = bitmap.to_pil()
                    buf = io.BytesIO()
                    pil_image.save(buf, format="PNG")
                    images.append(buf.getvalue())
                finally:
                    bitmap.close()
            finally:
                page.close()
    finally:
        doc.close()
    return images


def _extract_ats_text(pdf_path: Path) -> tuple[int, str, dict[str, Any]]:
    reader = PdfReader(str(pdf_path))
    page_count = len(reader.pages)
    text = "\n".join((page.extract_text() or "") for page in reader.pages)
    diagnostics = {
        "char_count": len(text.strip()),
        "has_replacement_chars": "\ufffd" in text,
        "has_cid_markers": "(cid:" in text.lower(),
    }
    return page_count, text, diagnostics


def _cleanup_aux_files(tex_path: Path) -> list[str]:
    removed: list[str] = []
    for ext in LATEX_AUX_EXTENSIONS:
        candidate = tex_path.with_name(tex_path.stem + ext)
        if candidate.is_file():
            candidate.unlink(missing_ok=True)
            removed.append(candidate.name)
    return removed


def _log_tail(log_path: Path, max_lines: int = 80) -> str:
    if not log_path.is_file():
        return ""
    lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(lines[-max_lines:])


def compile_and_verify_pdf(
    config: WorkspaceConfig,
    kind: str,
    tex_path: str,
    expected_pages: int | None = None,
    ascii_dates: bool | None = None,
    render_dpi: int = 150,
    max_render_pages: int = 5,
) -> tuple[dict[str, Any], list[bytes]]:
    doc_kind = parse_document_kind(kind)
    spec = DOCUMENT_SPECS[doc_kind]
    resolved_tex = resolve_jailed_path(config.root, tex_path, must_exist=True)
    allowed_dir = (config.root / spec.folder).resolve()

    if not resolved_tex.is_relative_to(allowed_dir):
        raise SecurityError(
            f"For kind={doc_kind.value!r}, tex_path must live under {spec.folder}/."
        )
    if resolved_tex.suffix.lower() != ".tex":
        raise ValidationError(f"Expected a .tex file, got {tex_path!r}.")

    engine_path = find_executable(spec.engine)
    if not engine_path:
        raise ToolExecutionError(f"Required LaTeX engine {spec.engine!r} was not found on PATH.")

    compile_argv = [
        engine_path,
        "-interaction=nonstopmode",
        "-no-shell-escape",
        resolved_tex.name,
    ]
    compile_res = run_subprocess(compile_argv, cwd=resolved_tex.parent, timeout=120.0)
    pdf_path = resolved_tex.with_suffix(".pdf")
    log_path = resolved_tex.with_suffix(".log")

    if compile_res.timed_out or compile_res.returncode != 0 or not pdf_path.is_file():
        return (
            {
                "ok": False,
                "kind": doc_kind.value,
                "engine": spec.engine,
                "tex_path": workspace_relative_posix(config.root, resolved_tex),
                "returncode": compile_res.returncode,
                "timed_out": compile_res.timed_out,
                "stderr": compile_res.stderr.strip(),
                "log_tail": _log_tail(log_path) or compile_res.stdout[-4000:],
            },
            [],
        )

    pages_check = spec.default_pages if expected_pages is None else expected_pages
    dates_check = spec.default_ascii_dates if ascii_dates is None else ascii_dates

    verify_args = [str(pdf_path), "--pages", str(pages_check)]
    if dates_check:
        verify_args.append("--ascii-dates")
    verify_proc = run_target_python(config, "tools/verify_pdf.py", verify_args, timeout=30.0)

    layout_proc = run_target_python(config, "tools/verify_layout.py", [str(pdf_path)], timeout=30.0)
    if layout_proc.returncode == 0:
        layout_verdict = LayoutVerdict.CLEAN
    elif layout_proc.returncode == 1:
        layout_verdict = LayoutVerdict.PROBLEMS
    elif layout_proc.returncode == 2:
        layout_verdict = LayoutVerdict.SKIPPED
    else:
        layout_verdict = LayoutVerdict.ERROR

    page_count, ats_text, ats_diagnostics = _extract_ats_text(pdf_path)
    png_images = _render_pdf_pages_png(pdf_path, dpi=render_dpi, max_pages=max_render_pages)
    cleaned_files = _cleanup_aux_files(resolved_tex)

    report: dict[str, Any] = {
        "ok": True,
        "kind": doc_kind.value,
        "engine": spec.engine,
        "tex_path": workspace_relative_posix(config.root, resolved_tex),
        "pdf_path": workspace_relative_posix(config.root, pdf_path),
        "page_count": page_count,
        "rendered_pages": len(png_images),
        "verify_pdf": {
            "passed": verify_proc.returncode == 0,
            "exit_code": verify_proc.returncode,
            "output": (verify_proc.stdout or verify_proc.stderr).strip(),
        },
        "verify_layout": {
            "verdict": layout_verdict.value,
            "exit_code": layout_proc.returncode,
            "output": (layout_proc.stdout or layout_proc.stderr).strip(),
        },
        "ats_text": ats_text,
        "ats_diagnostics": ats_diagnostics,
        "cleaned_aux_files": cleaned_files,
    }
    return report, png_images
