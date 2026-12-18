"""DepGuard MCP server: tool definitions.

Every tool is read-only except validate_upgrade, which needs an approval token before it installs
packages or runs tests. Nothing writes to the project directory.
"""

from __future__ import annotations

import argparse
import functools
import logging
from typing import Annotated, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from . import __version__, breaking, compat, planner, project, resolver, scan, validate
from . import graph as graph_mod
from .config import Settings, set_settings
from .errors import DepGuardError
from .models import (
    BreakingReport,
    CompatibleVersions,
    ConflictExplanation,
    GraphResult,
    ScanResult,
    UpgradePlan,
    UpgradeResult,
    ValidationResult,
)
from .pypi import get_pypi
from .security import redact, resolve_project_path

log = logging.getLogger("depguard")

INSTRUCTIONS = """\
DepGuard answers Python dependency upgrade questions with resolver output (uv), PyPI metadata,
static analysis and test runs, never with guesses.
- Start with scan_dependencies to see what is installed and outdated.
- check_upgrade / simulate_upgrade preview changes without touching the project.
- explain_conflict and find_compatible_versions explain and work around conflicts.
- check_breaking_changes finds removed or changed APIs that the project's code uses.
- validate_upgrade runs tests before and after. It first returns an approval token and a list of
  actions: show them to the user and only call again with the token if the user agrees.
Every result separates dependency compatibility (resolver) from application compatibility (code).
"""

mcp = FastMCP("depguard", instructions=INSTRUCTIONS, version=__version__)

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True)

ProjectPath = Annotated[
    str, Field(description="Absolute path to the project directory (must be an allowed root)")
]


def _tool(fn):
    """Turn DepGuard errors into clear tool errors with secrets redacted."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except DepGuardError as exc:
            raise ToolError(redact(str(exc))) from exc
        except Exception as exc:  # pragma: no cover - last resort, keep the server alive
            log.exception("unexpected error in %s", fn.__name__)
            raise ToolError(redact(f"Unexpected error in {fn.__name__}: {exc}")) from exc

    return wrapper


def _load(path: str) -> project.Project:
    return project.load(resolve_project_path(path))


@mcp.tool(annotations=READ_ONLY)
@_tool
def scan_dependencies(
    project_path: ProjectPath,
    check_outdated: Annotated[
        bool, Field(description="Look up the latest version of every package on PyPI")
    ] = True,
) -> ScanResult:
    """List direct and transitive dependencies, their versions and sources, and which are outdated.

    Reads requirements.txt, pyproject.toml and uv.lock. Read-only.
    """
    p = _load(project_path)
    return scan.scan(p, get_pypi() if check_outdated else None, check_outdated)


@mcp.tool(annotations=READ_ONLY)
@_tool
def get_dependency_graph(
    project_path: ProjectPath,
    package: Annotated[
        str | None,
        Field(description="Focus on one package: who depends on it, what it needs, constraints"),
    ] = None,
) -> GraphResult:
    """Show how packages depend on each other and what upgrading one package would affect."""
    p = _load(project_path)
    base = compat._require_baseline(p)
    return graph_mod.describe(p, base, package, get_pypi() if package else None)


@mcp.tool(annotations=READ_ONLY)
@_tool
def check_upgrade(
    project_path: ProjectPath,
    package: Annotated[str, Field(description="Package to upgrade")],
    version: Annotated[
        str | None, Field(description="Target version; omit for the newest allowed")
    ] = None,
    hold_others: Annotated[
        bool, Field(description="Fail rather than move any other package")
    ] = False,
) -> UpgradeResult:
    """Can this one package be upgraded? Returns every package that would change, the manifest
    edits needed, or the conflict with uv's explanation. Never modifies the project."""
    p = _load(project_path)
    return compat.simulate(p, {package: version}, get_pypi(), hold_others=hold_others)


@mcp.tool(annotations=READ_ONLY)
@_tool
def simulate_upgrade(
    project_path: ProjectPath,
    upgrades: Annotated[
        dict[str, str | None],
        Field(description='Package -> target version, e.g. {"flask": "3.0.0", "requests": null}'),
    ],
    hold_others: bool = False,
    include_lockfile: Annotated[
        bool, Field(description="Include the full resolved pin list in the response")
    ] = False,
) -> UpgradeResult:
    """Preview several upgrades together in a temporary copy: changed packages, required manifest
    edits and, optionally, the resulting pins. Never modifies the project."""
    p = _load(project_path)
    return compat.simulate(p, upgrades, get_pypi(), hold_others, include_preview=include_lockfile)


