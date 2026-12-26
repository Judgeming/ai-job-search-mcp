# ai-job-search-mcp

<!-- mcp-name: io.github.Judgeming/ai-job-search-mcp -->

[![CI](https://github.com/Judgeming/ai-job-search-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/Judgeming/ai-job-search-mcp/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![MCP: Streamable HTTP | stdio](https://img.shields.io/badge/MCP-Streamable%20HTTP%20%7C%20stdio-purple.svg)](https://modelcontextprotocol.io/)
[![Upstream: ai-job-search](https://img.shields.io/badge/upstream-ai--job--search-black.svg)](https://github.com/ai-job-search-dev/ai-job-search)

Run [`ai-job-search-dev/ai-job-search`](https://github.com/ai-job-search-dev/ai-job-search) from the **Gemini desktop app and Gemini web** using your **Google AI Pro or Google AI Ultra** usage—save your Claude Code, Antigravity, and coding-agent quota for engineering while keeping your local workspace files and upstream checkout untouched.

> [!WARNING]
> **Early version — do not leave connected:** `ai-job-search-mcp` is an early release with security hardening in progress. Only run the server and tunnel during active sessions, and stop them (`Ctrl+C`) when you are done.

[Quickstart](#quickstart) · [Why MCP vs. Coding Agents](#why-gemini-mcp-instead-of-a-coding-agent) · [Exposure Modes](#exposure-modes) · [Workflows & Tools](#workflows-and-tools) · [Security & Privacy](#security-and-privacy)

<!-- Demo video/GIF: paste your GitHub-hosted MP4/GIF URL here once recorded -->
[<img width="1200" height="434" alt="Code_Generated_Image" src="https://github.com/user-attachments/assets/f7741fd0-e30a-4040-9f37-241afdffc7d6" />](https://github.com/user-attachments/assets/0a0021ef-d405-466d-9b2c-c7e3b835891f)

## Why this exists

Upstream `ai-job-search` already supports coding agents (Claude Code, Codex, Antigravity, Gemini CLI), but job search workflows send long job postings, full candidate profiles, portal JSON results, and LaTeX source files on every turn—rapidly burning coding-agent quota.

If you have a **Google AI Pro** or **Google AI Ultra** subscription, your plan includes separate usage in the **Gemini desktop app and Gemini web**, which cannot access local files or CLIs directly. `ai-job-search-mcp` bridges your local `ai-job-search` checkout to Gemini over an authenticated Model Context Protocol (MCP) tunnel:

- **Use your Gemini web & desktop usage.** Offload prompt-heavy `/scrape`, `/rank`, `/apply`, `/interview`, and `/upskill` turns onto your Google AI subscription instead of paying separately for Claude Code or burning Antigravity / coding-agent quota.
- **Keep personal files in your local workspace.** No CVs, cover letters, tracker rows, or secrets are stored in this repository—files stay on disk in your local `ai-job-search` workspace. However, **the contents** of your CV, cover letters, and `CLAUDE.md` profile are sent to **Google** when Gemini reads them, and pass through **Cloudflare** when a Cloudflare tunnel is used (see [Data flow and privacy](#data-flow-and-privacy)).
- **Zero edits to upstream.** Runs as an independent sidecar package calling upstream `tools/*.py` scripts and Bun portal CLIs as subprocesses, so pulling upstream improvements never causes merge conflicts.
- **No auto-submission.** Like upstream `ai-job-search`, this server stops short of filling forms or submitting applications on your behalf—you review every compiled PDF and send it yourself.
- **Optional local & gateway modes.** Also supports `--local-only` loopback HTTP and `--stdio` (for [Supergateway](https://github.com/supercorp-ai/supergateway) or local stdio MCP clients) when needed.

### Why Gemini MCP instead of a coding agent?

| | Coding agents / forked ports | `ai-job-search-mcp` (Gemini sidecar) |
| --- | --- | --- |
| **Quota used** | Spends Claude Code, Antigravity, or API coding quota | Uses your **Google AI Pro / Ultra** usage in **Gemini web & desktop** |
| **Upstream `ai-job-search` updates** | Forked ports require rebases and manual merges | Clean `git pull` on upstream—zero files modified in your checkout |
| **Remote access security** | Runs locally inside a coding CLI | Loopback-only HTTP, OAuth 2.1 + PKCE, 8-char terminal consent code, DNS rebinding protection, and path confinement |
| **Personal data hygiene** | Easy to commit CVs or `CLAUDE.md` to a public fork by mistake | Server repo holds zero profile or application data |

## How it works

Both the Gemini desktop app and Gemini web connect to remote MCP servers from Google infrastructure over HTTPS and cannot reach `127.0.0.1` directly. `ai-job-search-mcp` keeps its HTTP server bound strictly to loopback (`127.0.0.1:8765`), puts OAuth 2.1 with PKCE in front of `/mcp`, and reaches Gemini through an outbound HTTPS tunnel.

```mermaid
flowchart LR
    Gemini["Gemini desktop app or Gemini web"] -->|"HTTPS + OAuth 2.1 (PKCE)"| Tunnel["Cloudflare Tunnel or Tailscale Funnel"]
    Tunnel -->|"Loopback HTTP (127.0.0.1:8765)"| Server["ai-job-search-mcp"]
    Server -->|"Subprocess and path-confined I/O"| Workspace["Local ai-job-search workspace"]
```

When Gemini calls MCP tools or reads MCP resources, the contents of your CV, cover letters, `CLAUDE.md` profile, and tracker entries are sent to **Google**, and pass through **Cloudflare** when using Cloudflare Quick Tunnel or Named Tunnel (or through **Tailscale** when using Tailscale Funnel).

Persistent OAuth state for permanent URL modes lives outside your workspace in your operating system state directory (`%LOCALAPPDATA%\ai-job-search-mcp` on Windows, `~/.local/state/ai-job-search-mcp` on macOS and Linux). Quick Tunnel mode keeps OAuth credentials in memory only.

## Requirements

Install the following before you start the server:

- Python 3.11 or newer (or `uv`)
- A local checkout of [`ai-job-search-dev/ai-job-search`](https://github.com/ai-job-search-dev/ai-job-search)
- `cloudflared` for Quick Tunnel and Cloudflare Named Tunnel modes (`winget install Cloudflare.cloudflared` on Windows, `brew install cloudflared` on macOS). You can skip `cloudflared` when you use Tailscale Funnel, `--local-only`, or `--stdio`.
- `bun` for portal search CLIs
- `lualatex` and `xelatex` for compiling CV and cover letter PDFs
- Optional: Poppler `pdftotext` with `-bbox` support for `tools/verify_layout.py` (when missing, layout checks report `skipped`)

## Quickstart

Follow these steps to connect the Gemini desktop app or Gemini web in a few minutes using the default Quick Tunnel mode.

1. Clone both repositories side by side so the launcher discovers your `ai-job-search` workspace automatically (or pass `--root <path>` when you start the server):

   ```bash
   git clone https://github.com/ai-job-search-dev/ai-job-search.git
   git clone https://github.com/Judgeming/ai-job-search-mcp.git
   cd ai-job-search-mcp
   ```

2. Start the MCP server with the launcher for your operating system:

   ```powershell
   # Windows
   .\connect.cmd
   ```

   ```bash
   # macOS and Linux
   ./connect.sh
   ```

   > **Using `uvx` or `pip` instead of cloning:** Run directly via uvx without cloning this repository:
   > ```bash
   > uvx ai-job-search-mcp --root /path/to/ai-job-search
   > ```

   The launcher creates `.venv`, installs `ai-job-search-mcp`, starts the loopback server on `127.0.0.1:8765`, opens a zero-config Cloudflare Quick Tunnel (`https://<random>.trycloudflare.com`), and prints:

   - `Gemini Web MCP URL`
   - `OAuth Approval Code` (an 8-character code)
   - `OAuth Client ID` and `OAuth Client Secret` (optional when Gemini uses Dynamic Client Registration)

3. Add the server in the Gemini desktop app or Gemini web:

   - Open MCP server settings in the Gemini desktop app or Gemini web and add a custom MCP server.
   - Paste the printed `Gemini Web MCP URL`. If Gemini asks for OAuth credentials, paste the printed `OAuth Client ID` and `OAuth Client Secret`.
   - When the browser opens the authorization page, type the 8-character `OAuth Approval Code` and select **Approve**.

4. Run your first job search workflow in Gemini:

   - Ask `"Run /scrape across my enabled portals"` to collect and deduplicate new roles.
   - Ask `"Run /rank on my newly scraped jobs"` to score matches against your `CLAUDE.md` profile.
   - Ask `"Run /apply for <job URL>"` (or paste a job description) to tailor, compile, and visually verify a CV and cover letter.

Quick Tunnel URLs and OAuth tokens stay in memory only, and stopping the launcher shuts down `cloudflared`. For daily use without re-adding the URL after each restart, switch to Tailscale Funnel or Cloudflare Named Tunnel below.

## Exposure modes

Choose the mode that matches how you run Gemini (or an optional local/gateway setup):

| Mode | Requirements | Permanent URL | Best for |
| --- | --- | --- | --- |
| Quick Tunnel (default) | `cloudflared` | No | Trying the Gemini desktop app and Gemini web with zero setup |
| Tailscale Funnel | Free Tailscale account | Yes (`*.ts.net`) | Regular Gemini desktop app and Gemini web use without a domain |
| Cloudflare Named Tunnel | Domain on Cloudflare and `cloudflared` | Yes (such as `mcp.example.com`) | Regular Gemini desktop app and Gemini web use on your own domain |
| Local-only (`--local-only`) | None | Local (`127.0.0.1`) | Optional local MCP clients on the same machine (Antigravity, Gemini CLI) |
| Stdio (`--stdio`) | None | N/A (stdio) | Optional [Supergateway](https://github.com/supercorp-ai/supergateway) or stdio MCP clients |

### Permanent URL without a domain (Tailscale Funnel)

If you do not own a domain, [Tailscale Funnel](https://tailscale.com/kb/1223/funnel) provides a free permanent HTTPS URL (`https://<machine>.<tailnet>.ts.net`) with persistent OAuth state and no `cloudflared` dependency.

1. Start Tailscale Funnel in the foreground (omit `--bg` so port `8765` closes when you stop the command):

   ```bash
   tailscale funnel 8765
   ```

2. Start `ai-job-search-mcp` in a second terminal with the HTTPS origin that Tailscale prints:

   ```powershell
   # Windows (use ./connect.sh on macOS and Linux)
   .\connect.cmd --public-url https://<machine>.<tailnet>.ts.net
   ```

### Permanent URL with your own domain (Cloudflare Named Tunnel)

If you own a domain on Cloudflare, point a dedicated subdomain (such as `mcp.example.com`) to `http://127.0.0.1:8765`. OAuth registrations and tokens persist in your OS state directory (override with `--state-dir` or `AI_JOB_SEARCH_STATE_DIR`) so Gemini stays connected across restarts.

Spawn a named tunnel by name:

```powershell
.\connect.cmd --public-url https://mcp.example.com --tunnel-name my-job-mcp
```

Or pass a Cloudflare Tunnel token through an environment variable (never on the command line):

```powershell
$env:AI_JOB_SEARCH_TUNNEL_TOKEN = "<your-tunnel-token>"
.\connect.cmd --public-url https://mcp.example.com
```

You can also pass `--tunnel-token-env MY_VAR` or `--tunnel-token-file C:\path\to\token.txt`. If you run `cloudflared` separately as a service, pass only `--public-url https://mcp.example.com`.

Matching environment variables: `AI_JOB_SEARCH_PUBLIC_URL`, `AI_JOB_SEARCH_TUNNEL_NAME`, `AI_JOB_SEARCH_TUNNEL_TOKEN`, `AI_JOB_SEARCH_TUNNEL_TOKEN_FILE`, and `AI_JOB_SEARCH_STATE_DIR`.

### Optional local-only mode (Antigravity and Gemini CLI)

If you want to connect a local MCP client on the same machine instead of the Gemini desktop app or Gemini web, pass `--local-only` (or set `AI_JOB_SEARCH_LOCAL_ONLY=1`). This mode skips `cloudflared` and OAuth and serves plain loopback HTTP at `http://127.0.0.1:8765/mcp`.

```powershell
.\connect.cmd --local-only
```

```json
{
	"mcpServers": {
		"ai-job-search": {
			"transport": "StreamableHTTP",
			"url": "http://127.0.0.1:8765/mcp"
		}
	}
}
```

### Optional stdio mode

For stdio-based MCP clients (or when running behind a gateway), pass `--stdio` (no tunnel or OAuth needed):

```json
{
	"mcpServers": {
		"ai-job-search": {
			"command": "uvx",
			"args": ["ai-job-search-mcp", "--stdio", "--root", "/path/to/ai-job-search"]
		}
	}
}
```

If running from a local git clone instead of `uvx`, set `"command"` to `"/path/to/ai-job-search-mcp/connect.sh"` (or `"connect.cmd"` on Windows) and `"args"` to `["--stdio", "--root", "/path/to/ai-job-search"]`.

### Using with Supergateway

`ai-job-search-mcp` supports [Supergateway](https://github.com/supercorp-ai/supergateway) in both directions: running `ai-job-search-mcp` in `--stdio` mode behind Supergateway, or bridging `ai-job-search-mcp`'s Streamable HTTP server through Supergateway.

Both `./connect.sh` and `connect.cmd` redirect virtual environment bootstrap output to `stderr`, so `stdout` stays clean for MCP JSON-RPC frames when launched with `--stdio` (or `AI_JOB_SEARCH_STDIO=1`).

#### Expose `--stdio` over Streamable HTTP, SSE, or WebSockets

Run `ai-job-search-mcp --stdio` behind Supergateway (replace `./connect.sh` with `.\connect.cmd` on Windows, or use the installed `ai-job-search-mcp` binary directly):

```bash
# Streamable HTTP (stateful, loopback-only, with live server health check)
npx -y supergateway \
  --stdio "./connect.sh --stdio --root /path/to/ai-job-search" \
  --outputTransport streamableHttp --stateful \
  --host 127.0.0.1 --port 8000 \
  --healthEndpoint /healthz --healthCheck server

# SSE
npx -y supergateway \
  --stdio "./connect.sh --stdio --root /path/to/ai-job-search" \
  --outputTransport sse \
  --host 127.0.0.1 --port 8000
```

If anything outside this machine can reach the Supergateway port, keep `--host 127.0.0.1` behind a reverse proxy or tunnel and protect it with Supergateway's `--apiKey` or `--jwtIssuer`.

#### Multi-server Supergateway config (`--config`)

Add `ai-job-search-mcp` alongside your other MCP servers in a Supergateway `servers.json` file:

```json
{
	"host": "127.0.0.1",
	"port": 8000,
	"mcpServers": {
		"ai-job-search": {
			"command": "/path/to/ai-job-search-mcp/connect.sh",
			"args": ["--stdio", "--root", "/path/to/ai-job-search"],
			"outputTransport": "streamableHttp",
			"stateful": true,
			"processSharing": "sequential",
			"healthEndpoint": "/healthz",
			"healthCheck": "server"
		}
	}
}
```

Validate and start the gateway:

```bash
npx -y supergateway --config servers.json --checkConfig
npx -y supergateway --config servers.json
```

#### Bridge Streamable HTTP to stdio clients

If `ai-job-search-mcp` is already running over Streamable HTTP, use Supergateway to connect stdio-only clients (such as Claude Desktop):

```bash
# Local-only server (./connect.sh --local-only)
npx -y supergateway --streamableHttp http://127.0.0.1:8765/mcp

# Authenticated remote server (--public-url or Quick Tunnel; uses OAuth 2.1 DCR + PKCE)
npx -y supergateway --streamableHttp https://mcp.example.com/mcp --oauth
```

## Workflows and tools

The server exposes 7 workflow prompts, 3 MCP resources, and 21 tools mapped directly to upstream `ai-job-search` commands.

| Workflow prompt | What it runs |
| --- | --- |
| `scrape` | Discovers enabled portals, runs batched deduplicated searches, and stores hits in `job_scraper/seen_jobs.json`. |
| `rank` | Sweeps expired deadlines, selects unscored entries, and persists match scores. |
| `apply` | Sanitizes a job posting, writes tailored LaTeX for your CV and cover letter, compiles PDFs, runs layout and ATS checks, and returns rendered page images. |
| `interview` | Loads your application archive and company research to prepare interview materials. |
| `outcome` | Updates `job_search_tracker.csv` and appends outcome history to `documents/applications/<slug>/outcome.md`. |
| `upskill` | Analyzes recurring skill gaps from tracked roles and generates learning plans. |
| `html-report` | Generates the HTML job search summary report via `tools/html_report.py`. |

Exposed MCP resources:

- `workflow://{command}` returns the canonical markdown specification for a workflow command.
- `profile://claude-md` returns your candidate profile and preferences from `CLAUDE.md`.
- `profile://skill/{filename}` returns a specific file from `.claude/skills/job-application-assistant/`.

<details>
<summary>Full tool reference (21 tools)</summary>

| Tool | Purpose |
| --- | --- |
| `get_workflow_spec` | Return the canonical markdown spec for a workflow command (auto-including sibling files such as `search-queries.md` for `/scrape`). |
| `get_candidate_profile` | Return `CLAUDE.md` and a manifest of `.claude/skills/job-application-assistant/*.md` files. |
| `list_portals` | Discover installed portal CLIs, `enabled` flags, documented flags, and Bun availability. |
| `run_portal_search` | Run a portal CLI `search --format json` with validated `extra_flags`, `posting_guard.py` text sanitization, and optional deduplication. |
| `run_portal_search_batch` | Run multiple portal CLI searches concurrently with per-portal rate caps, `posting_guard.py` sanitization, and pooled deduplication. |
| `run_portal_detail` | Run a portal CLI `detail --format json` and sanitize all string fields through `tools/posting_guard.py`. |
| `scrape_state_store` | Persist enriched scrape hits to `job_scraper/seen_jobs.json` via `tools/scrape_state.py`. |
| `fetch_and_guard_posting` | Run `tools/fetch_page.py` into a temporary directory and pipe the result through `tools/posting_guard.py`. |
| `guard_posting_text` | Sanitize pasted posting text through `tools/posting_guard.py` with optional counts-only archive. |
| `rank_candidates` | Select eligible scraped entries for scoring via `tools/rank_state.py candidates`. |
| `rank_sweep` | Run deadline expiry sweeps via `tools/rank_state.py sweep`. |
| `rank_apply` | Persist scoring results to `job_scraper/seen_jobs.json` via `tools/rank_state.py apply`. |
| `write_application_tex` | Normalize the application slug and write `cv/main_<slug>.tex` or `cover_letters/cover_<slug>.tex`. |
| `compile_and_verify_pdf` | Disabled by default (`--allow-latex-compile` to enable). Compiles with `lualatex` or `xelatex` using a stripped environment inside an OS sandbox (`bwrap` on Linux, `sandbox-exec` on macOS) or with per-compile terminal approval, verifies PDF and layout, extracts ATS text, returns page PNGs, and removes auxiliary files on success. |
| `tracker_list` | Read `job_search_tracker.csv` via `csv.DictReader` with optional status and company filters. |
| `tracker_upsert` | Update an open row or append a new row, migrate missing `deadline` headers, preserve unknown columns, and sanitize values. |
| `append_outcome` | Create or update `documents/applications/<slug>/outcome.md` using the archive status enum without overwriting history. |
| `generate_html_report` | Run `tools/html_report.py` and return the output path and summary line. |
| `list_workspace_files` | List entries in a workspace directory while hiding `.env*`, `.git/`, `.mcp.json`, `.npmrc`, `.pypirc`, `.netrc`, and `.claude/settings*.json`. |
| `read_workspace_file` | Read text files inside the workspace (blocking sensitive config/token files), extract PDF text under `documents/`, and auto-guard `documents/postings/`. |
| `write_workspace_file` | Write files inside allowed user data directories (`cv/`, `cover_letters/`, `documents/applications/`, `company_research/`, `upskill/`, `reports/`, `gmail_sync/`). |

</details>

## Security and privacy

### Data flow and privacy

- **Files stay local, contents are sent to Google.** Your CV, cover letters, `CLAUDE.md` profile, tracker CSV, and job archive files stay on disk inside your local `ai-job-search` workspace and are never stored in this repository. However, whenever Gemini reads them through MCP tools or resources, **their contents** (including CV text, profile details, job postings, tracker entries, and rendered PDF page images) are sent to **Google** for model processing.
- **Traffic passes through your tunnel provider.** When using **Cloudflare Quick Tunnel** or **Cloudflare Named Tunnel**, MCP requests and responses—including your CV and profile contents—pass through **Cloudflare's network** (Cloudflare terminates HTTPS at the edge before forwarding to your local `cloudflared` daemon). When using **Tailscale Funnel**, traffic routes through Tailscale's Funnel infrastructure. Only `--local-only` and `--stdio` modes avoid a remote tunnel.
- **Do not leave connected (early version).** Because `ai-job-search-mcp` is an early version undergoing security review, start the server and tunnel only when you are actively running a session and stop them immediately afterward.

### Local safety controls

`ai-job-search-mcp` enforces local safety boundaries before any remote Gemini call touches your files:

- **Loopback bind only.** The HTTP server binds only to `127.0.0.1`, `localhost`, or `::1` and rejects non-loopback `--host` values. Public access goes only through your outbound HTTPS tunnel.
- **Mandatory OAuth 2.1 on public origins.** Whenever a public origin is active, `/mcp` rejects unauthenticated requests with HTTP `401` and an RFC 9728 `WWW-Authenticate` challenge. Tokens require PKCE, RFC 8707 audience binding to the `/mcp` resource URL, and consent approval with the terminal approval code (locked out after 5 failed attempts). Pre-registered credentials allow only official Google OAuth redirect URIs plus explicit `--oauth-redirect-uri` entries. Dynamic Client Registration restricts redirect URIs to Google OAuth, loopback, or explicit `--oauth-redirect-uri` entries, sanitizes control characters from `client_name`, prints the redirect host next to the approval code, and caps total registrations at 20.
- **DNS rebinding protection.** The server checks the HTTP `Host` header against loopback hosts plus the active public origin and rejects unexpected hosts with HTTP `421`.
- **Workspace path confinement.** Every file tool rejects UNC and device paths (`\\host\share`, `//host/share`, `\\?\...`) before path resolution, rejects path segments ending in a dot or space (blocking Windows filename normalization bypasses), resolves paths inside the target workspace, and verifies identity with `os.path.samefile` to block `..` traversal, case-variant bypasses, and escaping symlinks.
- **Secret and credential denylist.** Reads and writes to `.env`, `.env.*`, `.git/`, `.mcp.json`, `.npmrc`, `.pypirc`, `.netrc`, `.claude/settings.json`, `.claude/settings.local.json`, `~/.ssh`, `~/.aws`, and `~/.gnupg` fail with `SecurityError` and are hidden from `list_workspace_files`.
- **Protected upstream and instruction paths.** Writes to `.git/` are unconditionally blocked at any depth. Writes to `.claude/`, `.agents/`, `.github/`, `CLAUDE.md` (nested), `CLAUDE.local.md`, `AGENTS.md`, `AGENTS.override.md`, `GEMINI.md`, `.gitignore`, `.gitattributes`, `.gitmodules`, `.mcp.json`, `.npmrc`, `bunfig.toml`, `salary_lookup.py`, hidden dot-paths inside user-data folders, `tools/`, and `node_modules/` fail unless `--allow-framework-edits` is set. Writes to root `CLAUDE.md` fail unless `--allow-profile-edits` is set.
- **Structured state protection.** `write_workspace_file` blocks direct writes to `job_search_tracker.csv`, `job_scraper/seen_jobs.json`, and `documents/applications/*/outcome.md`. Use `tracker_upsert`, `scrape_state_store`, `rank_apply`, and `append_outcome` instead.
- **Mandatory posting integrity gate.** `fetch_and_guard_posting`, `guard_posting_text`, `run_portal_search`, `run_portal_search_batch`, `run_portal_detail`, and reads under `documents/postings/` pass untrusted job postings and portal JSON text fields through `tools/posting_guard.py` using line-anchored output delimiter parsing. Archived `job_posting.md` files store cleaned text and integer finding counts only, never removed excerpts.
- **Opt-in, isolated LaTeX compilation.** `compile_and_verify_pdf` is disabled by default because TeX/LuaTeX can read files outside the workspace. Pass `--allow-latex-compile` to enable it; LaTeX runs in a temporary staging copy of the document folder (skipping symlinks and denied paths) with `-interaction=nonstopmode`, `-no-shell-escape`, `openin_any=p`, `openout_any=p`, and a minimal allowlisted environment (no inherited API keys or tunnel tokens) inside an OS sandbox (`bwrap` on Linux, `sandbox-exec` on macOS), falling back to explicit per-compile terminal approval where an OS sandbox is unavailable. Only verified regular `.pdf` and `.log` files (never symlinks or stray files) are copied back to the workspace.
- **Subprocess safety.** External commands run with argument arrays (`shell=False`) and explicit timeouts. Cloudflare tunnel tokens pass through the child environment, never in command arguments.

## Diagnostics and workspace resolution

Validate your target workspace and dependencies without starting the server:

```bash
./connect.sh --check
./connect.sh --local-only --check
./connect.sh --stdio --check
```

The server resolves your `ai-job-search` workspace in this order:

1. `--root <path>`
2. `AI_JOB_SEARCH_ROOT`
3. Current working directory and its parent directories
4. Nearby sibling or home `ai-job-search` directories

Set `AI_JOB_SEARCH_REINSTALL=1` to force reinstalling `.venv`. Check server health at `http://127.0.0.1:8765/healthz`, which returns `{"status": "ok"}`.

## Development and tests

Run the test suite with `pytest`:

```powershell
# Windows
.venv\Scripts\python.exe -m pytest -v
```

```bash
# macOS and Linux
.venv/bin/python -m pytest -v
```

## Credits and disclaimer

Built as an independent sidecar MCP server for [`ai-job-search-dev/ai-job-search`](https://github.com/ai-job-search-dev/ai-job-search).

This project is not affiliated with or endorsed by Google. Gemini, Antigravity, and Google AI are trademarks of Google LLC.

Released under the [MIT License](LICENSE).
