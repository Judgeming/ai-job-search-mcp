from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import ipaddress
import os
from pathlib import Path
import re
from typing import TypeAlias
from urllib.parse import urlsplit

from .models import ValidationError

_TRUTHY_ENV = frozenset({"1", "true", "yes", "on"})
_FALSY_ENV = frozenset({"0", "false", "no", "off", ""})
_SAFE_HOST_CHARS = re.compile(r"[^a-z0-9._-]+")
_VALID_HOSTNAME = re.compile(r"^[a-z0-9.-]+$")


def _is_disallowed_public_host(hostname: str) -> bool:
    if hostname == "localhost" or hostname.endswith(".localhost"):
        return True
    try:
        addr = ipaddress.ip_address(hostname)
    except ValueError:
        return not _VALID_HOSTNAME.match(hostname) or hostname.startswith(".") or hostname.endswith(".")
    return addr.is_loopback or addr.is_unspecified


@dataclass(frozen=True)
class PublicOrigin:
    hostname: str
    port: int | None = None

    @classmethod
    def parse(cls, raw: str) -> PublicOrigin:
        cleaned = (raw or "").strip()
        if not cleaned:
            raise ValidationError("Public URL must not be empty.")
        if "?" in cleaned or "#" in cleaned:
            raise ValidationError(f"Public URL {raw!r} must not include a query string or fragment.")

        parsed = urlsplit(cleaned)
        if parsed.scheme.lower() != "https":
            raise ValidationError(f"Public URL {raw!r} must use the https scheme.")
        if parsed.username is not None or parsed.password is not None:
            raise ValidationError(f"Public URL {raw!r} must not contain userinfo credentials.")
        if parsed.path not in ("", "/"):
            raise ValidationError(
                f"Public URL {raw!r} must be an origin without a path (for example https://mcp.example.com)."
            )

        try:
            port = parsed.port
        except ValueError as exc:
            raise ValidationError(f"Public URL {raw!r} has an invalid port.") from exc

        hostname = (parsed.hostname or "").strip().lower()
        if not hostname:
            raise ValidationError(f"Public URL {raw!r} must include a hostname.")
        if _is_disallowed_public_host(hostname):
            raise ValidationError(
                f"Public URL host {hostname!r} is not a valid public host "
                "(loopback and unspecified addresses are rejected)."
            )

        normalized_port = None if port in (None, 443) else port
        return cls(hostname=hostname, port=normalized_port)

    @property
    def host_header(self) -> str:
        base = f"[{self.hostname}]" if ":" in self.hostname else self.hostname
        if self.port is not None:
            return f"{base}:{self.port}"
        return base

    @property
    def origin(self) -> str:
        return f"https://{self.host_header}"

    @property
    def mcp_url(self) -> str:
        return f"{self.origin}/mcp"


@dataclass(frozen=True)
class QuickTunnelMode:
    cloudflared_bin: str | None = None


@dataclass(frozen=True)
class NamedPublicMode:
    public_origin: PublicOrigin
    tunnel_name: str | None = None
    tunnel_token: str | None = None
    tunnel_token_file: Path | None = None
    cloudflared_bin: str | None = None
    state_file: Path | None = None

    @property
    def uses_managed_tunnel(self) -> bool:
        return any(
            value is not None
            for value in (self.tunnel_name, self.tunnel_token, self.tunnel_token_file)
        )


@dataclass(frozen=True)
class LocalOnlyMode:
    pass


@dataclass(frozen=True)
class StdioMode:
    pass


ExposureMode: TypeAlias = QuickTunnelMode | NamedPublicMode | LocalOnlyMode | StdioMode


