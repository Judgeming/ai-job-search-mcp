from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import secrets
import sys
from typing import Any
from urllib.parse import parse_qs, urlsplit

from mcp.shared.auth import InvalidRedirectUriError
from pydantic import AnyUrl
import pytest
from starlette.testclient import TestClient

from ai_job_search_mcp.exposure import (
    LocalOnlyMode,
    NamedPublicMode,
    PublicOrigin,
    QuickTunnelMode,
    StdioMode,
    default_state_file,
    resolve_exposure_mode,
)
from ai_job_search_mcp.http_app import create_http_app
from ai_job_search_mcp.models import ToolExecutionError, ValidationError, WorkspaceConfig
from ai_job_search_mcp.oauth import LocalOAuthProvider, PreRegisteredClient
from ai_job_search_mcp.tunnel import start_named_tunnel, start_quick_tunnel

INIT_PAYLOAD = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "pytest-oauth", "version": "1.0"},
    },
}

MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
}


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def _extract_txn(location: str) -> str:
    parsed = urlsplit(location)
    assert parsed.path == "/oauth/consent"
    txns = parse_qs(parsed.query).get("txn")
    assert txns and len(txns) == 1
    return txns[0]


def test_public_origin_parse_and_normalization() -> None:
    origin = PublicOrigin.parse("HTTPS://MCP.Confibay.COM/")
    assert origin.hostname == "mcp.confibay.com"
    assert origin.port is None
    assert origin.host_header == "mcp.confibay.com"
    assert origin.origin == "https://mcp.confibay.com"
    assert origin.mcp_url == "https://mcp.confibay.com/mcp"

    default_port = PublicOrigin.parse("https://mcp.confibay.com:443/")
    assert default_port.port is None
    assert default_port.origin == "https://mcp.confibay.com"

    custom_port = PublicOrigin.parse("https://mcp.confibay.com:8443")
    assert custom_port.port == 8443
    assert custom_port.host_header == "mcp.confibay.com:8443"
    assert custom_port.origin == "https://mcp.confibay.com:8443"
    assert custom_port.mcp_url == "https://mcp.confibay.com:8443/mcp"

    invalid_urls = [
        "",
        "http://mcp.confibay.com",
        "https://mcp.confibay.com/mcp",
        "https://mcp.confibay.com?foo=bar",
        "https://mcp.confibay.com#frag",
        "https://user:pass@mcp.confibay.com",
        "https://localhost",
        "https://sub.localhost",
        "https://127.0.0.1",
        "https://[::1]",
        "https://0.0.0.0",
        "https://mcp.confibay.com:notaport",
    ]
    for bad in invalid_urls:
        with pytest.raises(ValidationError):
            PublicOrigin.parse(bad)


