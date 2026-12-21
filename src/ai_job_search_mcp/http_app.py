from __future__ import annotations

import ipaddress
from typing import Any

from mcp.server.auth.handlers.metadata import ProtectedResourceMetadataHandler
from mcp.server.auth.routes import cors_middleware
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.auth import ProtectedResourceMetadata
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .exposure import PublicOrigin
from .models import SecurityError, WorkspaceConfig
from .oauth import LocalOAuthProvider, attach_oauth_extensions
from .server import create_mcp_server

DEFAULT_LOOPBACK_HOSTS: tuple[str, ...] = (
    "127.0.0.1",
    "127.0.0.1:*",
    "localhost",
    "localhost:*",
    "[::1]",
    "[::1]:*",
)


def is_loopback_host(host: str) -> bool:
    cleaned = (host or "").strip().strip("[]").lower()
    if cleaned == "localhost":
        return True
    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


def validate_loopback_host(host: str) -> None:
    if not is_loopback_host(host):
        raise SecurityError(
            f"Refusing to bind non-loopback host {host!r}. "
            "This server binds only to loopback addresses (127.0.0.1, localhost, or ::1)."
        )


def _build_root_protected_resource_route(auth_settings: AuthSettings) -> Route:
    metadata = ProtectedResourceMetadata(
        resource=auth_settings.resource_server_url,
        authorization_servers=[auth_settings.issuer_url],
        scopes_supported=auth_settings.scopes_supported,
    )
    handler = ProtectedResourceMetadataHandler(metadata)
    return Route(
        "/.well-known/oauth-protected-resource",
        endpoint=cors_middleware(handler.handle, ["GET", "OPTIONS"]),
        methods=["GET", "OPTIONS"],
    )


def create_http_app(
    config: WorkspaceConfig,
    *,
    host: str = "127.0.0.1",
    public_origin: PublicOrigin | None = None,
    oauth_provider: LocalOAuthProvider | None = None,
) -> Any:
    validate_loopback_host(host)

    auth_settings: AuthSettings | None = None
    provider: LocalOAuthProvider | None = None
    allowed_hosts: list[str] = list(DEFAULT_LOOPBACK_HOSTS)

    if public_origin is not None:
        provider = oauth_provider if oauth_provider is not None else LocalOAuthProvider(public_origin)
        auth_settings = AuthSettings.model_validate(
            {
                "issuer_url": public_origin.origin,
                "resource_server_url": public_origin.mcp_url,
                "client_registration_options": ClientRegistrationOptions(
                    enabled=True,
                    valid_scopes=None,
                    default_scopes=["mcp:tools"],
                ),
                "revocation_options": RevocationOptions(enabled=True),
                "required_scopes": None,
                "scopes_supported": ["mcp:tools"],
                "validate_token_resource": True,
            }
        )
        allowed_hosts = list(
            dict.fromkeys([*DEFAULT_LOOPBACK_HOSTS, public_origin.hostname, public_origin.host_header])
        )

    mcp = create_mcp_server(config, auth=auth_settings, auth_server_provider=provider)

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
        validate_host=True,
        validate_origin=False,
    )
    app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        transport_security=transport_security,
        host=host,
    )
    if provider is not None and auth_settings is not None:
        return attach_oauth_extensions(
            app,
            provider,
            [_build_root_protected_resource_route(auth_settings)],
        )
    return app
