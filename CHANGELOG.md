# Changelog

All notable changes to `ai-job-search-mcp` will be documented in this file.

## [0.1.2] - 2026-12-26

### Security
- **Windows trailing dot/space path guard**: rejected any path segment (other than `.` and `..`) ending in a dot or space inside `resolve_jailed_path`, blocking Windows normalization bypasses such as `cv/CLAUDE.md.`, `cv/CLAUDE.md `, and `cv/AGENTS.md.`.
- **Additional agent instruction files blocked**: added `CLAUDE.local.md` and `AGENTS.override.md` to `PROTECTED_FRAMEWORK_FILES` so writes are blocked at workspace root and in subfolders unless `--allow-framework-edits` is enabled.
- **Temporary-directory LaTeX staging and regular-file copy-back**: copied the document folder (skipping symlinks and denied paths) into an isolated temporary staging directory before running LaTeX (`bwrap`, `sandbox-exec`, or terminal-approved), and copied back only verified regular (`lstat` + `O_NOFOLLOW`) `.pdf` and `.log` outputs so compiled documents cannot leak outside files via symlinks or write stray files into `cv/` or `cover_letters/`.

## [0.1.1] - 2026-12-25

### Security
- **Opt-in, isolated LaTeX compilation**: disabled `compile_and_verify_pdf` by default (`--allow-latex-compile` to enable), stripped inherited subprocess secrets using a minimal allowlisted environment with `openin_any=p` and `openout_any=p`, and added document-folder OS sandboxing (`bwrap` on Linux, `sandbox-exec` on macOS) with per-compile interactive terminal approval fallback.
- **Nested instruction, git, and sensitive file guards**: blocked `.git/` at any depth unconditionally; blocked `.claude/`, `.agents/`, `.github/`, nested `CLAUDE.md`, `AGENTS.md`, `GEMINI.md`, `.gitignore`, `.gitattributes`, `.gitmodules`, `.mcp.json`, and user-data dotfiles on write; blocked reads and hid listings for `.git/`, `.mcp.json`, `.npmrc`, `.pypirc`, `.netrc`, `.claude/settings.json`, and `.claude/settings.local.json`; rejected Windows UNC and device paths before path resolution.
- **`posting_guard` delimiter parsing**: anchored `--- findings ---` and `--- text ---` parsing to standalone lines so hidden HTML blocks containing marker text cannot hijack `cleaned_text` or drop findings.
- **OAuth Dynamic Client Registration hardening**: restricted DCR redirect URIs to Google OAuth, loopback, and explicit `--oauth-redirect-uri` entries, sanitized ANSI and control characters from `client_name`, printed the redirect host next to the approval code, capped registrations at 20, and enforced allowlist filtering on persisted client state.
- **Full portal guard coverage**: routed `run_portal_search`, `run_portal_search_batch`, and all string fields (including nested fields) in `run_portal_detail` through `tools/posting_guard.py`.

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