def test_resolve_exposure_mode_defaults_and_conflicts(tmp_path: Path) -> None:
    assert resolve_exposure_mode(env={}) == QuickTunnelMode()
    assert resolve_exposure_mode(stdio=True, env={}) == StdioMode()
    assert resolve_exposure_mode(env={"AI_JOB_SEARCH_STDIO": "true"}) == StdioMode()
    assert resolve_exposure_mode(local_only=True, env={}) == LocalOnlyMode()
    assert resolve_exposure_mode(env={"AI_JOB_SEARCH_LOCAL_ONLY": "true"}) == LocalOnlyMode()

    named = resolve_exposure_mode(
        public_url="https://mcp.confibay.com",
        tunnel_name="my-tunnel",
        state_dir=tmp_path,
        env={},
    )
    assert isinstance(named, NamedPublicMode)
    assert named.public_origin.origin == "https://mcp.confibay.com"
    assert named.tunnel_name == "my-tunnel"
    assert named.uses_managed_tunnel is True
    assert named.state_file == tmp_path / "oauth_mcp.confibay.com.json"

    with_env_token = resolve_exposure_mode(
        public_url="https://mcp.confibay.com",
        tunnel_token_env="CF_TOKEN",
        env={"CF_TOKEN": "secret-token", "AI_JOB_SEARCH_STATE_DIR": str(tmp_path)},
    )
    assert isinstance(with_env_token, NamedPublicMode)
    assert with_env_token.tunnel_token == "secret-token"
    assert with_env_token.state_file == tmp_path / "oauth_mcp.confibay.com.json"

    with pytest.raises(ValidationError):
        resolve_exposure_mode(stdio=True, local_only=True, env={})
    with pytest.raises(ValidationError):
        resolve_exposure_mode(stdio=True, public_url="https://mcp.confibay.com", env={})
    with pytest.raises(ValidationError):
        resolve_exposure_mode(stdio=True, tunnel_name="t1", env={})
    with pytest.raises(ValidationError):
        resolve_exposure_mode(stdio=True, tunnel_token_env="CF_TOKEN", env={"CF_TOKEN": "x"})
    with pytest.raises(ValidationError):
        resolve_exposure_mode(stdio=True, tunnel_token_file=tmp_path / "tok", env={})
    with pytest.raises(ValidationError):
        resolve_exposure_mode(local_only=True, public_url="https://mcp.confibay.com", env={})
    with pytest.raises(ValidationError):
        resolve_exposure_mode(local_only=True, tunnel_name="t1", env={})
    with pytest.raises(ValidationError):
        resolve_exposure_mode(local_only=True, tunnel_token_env="CF_TOKEN", env={"CF_TOKEN": "x"})
    with pytest.raises(ValidationError):
        resolve_exposure_mode(local_only=True, tunnel_token_file=tmp_path / "tok", env={})
    with pytest.raises(ValidationError):
        resolve_exposure_mode(tunnel_name="t1", env={})
    with pytest.raises(ValidationError):
        resolve_exposure_mode(tunnel_token_env="CF_TOKEN", env={"CF_TOKEN": "x"})
    with pytest.raises(ValidationError):
        resolve_exposure_mode(tunnel_token_file=tmp_path / "tok", env={})
    with pytest.raises(ValidationError):
        resolve_exposure_mode(
            public_url="https://mcp.confibay.com",
            tunnel_name="t1",
            tunnel_token_file=tmp_path / "tok",
            env={},
        )
    with pytest.raises(ValidationError):
        resolve_exposure_mode(
            public_url="https://mcp.confibay.com",
            tunnel_token_env="MISSING_TOKEN",
            env={},
        )

    origin = PublicOrigin.parse("https://mcp.confibay.com")
    state_path = default_state_file(origin, env={"AI_JOB_SEARCH_STATE_DIR": str(tmp_path)})
    assert state_path == tmp_path / "oauth_mcp.confibay.com.json"


def test_pre_registered_client_redirect_uri_allowlist() -> None:
    client = PreRegisteredClient(
        client_id="cid",
        client_secret="csec",
        token_endpoint_auth_method="client_secret_post",
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        extra_allowed_redirect_uris=("https://custom.example.com/callback",),
    )

    for allowed in (
        "https://vertexaisearch.cloud.google.com/oauth-redirect",
        "https://oauth-redirect.googleusercontent.com/r/abc123",
        "https://gemini.google.com/oauth/cb",
        "https://custom.example.com/callback",
    ):
        assert str(client.validate_redirect_uri(AnyUrl(allowed))) == allowed

    for rejected in (
        "https://evil.example.com/cb",
        "http://vertexaisearch.cloud.google.com/oauth-redirect",
        "https://oauth-redirect.googleusercontent.com/other",
        "https://gemini.google.com.evil.com/cb",
    ):
        with pytest.raises(InvalidRedirectUriError):
            client.validate_redirect_uri(AnyUrl(rejected))

    with pytest.raises(InvalidRedirectUriError):
        client.validate_redirect_uri(None)


