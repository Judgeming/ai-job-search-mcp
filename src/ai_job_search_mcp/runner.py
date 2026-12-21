from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import subprocess

from .models import ToolExecutionError, WorkspaceConfig
from .security import resolve_jailed_path


@dataclass(frozen=True)
class SubprocessResult:
    argv: list[str]
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False


def find_executable(name: str) -> str | None:
    return shutil.which(name)


def run_subprocess(
    argv: list[str],
    cwd: Path,
    timeout: float = 60.0,
    *,
    stdin_text: str | None = None,
    env_extra: dict[str, str] | None = None,
) -> SubprocessResult:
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
