from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

from ai_job_search_mcp import __version__

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_release_metadata_versions_and_mcp_registry_contract() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    server = json.loads((REPO_ROOT / "server.json").read_text(encoding="utf-8"))
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")

    project = pyproject["project"]
    assert project["version"] == __version__
    assert server["version"] == __version__
    assert len(server["description"]) <= 100

    pypi_packages = [p for p in server["packages"] if p["registryType"] == "pypi"]
    assert len(pypi_packages) == 1
    assert pypi_packages[0]["identifier"] == project["name"]
    assert pypi_packages[0]["version"] == __version__
    assert pypi_packages[0]["transport"]["type"] == "stdio"

    marker_pattern = rf"mcp-name:\s+{re.escape(server['name'])}(?:\s|-->|$)"
    assert re.search(marker_pattern, readme), (
        f"README.md must contain an MCP Registry verification marker for {server['name']}"
    )