def test_oauth_discovery_unauthenticated_401_and_dns_rebinding(
    workspace_config: WorkspaceConfig,
) -> None:
    origin = PublicOrigin.parse("https://mcp.confibay.com")
    provider = LocalOAuthProvider(origin)
    app = create_http_app(workspace_config, host="127.0.0.1", public_origin=origin, oauth_provider=provider)

    with TestClient(app, base_url=origin.origin) as client:
        unauth = client.post("/mcp", json=INIT_PAYLOAD, headers=MCP_HEADERS)
        assert unauth.status_code == 401
        www_auth = unauth.headers.get("www-authenticate", "")
        assert "Bearer" in www_auth
        assert "resource_metadata=" in www_auth
        assert "https://mcp.confibay.com/.well-known/oauth-protected-resource/mcp" in www_auth

        prm_sub = client.get("/.well-known/oauth-protected-resource/mcp")
        assert prm_sub.status_code == 200
        prm_sub_data = prm_sub.json()
        assert prm_sub_data["resource"] == "https://mcp.confibay.com/mcp"
        assert prm_sub_data["authorization_servers"] == ["https://mcp.confibay.com"]

        prm_root = client.get("/.well-known/oauth-protected-resource")
        assert prm_root.status_code == 200
        assert prm_root.json() == prm_sub_data

        prm_opt = client.options(
            "/.well-known/oauth-protected-resource",
            headers={
                "Origin": "https://gemini.google.com",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert prm_opt.status_code == 200
        assert prm_opt.headers.get("access-control-allow-origin") == "*"

        as_meta = client.get("/.well-known/oauth-authorization-server")
        assert as_meta.status_code == 200
        as_data = as_meta.json()
        assert as_data["issuer"] == "https://mcp.confibay.com"
        assert as_data["authorization_endpoint"] == "https://mcp.confibay.com/authorize"
        assert as_data["token_endpoint"] == "https://mcp.confibay.com/token"
        assert as_data["registration_endpoint"] == "https://mcp.confibay.com/register"
        assert as_data["revocation_endpoint"] == "https://mcp.confibay.com/revoke"

        health = client.get("/healthz")
        assert health.status_code == 200
        assert health.json() == {"status": "ok"}

        verifier, challenge = _pkce_pair()
        redirect_uri = "https://vertexaisearch.cloud.google.com/oauth-redirect"
        auth_resp = client.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": provider.client_id,
                "redirect_uri": redirect_uri,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "s1",
            },
            follow_redirects=False,
        )
        txn = _extract_txn(auth_resp.headers["location"])
        approve = client.post(
            "/oauth/consent",
            data={"txn": txn, "decision": "approve", "approval_code": provider.approval_code},
            follow_redirects=False,
        )
        assert approve.status_code == 303
        code = parse_qs(urlsplit(approve.headers["location"]).query)["code"][0]
        tok = client.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": provider.client_id,
                "client_secret": provider.client_secret,
                "code_verifier": verifier,
            },
        )
        assert tok.status_code == 200
        access_token = tok.json()["access_token"]

        blocked_host = client.post(
            "/mcp",
            json=INIT_PAYLOAD,
            headers={
                **MCP_HEADERS,
                "Authorization": f"Bearer {access_token}",
                "Host": "evil.example.com",
            },
        )
        assert blocked_host.status_code == 421


def test_oauth_consent_gate_errors_deny_and_lockout(
    workspace_config: WorkspaceConfig,
) -> None:
    origin = PublicOrigin.parse("https://mcp.confibay.com")
    provider = LocalOAuthProvider(origin)
    app = create_http_app(workspace_config, host="127.0.0.1", public_origin=origin, oauth_provider=provider)
    redirect_uri = "https://oauth-redirect.googleusercontent.com/r/project-1"

    with TestClient(app, base_url=origin.origin) as client:
        assert client.get("/oauth/consent", params={"txn": "unknown"}).status_code == 400

        _, challenge = _pkce_pair()
        bad_resource = client.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": provider.client_id,
                "redirect_uri": redirect_uri,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "resource": "https://other.example.com/mcp",
                "state": "st-bad",
            },
            follow_redirects=False,
        )
        assert bad_resource.status_code == 302
        bad_q = parse_qs(urlsplit(bad_resource.headers["location"]).query)
        assert bad_q["error"] == ["invalid_target"]
        assert bad_q["state"] == ["st-bad"]

        auth_deny = client.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": provider.client_id,
                "redirect_uri": redirect_uri,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "st-deny",
            },
            follow_redirects=False,
        )
        txn_deny = _extract_txn(auth_deny.headers["location"])
        consent_page = client.get("/oauth/consent", params={"txn": txn_deny})
        assert consent_page.status_code == 200
        assert consent_page.headers.get("cache-control") == "no-store"
        assert consent_page.headers.get("x-frame-options") == "DENY"
        csp = consent_page.headers.get("content-security-policy", "")
        assert "default-src 'none'" in csp
        assert "frame-ancestors 'none'" in csp
        assert "form-action" not in csp

        denied = client.post(
            "/oauth/consent",
            data={"txn": txn_deny, "decision": "deny"},
            follow_redirects=False,
        )
        assert denied.status_code == 303
        assert denied.headers.get("cache-control") == "no-store"
        denied_q = parse_qs(urlsplit(denied.headers["location"]).query)
        assert denied_q["error"] == ["access_denied"]
        assert denied_q["state"] == ["st-deny"]

        auth_lock = client.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": provider.client_id,
                "redirect_uri": redirect_uri,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "st-lock",
            },
            follow_redirects=False,
        )
        txn_lock = _extract_txn(auth_lock.headers["location"])
        for attempt in range(5):
            wrong = client.post(
                "/oauth/consent",
                data={"txn": txn_lock, "decision": "approve", "approval_code": "0000-0000"},
                follow_redirects=False,
            )
            assert wrong.status_code == 403
            if attempt < 4:
                assert "Invalid approval code" in wrong.text
            else:
                assert "Too many invalid approval code attempts" in wrong.text

        after_lock = client.post(
            "/oauth/consent",
            data={"txn": txn_lock, "decision": "approve", "approval_code": provider.approval_code},
            follow_redirects=False,
        )
        assert after_lock.status_code == 400


