from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import subprocess

from .models import ToolExecutionError, WorkspaceConfig
from .security import resolve_jailed_path

_COMMON_ENV_ALLOWLIST: tuple[str, ...] = (
    "PATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMPDIR",
    "TEMP",
    "TMP",
    "TZ",
)

_WINDOWS_ENV_ALLOWLIST: tuple[str, ...] = (
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "LOCALAPPDATA",
    "PROGRAMDATA",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
)

_TEX_ENV_ALLOWLIST: tuple[str, ...] = (
    "TEXMFDIST",
    "TEXMFMAIN",
    "TEXMFLOCAL",
    "TEXMFHOME",
    "TEXMFVAR",
    "TEXMFCACHE",
    "OSFONTDIR",
    "FONTCONFIG_PATH",
    "FONTCONFIG_FILE",
)


@dataclass(frozen=True)
class SubprocessResult:
    argv: list[str]
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False


def find_executable(name: str) -> str | None:
    return shutil.which(name)


def build_minimal_env(
    extra: dict[str, str] | None = None,
    *,
    base_env: Mapping[str, str] | None = None,
    include_tex: bool = False,
) -> dict[str, str]:
    source = os.environ if base_env is None else base_env
    allowed: list[str] = list(_COMMON_ENV_ALLOWLIST)
    if os.name == "nt":
        allowed.extend(_WINDOWS_ENV_ALLOWLIST)
    if include_tex:
        allowed.extend(_TEX_ENV_ALLOWLIST)

    env: dict[str, str] = {}
    for key in allowed:
        if key in source:
            env[key] = source[key]

    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if extra:
        env.update(extra)
    return env


def run_subprocess(
    argv: list[str],
    cwd: Path,
    timeout: float = 60.0,
    *,
    stdin_text: str | None = None,
    env_extra: dict[str, str] | None = None,
    env_override: dict[str, str] | None = None,
) -> SubprocessResult:
    if env_override is not None:
        env = dict(env_override)
    else:
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
    if env_extra:
        env.update(env_extra)

    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd),
            input=stdin_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=timeout,
            shell=False,
        )
        return SubprocessResult(
            argv=argv,
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
        )
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout or b"").decode("utf-8", "replace")
        stderr = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr or b"").decode("utf-8", "replace")
        return SubprocessResult(
            argv=argv,
            returncode=124,
            stdout=stdout,
            stderr=stderr or f"Command timed out after {timeout}s.",
            timed_out=True,
        )
    except FileNotFoundError as exc:
        raise ToolExecutionError(f"Executable not found: {argv[0]}") from exc
    except OSError as exc:
        raise ToolExecutionError(f"Failed to execute {argv[0]}: {exc}") from exc


def run_target_python(
    config: WorkspaceConfig,
    script_rel: str,
    args: list[str],
    *,
    timeout: float = 60.0,
    stdin_text: str | None = None,
) -> SubprocessResult:
    script_path = resolve_jailed_path(config.root, script_rel, must_exist=True)
    tools_dir = (config.root / "tools").resolve()
    if not script_path.is_relative_to(tools_dir):
        raise ToolExecutionError(f"Refusing to run Python script outside tools/: {script_rel}")
    argv = [str(config.python_executable), str(script_path), *args]
    return run_subprocess(argv, cwd=config.root, timeout=timeout, stdin_text=stdin_text)