@mcp.tool(annotations=READ_ONLY)
@_tool
def find_compatible_versions(
    project_path: ProjectPath,
    package: str,
    hold_others: Annotated[
        bool, Field(description="Only versions that need no other package to move")
    ] = False,
    include_prereleases: bool = False,
) -> CompatibleVersions:
    """Newest version of a package that resolves with the project's other dependencies, verified
    by the resolver, plus why newer versions are blocked."""
    p = _load(project_path)
    return compat.find_compatible(p, package, get_pypi(), hold_others, include_prereleases)


@mcp.tool(annotations=READ_ONLY)
@_tool
def explain_conflict(
    project_path: ProjectPath,
    package: str,
    version: Annotated[str | None, Field(description="Version that fails; omit for latest")] = None,
) -> ConflictExplanation:
    """Why can't this package be upgraded? Names who requires what, gives uv's derivation and
    suggests verified fixes (for example upgrading the blocking parent too)."""
    p = _load(project_path)
    return compat.explain(p, package, version, get_pypi())


@mcp.tool(annotations=READ_ONLY)
@_tool
def check_breaking_changes(
    project_path: ProjectPath,
    package: str,
    to_version: Annotated[str | None, Field(description="Target version; omit for latest")] = None,
    from_version: Annotated[
        str | None, Field(description="Current version; omit to use the resolved one")
    ] = None,
) -> BreakingReport:
    """Removed, renamed or changed APIs between two versions that the project's code actually
    uses, with file:line, from static analysis of both releases and the changelog. Downloads the
    two distributions to a cache but never installs or imports them."""
    p = _load(project_path)
    pypi = get_pypi()
    base = compat._require_baseline(p)
    target = to_version or pypi.latest(package)
    if not target:
        raise DepGuardError(f"No releases of {package} found.")
    return breaking.analyze(
        p, package, target, from_version, pypi, base.pins.get(package.lower().replace("_", "-"))
    )


@mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)
)
@_tool
def validate_upgrade(
    project_path: ProjectPath,
    upgrades: Annotated[dict[str, str | None], Field(description="Package -> target version")],
    approval_token: Annotated[
        str | None,
        Field(
            description="Token from a previous call. Only pass it after the user approved the "
            "listed actions."
        ),
    ] = None,
    test_command: Annotated[
        list[str] | None, Field(description='Defaults to ["python", "-m", "pytest", "-q"]')
    ] = None,
    isolation: Literal["venv", "docker"] = "venv",
    python: Annotated[str | None, Field(description="Python version for the environments")] = None,
) -> ValidationResult:
    """Run the project's tests before and after the upgrade in isolated temporary copies and
    report per-test differences. The first call only returns the actions and an approval token;
    nothing is installed or executed until it is called again with that token."""
    p = _load(project_path)
    return validate.validate(p, upgrades, test_command, approval_token, isolation, python)


@mcp.tool(annotations=READ_ONLY)
@_tool
def generate_upgrade_plan(
    project_path: ProjectPath,
    include_major: Annotated[bool, Field(description="Plan major version upgrades too")] = True,
    packages: Annotated[
        list[str] | None, Field(description="Limit the plan to these direct dependencies")
    ] = None,
) -> UpgradePlan:
    """Resolver-verified plan to bring outdated direct dependencies up to date in low-risk steps,
    with the fewest unrequested changes, and what cannot move yet and why."""
    p = _load(project_path)
    return planner.plan(p, get_pypi(), include_major, packages)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="depguard-mcp", description=__doc__)
    parser.add_argument(
        "--root",
        action="append",
        default=[],
        help="Allowed project root (repeatable). Default: current directory.",
    )
    parser.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--version", action="version", version=__version__)
    args = parser.parse_args(argv)
    set_settings(Settings.from_env(args.root))
    logging.basicConfig(level=logging.WARNING)
    if args.transport == "http":
        mcp.run(transport="http", host=args.host, port=args.port, show_banner=False)
    else:
        mcp.run(show_banner=False)


__all__ = ["main", "mcp", "resolver"]


if __name__ == "__main__":
    main()