@pytest.mark.parametrize("auth_method", ["dcr", "dcr_public", "pre_post", "pre_basic"])
def test_oauth_full_pkce_flow_refresh_and_mcp_initialize(
    workspace_config: WorkspaceConfig,
    auth_method: str,
) -> None:
    origin = PublicOrigin.parse("https://mcp.confibay.com")
    provider = LocalOAuthProvider(origin)
    app = create_http_app(workspace_config, host="127.0.0.1", public_origin=origin, oauth_provider=provider)

    with TestClient(app, base_url=origin.origin) as client:
        client_secret: str | None
        if auth_method == "dcr":
            redirect_uri = "https://oauth-redirect.googleusercontent.com/r/dcr-client"
            reg = client.post(
                "/register",
                json={
                    "client_name": "Gemini DCR",
                    "redirect_uris": [redirect_uri],
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                    "token_endpoint_auth_method": "client_secret_post",
                },
            )
            assert reg.status_code == 201
            reg_data = reg.json()
            client_id = reg_data["client_id"]
            client_secret = reg_data["client_secret"]
        elif auth_method == "dcr_public":
            redirect_uri = "http://localhost:54321/callback"
            reg = client.post(
                "/register",
                json={
                    "client_name": "supergateway",
                    "redirect_uris": [redirect_uri],
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                    "token_endpoint_auth_method": "none",
                },
            )
            assert reg.status_code == 201
            reg_data = reg.json()
            client_id = reg_data["client_id"]
            client_secret = None
        else:
            redirect_uri = "https://vertexaisearch.cloud.google.com/oauth-redirect"
            client_id = provider.client_id
            client_secret = provider.client_secret

        verifier, challenge = _pkce_pair()
        auth_resp = client.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "resource": origin.mcp_url,
                "state": "state-xyz",
            },
            follow_redirects=False,
        )
        assert auth_resp.status_code == 302
        txn = _extract_txn(auth_resp.headers["location"])

        relaxed_code = provider.approval_code.lower().replace("-", " ")
        approved = client.post(
            "/oauth/consent",
            data={"txn": txn, "decision": "approve", "approval_code": relaxed_code},
            follow_redirects=False,
        )
        assert approved.status_code == 303
        assert approved.headers.get("cache-control") == "no-store"
        approved_q = parse_qs(urlsplit(approved.headers["location"]).query)
        assert approved_q["state"] == ["state-xyz"]
        auth_code = approved_q["code"][0]

        token_headers: dict[str, str] = {}
        token_data: dict[str, str] = {
            "grant_type": "authorization_code",
            "code": auth_code,
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
        }
        if auth_method == "pre_basic":
            encoded = base64.b64encode(f"{client_id}:{client_secret}".encode("utf-8")).decode("ascii")
            token_headers["Authorization"] = f"Basic {encoded}"
        else:
            token_data["client_id"] = client_id
            if client_secret is not None:
                token_data["client_secret"] = client_secret

        token_resp = client.post("/token", data=token_data, headers=token_headers)
        assert token_resp.status_code == 200
        tokens = token_resp.json()
        access_token = tokens["access_token"]
        refresh_token = tokens["refresh_token"]
        assert tokens["token_type"].lower() == "bearer"

        replay = client.post("/token", data=token_data, headers=token_headers)
        assert replay.status_code == 400
        assert replay.json()["error"] == "invalid_grant"

        mcp_ok = client.post(
            "/mcp",
            json=INIT_PAYLOAD,
            headers={**MCP_HEADERS, "Authorization": f"Bearer {access_token}"},
        )
        assert mcp_ok.status_code == 200
        assert "ai-job-search-mcp" in mcp_ok.text

        refresh_data: dict[str, str] = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        }
        if auth_method != "pre_basic":
            refresh_data["client_id"] = client_id
            if client_secret is not None:
                refresh_data["client_secret"] = client_secret

        refreshed = client.post("/token", data=refresh_data, headers=token_headers)
        assert refreshed.status_code == 200
        new_tokens = refreshed.json()
        assert new_tokens["access_token"] != access_token
        assert new_tokens["refresh_token"] != refresh_token

        old_refresh_again = client.post("/token", data=refresh_data, headers=token_headers)
        assert old_refresh_again.status_code == 400
        assert old_refresh_again.json()["error"] == "invalid_grant"

        mcp_refreshed = client.post(
            "/mcp",
            json=INIT_PAYLOAD,
            headers={**MCP_HEADERS, "Authorization": f"Bearer {new_tokens['access_token']}"},
        )
        assert mcp_refreshed.status_code == 200

        revoke_data: dict[str, str] = {"token": new_tokens["access_token"]}
        if auth_method != "pre_basic":
            revoke_data["client_id"] = client_id
            if client_secret is not None:
                revoke_data["client_secret"] = client_secret
        revoked = client.post("/revoke", data=revoke_data, headers=token_headers)
        assert revoked.status_code == 200

        mcp_after_revoke = client.post(
            "/mcp",
            json=INIT_PAYLOAD,
            headers={**MCP_HEADERS, "Authorization": f"Bearer {new_tokens['access_token']}"},
        )
        assert mcp_after_revoke.status_code == 401


