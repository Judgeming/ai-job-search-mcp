from __future__ import annotations

from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import fields
import json
from pathlib import Path
import re
import secrets
import shutil
import tempfile
import threading
from typing import Any

import yaml

from ..models import (
    GuardOutcome,
    PortalSearchSpec,
    PostingGuardResult,
    ToolExecutionError,
    ValidationError,
    WorkspaceConfig,
)
from ..runner import find_executable, run_subprocess, run_target_python
from ..security import (
    resolve_jailed_path,
    validate_extra_flags,
    validate_portal_name,
)
from .postings import run_posting_guard

FRONTMATTER_RE = re.compile(r"^---\s*\r?\n(.*?)\r?\n---\s*(?:\r?\n(.*))?$", re.DOTALL)
_HTML_TAG_RE = re.compile(r"<[a-zA-Z!/]")
DETAIL_TEXT_FIELDS = ("description", "body", "text", "summary")
MAX_BATCH_SEARCHES = 30
DEFAULT_BATCH_WORKERS = 4
MAX_BATCH_WORKERS = 8
MAX_CONCURRENT_PER_PORTAL = 2
_SEARCH_SPEC_FIELDS = frozenset(f.name for f in fields(PortalSearchSpec))


def _parse_skill_md(skill_md: Path) -> tuple[dict[str, Any], str]:
    if not skill_md.is_file():
        return {}, ""
    raw = skill_md.read_text(encoding="utf-8", errors="replace")
    match = FRONTMATTER_RE.match(raw)
    if not match:
        return {}, raw
    try:
        meta = yaml.safe_load(match.group(1))
    except yaml.YAMLError:
        meta = {}
    return (meta if isinstance(meta, dict) else {}), (match.group(2) or "")


def _extract_flags_excerpt(body: str, limit: int = 800) -> str:
    lines = body.splitlines()
    captured: list[str] = []
    recording = False
    for line in lines:
        if re.match(r"^(key flags:|###\s*search job listings)", line.strip(), re.I):
            recording = True
        elif recording and line.startswith("## "):
            break
        if recording:
            captured.append(line)
    excerpt = "\n".join(captured).strip()
    return excerpt[:limit]


def _resolve_portal_cli(config: WorkspaceConfig, portal: str) -> Path:
    name = validate_portal_name(portal)
    cli_path = resolve_jailed_path(
        config.root, f".agents/skills/{name}/cli/src/cli.ts"
    )
    if not cli_path.is_file():
        raise ValidationError(f"Portal {name!r} is not installed (missing {cli_path.name}).")
    return cli_path


def _parse_json_stdout(stdout: str, stderr: str) -> Any:
    text = (stdout or "").strip()
    if not text:
        raise ToolExecutionError(f"Command produced empty JSON output. stderr: {stderr.strip()}")
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ToolExecutionError(
            f"Command returned invalid JSON: {exc}. stdout preview: {text[:300]}"
        ) from exc


def _parse_stderr_error(stderr: str) -> dict[str, Any] | str:
    text = (stderr or "").strip()
    if not text:
        return "Portal command failed with no stderr output."
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else text
    except json.JSONDecodeError:
        return text


def list_portals(config: WorkspaceConfig) -> dict[str, Any]:
    bun_path = find_executable("bun")
    skills_dir = config.root / ".agents" / "skills"
    portals: list[dict[str, Any]] = []

    if skills_dir.is_dir():
        for cli_ts in sorted(skills_dir.glob("*/cli/src/cli.ts")):
            portal_dir = cli_ts.parent.parent.parent
            meta, body = _parse_skill_md(portal_dir / "SKILL.md")
            enabled_val = meta.get("enabled", True)
            enabled = bool(enabled_val) if isinstance(enabled_val, bool) else str(enabled_val).lower() != "false"
            portals.append(
                {
                    "name": str(meta.get("name") or portal_dir.name),
                    "directory": portal_dir.name,
                    "version": meta.get("version"),
                    "enabled": enabled,
                    "description": str(meta.get("description") or "").strip(),
                    "cli_path": cli_ts.relative_to(config.root).as_posix(),
                    "flags_excerpt": _extract_flags_excerpt(body),
                    "available": bun_path is not None and cli_ts.is_file(),
                }
            )

    return {
        "bun_available": bun_path is not None,
        "bun_path": bun_path,
        "count": len(portals),
        "portals": portals,
    }


