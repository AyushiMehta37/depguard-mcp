"""Regenerate the example responses in this folder from the test fixtures.

    uv run python examples/generate.py

Each file is the real structured output of one MCP tool call.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
from pathlib import Path

from fastmcp import Client

from depguard.config import Settings, set_settings
from depguard.server import mcp

HERE = Path(__file__).resolve().parent
FIXTURES = HERE.parent / "tests" / "fixtures"

CALLS = [
    ("scan_dependencies", "req_flask", {}),
    ("get_dependency_graph", "req_flask", {"package": "werkzeug"}),
    ("check_upgrade", "req_flask", {"package": "flask", "version": "3.0.0"}),
    ("explain_conflict", "req_conflict", {"package": "urllib3", "version": "2.0.0"}),
    ("find_compatible_versions", "req_conflict", {"package": "urllib3"}),
    ("check_breaking_changes", "req_flask", {"package": "werkzeug", "to_version": "3.0.0"}),
    ("generate_upgrade_plan", "req_conflict", {}),
    ("validate_upgrade", "pkg_regression", {"upgrades": {"packaging": "22.0"}}),
]


async def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp).resolve()
        set_settings(Settings(allowed_roots=[work]))
        async with Client(mcp) as client:
            for tool, fixture, args in CALLS:
                root = work / fixture
                if not root.exists():
                    shutil.copytree(FIXTURES / fixture, root)
                result = await client.call_tool(tool, {"project_path": str(root), **args})
                text = json.dumps(result.structured_content, indent=2).replace(str(work), "<tmp>")
                (HERE / f"{tool}.json").write_text(text + "\n")
                print(f"{tool}: {result.structured_content.get('summary', '')}")


if __name__ == "__main__":
    asyncio.run(main())