def test_oauth_state_persistence_across_restarts(
    workspace_config: WorkspaceConfig,
    tmp_path: Path,
) -> None:
    origin = PublicOrigin.parse("https://mcp.confibay.com")
    state_file = tmp_path / "oauth_state.json"

    provider1 = LocalOAuthProvider(origin, state_file=state_file)
    app1 = create_http_app(workspace_config, host="127.0.0.1", public_origin=origin, oauth_provider=provider1)
    redirect_uri = "https://vertexaisearch.cloud.google.com/oauth-redirect"

    with TestClient(app1, base_url=origin.origin) as client1:
        verifier, challenge = _pkce_pair()
        auth_resp = client1.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": provider1.client_id,
                "redirect_uri": redirect_uri,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )
        txn = _extract_txn(auth_resp.headers["location"])
        approved = client1.post(
            "/oauth/consent",
            data={"txn": txn, "decision": "approve", "approval_code": provider1.approval_code},
            follow_redirects=False,
        )
        assert approved.status_code == 303
        code = parse_qs(urlsplit(approved.headers["location"]).query)["code"][0]
        tok = client1.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": provider1.client_id,
                "client_secret": provider1.client_secret,
                "code_verifier": verifier,
            },
        )
        assert tok.status_code == 200
        tokens = tok.json()

    assert state_file.is_file()

    provider2 = LocalOAuthProvider(origin, state_file=state_file)
    assert provider2.client_id == provider1.client_id
    assert provider2.client_secret == provider1.client_secret
    app2 = create_http_app(workspace_config, host="127.0.0.1", public_origin=origin, oauth_provider=provider2)

    with TestClient(app2, base_url=origin.origin) as client2:
        mcp_ok = client2.post(
            "/mcp",
            json=INIT_PAYLOAD,
            headers={**MCP_HEADERS, "Authorization": f"Bearer {tokens['access_token']}"},
        )
        assert mcp_ok.status_code == 200

        refreshed = client2.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
                "client_id": provider2.client_id,
                "client_secret": provider2.client_secret,
            },
        )
        assert refreshed.status_code == 200


def test_oauth_accepts_arbitrary_client_scopes_and_rejects_corrupt_state_file(
    workspace_config: WorkspaceConfig,
    tmp_path: Path,
) -> None:
    origin = PublicOrigin.parse("https://mcp.confibay.com")
    bad_file = tmp_path / "broken.json"
    bad_file.write_text("{not-json", encoding="utf-8")
    with pytest.raises(ValidationError):
        LocalOAuthProvider(origin, state_file=bad_file)

    bad_root = tmp_path / "list.json"
    bad_root.write_text("[]", encoding="utf-8")
    with pytest.raises(ValidationError):
        LocalOAuthProvider(origin, state_file=bad_root)

    provider = LocalOAuthProvider(origin)
    app = create_http_app(workspace_config, host="127.0.0.1", public_origin=origin, oauth_provider=provider)
    redirect_uri = "https://vertexaisearch.cloud.google.com/oauth-redirect"

    with TestClient(app, base_url=origin.origin) as client:
        reg = client.post(
            "/register",
            json={
                "client_name": "Gemini Custom Scope",
                "redirect_uris": [redirect_uri],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "scope": "openid mcp:read",
            },
        )
        assert reg.status_code == 201

        _, challenge = _pkce_pair()
        auth_resp = client.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": provider.client_id,
                "redirect_uri": redirect_uri,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "scope": "openid mcp:read",
            },
            follow_redirects=False,
        )
        assert auth_resp.status_code == 302
        assert "/oauth/consent?txn=" in auth_resp.headers["location"]
        txn = _extract_txn(auth_resp.headers["location"])
        non_ascii = client.post(
            "/oauth/consent",
            data={"txn": txn, "decision": "approve", "approval_code": "无效代码-🚀"},
            follow_redirects=False,
        )
        assert non_ascii.status_code == 403


