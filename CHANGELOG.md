# Changelog

All notable changes to `ai-job-search-mcp` will be documented in this file.

## [0.1.0] - 2026-12-22

### Added
- **Gemini MCP sidecar for [`ai-job-search-dev/ai-job-search`](https://github.com/ai-job-search-dev/ai-job-search)**: run the full job search workflow from the **Gemini desktop app and Gemini web** using your **Google AI Pro/Ultra** usage (saving Claude Code, Antigravity, and coding-agent quota), exposing 7 workflow prompts (`scrape`, `rank`, `apply`, `interview`, `outcome`, `upskill`, `html-report`), 3 MCP resources, and 21 tools with zero modifications to upstream.
- **Multiple exposure modes**:
  - **Cloudflare Quick Tunnel** (default zero-config HTTPS) with in-memory OAuth 2.1 + PKCE and an 8-character terminal approval code.
  - **Permanent HTTPS URL modes** via **Tailscale Funnel** or **Cloudflare Named Tunnel** with persistent OS-level OAuth state.
  - **Optional local-only Streamable HTTP** (`--local-only`) and **stdio transport** (`--stdio`) for local clients or bidirectional **[Supergateway](https://github.com/supercorp-ai/supergateway)** integration.
- **Local-first security boundaries**: loopback-only HTTP bind, RFC 9728/8707 OAuth 2.1 with PKCE, DNS rebinding protection, `os.path.samefile` workspace path confinement, secret denylist (`.env*`, `~/.ssh`, `~/.aws`, `~/.gnupg`), protected upstream paths, structured state guards, mandatory `posting_guard.py` sanitization, and safe subprocess execution (`shell=False`, `-no-shell-escape`).
- **Cross-platform launchers and diagnostics**: `./connect.sh` (macOS/Linux), `connect.cmd` (Windows), and `--check` dependency verification.
- **Packaging and registry readiness**: Python >= 3.11 (`mcp>=2.4.0`), `server.json` for the Official MCP Registry, and automated PyPI + MCP Registry publishing workflow.
