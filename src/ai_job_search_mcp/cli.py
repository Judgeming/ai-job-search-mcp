from __future__ import annotations

import argparse
import importlib.util
import os
import shutil
import subprocess
import sys

import uvicorn

from .config import build_workspace_config
from .exposure import LocalOnlyMode, NamedPublicMode, QuickTunnelMode, StdioMode, resolve_exposure_mode
from .http_app import create_http_app, validate_loopback_host
from .models import SecurityError, ToolExecutionError, ValidationError
from .oauth import LocalOAuthProvider
from .server import create_mcp_server
from .tunnel import find_cloudflared, start_named_tunnel, start_quick_tunnel


def _check_poppler_bbox() -> tuple[bool, str]:
    candidates: list[str] = []
    seen: set[str] = set()
    for entry in os.get_exec_path():
        cand = shutil.which("pdftotext", path=entry)
        if cand and cand not in seen:
            seen.add(cand)
            candidates.append(cand)
    if not candidates:
        return False, "not found (layout checks will report skipped)"
    for cand in candidates:
        try:
            proc = subprocess.run(
                [cand, "-h"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
            )
            if "-bbox" in ((proc.stdout or "") + (proc.stderr or "")):
                return True, f"ok ({cand})"
        except (OSError, subprocess.SubprocessError):
            continue
    return False, f"found {candidates[0]}, missing -bbox flag (layout checks will report skipped)"


def check_dependencies(
    *,
    cloudflared_required: bool = True,
    cloudflared_bin: str | None = None,
) -> list[tuple[str, bool, bool, str]]:
    items: list[tuple[str, bool, bool, str]] = [("python", True, True, sys.executable)]
    for pkg in ("mcp", "pypdf", "pypdfium2", "PIL", "yaml", "starlette", "uvicorn"):
        ok = importlib.util.find_spec(pkg) is not None
        items.append((f"python:{pkg}", True, ok, "installed" if ok else "missing"))
    for binary in ("bun", "lualatex", "xelatex"):
        found = shutil.which(binary)
        items.append((binary, True, found is not None, found or "not found"))
    try:
        cf_path = find_cloudflared(cloudflared_bin)
        items.append(("cloudflared", cloudflared_required, True, str(cf_path)))
    except ToolExecutionError as exc:
        items.append(("cloudflared", cloudflared_required, False, str(exc)))
    poppler_ok, poppler_detail = _check_poppler_bbox()
    items.append(("pdftotext (-bbox)", False, poppler_ok, poppler_detail))
    return items


def _format_base_url(host: str, port: int) -> str:
    cleaned = host.strip().strip("[]")
    display_host = f"[{cleaned}]" if ":" in cleaned else cleaned
    return f"http://{display_host}:{port}"


def _print_authenticated_summary(
    *,
    workspace_root: object,
    mode_label: str,
    mcp_url: str,
    provider: LocalOAuthProvider,
    local_health_url: str,
    state_file: object | None = None,
) -> None:
    print(f"Target workspace:               {workspace_root}")
    print(f"Exposure mode:                  {mode_label}")
    print(f"Gemini Web MCP URL:             {mcp_url}")
    print(f"OAuth Approval Code:            {provider.approval_code}")
    print(f"OAuth Client ID (optional):     {provider.client_id}")
    print(f"OAuth Client Secret (optional): {provider.client_secret}")
    if state_file is not None:
        print(f"OAuth State File:               {state_file}")
    print(f"Local health check:             {local_health_url}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ai-job-search-mcp",
        description="MCP server for ai-job-search supporting Streamable HTTP (with OAuth 2.1) and stdio (for Supergateway and local clients).",
    )
    parser.add_argument("--root", default=None, help="Path to the ai-job-search workspace.")
    parser.add_argument(
        "--python",
        dest="python_exe",
        default=None,
        help="Python interpreter for upstream tools/*.py.",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Loopback bind host (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8765,
        help="Loopback bind port (default: 8765).",
    )
    parser.add_argument(
        "--stdio",
        action="store_true",
        help="Run over stdio instead of HTTP (for Supergateway or stdio MCP clients; or set AI_JOB_SEARCH_STDIO=1).",
    )
    parser.add_argument(
        "--local-only",
        action="store_true",
        help="Run local loopback HTTP without Cloudflare Tunnel or OAuth (for Antigravity or Gemini CLI).",
    )
    parser.add_argument(
        "--public-url",
        default=None,
        help="Custom HTTPS origin for a Cloudflare Named Tunnel (or set AI_JOB_SEARCH_PUBLIC_URL).",
    )
    parser.add_argument(
        "--tunnel-name",
        default=None,
        help="Cloudflare Named Tunnel name to spawn with --public-url (or set AI_JOB_SEARCH_TUNNEL_NAME).",
    )
    parser.add_argument(
        "--tunnel-token-env",
        default=None,
        help="Environment variable name holding a Cloudflare Tunnel token (default env: AI_JOB_SEARCH_TUNNEL_TOKEN).",
    )
    parser.add_argument(
        "--tunnel-token-file",
        default=None,
        help="Path to a Cloudflare Tunnel token file (or set AI_JOB_SEARCH_TUNNEL_TOKEN_FILE).",
    )
    parser.add_argument(
        "--cloudflared",
        default=None,
        help="Explicit path to the cloudflared executable.",
    )
    parser.add_argument(
        "--oauth-redirect-uri",
        action="append",
        default=None,
        help="Extra allowed OAuth redirect URI for the pre-registered client (repeatable).",
    )
    parser.add_argument(
        "--state-dir",
        default=None,
        help="Directory for persisted OAuth state when using --public-url (or set AI_JOB_SEARCH_STATE_DIR).",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Validate the workspace and local dependencies, then exit.",
    )
    parser.add_argument(
        "--allow-framework-edits",
        action="store_true",
        help="Allow writes to protected framework directories.",
    )
    parser.add_argument(
        "--allow-profile-edits",
        action="store_true",
        help="Allow writes to CLAUDE.md.",
    )
    parser.add_argument(
        "--allow-latex-compile",
        action="store_true",
        default=False,
        help="Allow compile_and_verify_pdf to run lualatex/xelatex (sandboxed on Linux/macOS, or with per-compile terminal approval).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        config = build_workspace_config(
            cli_root=args.root,
            cli_python=args.python_exe,
            allow_framework_edits=args.allow_framework_edits,
            allow_profile_edits=args.allow_profile_edits,
            allow_latex_compile=args.allow_latex_compile,
        )
        mode = resolve_exposure_mode(
            stdio=args.stdio,
            local_only=args.local_only,
            public_url=args.public_url,
            tunnel_name=args.tunnel_name,
            tunnel_token_env=args.tunnel_token_env,
            tunnel_token_file=args.tunnel_token_file,
            cloudflared_bin=args.cloudflared,
            state_dir=args.state_dir,
        )

        if args.check:
            cloudflared_required = isinstance(mode, QuickTunnelMode) or (
                isinstance(mode, NamedPublicMode) and mode.uses_managed_tunnel
            )
            cloudflared_bin = mode.cloudflared_bin if isinstance(mode, (QuickTunnelMode, NamedPublicMode)) else None
            print(f"Target workspace: {config.root}")
            print("\nDependencies:")
            missing_required = False
            for name, required, ok, detail in check_dependencies(
                cloudflared_required=cloudflared_required,
                cloudflared_bin=cloudflared_bin,
            ):
                marker = "OK" if ok else ("MISSING" if required else "OPTIONAL")
                if required and not ok:
                    missing_required = True
                print(f"  [{marker:8s}] {name:20s} {detail}")
            return 1 if missing_required else 0

        if isinstance(mode, StdioMode):
            mcp = create_mcp_server(config)
            mcp.run(transport="stdio")
            return 0

        validate_loopback_host(args.host)
        local_base_url = _format_base_url(args.host, args.port)
        local_health_url = f"{local_base_url}/healthz"

        if isinstance(mode, LocalOnlyMode):
            app = create_http_app(config, host=args.host)
            print(f"Target workspace:              {config.root}")
            print("Exposure mode:                 Local loopback only (no OAuth)")
            print(f"Local MCP URL:                 {local_base_url}/mcp")
            print(f"Health check:                  {local_health_url}")
            uvicorn.run(app, host=args.host, port=args.port, log_level="info")
            return 0

        if isinstance(mode, QuickTunnelMode):
            tunnel = start_quick_tunnel(local_base_url, cloudflared_bin=mode.cloudflared_bin)
            with tunnel:
                provider = LocalOAuthProvider(
                    tunnel.public_origin,
                    allowed_redirect_uris=args.oauth_redirect_uri,
                )
                app = create_http_app(
                    config,
                    host=args.host,
                    public_origin=tunnel.public_origin,
                    oauth_provider=provider,
                )
                _print_authenticated_summary(
                    workspace_root=config.root,
                    mode_label="Cloudflare Quick Tunnel (ephemeral URL)",
                    mcp_url=tunnel.public_origin.mcp_url,
                    provider=provider,
                    local_health_url=local_health_url,
                )
                uvicorn.run(app, host=args.host, port=args.port, log_level="info")
            return 0

        provider = LocalOAuthProvider(
            mode.public_origin,
            state_file=mode.state_file,
            allowed_redirect_uris=args.oauth_redirect_uri,
        )
        app = create_http_app(
            config,
            host=args.host,
            public_origin=mode.public_origin,
            oauth_provider=provider,
        )
        if mode.uses_managed_tunnel:
            tunnel = start_named_tunnel(
                local_base_url,
                mode.public_origin,
                tunnel_name=mode.tunnel_name,
                tunnel_token=mode.tunnel_token,
                tunnel_token_file=mode.tunnel_token_file,
                cloudflared_bin=mode.cloudflared_bin,
            )
            with tunnel:
                _print_authenticated_summary(
                    workspace_root=config.root,
                    mode_label="Cloudflare Named Tunnel (managed)",
                    mcp_url=mode.public_origin.mcp_url,
                    provider=provider,
                    local_health_url=local_health_url,
                    state_file=mode.state_file,
                )
                uvicorn.run(app, host=args.host, port=args.port, log_level="info")
        else:
            _print_authenticated_summary(
                workspace_root=config.root,
                mode_label="Custom public origin (external tunnel)",
                mcp_url=mode.public_origin.mcp_url,
                provider=provider,
                local_health_url=local_health_url,
                state_file=mode.state_file,
            )
            uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    except (SecurityError, ValidationError, ToolExecutionError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
