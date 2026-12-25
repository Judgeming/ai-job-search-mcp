from __future__ import annotations

from collections.abc import Iterable
from contextvars import ContextVar
from dataclasses import dataclass
import hmac
import html
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
import time
from typing import Any
import unicodedata
from urllib.parse import urlsplit

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.routes import REVOCATION_PATH, TOKEN_PATH
from mcp.shared.auth import (
    InvalidRedirectUriError,
    OAuthClientInformationFull,
    OAuthToken,
)
from pydantic import AnyHttpUrl, AnyUrl, Field, ValidationError as PydanticValidationError
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from .exposure import PublicOrigin
from .models import ValidationError

_CROCKFORD_BASE32 = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_APPROVAL_CLEAN_RE = re.compile(r"[\s-]+")
_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_ANSI_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_CONSENT_TTL_SECONDS = 900
_AUTH_CODE_TTL_SECONDS = 300
_ACCESS_TOKEN_TTL_SECONDS = 3600
_REFRESH_TOKEN_TTL_SECONDS = 30 * 24 * 3600
_MAX_CONSENT_ATTEMPTS = 5
_MAX_REGISTERED_CLIENTS = 20
_DEFAULT_SCOPE = "mcp:tools"
_TOKEN_AUTH_PATHS: frozenset[str] = frozenset({TOKEN_PATH, REVOCATION_PATH})

_GOOGLE_EXACT_REDIRECT_URIS: frozenset[str] = frozenset(
    {
        "https://vertexaisearch.cloud.google.com/oauth-redirect",
    }
)
_GOOGLE_PREFIX_REDIRECT_URIS: tuple[tuple[str, str], ...] = (
    ("oauth-redirect.googleusercontent.com", "/r/"),
    ("gemini.google.com", "/"),
)
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1"})

_CONSENT_SECURITY_HEADERS: dict[str, str] = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
}

_REQUEST_USES_BASIC_AUTH: ContextVar[bool] = ContextVar("_REQUEST_USES_BASIC_AUTH", default=False)


def _generate_approval_code() -> str:
    chars = "".join(secrets.choice(_CROCKFORD_BASE32) for _ in range(8))
    return f"{chars[:4]}-{chars[4:]}"


def _normalize_approval_code(raw: str) -> str:
    return _APPROVAL_CLEAN_RE.sub("", (raw or "").upper())


def _canonical_url(raw: str) -> str | None:
    try:
        return str(AnyHttpUrl(raw)).rstrip("/")
    except PydanticValidationError:
        return None


def _is_allowed_redirect_uri(
    raw: str,
    *,
    extra_allowed: tuple[str, ...],
    allow_loopback: bool,
) -> bool:
    if raw in _GOOGLE_EXACT_REDIRECT_URIS or raw in extra_allowed:
        return True

    parsed = urlsplit(raw)
    try:
        port = parsed.port
    except ValueError:
        return False

    if parsed.username is not None or parsed.password is not None:
        return False

    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower().strip("[]")

    if scheme == "https" and port is None:
        path = parsed.path or ""
        for allowed_host, path_prefix in _GOOGLE_PREFIX_REDIRECT_URIS:
            if host == allowed_host and path.startswith(path_prefix):
                return True

    if allow_loopback and scheme in ("http", "https") and host in _LOOPBACK_HOSTS:
        return True

    return False


def _sanitize_client_name(raw: str | None, fallback: str, *, max_len: int = 64) -> str:
    text = _ANSI_OSC_RE.sub("", raw or "")
    text = _ANSI_CSI_RE.sub("", text)
    cleaned = "".join(ch for ch in text if unicodedata.category(ch)[0] != "C")
    cleaned = " ".join(cleaned.split())[:max_len].strip()
    return cleaned or fallback


class TokenAuthMethodMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope.get("path") in _TOKEN_AUTH_PATHS:
            uses_basic = False
            for name, value in scope.get("headers") or ():
                if name.lower() == b"authorization":
                    try:
                        decoded = value.decode("latin-1")
                    except UnicodeDecodeError:
                        decoded = ""
                    if decoded.startswith("Basic "):
                        uses_basic = True
                    break
            token = _REQUEST_USES_BASIC_AUTH.set(uses_basic)
            try:
                await self.app(scope, receive, send)
            finally:
                _REQUEST_USES_BASIC_AUTH.reset(token)
            return
        await self.app(scope, receive, send)


class PreRegisteredClient(OAuthClientInformationFull):
    extra_allowed_redirect_uris: tuple[str, ...] = Field(default=(), exclude=True)

    def validate_scope(self, requested_scope: str | None) -> list[str] | None:
        if not requested_scope:
            return None
        return list(dict.fromkeys(requested_scope.split())) or None

    def validate_redirect_uri(self, redirect_uri: AnyUrl | None) -> AnyUrl:
        if redirect_uri is None:
            raise InvalidRedirectUriError("redirect_uri is required for the pre-registered client")

        if _is_allowed_redirect_uri(
            str(redirect_uri),
            extra_allowed=self.extra_allowed_redirect_uris,
            allow_loopback=False,
        ):
            return redirect_uri

        raise InvalidRedirectUriError(f"Redirect URI '{redirect_uri}' is not allowed for this client")


@dataclass
class _PendingConsent:
    txn_id: str
    client_id: str
    client_name: str
    scopes: list[str]
    code_challenge: str
    redirect_uri: AnyUrl
    redirect_uri_provided_explicitly: bool
    state: str | None
    resource: str
    expires_at: float
    attempts: int = 0
    max_attempts: int = _MAX_CONSENT_ATTEMPTS


@dataclass(frozen=True)
class ConsentApproved:
    redirect_url: str


@dataclass(frozen=True)
class ConsentInvalidCode:
    txn: _PendingConsent


@dataclass(frozen=True)
class ConsentLocked:
    pass


@dataclass(frozen=True)
class ConsentExpired:
    pass


ConsentDecisionResult = ConsentApproved | ConsentInvalidCode | ConsentLocked | ConsentExpired


