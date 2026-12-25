from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import io
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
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
from ..runner import build_minimal_env, find_executable, run_subprocess, run_target_python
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

_BWRAP_RO_PATHS: tuple[str, ...] = (
    "/usr",
    "/bin",
    "/lib",
    "/lib64",
    "/etc/fonts",
    "/etc/texmf",
    "/etc/ld.so.cache",
    "/etc/ld.so.conf",
    "/etc/ld.so.conf.d",
    "/etc/alternatives",
    "/etc/localtime",
    "/var/lib/texmf",
    "/var/cache/fontconfig",
)

_TERMINAL_APPROVAL_LOCK = threading.Lock()
_TTY_PATH = "/dev/tty"


class LatexExecutionMode(str, Enum):
    BWRAP = "bwrap"
    SANDBOX_EXEC = "sandbox-exec"
    TERMINAL_APPROVED = "terminal_approved"


@dataclass(frozen=True)
class _LatexExecutionPlan:
    mode: LatexExecutionMode
    argv: list[str]
    env: dict[str, str]
    cleanup_paths: tuple[Path, ...] = ()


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


def _is_bwrap_usable(bwrap_path: str) -> bool:
    true_bin = find_executable("true") or "/usr/bin/true"
    probe_argv: list[str] = [bwrap_path, "--unshare-all"]
    for sys_path in ("/usr", "/bin", "/lib", "/lib64"):
        if Path(sys_path).exists():
            probe_argv.extend(["--ro-bind", sys_path, sys_path])
    probe_argv.extend(["--", true_bin])
    try:
        res = run_subprocess(
            probe_argv,
            cwd=Path(tempfile.gettempdir()),
            timeout=5.0,
            env_override=build_minimal_env(),
        )
    except ToolExecutionError:
        return False
    return not res.timed_out and res.returncode == 0


def _validate_sbpl_path(path_str: str) -> str:
    if any(ch in ('"', "\\") or ord(ch) < 32 or ord(ch) == 127 for ch in path_str):
        raise SecurityError(
            f"Path contains characters unsafe for macOS sandbox-exec profile: {path_str!r}."
        )
    return path_str


def _stream_is_tty(stream: Any) -> bool:
    try:
        return bool(stream is not None and stream.isatty())
    except (AttributeError, OSError, ValueError):
        return False


def _prompt_terminal_approval(rel_path: str, engine: str) -> bool:
    prompt = f"\n>>> Allow LaTeX compile of {rel_path} with {engine}? [y/N]: "
    no_tty_error = (
        "LaTeX compilation requires an OS sandbox (bwrap on Linux or sandbox-exec on macOS) "
        "or an interactive terminal for per-compile approval."
    )
    with _TERMINAL_APPROVAL_LOCK:
        if _stream_is_tty(sys.stdin) and _stream_is_tty(sys.stderr):
            sys.stderr.write(prompt)
            sys.stderr.flush()
            answer = sys.stdin.readline()
            return answer.strip().lower() in ("y", "yes")

        if os.name == "nt" or sys.platform == "win32":
            raise SecurityError(no_tty_error)

        try:
            with open(_TTY_PATH, "r+", encoding="utf-8", errors="replace") as tty:
                tty.write(prompt)
                tty.flush()
                answer = tty.readline()
                return answer.strip().lower() in ("y", "yes")
        except OSError as exc:
            raise SecurityError(no_tty_error) from exc


def _build_bwrap_plan(
    config: WorkspaceConfig,
    resolved_tex: Path,
    engine_path: str,
    bwrap_path: str,
    compile_argv: list[str],
    minimal_env: dict[str, str],
) -> _LatexExecutionPlan:
    bwrap_argv: list[str] = [
        bwrap_path,
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
    ]
    bound: set[str] = set()
    for sys_path in _BWRAP_RO_PATHS:
        if Path(sys_path).exists() and sys_path not in bound:
            bwrap_argv.extend(["--ro-bind", sys_path, sys_path])
            bound.add(sys_path)

    workspace_root = config.root.resolve()
    for candidate in (Path(engine_path), Path(engine_path).resolve()):
        if len(candidate.parts) >= 2 and candidate.parts[1] in ("opt", "nix", "snap"):
            prefix = f"/{candidate.parts[1]}"
            prefix_path = Path(prefix)
            if (
                prefix not in bound
                and prefix_path.exists()
                and not workspace_root.is_relative_to(prefix_path)
            ):
                bwrap_argv.extend(["--ro-bind", prefix, prefix])
                bound.add(prefix)

    doc_dir = str(resolved_tex.parent)
    bwrap_argv.extend(["--bind", doc_dir, doc_dir, "--chdir", doc_dir, "--", *compile_argv])
    bwrap_env = {
        **minimal_env,
        "HOME": "/tmp",
        "TMPDIR": "/tmp",
        "TEXMFVAR": "/tmp/texmf-var",
        "TEXMFCACHE": "/tmp/texmf-cache",
    }
    return _LatexExecutionPlan(
        mode=LatexExecutionMode.BWRAP,
        argv=bwrap_argv,
        env=bwrap_env,
    )


