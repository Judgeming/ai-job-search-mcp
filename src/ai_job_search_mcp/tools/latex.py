from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import io
import os
from pathlib import Path
import shutil
import stat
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
    is_denied_path_parts,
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
_LINK_REPARSE_TAGS: frozenset[int] = frozenset({0xA0000003, 0xA000000C})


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


def _is_link_or_junction(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        is_junction = getattr(path, "is_junction", None)
        if callable(is_junction) and is_junction():
            return True
        st = path.lstat()
    except OSError:
        return False
    return getattr(st, "st_reparse_tag", 0) in _LINK_REPARSE_TAGS


def _cleanup_aux_files(tex_path: Path) -> list[str]:
    removed: list[str] = []
    for ext in LATEX_AUX_EXTENSIONS:
        candidate = tex_path.with_name(tex_path.stem + ext)
        if not _is_link_or_junction(candidate) and candidate.is_file():
            candidate.unlink(missing_ok=True)
            removed.append(candidate.name)
    return removed


def _list_aux_file_names(tex_path: Path) -> list[str]:
    names: list[str] = []
    for ext in LATEX_AUX_EXTENSIONS:
        candidate = tex_path.with_name(tex_path.stem + ext)
        if candidate.exists() or _is_link_or_junction(candidate):
            names.append(candidate.name)
    return names


def _log_tail_from_bytes(log_bytes: bytes | None, max_lines: int = 80) -> str:
    if log_bytes is None:
        return ""
    lines = log_bytes.decode("utf-8", errors="replace").splitlines()
    return "\n".join(lines[-max_lines:])


def _copy_doc_dir_to_staging(
    doc_dir: Path,
    stage_dir: Path,
    *,
    skip_names: frozenset[str] = frozenset(),
    rel_prefix: tuple[str, ...] = (),
) -> None:
    case_insensitive = os.name == "nt" or sys.platform == "win32"
    effective_skip = (
        frozenset(name.lower() for name in skip_names) if case_insensitive else skip_names
    )
    for entry in doc_dir.iterdir():
        if _is_link_or_junction(entry):
            continue
        rel_parts = (*rel_prefix, entry.name)
        if is_denied_path_parts(rel_parts):
            continue
        if not rel_prefix and (entry.name.lower() if case_insensitive else entry.name) in effective_skip:
            continue
        try:
            st = entry.lstat()
        except OSError:
            continue
        dest = stage_dir / entry.name
        if stat.S_ISDIR(st.st_mode):
            dest.mkdir(exist_ok=True)
            _copy_doc_dir_to_staging(entry, dest, rel_prefix=rel_parts)
        elif stat.S_ISREG(st.st_mode):
            shutil.copy2(entry, dest, follow_symlinks=False)


def _read_regular_file_bytes(path: Path) -> bytes | None:
    if _is_link_or_junction(path):
        return None
    try:
        st = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        fd_st = os.fstat(fd)
        if not stat.S_ISREG(fd_st.st_mode):
            return None
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            return handle.read()
    finally:
        if fd >= 0:
            os.close(fd)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    if _is_link_or_junction(path):
        raise SecurityError(f"Refusing to overwrite symlink or junction {path.name!r}.")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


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
    stage_dir: Path,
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

    stage_dir_str = str(stage_dir)
    bwrap_argv.extend(["--bind", stage_dir_str, "/work", "--chdir", "/work", "--", *compile_argv])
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
    stage_dir: Path,
    sandbox_exec: str,
    compile_argv: list[str],
    minimal_env: dict[str, str],
) -> _LatexExecutionPlan:
    stage_str = _validate_sbpl_path(stage_dir.as_posix())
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
                f'(allow file-read* file-write* (subpath "{stage_str}") (subpath "{scratch_str}"))',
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
    stage_dir: Path,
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
                stage_dir,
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
                stage_dir,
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

    scratch_dir = Path(tempfile.mkdtemp(prefix="aijs_latex_home_")).resolve()
    approved_env = {
        **minimal_env,
        "HOME": str(scratch_dir),
    }
    if os.name == "nt" or sys.platform == "win32":
        approved_env["USERPROFILE"] = str(scratch_dir)

    return _LatexExecutionPlan(
        mode=LatexExecutionMode.TERMINAL_APPROVED,
        argv=compile_argv,
        env=approved_env,
        cleanup_paths=(scratch_dir,),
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

    pdf_path = resolved_tex.with_suffix(".pdf")
    log_path = resolved_tex.with_suffix(".log")

    stage_dir = Path(tempfile.mkdtemp(prefix="aijs_latex_stage_")).resolve()
    plan: _LatexExecutionPlan | None = None
    try:
        plan = _build_latex_execution_plan(
            config, resolved_tex, stage_dir, spec.engine, engine_path
        )
        _copy_doc_dir_to_staging(
            resolved_tex.parent,
            stage_dir,
            skip_names=frozenset({pdf_path.name, log_path.name}),
        )
        compile_res = run_subprocess(
            plan.argv,
            cwd=stage_dir,
            timeout=120.0,
            env_override=plan.env,
        )
        stage_tex = stage_dir / resolved_tex.name
        pdf_bytes = _read_regular_file_bytes(stage_tex.with_suffix(".pdf"))
        log_bytes = _read_regular_file_bytes(stage_tex.with_suffix(".log"))
        staged_aux = _list_aux_file_names(stage_tex)
    finally:
        if plan is not None:
            _cleanup_plan_paths(plan.cleanup_paths)
        shutil.rmtree(stage_dir, ignore_errors=True)

    if compile_res.timed_out or compile_res.returncode != 0 or pdf_bytes is None:
        if log_bytes is not None:
            _atomic_write_bytes(log_path, log_bytes)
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
                "log_tail": _log_tail_from_bytes(log_bytes) or compile_res.stdout[-4000:],
            },
            [],
        )

    _atomic_write_bytes(pdf_path, pdf_bytes)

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
    for aux_name in staged_aux:
        if aux_name not in cleaned_files:
            cleaned_files.append(aux_name)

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
