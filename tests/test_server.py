import asyncio

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from depguard.server import mcp

EXPECTED = {
    "scan_dependencies",
    "get_dependency_graph",
    "check_upgrade",
    "find_compatible_versions",
    "explain_conflict",
    "simulate_upgrade",
    "check_breaking_changes",
    "validate_upgrade",
    "generate_upgrade_plan",
}


def _run(coro):
    return asyncio.run(coro)


def test_tools_registered_with_annotations():
    async def go():
        async with Client(mcp) as client:
            return await client.list_tools()

    tools = {t.name: t for t in _run(go())}
    assert set(tools) == EXPECTED
    for name, tool in tools.items():
        assert tool.annotations.readOnlyHint is (name != "validate_upgrade")
        assert tool.outputSchema is not None


def test_outside_root_is_a_clear_tool_error(tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside")

    async def go():
        async with Client(mcp) as client:
            await client.call_tool("scan_dependencies", {"project_path": str(outside)})

    with pytest.raises(ToolError, match="outside the allowed project roots"):
        _run(go())


@pytest.mark.network
def test_check_upgrade_over_mcp(fixture_copy):
    root = fixture_copy("req_flask")

    async def go():
        async with Client(mcp) as client:
            return await client.call_tool(
                "check_upgrade", {"project_path": str(root), "package": "flask", "version": "3.0.0"}
            )

    result = _run(go())
    data = result.structured_content
    assert data["compatibility"]["dependency"] == "compatible"
    assert data["compatibility"]["application"] == "untested"