def _run_temp_json_tool(
    config: WorkspaceConfig,
    script_rel: str,
    prefix_args: list[str],
    payload: Any,
    extra_args: list[str] | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    temp_dir = Path(tempfile.mkdtemp(prefix="aijs_state_"))
    tmp_json = temp_dir / "payload.json"
    try:
        tmp_json.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        args = [*prefix_args, "--results", str(tmp_json), *(extra_args or [])]
        proc = run_target_python(config, script_rel, args, timeout=timeout)
        if proc.returncode != 0:
            raise ToolExecutionError(
                f"{script_rel} failed (exit {proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
            )
        parsed = _parse_json_stdout(proc.stdout, proc.stderr)
        return parsed if isinstance(parsed, dict) else {"result": parsed}
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def _looks_like_html(text: str) -> bool:
    return ">" in text and bool(_HTML_TAG_RE.search(text))


def _guard_report_from_result(res: PostingGuardResult) -> dict[str, Any]:
    return {
        "outcome": res.outcome.value,
        "verdict": res.verdict,
        "alarm": res.alarm,
        "counts": res.counts(),
        "findings": res.findings,
    }


def _aggregate_guard_results(results: list[PostingGuardResult]) -> dict[str, Any]:
    if len(results) == 1:
        return _guard_report_from_result(results[0])

    alarm = any(r.alarm for r in results)
    if alarm or any(r.outcome == GuardOutcome.ALARM for r in results):
        outcome = GuardOutcome.ALARM.value
    elif any(r.outcome == GuardOutcome.ERROR for r in results):
        outcome = GuardOutcome.ERROR.value
    elif all(r.outcome == GuardOutcome.REFUSED for r in results):
        outcome = GuardOutcome.REFUSED.value
    else:
        outcome = GuardOutcome.CLEAN.value

    counts: dict[str, int] = {}
    for r in results:
        for k, v in r.counts().items():
            counts[k] = counts.get(k, 0) + int(v)

    merged_findings: dict[str, Any] = {
        "hidden_blocks": [],
        "instruction_like": [],
        "invisible_chars": {},
        "invisible_flagged": 0,
        "invisible_text": [],
        "hidden_urls": [],
        "visible_url_count": 0,
        "homoglyph_runs": [],
    }
    errors: list[str] = []
    for r in results:
        findings = r.findings
        for list_key in ("hidden_blocks", "instruction_like", "invisible_text", "hidden_urls", "homoglyph_runs"):
            items = findings.get(list_key)
            if isinstance(items, list):
                merged_findings[list_key].extend(items)
        inv_chars = findings.get("invisible_chars")
        if isinstance(inv_chars, dict):
            for ch_key, cnt in inv_chars.items():
                if isinstance(cnt, (int, float)):
                    merged_findings["invisible_chars"][ch_key] = (
                        merged_findings["invisible_chars"].get(ch_key, 0) + int(cnt)
                    )
        for int_key in ("invisible_flagged", "visible_url_count"):
            val = findings.get(int_key)
            if isinstance(val, (int, float)):
                merged_findings[int_key] += int(val)
        err = findings.get("error")
        if isinstance(err, str) and err:
            errors.append(err)
    if errors:
        merged_findings["error"] = "; ".join(errors)

    verdict = next((r.verdict for r in results if r.alarm and r.verdict), None)
    if verdict is None and outcome == GuardOutcome.ERROR.value:
        verdict = next((r.verdict for r in results if r.outcome == GuardOutcome.ERROR and r.verdict), None)
    if verdict is None:
        verdict = next(
            (r.verdict for r in results if r.verdict and r.verdict != "posting_guard: clean"),
            results[0].verdict,
        )

    return {
        "outcome": outcome,
        "verdict": verdict,
        "alarm": alarm,
        "counts": counts,
        "findings": merged_findings,
    }


def _unpack_batched_guard_text(cleaned_text: str, marker: str, expected_count: int) -> list[str] | None:
    tokens = re.split(rf"(?:^|\s+){re.escape(marker)}(\d+|END)(?=\s+|$)", cleaned_text)
    if len(tokens) != 2 * expected_count + 3:
        return None
    if tokens[0].strip():
        return None
    unpacked: list[str] = []
    for idx in range(expected_count):
        label = tokens[1 + 2 * idx]
        body = tokens[2 + 2 * idx]
        if label != str(idx):
            return None
        unpacked.append(body.strip())
    if tokens[-2] != "END" or tokens[-1].strip():
        return None
    return unpacked


def _guard_json_value(
    config: WorkspaceConfig,
    data: Any,
    *,
    skip_top_level_keys: frozenset[str] = frozenset(),
) -> tuple[Any, dict[str, Any] | None]:
    html_slots: list[tuple[int, str]] = []
    plain_slots: list[tuple[int, str]] = []
    next_slot = 0

    def _collect(node: Any, *, is_top_level: bool = False) -> None:
        nonlocal next_slot
        if isinstance(node, str):
            if node.strip():
                slot = next_slot
                next_slot += 1
                if _looks_like_html(node):
                    html_slots.append((slot, node))
                else:
                    plain_slots.append((slot, node))
        elif isinstance(node, dict):
            for k, v in node.items():
                if is_top_level and k in skip_top_level_keys:
                    continue
                _collect(v)
        elif isinstance(node, list):
            for item in node:
                _collect(item)

    _collect(data, is_top_level=True)
    if next_slot == 0:
        return data, None

    cleaned_by_slot: dict[int, str] = {}
    guard_results: list[PostingGuardResult] = []

    for slot, val in html_slots:
        res = run_posting_guard(config, raw_text=val, mode="auto")
        cleaned_by_slot[slot] = res.cleaned_text
        guard_results.append(res)

    if plain_slots:
        if len(plain_slots) == 1:
            slot, val = plain_slots[0]
            res = run_posting_guard(config, raw_text=val, mode="text")
            cleaned_by_slot[slot] = res.cleaned_text
            guard_results.append(res)
        else:
            marker = f"AIJSSEP{secrets.token_hex(12)}"
            packed_parts = [f"{marker}{i}\n{val}" for i, (_, val) in enumerate(plain_slots)]
            packed_parts.append(f"{marker}END")
            packed = "\n".join(packed_parts)
            batch_res = run_posting_guard(config, raw_text=packed, mode="text")
            unpacked = (
                _unpack_batched_guard_text(batch_res.cleaned_text, marker, len(plain_slots))
                if batch_res.outcome != GuardOutcome.ERROR
                else None
            )
            if unpacked is not None:
                for (slot, _), cleaned in zip(plain_slots, unpacked):
                    cleaned_by_slot[slot] = cleaned
                guard_results.append(batch_res)
            else:
                for slot, val in plain_slots:
                    res = run_posting_guard(config, raw_text=val, mode="text")
                    cleaned_by_slot[slot] = res.cleaned_text
                    guard_results.append(res)

    cursor = 0

    def _rebuild(node: Any, *, is_top_level: bool = False) -> Any:
        nonlocal cursor
        if isinstance(node, str):
            if node.strip():
                slot = cursor
                cursor += 1
                return cleaned_by_slot[slot]
            return node
        if isinstance(node, dict):
            rebuilt: dict[Any, Any] = {}
            for k, v in node.items():
                if is_top_level and k in skip_top_level_keys:
                    rebuilt[k] = v
                else:
                    rebuilt[k] = _rebuild(v)
            return rebuilt
        if isinstance(node, list):
            return [_rebuild(item) for item in node]
        return node

    sanitized = _rebuild(data, is_top_level=True)
    return sanitized, _aggregate_guard_results(guard_results)


def run_portal_search(
    config: WorkspaceConfig,
    portal: str,
    query: str | None = None,
    location: str | None = None,
    jobage: int | None = None,
    page: int | None = None,
    limit: int | None = None,
    extra_flags: dict[str, str | bool | list[str]] | None = None,
    dedup: bool = False,
) -> dict[str, Any]:
    bun_path = find_executable("bun")
    if not bun_path:
        raise ToolExecutionError("`bun` executable was not found on PATH.")
    cli_path = _resolve_portal_cli(config, portal)

    argv: list[str] = [bun_path, "run", str(cli_path), "search", "--format", "json"]
    if query is not None:
        argv.extend(["--query", query])
    if location is not None:
        argv.extend(["--location", location])
    if jobage is not None:
        argv.extend(["--jobage", str(jobage)])
    if page is not None:
        argv.extend(["--page", str(page)])
    if limit is not None:
        argv.extend(["--limit", str(limit)])
    argv.extend(validate_extra_flags(extra_flags))

    proc = run_subprocess(argv, cwd=config.root, timeout=60.0)
    if proc.returncode != 0:
        return {
            "portal": portal,
            "ok": False,
            "exit_code": proc.returncode,
            "error": _parse_stderr_error(proc.stderr),
        }

    raw_data = _parse_json_stdout(proc.stdout, proc.stderr)
    data, guard_report = _guard_json_value(config, raw_data)
    output: dict[str, Any] = {
        "portal": portal,
        "ok": True,
        "alarm": bool(guard_report and guard_report["alarm"]),
        "guard": guard_report,
        "data": data,
    }
    if proc.stderr.strip():
        output["warnings"] = proc.stderr.strip()

    if dedup:
        results = data.get("results", []) if isinstance(data, dict) else data
        if isinstance(results, list):
            output["dedup"] = _run_temp_json_tool(
                config, "tools/scrape_state.py", ["candidates"], results
            )
    return output


def _coerce_search_spec(item: PortalSearchSpec | Mapping[str, Any]) -> PortalSearchSpec:
    if isinstance(item, PortalSearchSpec):
        raw: Mapping[str, Any] = {
            "portal": item.portal,
            "query": item.query,
            "location": item.location,
            "jobage": item.jobage,
            "page": item.page,
            "limit": item.limit,
            "extra_flags": item.extra_flags,
        }
    elif isinstance(item, Mapping):
        unknown = [str(k) for k in item if k not in _SEARCH_SPEC_FIELDS]
        if unknown:
            raise ValidationError(
                f"Unknown search spec field(s): {', '.join(sorted(unknown))}."
            )
        raw = item
    else:
        raise ValidationError(
            f"Each search spec must be a mapping or PortalSearchSpec, got {type(item).__name__}."
        )

    portal = raw.get("portal")
    if not isinstance(portal, str) or not portal.strip():
        raise ValidationError("Each search spec requires a non-empty 'portal' string.")

    for str_field in ("query", "location"):
        val = raw.get(str_field)
        if val is not None and not isinstance(val, str):
            raise ValidationError(
                f"Search spec field {str_field!r} must be a string or null, got {type(val).__name__}."
            )

    for int_field in ("jobage", "page", "limit"):
        val = raw.get(int_field)
        if val is not None and (isinstance(val, bool) or not isinstance(val, int)):
            raise ValidationError(
                f"Search spec field {int_field!r} must be an integer or null, got {type(val).__name__}."
            )

    return PortalSearchSpec(
        portal=portal.strip(),
        query=raw.get("query"),
        location=raw.get("location"),
        jobage=raw.get("jobage"),
        page=raw.get("page"),
        limit=raw.get("limit"),
        extra_flags=raw.get("extra_flags"),
    )


def _dedup_hits_by_url(hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen_urls: set[str] = set()
    unique: list[dict[str, Any]] = []
    for item in hits:
        raw_url = item.get("url")
        if isinstance(raw_url, str) and raw_url.strip():
            norm_url = raw_url.strip().rstrip("/")
            if norm_url in seen_urls:
                continue
            seen_urls.add(norm_url)
        unique.append(item)
    return unique


def run_portal_search_batch(
    config: WorkspaceConfig,
    searches: Sequence[PortalSearchSpec | dict[str, Any]],
    *,
    dedup: bool = True,
    max_workers: int = DEFAULT_BATCH_WORKERS,
) -> dict[str, Any]:
    if isinstance(searches, (str, bytes)) or not isinstance(searches, (list, tuple)):
        raise ValidationError("searches must be a non-empty list of search specs.")
    if not searches:
        raise ValidationError("searches must contain at least one search spec.")
    if len(searches) > MAX_BATCH_SEARCHES:
        raise ValidationError(
            f"searches exceeds maximum batch size of {MAX_BATCH_SEARCHES} (got {len(searches)})."
        )
    if (
        isinstance(max_workers, bool)
        or not isinstance(max_workers, int)
        or not (1 <= max_workers <= MAX_BATCH_WORKERS)
    ):
        raise ValidationError(
            f"max_workers must be an integer between 1 and {MAX_BATCH_WORKERS}, got {max_workers!r}."
        )

    specs: list[PortalSearchSpec] = []
    for item in searches:
        spec = _coerce_search_spec(item)
        _resolve_portal_cli(config, spec.portal)
        validate_extra_flags(spec.extra_flags)
        specs.append(spec)

    if not find_executable("bun"):
        raise ToolExecutionError("`bun` executable was not found on PATH.")

    portal_semaphores = {
        spec.portal: threading.Semaphore(MAX_CONCURRENT_PER_PORTAL)
        for spec in specs
    }

    def _execute_one(index: int, spec: PortalSearchSpec) -> tuple[int, PortalSearchSpec, dict[str, Any]]:
        with portal_semaphores[spec.portal]:
            try:
                outcome = run_portal_search(
                    config,
                    portal=spec.portal,
                    query=spec.query,
                    location=spec.location,
                    jobage=spec.jobage,
                    page=spec.page,
                    limit=spec.limit,
                    extra_flags=spec.extra_flags,
                    dedup=False,
                )
            except Exception as exc:
                outcome = {
                    "portal": spec.portal,
                    "ok": False,
                    "error": str(exc),
                }
        return index, spec, outcome

    with ThreadPoolExecutor(max_workers=min(max_workers, len(specs))) as executor:
        futures = [executor.submit(_execute_one, idx, spec) for idx, spec in enumerate(specs)]
        completed = [future.result() for future in futures]

    runs: list[dict[str, Any]] = []
    pooled: list[dict[str, Any]] = []
    succeeded = 0
    failed = 0
    any_alarm = False

    for idx, spec, outcome in completed:
        if outcome.get("ok"):
            data = outcome.get("data")
            raw_hits = data.get("results", []) if isinstance(data, dict) else data
            dict_hits = [h for h in raw_hits if isinstance(h, dict)] if isinstance(raw_hits, list) else []
            run_alarm = bool(outcome.get("alarm", False))
            any_alarm = any_alarm or run_alarm
            run_entry: dict[str, Any] = {
                "index": idx,
                "portal": spec.portal,
                "query": spec.query,
                "ok": True,
                "result_count": len(dict_hits),
                "alarm": run_alarm,
            }
            if outcome.get("guard") is not None:
                run_entry["guard"] = outcome["guard"]
            if outcome.get("warnings"):
                run_entry["warnings"] = outcome["warnings"]
            runs.append(run_entry)
            succeeded += 1

            for hit in dict_hits:
                tagged = dict(hit)
                tagged.setdefault("portal", spec.portal)
                tagged.setdefault("source", "cli")
                if spec.query:
                    tagged.setdefault("matched_query", spec.query)
                pooled.append(tagged)
        else:
            runs.append(
                {
                    "index": idx,
                    "portal": spec.portal,
                    "query": spec.query,
                    "ok": False,
                    "result_count": 0,
                    "alarm": False,
                    "error": outcome.get("error", "Portal search failed."),
                }
            )
            failed += 1

    dedup_summary: dict[str, Any] | None
    if dedup:
        if pooled:
            dedup_out = _run_temp_json_tool(
                config, "tools/scrape_state.py", ["candidates"], pooled
            )
            results = dedup_out.get("selected", [])
            dedup_summary = {
                "already_seen": dedup_out.get("already_seen", 0),
                "already_applied": dedup_out.get("already_applied", 0),
                "repeated_in_batch": dedup_out.get("repeated_in_batch", 0),
                "invalid": dedup_out.get("invalid", []),
            }
        else:
            results = []
            dedup_summary = {
                "already_seen": 0,
                "already_applied": 0,
                "repeated_in_batch": 0,
                "invalid": [],
            }
    else:
        results = _dedup_hits_by_url(pooled)
        dedup_summary = None

    return {
        "total_searches": len(specs),
        "succeeded": succeeded,
        "failed": failed,
        "alarm": any_alarm,
        "raw_result_count": len(pooled),
        "runs": runs,
        "dedup": dedup_summary,
        "results": results,
    }


def run_portal_detail(
    config: WorkspaceConfig,
    portal: str,
    job_id_or_url: str,
) -> dict[str, Any]:
    bun_path = find_executable("bun")
    if not bun_path:
        raise ToolExecutionError("`bun` executable was not found on PATH.")
    cli_path = _resolve_portal_cli(config, portal)
    target = (job_id_or_url or "").strip()
    if not target or "\x00" in target:
        raise ValidationError("job_id_or_url must be a non-empty string.")

    argv = [bun_path, "run", str(cli_path), "detail", target, "--format", "json"]
    proc = run_subprocess(argv, cwd=config.root, timeout=60.0)
    if proc.returncode != 0:
        return {
            "portal": portal,
            "ok": False,
            "exit_code": proc.returncode,
            "error": _parse_stderr_error(proc.stderr),
        }

    data = _parse_json_stdout(proc.stdout, proc.stderr)
    if isinstance(data, dict):
        guard_reports: dict[str, Any] = {}
        sanitized = dict(data)
        any_alarm = False
        for key in DETAIL_TEXT_FIELDS:
            val = sanitized.get(key)
            if isinstance(val, str) and val.strip():
                res = run_posting_guard(config, raw_text=val, mode="auto")
                sanitized[key] = res.cleaned_text
                guard_reports[key] = _guard_report_from_result(res)
                any_alarm = any_alarm or res.alarm

        sanitized, other_guard = _guard_json_value(
            config,
            sanitized,
            skip_top_level_keys=frozenset(guard_reports.keys()),
        )
        if other_guard is not None:
            guard_reports["other_fields"] = other_guard
            any_alarm = any_alarm or bool(other_guard["alarm"])

        return {
            "portal": portal,
            "ok": True,
            "alarm": any_alarm,
            "guard": guard_reports,
            "detail": sanitized,
        }

    sanitized, guard_report = _guard_json_value(config, data)
    return {
        "portal": portal,
        "ok": True,
        "alarm": bool(guard_report and guard_report["alarm"]),
        "guard": guard_report,
        "detail": sanitized,
    }


def scrape_state_store(
    config: WorkspaceConfig,
    jobs: list[dict[str, Any]],
) -> dict[str, Any]:
    if not isinstance(jobs, list):
        raise ValidationError("jobs must be a list of job objects.")
    return _run_temp_json_tool(config, "tools/scrape_state.py", ["store"], jobs)


def rank_candidates(
    config: WorkspaceConfig,
    include_all: bool = False,
    focus: str | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    args = ["candidates", "--limit", str(limit)]
    if include_all:
        args.append("--all")
    if focus:
        args.extend(["--focus", focus])
    proc = run_target_python(config, "tools/rank_state.py", args, timeout=30.0)
    if proc.returncode != 0:
        raise ToolExecutionError(
            f"tools/rank_state.py candidates failed (exit {proc.returncode}): "
            f"{(proc.stderr or proc.stdout).strip()}"
        )
    parsed = _parse_json_stdout(proc.stdout, proc.stderr)
    return parsed if isinstance(parsed, dict) else {"result": parsed}


def rank_sweep(
    config: WorkspaceConfig,
    write: bool = False,
    exclude: list[str] | None = None,
) -> dict[str, Any]:
    args = ["sweep"]
    if write:
        args.append("--write")
    if exclude:
        args.extend(["--exclude", ",".join(str(k).strip() for k in exclude if str(k).strip())])
    proc = run_target_python(config, "tools/rank_state.py", args, timeout=30.0)
    if proc.returncode != 0:
        raise ToolExecutionError(
            f"tools/rank_state.py sweep failed (exit {proc.returncode}): "
            f"{(proc.stderr or proc.stdout).strip()}"
        )
    parsed = _parse_json_stdout(proc.stdout, proc.stderr)
    return parsed if isinstance(parsed, dict) else {"result": parsed}


def rank_apply(
    config: WorkspaceConfig,
    results: list[dict[str, Any]],
    dry_run: bool = False,
) -> dict[str, Any]:
    if not isinstance(results, list):
        raise ValidationError("results must be a list of scoring objects.")
    extra = ["--dry-run"] if dry_run else []
    return _run_temp_json_tool(
        config, "tools/rank_state.py", ["apply"], results, extra_args=extra
    )
