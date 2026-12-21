from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from types import TracebackType

from .exposure import PublicOrigin
from .models import ToolExecutionError, ValidationError

_QUICK_TUNNEL_URL_RE = re.compile(r"https://(?!api\.)[a-z0-9-]+\.trycloudflare\.com", re.IGNORECASE)
_WINDOWS_CLOUDFLARED_PATHS: tuple[Path, ...] = (
    Path(r"C:\Program Files (x86)\cloudflared\cloudflared.exe"),
    Path(r"C:\Program Files\cloudflared\cloudflared.exe"),
)
_INSTALL_HINT = (
    "Install cloudflared first: 'winget install Cloudflare.cloudflared' on Windows "
    "or 'brew install cloudflared' on macOS, or run with --local-only for local MCP clients."
)


def find_cloudflared(explicit: str | None = None) -> Path:
    if explicit:
        expanded = Path(explicit).expanduser()
        if expanded.is_file():
            return expanded.resolve()
        found_explicit = shutil.which(explicit)
        if found_explicit:
            return Path(found_explicit).resolve()
        raise ToolExecutionError(f"cloudflared executable not found at {explicit!r}. {_INSTALL_HINT}")

    found_on_path = shutil.which("cloudflared")
    if found_on_path:
        return Path(found_on_path).resolve()

    if os.name == "nt":
        for candidate in _WINDOWS_CLOUDFLARED_PATHS:
            if candidate.is_file():
                return candidate.resolve()

    raise ToolExecutionError(f"cloudflared executable not found. {_INSTALL_HINT}")


class ManagedTunnel:
    def __init__(
        self,
        public_origin: PublicOrigin,
        process: subprocess.Popen[str],
        stderr_lines: deque[str],
        stderr_lock: threading.Lock,
        reader_thread: threading.Thread,
    ) -> None:
        self.public_origin = public_origin
        self.process = process
        self._stderr_lines = stderr_lines
        self._stderr_lock = stderr_lock
        self._reader_thread = reader_thread
        self._stopped = False

    def recent_stderr(self, limit: int = 20) -> str:
        with self._stderr_lock:
            lines = list(self._stderr_lines)[-limit:]
        return "\n".join(lines)

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        _terminate_process(self.process, self._reader_thread)

    def __enter__(self) -> ManagedTunnel:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.stop()


@dataclass
class _WatchState:
    matched: str | None = None
    eof: bool = False


@dataclass(frozen=True)
class _WatchResult:
    process: subprocess.Popen[str]
    stderr_lines: deque[str]
    stderr_lock: threading.Lock
    reader: threading.Thread
    matched: str | None
    eof: bool