def test_oauth_dcr_redirect_uri_allowlist(workspace_config: WorkspaceConfig) -> None:
    origin = PublicOrigin.parse("https://mcp.confibay.com")
    extra_uri = "https://custom.example.com/oauth/callback"
    provider = LocalOAuthProvider(origin, allowed_redirect_uris=[extra_uri])
    app = create_http_app(workspace_config, host="127.0.0.1", public_origin=origin, oauth_provider=provider)

    rejected_uris = (
        "https://evil.example.com/cb",
        "http://192.168.1.5/cb",
        "https://gemini.google.com.evil.com/cb",
        "http://localhost@evil.example/cb",
        "http://vertexaisearch.cloud.google.com/oauth-redirect",
        "https://oauth-redirect.googleusercontent.com/other",
    )
    accepted_uris = (
        "https://vertexaisearch.cloud.google.com/oauth-redirect",
        "https://oauth-redirect.googleusercontent.com/r/dcr-test",
        "https://gemini.google.com/oauth/cb",
        "http://127.0.0.1:9999/cb",
        "http://[::1]:8080/cb",
        "http://localhost:54321/callback",
        extra_uri,
    )

    with TestClient(app, base_url=origin.origin) as client:
        for bad_uri in rejected_uris:
            resp = client.post(
                "/register",
                json={
                    "client_name": "Evil Client",
                    "redirect_uris": [bad_uri],
                    "grant_types": ["authorization_code"],
                    "response_types": ["code"],
                },
            )
            assert resp.status_code == 400, f"expected 400 for {bad_uri}, got {resp.status_code}"
            assert resp.json()["error"] == "invalid_redirect_uri"

        mixed = client.post(
            "/register",
            json={
                "client_name": "Mixed Client",
                "redirect_uris": ["http://localhost:54321/callback", "https://evil.example.com/cb"],
                "grant_types": ["authorization_code"],
                "response_types": ["code"],
            },
        )
        assert mixed.status_code == 400
        assert mixed.json()["error"] == "invalid_redirect_uri"

        for good_uri in accepted_uris:
            resp = client.post(
                "/register",
                json={
                    "client_name": "Allowed Client",
                    "redirect_uris": [good_uri],
                    "grant_types": ["authorization_code"],
                    "response_types": ["code"],
                },
            )
            assert resp.status_code == 201, f"expected 201 for {good_uri}, got {resp.status_code}: {resp.text}"


def test_oauth_dcr_sanitizes_client_name_and_prints_redirect_host(
    workspace_config: WorkspaceConfig,
    capsys: pytest.CaptureFixture[str],
) -> None:
    origin = PublicOrigin.parse("https://mcp.confibay.com")
    provider = LocalOAuthProvider(origin)
    app = create_http_app(workspace_config, host="127.0.0.1", public_origin=origin, oauth_provider=provider)

    dirty_name = "Gemini\x1b[31m\x1b]0;spoof\x07\r\n\x00FAKE CODE: 0000\u202e"
    redirect_uri = "http://127.0.0.1:9999/cb"

    with TestClient(app, base_url=origin.origin) as client:
        reg = client.post(
            "/register",
            json={
                "client_name": dirty_name,
                "redirect_uris": [redirect_uri],
                "grant_types": ["authorization_code"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
            },
        )
        assert reg.status_code == 201
        reg_data = reg.json()
        safe_name = reg_data["client_name"]
        for forbidden in ("\x1b", "\r", "\n", "\x00", "\u202e", "\x07", "[31m", "spoof"):
            assert forbidden not in safe_name
        assert safe_name.startswith("Gemini")

        capsys.readouterr()
        _, challenge = _pkce_pair()
        auth_resp = client.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": reg_data["client_id"],
                "redirect_uri": redirect_uri,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )
        assert auth_resp.status_code == 302
        stdout = capsys.readouterr().out
        assert safe_name in stdout
        assert "(redirect: 127.0.0.1:9999)" in stdout
        assert provider.approval_code in stdout
        for forbidden in ("\x1b", "\r", "\x00", "\u202e", "\x07", "[31m", "spoof"):
            assert forbidden not in stdout
        approval_lines = [line for line in stdout.splitlines() if "OAuth approval requested" in line]
        assert len(approval_lines) == 1
        assert provider.approval_code in approval_lines[0]

        txn = _extract_txn(auth_resp.headers["location"])
        consent_page = client.get("/oauth/consent", params={"txn": txn})
        assert consent_page.status_code == 200
        assert safe_name in consent_page.text
        for forbidden in ("\x1b", "\x00", "\u202e", "\x07", "[31m", "spoof"):
            assert forbidden not in consent_page.text