def default_state_file(
    public_origin: PublicOrigin,
    state_dir: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    environ = os.environ if env is None else env
    if state_dir is not None:
        base_dir = Path(state_dir).expanduser()
    elif (env_dir := (environ.get("AI_JOB_SEARCH_STATE_DIR") or "").strip()):
        base_dir = Path(env_dir).expanduser()
    elif os.name == "nt":
        local_app_data = (environ.get("LOCALAPPDATA") or "").strip()
        root = Path(local_app_data) if local_app_data else Path.home() / "AppData" / "Local"
        base_dir = root / "ai-job-search-mcp"
    else:
        xdg_state = (environ.get("XDG_STATE_HOME") or "").strip()
        root = Path(xdg_state) if xdg_state else Path.home() / ".local" / "state"
        base_dir = root / "ai-job-search-mcp"

    safe_host = _SAFE_HOST_CHARS.sub("_", public_origin.hostname.lower()).strip("._") or "public"
    if public_origin.port is not None:
        filename = f"oauth_{safe_host}_{public_origin.port}.json"
    else:
        filename = f"oauth_{safe_host}.json"
    return base_dir / filename


def _parse_env_bool(raw: str | None, *, name: str) -> bool:
    if raw is None:
        return False
    cleaned = raw.strip().lower()
    if cleaned in _TRUTHY_ENV:
        return True
    if cleaned in _FALSY_ENV:
        return False
    raise ValidationError(f"Environment variable {name} has invalid boolean value {raw!r}.")


def _clean_optional(value: str | Path | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def resolve_exposure_mode(
    *,
    stdio: bool = False,
    local_only: bool = False,
    public_url: str | None = None,
    tunnel_name: str | None = None,
    tunnel_token_env: str | None = None,
    tunnel_token_file: str | Path | None = None,
    cloudflared_bin: str | None = None,
    state_dir: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> ExposureMode:
    environ = os.environ if env is None else env
    effective_stdio = stdio or _parse_env_bool(
        environ.get("AI_JOB_SEARCH_STDIO"),
        name="AI_JOB_SEARCH_STDIO",
    )
    effective_local_only = local_only or _parse_env_bool(
        environ.get("AI_JOB_SEARCH_LOCAL_ONLY"),
        name="AI_JOB_SEARCH_LOCAL_ONLY",
    )

    effective_public_url = _clean_optional(public_url) or _clean_optional(
        environ.get("AI_JOB_SEARCH_PUBLIC_URL")
    )
    effective_tunnel_name = _clean_optional(tunnel_name) or _clean_optional(
        environ.get("AI_JOB_SEARCH_TUNNEL_NAME")
    )
    effective_token_env = _clean_optional(tunnel_token_env)
    effective_token_file = _clean_optional(tunnel_token_file) or _clean_optional(
        environ.get("AI_JOB_SEARCH_TUNNEL_TOKEN_FILE")
    )
    default_env_token = _clean_optional(environ.get("AI_JOB_SEARCH_TUNNEL_TOKEN"))
    has_token_source = effective_token_env is not None or default_env_token is not None

    if effective_stdio:
        if any(
            (
                effective_local_only,
                effective_public_url,
                effective_tunnel_name,
                has_token_source,
                effective_token_file,
            )
        ):
            raise ValidationError(
                "--stdio cannot be combined with --local-only, --public-url, --tunnel-name, "
                "--tunnel-token-env, or --tunnel-token-file."
            )
        return StdioMode()

    if effective_local_only:
        if any(
            (
                effective_public_url,
                effective_tunnel_name,
                has_token_source,
                effective_token_file,
            )
        ):
            raise ValidationError(
                "--local-only cannot be combined with --public-url, --tunnel-name, "
                "--tunnel-token-env, or --tunnel-token-file."
            )
        return LocalOnlyMode()

    tunnel_source_count = sum(
        1 for present in (effective_tunnel_name is not None, has_token_source, effective_token_file is not None) if present
    )
    if tunnel_source_count > 1:
        raise ValidationError(
            "Specify at most one of --tunnel-name, --tunnel-token-env/AI_JOB_SEARCH_TUNNEL_TOKEN, "
            "or --tunnel-token-file."
        )
    if tunnel_source_count > 0 and effective_public_url is None:
        raise ValidationError(
            "--tunnel-name, --tunnel-token-env, and --tunnel-token-file require --public-url "
            "(or AI_JOB_SEARCH_PUBLIC_URL)."
        )

    cleaned_cloudflared = _clean_optional(cloudflared_bin)
    if effective_public_url is None:
        return QuickTunnelMode(cloudflared_bin=cleaned_cloudflared)

    origin = PublicOrigin.parse(effective_public_url)
    resolved_token: str | None = None
    if effective_token_env is not None:
        resolved_token = _clean_optional(environ.get(effective_token_env))
        if resolved_token is None:
            raise ValidationError(
                f"Environment variable {effective_token_env!r} is not set or empty."
            )
    elif default_env_token is not None:
        resolved_token = default_env_token

    resolved_token_file = Path(effective_token_file).expanduser() if effective_token_file else None
    resolved_state_dir = Path(state_dir).expanduser() if _clean_optional(state_dir) else None
    state_file = default_state_file(origin, resolved_state_dir, env=environ)

    return NamedPublicMode(
        public_origin=origin,
        tunnel_name=effective_tunnel_name,
        tunnel_token=resolved_token,
        tunnel_token_file=resolved_token_file,
        cloudflared_bin=cleaned_cloudflared,
        state_file=state_file,
    )