def _spawn_and_watch(
    cmd: list[str],
    *,
    env: dict[str, str] | None,
    matcher: Callable[[str], str | None],
    timeout: float,
) -> _WatchResult:
    try:
        proc = subprocess.Popen(
            cmd,
            shell=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
    except OSError as exc:
        raise ToolExecutionError(f"Failed to start cloudflared: {exc}") from exc

    stderr_lines: deque[str] = deque(maxlen=50)
    stderr_lock = threading.Lock()
    cond = threading.Condition(stderr_lock)
    state = _WatchState()

    def _drain_stderr() -> None:
        pipe = proc.stderr
        if pipe is None:
            with cond:
                state.eof = True
                cond.notify_all()
            return
        try:
            for raw_line in pipe:
                line = raw_line.rstrip("\r\n")
                with cond:
                    stderr_lines.append(line)
                    needs_match = state.matched is None
                match_value = matcher(line) if needs_match else None
                if match_value is not None:
                    with cond:
                        if state.matched is None:
                            state.matched = match_value
                            cond.notify_all()
        except ValueError:
            pass
        finally:
            with cond:
                state.eof = True
                cond.notify_all()

    reader = threading.Thread(target=_drain_stderr, name="cloudflared-stderr", daemon=True)
    reader.start()

    deadline = time.monotonic() + max(0.0, timeout)
    try:
        with cond:
            while state.matched is None and not state.eof:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                cond.wait(timeout=remaining)
            matched = state.matched
            eof = state.eof
    except BaseException:
        _terminate_process(proc, reader)
        raise

    return _WatchResult(
        process=proc,
        stderr_lines=stderr_lines,
        stderr_lock=stderr_lock,
        reader=reader,
        matched=matched,
        eof=eof,
    )


def _terminate_process(proc: subprocess.Popen[str], reader: threading.Thread) -> None:
    if proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        except OSError:
            pass
    if reader.is_alive() and threading.current_thread() is not reader:
        reader.join(timeout=1.0)
    if not reader.is_alive() and proc.stderr is not None:
        try:
            proc.stderr.close()
        except OSError:
            pass


def _format_stderr_tail(stderr_lines: deque[str], stderr_lock: threading.Lock) -> str:
    with stderr_lock:
        tail = "\n".join(list(stderr_lines)[-20:]).strip()
    return tail or "(no stderr output)"


def start_quick_tunnel(
    local_url: str,
    *,
    cloudflared_bin: str | None = None,
    timeout: float = 30.0,
) -> ManagedTunnel:
    exe = find_cloudflared(cloudflared_bin)
    cmd = [str(exe), "tunnel", "--config", os.devnull, "--no-autoupdate", "--url", local_url]

    def _match_url(line: str) -> str | None:
        found = _QUICK_TUNNEL_URL_RE.search(line)
        return found.group(0) if found else None

    result = _spawn_and_watch(
        cmd,
        env=None,
        matcher=_match_url,
        timeout=timeout,
    )

    if result.matched is not None:
        try:
            origin = PublicOrigin.parse(result.matched)
        except ValidationError as exc:
            _terminate_process(result.process, result.reader)
            raise ToolExecutionError(f"cloudflared emitted an invalid URL {result.matched!r}: {exc}") from exc
        return ManagedTunnel(origin, result.process, result.stderr_lines, result.stderr_lock, result.reader)

    if result.eof and result.process.poll() is None:
        try:
            result.process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            pass

    exit_code = result.process.poll()
    tail = _format_stderr_tail(result.stderr_lines, result.stderr_lock)
    _terminate_process(result.process, result.reader)
    if exit_code is not None:
        raise ToolExecutionError(
            f"cloudflared quick tunnel exited early with code {exit_code}.\n{tail}"
        )
    raise ToolExecutionError(
        f"Timed out after {timeout:.1f}s waiting for cloudflared quick tunnel URL.\n{tail}"
    )


def start_named_tunnel(
    local_url: str,
    public_origin: PublicOrigin,
    *,
    tunnel_name: str | None = None,
    tunnel_token: str | None = None,
    tunnel_token_file: Path | None = None,
    cloudflared_bin: str | None = None,
    ready_grace_seconds: float = 15.0,
) -> ManagedTunnel:
    sources = [s for s in (tunnel_name, tunnel_token, tunnel_token_file) if s is not None]
    if len(sources) != 1:
        raise ValidationError(
            "start_named_tunnel requires exactly one of tunnel_name, tunnel_token, or tunnel_token_file."
        )

    exe = find_cloudflared(cloudflared_bin)
    base_cmd = [str(exe), "tunnel", "--config", os.devnull, "--no-autoupdate", "run"]
    env: dict[str, str] | None = None
    if tunnel_token is not None:
        cmd = base_cmd
        env = {**os.environ, "TUNNEL_TOKEN": tunnel_token}
    elif tunnel_token_file is not None:
        cmd = [*base_cmd, "--token-file", str(tunnel_token_file)]
    else:
        cmd = [*base_cmd, "--url", local_url, str(tunnel_name)]

    def _match_registered(line: str) -> str | None:
        return "registered" if "registered tunnel connection" in line.lower() else None

    result = _spawn_and_watch(
        cmd,
        env=env,
        matcher=_match_registered,
        timeout=ready_grace_seconds,
    )

    if result.matched is not None:
        return ManagedTunnel(
            public_origin, result.process, result.stderr_lines, result.stderr_lock, result.reader
        )

    if result.eof and result.process.poll() is None:
        try:
            result.process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            pass

    exit_code = result.process.poll()
    if exit_code is not None:
        tail = _format_stderr_tail(result.stderr_lines, result.stderr_lock)
        _terminate_process(result.process, result.reader)
        raise ToolExecutionError(
            f"cloudflared named tunnel exited early with code {exit_code}.\n{tail}"
        )

    return ManagedTunnel(
        public_origin, result.process, result.stderr_lines, result.stderr_lock, result.reader
    )