def test_oauth_dcr_enforces_registration_cap(workspace_config: WorkspaceConfig) -> None:
    origin = PublicOrigin.parse("https://mcp.confibay.com")
    provider = LocalOAuthProvider(origin, max_registered_clients=2)
    app = create_http_app(workspace_config, host="127.0.0.1", public_origin=origin, oauth_provider=provider)

    payload = {
        "client_name": "Loopback Client",
        "redirect_uris": ["http://127.0.0.1:9999/cb"],
        "grant_types": ["authorization_code"],
        "response_types": ["code"],
    }

    with TestClient(app, base_url=origin.origin) as client:
        assert client.post("/register", json=payload).status_code == 201
        assert client.post("/register", json=payload).status_code == 201
        third = client.post("/register", json=payload)
        assert third.status_code == 400
        assert third.json()["error"] == "invalid_client_metadata"


def _install_fake_cloudflared(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    script_body: str,
) -> Path:
    py_script = tmp_path / "fake_cf.py"
    py_script.write_text(script_body, encoding="utf-8")
    fake_bin = tmp_path / "cloudflared.exe"
    fake_bin.write_text("", encoding="utf-8")

    import subprocess
    from ai_job_search_mcp import tunnel as tunnel_mod

    real_popen = subprocess.Popen

    def _patched_popen(cmd: list[str], *args: Any, **kwargs: Any) -> Any:
        if cmd and Path(cmd[0]).resolve() == fake_bin.resolve():
            cmd = [sys.executable, str(py_script), *cmd[1:]]
        return real_popen(cmd, *args, **kwargs)

    monkeypatch.setattr(tunnel_mod.subprocess, "Popen", _patched_popen)
    return fake_bin


def test_quick_tunnel_parses_url_and_stops_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dump_file = tmp_path / "quick_argv.json"
    fake_cf = _install_fake_cloudflared(
        tmp_path,
        monkeypatch,
        (
            "import json, pathlib, sys, time\n"
            f"pathlib.Path({str(dump_file)!r}).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
            "sys.stderr.write('INF Requesting new quick Tunnel...\\n')\n"
            "sys.stderr.write('INF |  https://demo-job-123.trycloudflare.com  |\\n')\n"
            "sys.stderr.flush()\n"
            "time.sleep(30)\n"
        ),
    )

    with start_quick_tunnel("http://127.0.0.1:8765", cloudflared_bin=str(fake_cf), timeout=5.0) as tunnel:
        assert tunnel.public_origin.origin == "https://demo-job-123.trycloudflare.com"
        assert tunnel.public_origin.mcp_url == "https://demo-job-123.trycloudflare.com/mcp"
        assert tunnel.process.poll() is None

    assert tunnel.process.poll() is not None
    assert json.loads(dump_file.read_text(encoding="utf-8")) == [
        "tunnel",
        "--config",
        os.devnull,
        "--no-autoupdate",
        "--url",
        "http://127.0.0.1:8765",
    ]


