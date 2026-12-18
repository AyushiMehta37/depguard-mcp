"""scan_dependencies: direct, transitive and outdated packages with their sources."""

from __future__ import annotations

from packaging.version import InvalidVersion, Version

from . import compat, resolver
from .models import Evidence, Package, ScanResult
from .planner import _latest_map
from .project import ROOT, Project
from .pypi import PyPI


def scan(project: Project, pypi: PyPI | None, check_outdated: bool = True) -> ScanResult:
    base = compat._require_baseline(project)
    warnings = list(project.warnings) + resolver.drift(project, base)
    declared = {}
    for dep in project.direct:
        declared.setdefault(dep.name, dep)
    constrained = {c.name: c for c in project.constraints}
    latest = _latest_map(sorted(base.pins), pypi) if (check_outdated and pypi) else {}
    packages: list[Package] = []
    for name in sorted(base.pins):
        version = base.pins[name]
        dep = declared.get(name)
        new = latest.get(name)
        outdated = kind = None
        if new:
            try:
                outdated = Version(new) > Version(version)
            except InvalidVersion:
                outdated = None
            kind = resolver.bump_kind(version, new) if outdated else None
        packages.append(
            Package(
                name=name,
                version=version,
                direct=dep is not None,
                declared=_declared_text(dep, constrained.get(name)),
                source=dep.source if dep else None,
                group=dep.group if dep else None,
                latest=new,
                outdated=outdated,
                update_kind=kind,
                required_by=[p for p in base.parents(name) if p != ROOT],
            )
        )
    for name, dep in declared.items():
        if name not in base.pins:
            warnings.append(
                f"{name} is declared ({dep.source}, {dep.group}) but not in the "
                "resolution (marker excludes it, or it is in an extra/group not "
                "resolved here)."
            )
    direct = sum(1 for p in packages if p.direct)
    outdated_pkgs = [p for p in packages if p.outdated]
    od_direct = [p.name for p in outdated_pkgs if p.direct]
    summary = (
        f"{project.kind} project: {direct} direct and {len(packages) - direct} transitive packages."
    )
    if check_outdated and pypi:
        summary += (
            f" {len(outdated_pkgs)} outdated ({len(od_direct)} direct"
            + (f": {', '.join(od_direct[:10])}" if od_direct else "")
            + ")."
        )
    evidence = [
        Evidence(
            source="uv.lock" if project.kind == "uv" else "uv",
            detail=f"{len(packages)} resolved packages",
            ref=base.command,
        )
    ]
    if latest:
        evidence.append(
            Evidence(
                source="pypi",
                detail=f"latest versions for {len(latest)} packages (cached up to 1 h)",
            )
        )
    return ScanResult(
        summary=summary,
        project=str(project.root),
        kind=project.kind,
        files=project.files,
        requires_python=project.requires_python,
        direct_count=direct,
        transitive_count=len(packages) - direct,
        outdated_count=len(outdated_pkgs) if (check_outdated and pypi) else None,
        packages=packages,
        warnings=warnings,
        evidence=evidence,
    )


def _declared_text(dep, con) -> str | None:
    text = (dep.specifier or "(any)") if dep else None
    if con is not None:
        pinned = f"constraint {con.specifier} ({con.source})"
        text = f"{text}; {pinned}" if text else pinned
    return text