def _build_sandbox_exec_plan(
    resolved_tex: Path,
    sandbox_exec: str,
    compile_argv: list[str],
    minimal_env: dict[str, str],
) -> _LatexExecutionPlan:
    doc_dir = _validate_sbpl_path(resolved_tex.parent.as_posix())
    scratch_dir = Path(tempfile.mkdtemp(prefix="aijs_latex_sb_")).resolve()
    try:
        scratch_str = _validate_sbpl_path(scratch_dir.as_posix())
        profile_path = scratch_dir / "latex.sb"
        profile_text = "\n".join(
            [
                "(version 1)",
                "(deny default)",
                "(deny network*)",
                "(allow process-exec* process-fork sysctl-read mach-lookup)",
                "(allow file-read-metadata)",
                (
                    '(allow file-read* (subpath "/System") (subpath "/usr") '
                    '(subpath "/Library/TeX") (subpath "/Library/Fonts") '
                    '(subpath "/System/Library/Fonts") (subpath "/opt/homebrew") '
                    '(subpath "/usr/local") (subpath "/dev"))'
                ),
                f'(allow file-read* file-write* (subpath "{doc_dir}") (subpath "{scratch_str}"))',
                "",
            ]
        )
        profile_path.write_text(profile_text, encoding="utf-8")
    except Exception:
        shutil.rmtree(scratch_dir, ignore_errors=True)
        raise

    sandbox_env = {
        **minimal_env,
        "HOME": scratch_str,
        "TMPDIR": scratch_str,
        "TEXMFVAR": str(scratch_dir / "texmf-var"),
        "TEXMFCACHE": str(scratch_dir / "texmf-cache"),
    }
    return _LatexExecutionPlan(
        mode=LatexExecutionMode.SANDBOX_EXEC,
        argv=[sandbox_exec, "-f", str(profile_path), *compile_argv],
        env=sandbox_env,
        cleanup_paths=(scratch_dir,),
    )


def _build_latex_execution_plan(
    config: WorkspaceConfig,
    resolved_tex: Path,
    engine: str,
    engine_path: str,
) -> _LatexExecutionPlan:
    compile_argv = [
        engine_path,
        "-interaction=nonstopmode",
        "-no-shell-escape",
        resolved_tex.name,
    ]
    minimal_env = build_minimal_env(
        extra={"openin_any": "p", "openout_any": "p"},
        include_tex=True,
    )

    if sys.platform.startswith("linux"):
        bwrap_path = find_executable("bwrap")
        if bwrap_path and _is_bwrap_usable(bwrap_path):
            return _build_bwrap_plan(
                config,
                resolved_tex,
                engine_path,
                bwrap_path,
                compile_argv,
                minimal_env,
            )
    elif sys.platform == "darwin":
        sandbox_exec = (
            "/usr/bin/sandbox-exec"
            if Path("/usr/bin/sandbox-exec").is_file()
            else find_executable("sandbox-exec")
        )
        if sandbox_exec:
            return _build_sandbox_exec_plan(
                resolved_tex,
                sandbox_exec,
                compile_argv,
                minimal_env,
            )

    rel_path = workspace_relative_posix(config.root, resolved_tex)
    if config.latex_approval_callback is not None:
        approved = bool(config.latex_approval_callback(resolved_tex, engine))
    else:
        approved = _prompt_terminal_approval(rel_path, engine)

    if not approved:
        raise SecurityError(f"LaTeX compilation of {rel_path!r} was denied.")

    return _LatexExecutionPlan(
        mode=LatexExecutionMode.TERMINAL_APPROVED,
        argv=compile_argv,
        env=minimal_env,
    )


def _cleanup_plan_paths(paths: tuple[Path, ...]) -> None:
    for path in paths:
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)


def compile_and_verify_pdf(
    config: WorkspaceConfig,
    kind: str,
    tex_path: str,
    expected_pages: int | None = None,
    ascii_dates: bool | None = None,
    render_dpi: int = 150,
    max_render_pages: int = 5,
) -> tuple[dict[str, Any], list[bytes]]:
    if not config.allow_latex_compile:
        raise SecurityError(
            "LaTeX compilation is disabled by default because TeX/LuaTeX can read files "
            "outside the workspace. Compile locally or restart with --allow-latex-compile."
        )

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

    plan = _build_latex_execution_plan(config, resolved_tex, spec.engine, engine_path)
    try:
        compile_res = run_subprocess(
            plan.argv,
            cwd=resolved_tex.parent,
            timeout=120.0,
            env_override=plan.env,
        )
    finally:
        _cleanup_plan_paths(plan.cleanup_paths)

    pdf_path = resolved_tex.with_suffix(".pdf")
    log_path = resolved_tex.with_suffix(".log")

    if compile_res.timed_out or compile_res.returncode != 0 or not pdf_path.is_file():
        return (
            {
                "ok": False,
                "kind": doc_kind.value,
                "engine": spec.engine,
                "execution_mode": plan.mode.value,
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
        "execution_mode": plan.mode.value,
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