def test_quick_tunnel_early_exit_and_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    early_cf = _install_fake_cloudflared(
        tmp_path,
        monkeypatch,
        "import sys\nsys.stderr.write('ERR network unreachable\\n')\nsys.exit(2)\n",
    )
    with pytest.raises(ToolExecutionError, match="network unreachable"):
        start_quick_tunnel("http://127.0.0.1:8765", cloudflared_bin=str(early_cf), timeout=5.0)

    api_error_cf = _install_fake_cloudflared(
        tmp_path,
        monkeypatch,
        (
            "import sys\n"
            "sys.stderr.write('failed to request quick Tunnel: "
            'Post "https://api.trycloudflare.com/tunnel": dial tcp: no such host\\n\')\n'
            "sys.exit(1)\n"
        ),
    )
    with pytest.raises(ToolExecutionError, match=r"api\.trycloudflare\.com.*no such host"):
        start_quick_tunnel("http://127.0.0.1:8765", cloudflared_bin=str(api_error_cf), timeout=5.0)

    slow_cf = _install_fake_cloudflared(
        tmp_path,
        monkeypatch,
        "import sys, time\nsys.stderr.write('INF still starting\\n')\nsys.stderr.flush()\ntime.sleep(30)\n",
    )
    with pytest.raises(ToolExecutionError, match="Timed out"):
        start_quick_tunnel("http://127.0.0.1:8765", cloudflared_bin=str(slow_cf), timeout=0.3)


def test_named_tunnel_passes_token_via_env_not_argv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dump_file = tmp_path / "captured.txt"
    fake_cf = _install_fake_cloudflared(
        tmp_path,
        monkeypatch,
        (
            "import json, os, pathlib, sys, time\n"
            f"pathlib.Path({str(dump_file)!r}).write_text("
            "json.dumps({'argv': sys.argv[1:], 'env_token': os.environ.get('TUNNEL_TOKEN')}), encoding='utf-8')\n"
            "sys.stderr.write('INF Registered tunnel connection connIndex=0\\n')\n"
            "sys.stderr.flush()\n"
            "time.sleep(30)\n"
        ),
    )
    origin = PublicOrigin.parse("https://mcp.confibay.com")
    secret_token = "super-secret-cf-token"

    with start_named_tunnel(
        "http://127.0.0.1:8765",
        origin,
        tunnel_token=secret_token,
        cloudflared_bin=str(fake_cf),
        ready_grace_seconds=5.0,
    ) as tunnel:
        assert tunnel.public_origin == origin

    captured: dict[str, Any] = json.loads(dump_file.read_text(encoding="utf-8"))
    assert captured["env_token"] == secret_token
    assert secret_token not in captured["argv"]
    assert captured["argv"] == ["tunnel", "--config", os.devnull, "--no-autoupdate", "run"]

    token_file = tmp_path / "cf.token"
    token_file.write_text("file-token", encoding="utf-8")
    with start_named_tunnel(
        "http://127.0.0.1:8765",
        origin,
        tunnel_token_file=token_file,
        cloudflared_bin=str(fake_cf),
        ready_grace_seconds=5.0,
    ) as tunnel:
        assert tunnel.public_origin == origin

    captured_file: dict[str, Any] = json.loads(dump_file.read_text(encoding="utf-8"))
    assert captured_file["argv"] == [
        "tunnel",
        "--config",
        os.devnull,
        "--no-autoupdate",
        "run",
        "--token-file",
        str(token_file),
    ]

    with start_named_tunnel(
        "http://127.0.0.1:8765",
        origin,
        tunnel_name="my-tunnel",
        cloudflared_bin=str(fake_cf),
        ready_grace_seconds=5.0,
    ) as tunnel:
        assert tunnel.public_origin == origin

    captured_name: dict[str, Any] = json.loads(dump_file.read_text(encoding="utf-8"))
    assert captured_name["argv"] == [
        "tunnel",
        "--config",
        os.devnull,
        "--no-autoupdate",
        "run",
        "--url",
        "http://127.0.0.1:8765",
        "my-tunnel",
    ]

    early_named = _install_fake_cloudflared(
        tmp_path,
        monkeypatch,
        "import sys\nsys.stderr.write('ERR bad tunnel credentials\\n')\nsys.exit(1)\n",
    )
    with pytest.raises(ToolExecutionError, match="bad tunnel credentials"):
        start_named_tunnel(
            "http://127.0.0.1:8765",
            origin,
            tunnel_name="my-tunnel",
            cloudflared_bin=str(early_named),
            ready_grace_seconds=5.0,
        )

    quiet_named = _install_fake_cloudflared(
        tmp_path,
        monkeypatch,
        "import sys, time\nsys.stderr.write('INF starting...\\n')\nsys.stderr.flush()\ntime.sleep(30)\n",
    )
    with start_named_tunnel(
        "http://127.0.0.1:8765",
        origin,
        tunnel_name="my-tunnel",
        cloudflared_bin=str(quiet_named),
        ready_grace_seconds=0.3,
    ) as tunnel:
        assert tunnel.process.poll() is None
    assert tunnel.process.poll() is not None