class LocalOAuthProvider(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
    def __init__(
        self,
        public_origin: PublicOrigin,
        *,
        state_file: Path | None = None,
        allowed_redirect_uris: Iterable[str] | None = None,
        max_registered_clients: int = _MAX_REGISTERED_CLIENTS,
    ) -> None:
        self.public_origin = public_origin
        self.issuer_url = public_origin.origin
        self.resource_server_url = public_origin.mcp_url
        self._state_file = state_file
        if isinstance(max_registered_clients, bool) or not isinstance(max_registered_clients, int) or max_registered_clients < 0:
            raise ValidationError(f"max_registered_clients must be a non-negative integer, got {max_registered_clients!r}.")
        self._max_registered_clients = max_registered_clients
        parsed_extra_uris: list[str] = []
        for uri in allowed_redirect_uris or ():
            cleaned = (uri or "").strip()
            if not cleaned:
                continue
            try:
                parsed_extra_uris.append(str(AnyUrl(cleaned)))
            except PydanticValidationError as exc:
                raise ValidationError(f"Invalid OAuth redirect URI {uri!r}.") from exc
        self._extra_redirect_uris = tuple(parsed_extra_uris)
        self.approval_code = _generate_approval_code()

        self.client_id = f"ai-job-search-{secrets.token_hex(8)}"
        self.client_secret = secrets.token_urlsafe(32)
        self._client_id_issued_at = int(time.time())

        self._registered_clients: dict[str, OAuthClientInformationFull] = {}
        self._pending_txns: dict[str, _PendingConsent] = {}
        self._auth_codes: dict[str, AuthorizationCode] = {}
        self._access_tokens: dict[str, AccessToken] = {}
        self._refresh_tokens: dict[str, RefreshToken] = {}

        if self._state_file is not None:
            if self._state_file.exists():
                self._load_state()
            else:
                self._save_state()

    def _prune_ephemeral(self) -> None:
        now = time.time()
        expired_txns = [k for k, v in self._pending_txns.items() if v.expires_at <= now]
        for key in expired_txns:
            self._pending_txns.pop(key, None)
        expired_codes = [k for k, v in self._auth_codes.items() if v.expires_at <= now]
        for key in expired_codes:
            self._auth_codes.pop(key, None)

    def _load_state(self) -> None:
        if self._state_file is None:
            return
        try:
            data = json.loads(self._state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValidationError(
                f"Failed to read OAuth state file {self._state_file}: {exc}"
            ) from exc
        if not isinstance(data, dict):
            raise ValidationError(
                f"OAuth state file {self._state_file} must contain a JSON object."
            )
        if isinstance(data.get("client_id"), str) and data["client_id"]:
            self.client_id = data["client_id"]
        if isinstance(data.get("client_secret"), str) and data["client_secret"]:
            self.client_secret = data["client_secret"]
        if isinstance(data.get("client_id_issued_at"), int):
            self._client_id_issued_at = data["client_id_issued_at"]

        now = time.time()
        for cid, raw_client in (data.get("registered_clients") or {}).items():
            try:
                parsed_client = OAuthClientInformationFull.model_validate(raw_client)
            except PydanticValidationError:
                continue
            redirect_uris = parsed_client.redirect_uris or []
            if not redirect_uris or not all(
                _is_allowed_redirect_uri(
                    str(uri),
                    extra_allowed=self._extra_redirect_uris,
                    allow_loopback=True,
                )
                for uri in redirect_uris
            ):
                continue
            safe_name = _sanitize_client_name(parsed_client.client_name, parsed_client.client_id)
            self._registered_clients[cid] = parsed_client.model_copy(update={"client_name": safe_name})

        for tok, raw_access in (data.get("access_tokens") or {}).items():
            try:
                parsed = AccessToken.model_validate(raw_access)
            except PydanticValidationError:
                continue
            if parsed.expires_at is None or parsed.expires_at > now:
                self._access_tokens[tok] = parsed

        for tok, raw_refresh in (data.get("refresh_tokens") or {}).items():
            try:
                parsed = RefreshToken.model_validate(raw_refresh)
            except PydanticValidationError:
                continue
            if parsed.expires_at is None or parsed.expires_at > now:
                self._refresh_tokens[tok] = parsed

    def _save_state(self) -> None:
        if self._state_file is None:
            return
        now = time.time()
        payload = {
            "version": 1,
            "issuer": self.issuer_url,
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "client_id_issued_at": self._client_id_issued_at,
            "registered_clients": {
                cid: client.model_dump(mode="json")
                for cid, client in self._registered_clients.items()
            },
            "access_tokens": {
                tok: item.model_dump(mode="json")
                for tok, item in self._access_tokens.items()
                if item.expires_at is None or item.expires_at > now
            },
            "refresh_tokens": {
                tok: item.model_dump(mode="json")
                for tok, item in self._refresh_tokens.items()
                if item.expires_at is None or item.expires_at > now
            },
        }
        self._state_file.parent.mkdir(parents=True, exist_ok=True)
        serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            prefix=".oauth_state_",
            suffix=".tmp",
            dir=str(self._state_file.parent),
        )
        try:
            if os.name != "nt":
                os.chmod(tmp_name, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self._state_file)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def _build_pre_registered_client(self) -> PreRegisteredClient:
        auth_method = "client_secret_basic" if _REQUEST_USES_BASIC_AUTH.get() else "client_secret_post"
        return PreRegisteredClient(
            client_id=self.client_id,
            client_secret=self.client_secret,
            client_id_issued_at=self._client_id_issued_at,
            client_secret_expires_at=0,
            token_endpoint_auth_method=auth_method,
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            scope=_DEFAULT_SCOPE,
            client_name="Gemini Web",
            extra_allowed_redirect_uris=self._extra_redirect_uris,
        )

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        if hmac.compare_digest(client_id, self.client_id):
            return self._build_pre_registered_client()
        return self._registered_clients.get(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if (
            client_info.client_id not in self._registered_clients
            and len(self._registered_clients) >= self._max_registered_clients
        ):
            raise RegistrationError(
                error="invalid_client_metadata",
                error_description=(
                    f"Maximum number of registered OAuth clients ({self._max_registered_clients}) reached."
                ),
            )

        redirect_uris = client_info.redirect_uris or []
        if not redirect_uris:
            raise RegistrationError(
                error="invalid_redirect_uri",
                error_description=(
                    "Redirect URI is required. Only Google OAuth, loopback, "
                    "or configured --oauth-redirect-uri addresses are permitted."
                ),
            )
        for uri in redirect_uris:
            if not _is_allowed_redirect_uri(
                str(uri),
                extra_allowed=self._extra_redirect_uris,
                allow_loopback=True,
            ):
                raise RegistrationError(
                    error="invalid_redirect_uri",
                    error_description=(
                        f"Redirect URI '{uri}' is not allowed. Only Google OAuth, loopback, "
                        "or configured --oauth-redirect-uri addresses are permitted."
                    ),
                )

        safe_name = _sanitize_client_name(client_info.client_name, client_info.client_id)
        client_info.client_name = safe_name
        sanitized_client = client_info.model_copy(update={"client_name": safe_name})
        self._registered_clients[sanitized_client.client_id] = sanitized_client
        self._save_state()

    def _validate_resource(self, requested_resource: str | None) -> str:
        if requested_resource is None or not requested_resource.strip():
            return self.resource_server_url
        candidate = _canonical_url(requested_resource.strip())
        accepted = {
            _canonical_url(self.resource_server_url),
            _canonical_url(self.issuer_url),
        }
        if candidate is None or candidate not in accepted:
            raise AuthorizeError(
                error="invalid_target",
                error_description=f"Unsupported resource target {requested_resource!r}.",
            )
        return self.resource_server_url

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        self._prune_ephemeral()
        resource = self._validate_resource(params.resource)
        txn_id = secrets.token_urlsafe(24)
        scopes = list(params.scopes) if params.scopes else [_DEFAULT_SCOPE]
        safe_name = _sanitize_client_name(client.client_name, client.client_id)
        self._pending_txns[txn_id] = _PendingConsent(
            txn_id=txn_id,
            client_id=client.client_id,
            client_name=safe_name,
            scopes=scopes,
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            state=params.state,
            resource=resource,
            expires_at=time.time() + _CONSENT_TTL_SECONDS,
        )
        redirect_host = urlsplit(str(params.redirect_uri)).netloc or str(params.redirect_uri)
        print(
            f"\n>>> OAuth approval requested by {safe_name} (redirect: {redirect_host}). "
            f"Enter Approval Code: {self.approval_code}\n",
            flush=True,
        )
        return f"{self.issuer_url}/oauth/consent?txn={txn_id}"

    def get_pending_consent(self, txn_id: str) -> _PendingConsent | None:
        self._prune_ephemeral()
        return self._pending_txns.get(txn_id)

    def deny_consent(self, txn_id: str) -> str | None:
        self._prune_ephemeral()
        txn = self._pending_txns.pop(txn_id, None)
        if txn is None:
            return None
        return construct_redirect_uri(
            str(txn.redirect_uri),
            error="access_denied",
            error_description="Authorization denied by user",
            state=txn.state,
        )

    def approve_consent(self, txn_id: str, provided_code: str) -> ConsentDecisionResult:
        self._prune_ephemeral()
        txn = self._pending_txns.get(txn_id)
        if txn is None:
            return ConsentExpired()

        expected_norm = _normalize_approval_code(self.approval_code)
        provided_norm = _normalize_approval_code(provided_code)
        if not hmac.compare_digest(expected_norm.encode("utf-8"), provided_norm.encode("utf-8")):
            txn.attempts += 1
            if txn.attempts >= txn.max_attempts:
                self._pending_txns.pop(txn_id, None)
                return ConsentLocked()
            return ConsentInvalidCode(txn=txn)

        self._pending_txns.pop(txn_id, None)
        code = secrets.token_urlsafe(32)
        self._auth_codes[code] = AuthorizationCode(
            code=code,
            scopes=txn.scopes,
            expires_at=time.time() + _AUTH_CODE_TTL_SECONDS,
            client_id=txn.client_id,
            code_challenge=txn.code_challenge,
            redirect_uri=txn.redirect_uri,
            redirect_uri_provided_explicitly=txn.redirect_uri_provided_explicitly,
            resource=txn.resource,
        )
        redirect_url = construct_redirect_uri(
            str(txn.redirect_uri),
            code=code,
            state=txn.state,
        )
        return ConsentApproved(redirect_url=redirect_url)

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        self._prune_ephemeral()
        stored = self._auth_codes.get(authorization_code)
        if stored is None or stored.client_id != client.client_id:
            return None
        return stored

    def _mint_token_pair(self, client_id: str, scopes: list[str]) -> OAuthToken:
        now = int(time.time())
        access_value = secrets.token_urlsafe(32)
        refresh_value = secrets.token_urlsafe(32)
        self._access_tokens[access_value] = AccessToken(
            token=access_value,
            client_id=client_id,
            scopes=list(scopes),
            expires_at=now + _ACCESS_TOKEN_TTL_SECONDS,
            resource=self.resource_server_url,
        )
        self._refresh_tokens[refresh_value] = RefreshToken(
            token=refresh_value,
            client_id=client_id,
            scopes=list(scopes),
            expires_at=now + _REFRESH_TOKEN_TTL_SECONDS,
            resource=self.resource_server_url,
        )
        self._save_state()
        return OAuthToken(
            access_token=access_value,
            token_type="Bearer",
            expires_in=_ACCESS_TOKEN_TTL_SECONDS,
            scope=" ".join(scopes) if scopes else None,
            refresh_token=refresh_value,
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        stored = self._auth_codes.pop(authorization_code.code, None)
        if stored is None or stored.client_id != client.client_id or stored.expires_at < time.time():
            raise TokenError(
                error="invalid_grant",
                error_description="Authorization code is invalid or has already been used.",
            )
        scopes = stored.scopes or [_DEFAULT_SCOPE]
        return self._mint_token_pair(client.client_id, scopes)

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        stored = self._refresh_tokens.get(refresh_token)
        if stored is None or stored.client_id != client.client_id:
            return None
        if stored.expires_at is not None and stored.expires_at < time.time():
            self._refresh_tokens.pop(refresh_token, None)
            self._save_state()
            return None
        return stored

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        stored = self._refresh_tokens.pop(refresh_token.token, None)
        if stored is None or stored.client_id != client.client_id:
            raise TokenError(
                error="invalid_grant",
                error_description="Refresh token is invalid or has already been rotated.",
            )
        if stored.expires_at is not None and stored.expires_at < time.time():
            self._save_state()
            raise TokenError(
                error="invalid_grant",
                error_description="Refresh token has expired.",
            )
        effective_scopes = list(scopes) if scopes else list(stored.scopes or [_DEFAULT_SCOPE])
        return self._mint_token_pair(client.client_id, effective_scopes)

    async def load_access_token(self, token: str) -> AccessToken | None:
        stored = self._access_tokens.get(token)
        if stored is None:
            return None
        if stored.expires_at is not None and stored.expires_at < time.time():
            self._access_tokens.pop(token, None)
            self._save_state()
            return None
        return stored

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        changed = False
        if isinstance(token, AccessToken):
            if self._access_tokens.pop(token.token, None) is not None:
                changed = True
        elif isinstance(token, RefreshToken):
            if self._refresh_tokens.pop(token.token, None) is not None:
                changed = True
        if changed:
            self._save_state()


def _render_error_page(title: str, message: str) -> str:
    safe_title = html.escape(title, quote=True)
    safe_message = html.escape(message, quote=True)
    return (
        "<!doctype html>"
        "<html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"color-scheme\" content=\"light dark\">"
        f"<title>{safe_title}</title>"
        "<style>"
        ":root{color-scheme:light dark;--bg:#ffffff;--card:#ffffff;--fg:#1f2328;--muted:#57606a;--border:#d0d7de;}"
        "@media (prefers-color-scheme:dark){:root{--bg:#0d1117;--card:#161b22;--fg:#e6edf3;--muted:#8b949e;--border:#30363d;}}"
        "body{font-family:system-ui,sans-serif;max-width:480px;margin:48px auto;padding:0 16px;background:var(--bg);color:var(--fg);}"
        ".card{background:var(--card);border:1px solid var(--border);border-radius:8px;padding:24px;}"
        "h1{font-size:1.25rem;margin-top:0;}"
        "</style></head>"
        f"<body><div class=\"card\"><h1>{safe_title}</h1><p>{safe_message}</p></div></body></html>"
    )


def _render_consent_form(txn: _PendingConsent, *, error_message: str | None = None) -> str:
    safe_client = html.escape(txn.client_name, quote=True)
    safe_client_id = html.escape(txn.client_id, quote=True)
    safe_scopes = html.escape(" ".join(txn.scopes), quote=True)
    safe_resource = html.escape(txn.resource, quote=True)
    safe_redirect_host = html.escape(urlsplit(str(txn.redirect_uri)).netloc or str(txn.redirect_uri), quote=True)
    safe_txn = html.escape(txn.txn_id, quote=True)
    error_block = ""
    if error_message:
        error_block = f"<p class=\"error\">{html.escape(error_message, quote=True)}</p>"

    return (
        "<!doctype html>"
        "<html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"color-scheme\" content=\"light dark\">"
        "<title>Approve ai-job-search-mcp access</title>"
        "<style>"
        ":root{color-scheme:light dark;--bg:#ffffff;--card:#ffffff;--fg:#1f2328;--muted:#57606a;"
        "--border:#d0d7de;--input-bg:#ffffff;--input-border:#8c959f;--deny-bg:#f6f8fa;--deny-fg:#24292f;--err:#cf222e;}"
        "@media (prefers-color-scheme:dark){:root{--bg:#0d1117;--card:#161b22;--fg:#e6edf3;--muted:#8b949e;"
        "--border:#30363d;--input-bg:#0d1117;--input-border:#6e7681;--deny-bg:#21262d;--deny-fg:#e6edf3;--err:#ff7b72;}}"
        "body{font-family:system-ui,sans-serif;max-width:520px;margin:40px auto;padding:0 16px;background:var(--bg);color:var(--fg);}"
        ".card{background:var(--card);border:1px solid var(--border);border-radius:8px;padding:24px;}"
        "h1{font-size:1.25rem;margin-top:0;}"
        "dl{display:grid;grid-template-columns:120px 1fr;gap:6px 12px;font-size:0.9rem;}"
        "dt{color:var(--muted);font-weight:600;}dd{margin:0;word-break:break-all;}"
        "input[type=text]{width:100%;box-sizing:border-box;padding:10px;font-size:1rem;background:var(--input-bg);color:var(--fg);"
        "font-family:monospace;letter-spacing:0.08em;margin:8px 0 16px;border:1px solid var(--input-border);border-radius:6px;}"
        ".actions{display:flex;gap:12px;}"
        "button{padding:10px 16px;border-radius:6px;border:1px solid var(--border);font-size:0.95rem;cursor:pointer;}"
        ".approve{background:#1f883d;color:#fff;border-color:#1f883d;}"
        ".deny{background:var(--deny-bg);color:var(--deny-fg);}"
        ".error{color:var(--err);font-weight:600;}"
        "</style></head><body><div class=\"card\">"
        "<h1>Approve MCP Connection</h1>"
        "<p>Enter the approval code printed in your local <code>ai-job-search-mcp</code> terminal.</p>"
        f"{error_block}"
        "<dl>"
        f"<dt>Client</dt><dd>{safe_client} ({safe_client_id})</dd>"
        f"<dt>Resource</dt><dd>{safe_resource}</dd>"
        f"<dt>Redirect host</dt><dd>{safe_redirect_host}</dd>"
        f"<dt>Scopes</dt><dd>{safe_scopes}</dd>"
        "</dl>"
        "<form method=\"post\" action=\"/oauth/consent\">"
        f"<input type=\"hidden\" name=\"txn\" value=\"{safe_txn}\">"
        "<label for=\"approval_code\"><strong>Approval Code</strong></label>"
        "<input id=\"approval_code\" name=\"approval_code\" type=\"text\" "
        "autocomplete=\"off\" placeholder=\"XXXX-XXXX\">"
        "<div class=\"actions\">"
        "<button class=\"approve\" type=\"submit\" name=\"decision\" value=\"approve\">Approve</button>"
        "<button class=\"deny\" type=\"submit\" name=\"decision\" value=\"deny\">Deny</button>"
        "</div></form></div></body></html>"
    )


def build_consent_routes(provider: LocalOAuthProvider) -> list[Route]:
    async def consent_get(request: Request) -> Response:
        txn_id = request.query_params.get("txn", "")
        txn = provider.get_pending_consent(txn_id)
        if txn is None:
            return HTMLResponse(
                _render_error_page(
                    "Authorization Expired",
                    "This authorization request is unknown or has expired. Restart the connection from Gemini.",
                ),
                status_code=400,
                headers=_CONSENT_SECURITY_HEADERS,
            )
        return HTMLResponse(_render_consent_form(txn), status_code=200, headers=_CONSENT_SECURITY_HEADERS)

    async def consent_post(request: Request) -> Response:
        form = await request.form()
        txn_id = str(form.get("txn") or "")
        decision = str(form.get("decision") or "").strip().lower()
        code_input = str(form.get("approval_code") or "")

        if decision == "deny":
            redirect_url = provider.deny_consent(txn_id)
            if redirect_url is None:
                return HTMLResponse(
                    _render_error_page(
                        "Authorization Expired",
                        "This authorization request is unknown or has expired.",
                    ),
                    status_code=400,
                    headers=_CONSENT_SECURITY_HEADERS,
                )
            return RedirectResponse(
                url=redirect_url,
                status_code=303,
                headers={"Cache-Control": "no-store"},
            )

        if decision == "approve":
            result = provider.approve_consent(txn_id, code_input)
            if isinstance(result, ConsentApproved):
                return RedirectResponse(
                    url=result.redirect_url,
                    status_code=303,
                    headers={"Cache-Control": "no-store"},
                )
            if isinstance(result, ConsentInvalidCode):
                remaining = result.txn.max_attempts - result.txn.attempts
                return HTMLResponse(
                    _render_consent_form(
                        result.txn,
                        error_message=f"Invalid approval code. {remaining} attempt(s) remaining.",
                    ),
                    status_code=403,
                    headers=_CONSENT_SECURITY_HEADERS,
                )
            if isinstance(result, ConsentLocked):
                return HTMLResponse(
                    _render_error_page(
                        "Authorization Cancelled",
                        "Too many invalid approval code attempts. Start a new connection from Gemini.",
                    ),
                    status_code=403,
                    headers=_CONSENT_SECURITY_HEADERS,
                )
            return HTMLResponse(
                _render_error_page(
                    "Authorization Expired",
                    "This authorization request is unknown or has expired.",
                ),
                status_code=400,
                headers=_CONSENT_SECURITY_HEADERS,
            )

        return HTMLResponse(
            _render_error_page("Invalid Decision", "Submit either Approve or Deny."),
            status_code=400,
            headers=_CONSENT_SECURITY_HEADERS,
        )

    return [
        Route("/oauth/consent", endpoint=consent_get, methods=["GET"]),
        Route("/oauth/consent", endpoint=consent_post, methods=["POST"]),
    ]


def attach_oauth_extensions(app: Any, provider: LocalOAuthProvider, extra_routes: list[Route]) -> Any:
    app.router.routes.extend(build_consent_routes(provider))
    app.router.routes.extend(extra_routes)
    app.add_middleware(TokenAuthMethodMiddleware)
    return app
