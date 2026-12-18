"""Compatibility analysis: simulate upgrades, find compatible versions, explain conflicts."""

from __future__ import annotations

from packaging.markers import default_environment
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from . import graph as graph_mod
from . import resolver
from .errors import DepGuardError
from .models import (
    Blocker,
    Compatibility,
    CompatibleVersions,
    ConflictExplanation,
    ConflictInfo,
    Evidence,
    UpgradeResult,
    VersionCheck,
)
from .project import ROOT, Project
from .pypi import PyPI
from .resolver import Conflict, Resolution

_MAX_PARENT_SCAN = 15


def _require_baseline(project: Project) -> Resolution:
    base = resolver.baseline(project)
    if isinstance(base, Conflict):
        raise DepGuardError(
            "The project's current dependencies do not resolve, so upgrades cannot be compared. "
            f"uv says:\n{base.derivation}"
        )
    return base


def _uv_evidence(outcome) -> Evidence:
    cached = " (cached)" if outcome.from_cache else ""
    return Evidence(
        source="uv", detail=f"resolved in {outcome.seconds}s{cached}", ref=outcome.command
    )


# ---------------------------------------------------------------- simulate / check


def simulate(
    project: Project,
    upgrades: dict[str, str | None],
    pypi: PyPI | None,
    hold_others: bool = False,
    include_preview: bool = False,
) -> UpgradeResult:
    upgrades = {canonicalize_name(k): (v or None) for k, v in upgrades.items()}
    if not upgrades:
        raise DepGuardError("Give at least one package to upgrade.")
    base = _require_baseline(project)
    warnings = list(project.warnings) + resolver.drift(project, base)
    # "Newest allowed" means nothing for an exact pin: the pin is what is allowed. Use the
    # latest release instead, so the answer says what moving the pin would take.
    for name, version in list(upgrades.items()):
        pins = [d for d in project.declared(name) if d.exact_pin]
        if version is None and pins and pypi is not None:
            latest = pypi.latest(name)
            if latest and latest != pins[0].exact_pin:
                upgrades[name] = latest
                warnings.append(
                    f"{name} is pinned to {pins[0].exact_pin} in {pins[0].source}; checking the "
                    f"latest release, {latest}."
                )
    for name in upgrades:
        if name not in base.pins:
            warnings.append(f"{name} is not currently installed; it will be added.")
    outcome = resolver.resolve(project, upgrades, hold_others=hold_others)
    requested_text = ", ".join(
        f"{n}=={v}" if v else f"{n} (newest allowed)" for n, v in upgrades.items()
    )

    if isinstance(outcome, Conflict):
        blockers = _blockers(project, base, upgrades, pypi) if pypi else []
        held = " with all other packages held" if hold_others else ""
        return UpgradeResult(
            summary=f"Cannot upgrade to {requested_text}{held}: the resolver found a conflict.",
            requested=upgrades,
            compatibility=Compatibility(
                dependency="conflict",
                application="untested",
                note="No consistent set of versions exists for this request.",
            ),
            conflict=ConflictInfo(
                derivation=outcome.derivation,
                packages_involved=outcome.packages,
                blockers=blockers,
            ),
            manifest_edits=outcome.manifest_edits,
            evidence=[_uv_evidence(outcome)],
            warnings=warnings,
            next_steps=[
                "Call explain_conflict for fixes, or find_compatible_versions for the newest "
                "version that does resolve."
            ],
        )

    changes = resolver.diff(base, outcome, set(upgrades))
    unrequested = [c for c in changes if not c.requested]
    for name, version in upgrades.items():
        if version and outcome.pins.get(name) != version:
            warnings.append(f"Resolver chose {name}=={outcome.pins.get(name)}, not {version}.")
    downgrades = [c for c in unrequested if c.kind == "downgrade"]
    if downgrades:
        warnings.append(
            "Downgrade: to satisfy the request the resolver moves "
            + ", ".join(f"{c.name} {c.before} -> {c.after}" for c in downgrades)
            + " backwards. Check this is acceptable, or use hold_others=true."
        )
    majors = [c.name for c in changes if c.bump == "major"]
    if not changes:
        summary = f"{requested_text}: already at the requested version; nothing changes."
    else:
        moved = ", ".join(f"{c.name} {c.before or '-'} -> {c.after or '-'}" for c in changes[:8])
        more = f" (+{len(changes) - 8} more)" if len(changes) > 8 else ""
        summary = (
            f"Dependency-compatible. {len(changes)} package(s) change, {len(unrequested)} not "
            f"requested: {moved}{more}."
        )
    next_steps = []
    if majors:
        next_steps.append(
            f"Major version change for {', '.join(majors)}: run check_breaking_changes."
        )
    next_steps.append("Run validate_upgrade to compare test results before and after.")
    return UpgradeResult(
        summary=summary,
        requested=upgrades,
        compatibility=Compatibility(
            dependency="compatible",
            application="untested",
            note="Resolution succeeded. Application behaviour is not checked until "
            "check_breaking_changes or validate_upgrade runs.",
        ),
        changes=changes,
        unrequested_changes=len(unrequested),
        manifest_edits=outcome.manifest_edits,
        lockfile_preview=outcome.preview if include_preview else None,
        evidence=[_uv_evidence(outcome)],
        warnings=warnings,
        next_steps=next_steps,
    )


# ---------------------------------------------------------------- blockers


def _env(project: Project) -> dict[str, str]:
    env = default_environment()
    py = resolver.min_python(project.requires_python)
    if py:
        env["python_version"] = py
        env["python_full_version"] = f"{py}.0"
    return env


def _applies(req: Requirement, env: dict[str, str]) -> bool:
    if req.marker is None:
        return True
    try:
        return req.marker.evaluate({**env, "extra": ""})
    except Exception:
        return True


def _blockers(
    project: Project, base: Resolution, upgrades: dict[str, str | None], pypi: PyPI
) -> list[Blocker]:
    g = graph_mod.build(project, base)
    env = _env(project)
    out: list[Blocker] = []
    for name, version in upgrades.items():
        if not version:
            continue
        try:
            target = Version(version)
        except InvalidVersion:
            continue
        # 1. Parents whose requirement on `name` excludes the target version.
        constraints, _ = graph_mod.parent_constraints(g, project, name, pypi)
        for c in constraints:
            if c.specifier in ("(any)", "") or c.specifier.startswith("@"):
                continue
            if c.parent.startswith(ROOT):
                continue  # the package's own declaration is a manifest edit, not a blocker
            if not SpecifierSet(c.specifier).contains(target, prereleases=True):
                who = c.parent
                out.append(
                    Blocker(
                        package=who,
                        version=c.parent_version,
                        requires=f"{name}{c.specifier}",
                        reason=f"{who}{'==' + c.parent_version if c.parent_version else ''} "
                        f"allows only {name}{c.specifier}, which excludes {version}",
                    )
                )
        # 2. The target's own requirements versus pins and declared specifiers.
        try:
            reqs = pypi.requirements(name, version)
            requires_python = pypi.version_info(name, version)["requires_python"]
        except DepGuardError:
            continue
        for req in reqs:
            if not _applies(req, env):
                continue
            dep = canonicalize_name(req.name)
            if dep in upgrades:
                continue
            for declared in project.declared(dep):
                spec = declared.specifier
                if (
                    spec
                    and not spec.startswith("@")
                    and _disjoint(spec, str(req.specifier), dep, pypi)
                ):
                    out.append(
                        Blocker(
                            package=f"{ROOT} ({declared.source})",
                            requires=f"{dep}{spec}",
                            reason=f"{name}=={version} needs {dep}{req.specifier}, but your "
                            f"manifest declares {dep}{spec}",
                        )
                    )
            pinned = base.pins.get(dep)
            if pinned and req.specifier and not req.specifier.contains(pinned, prereleases=True):
                out.append(
                    Blocker(
                        package=f"{name}",
                        version=version,
                        requires=f"{dep}{req.specifier}",
                        reason=f"{name}=={version} needs {dep}{req.specifier}; current {dep} is "
                        f"{pinned}, so {dep} must move too",
                    )
                )
        # 3. Python version.
        py = resolver.min_python(project.requires_python)
        if requires_python and py and Version(py) not in SpecifierSet(requires_python):
            out.append(
                Blocker(
                    package=name,
                    version=version,
                    requires=f"python{requires_python}",
                    reason=f"{name}=={version} requires Python {requires_python}; the project "
                    f"supports Python {project.requires_python}",
                )
            )
    return _dedupe(out)


def _disjoint(declared: str, required: str, dep: str, pypi: PyPI) -> bool:
    """True if no released version of `dep` satisfies both specifiers."""
    if not required:
        return False
    a, b = SpecifierSet(declared), SpecifierSet(required)
    try:
        versions = pypi.versions(dep)
    except DepGuardError:
        return False
    return not any(v in a and v in b for v in versions)


def _dedupe(blockers: list[Blocker]) -> list[Blocker]:
    seen, out = set(), []
    for b in blockers:
        key = (b.package, b.requires)
        if key not in seen:
            seen.add(key)
            out.append(b)
    return out


# ---------------------------------------------------------------- find compatible


def candidates(
    project: Project, name: str, pypi: PyPI, include_prereleases: bool
) -> tuple[list[Version], list[VersionCheck]]:
    """Released versions, minus those whose Requires-Python excludes the project."""
    py = resolver.min_python(project.requires_python)
    keep: list[Version] = []
    dropped: list[VersionCheck] = []
    for v in pypi.versions(name, include_prereleases):
        rp = pypi.release_requires_python(name, str(v))
        if py and rp:
            try:
                ok = Version(py) in SpecifierSet(rp)
            except Exception:
                ok = True
            if not ok:
                dropped.append(
                    VersionCheck(
                        version=str(v),
                        compatible=False,
                        reason=f"requires Python {rp}; project supports {project.requires_python}",
                    )
                )
                continue
        keep.append(v)
    return keep, dropped


def find_compatible(
    project: Project,
    name: str,
    pypi: PyPI,
    hold_others: bool = False,
    include_prereleases: bool = False,
    max_checks: int = 8,
) -> CompatibleVersions:
    name = canonicalize_name(name)
    base = _require_baseline(project)
    current = base.pins.get(name)
    versions, dropped = candidates(project, name, pypi, include_prereleases)
    latest = str(versions[-1]) if versions else None
    checks: list[VersionCheck] = []
    evidence: list[Evidence] = [
        Evidence(
            source="pypi",
            detail=f"{len(versions)} candidate releases of {name}",
            ref=f"{pypi.base}/pypi/{name}/json",
        )
    ]
    warnings: list[str] = []

    declared = project.declared(name)
    within = None
    specs = [d.specifier for d in declared if d.specifier and not d.specifier.startswith("@")]
    if specs:  # every declaration and constraint line must allow it
        spec = SpecifierSet(",".join(specs))
        allowed = [v for v in versions if v in spec]
        within = str(allowed[-1]) if allowed else None

    cur_v = Version(current) if current else None
    newer = [v for v in versions if cur_v is None or v > cur_v]
    if not newer:
        return CompatibleVersions(
            summary=f"{name} {current} is already the newest release.",
            package=name,
            current=current,
            latest=latest,
            latest_compatible=current,
            latest_within_declared=within,
            hold_others=hold_others,
            checks=dropped[-3:],
            compatibility=Compatibility(dependency="compatible", application="untested"),
            evidence=evidence,
        )

    def ok(v: Version) -> bool:
        outcome = resolver.resolve(project, {name: str(v)}, hold_others=hold_others)
        good = isinstance(outcome, Resolution)
        reason = "resolves" if good else _first_line(outcome.derivation)
        checks.append(VersionCheck(version=str(v), compatible=good, reason=reason))
        evidence.append(_uv_evidence(outcome))
        return good

    best: Version | None = None
    if ok(newer[-1]):
        best = newer[-1]
    else:
        # Binary search: assumes that if version N resolves, older ones mostly do too.
        lo, hi = 0, len(newer) - 2
        budget = max_checks - 1
        while lo <= hi and budget > 0:
            mid = (lo + hi) // 2
            budget -= 1
            if ok(newer[mid]):
                best = newer[mid]
                lo = mid + 1
            else:
                hi = mid - 1
        if lo <= hi:
            warnings.append(
                f"Stopped after {max_checks} resolver checks; a version between "
                f"{newer[lo]} and {newer[hi]} may also work."
            )
        warnings.append(
            "Search assumes newer versions are at least as hard to resolve as older ones; "
            "the versions listed in checks are verified."
        )

    best_s = str(best) if best else None
    if best_s == latest:
        summary = f"The latest {name} ({latest}) is compatible with your dependencies."
    elif best_s:
        summary = (
            f"Newest compatible {name} is {best_s} (current {current}, latest {latest}). "
            f"{latest} is blocked: {checks[0].reason}"
        )
    else:
        summary = f"No newer version of {name} than {current} resolves with your dependencies."
    if hold_others:
        summary += " (all other packages held at their current versions)"
    return CompatibleVersions(
        summary=summary,
        package=name,
        current=current,
        latest=latest,
        latest_compatible=best_s or current,
        latest_within_declared=within,
        hold_others=hold_others,
        checks=checks + dropped[-3:],
        compatibility=Compatibility(
            dependency="compatible" if best_s else "conflict",
            application="untested",
            note="Verified by the resolver only.",
        ),
        evidence=evidence,
        warnings=warnings,
    )


def _first_line(text: str) -> str:
    for line in text.splitlines():
        line = line.strip()
        if line.startswith(("cause:", "Because", "╰─▶")) or "Because" in line:
            return line.replace("cause:", "").replace("╰─▶", "").strip()[:300]
    return text.strip().splitlines()[-1][:300] if text.strip() else "conflict"


# ---------------------------------------------------------------- explain


def explain(project: Project, name: str, version: str | None, pypi: PyPI) -> ConflictExplanation:
    name = canonicalize_name(name)
    version = version or pypi.latest(name)
    if not version:
        raise DepGuardError(f"No releases of {name} found.")
    base = _require_baseline(project)
    outcome = resolver.resolve(project, {name: version})
    evidence = [_uv_evidence(outcome)]
    if isinstance(outcome, Resolution):
        changes = resolver.diff(base, outcome, {name})
        return ConflictExplanation(
            summary=f"No conflict: {name}=={version} resolves ({len(changes)} package(s) change).",
            package=name,
            version=version,
            conflict=False,
            evidence=evidence,
            suggestions=["Use check_upgrade to see the exact changes."],
        )

    blockers = _blockers(project, base, {name: version}, pypi)
    suggestions: list[str] = []
    for b in blockers:
        if b.package.startswith(ROOT):
            suggestions.append(
                f"Relax '{b.requires}' in {b.package[len(ROOT) + 2 : -1]}: {b.reason}."
            )
        elif b.requires.startswith("python"):
            suggestions.append(f"Raise requires-python or stay below {name} {version}: {b.reason}.")
        elif b.package != name and b.version:
            fix = _parent_fix(project, b.package, name, version, pypi)
            if fix:
                suggestions.append(fix)
            else:
                suggestions.append(
                    f"No released {b.package} allows {name}=={version} yet; "
                    f"stay on an older {name}."
                )
    suggestions.append(
        f"Call find_compatible_versions('{name}') for the newest version that resolves today."
    )
    culprits = sorted({b.package for b in blockers})
    summary = (
        f"{name}=={version} conflicts with: {', '.join(culprits)}."
        if culprits
        else f"{name}=={version} conflicts; see uv's derivation for the chain."
    )
    for b in blockers:
        evidence.append(Evidence(source="pypi", detail=b.reason, ref=b.requires))
    return ConflictExplanation(
        summary=summary,
        package=name,
        version=version,
        conflict=True,
        blockers=blockers,
        suggestions=_unique(suggestions),
        derivation=outcome.derivation,
        evidence=evidence,
    )


def _parent_fix(project: Project, parent: str, name: str, version: str, pypi: PyPI) -> str | None:
    """Newest release of `parent` whose metadata allows name==version, verified by the resolver."""
    target = Version(version)
    try:
        releases = list(reversed(pypi.versions(parent)))[:_MAX_PARENT_SCAN]
    except DepGuardError:
        return None
    for rel in releases:
        try:
            reqs = pypi.requirements(parent, str(rel))
        except DepGuardError:
            continue
        specs = [r.specifier for r in reqs if canonicalize_name(r.name) == name]
        if specs and not all(s.contains(target, prereleases=True) for s in specs):
            continue
        outcome = resolver.resolve(project, {name: version, parent: str(rel)})
        if isinstance(outcome, Resolution):
            edits = [e for e in outcome.manifest_edits if e.package == parent]
            note = f"; this needs '{edits[0].current}' relaxed in {edits[0].file}" if edits else ""
            return (
                f"Upgrade {parent} to {rel} together with {name}=={version} (verified by uv){note}."
            )
        return (
            f"{parent} {rel} allows {name}=={version}, but the pair still conflicts elsewhere; "
            "run check_upgrade with both to see why."
        )
    return None


def _unique(items: list[str]) -> list[str]:
    seen: set[str] = set()
    return [x for x in items if not (x in seen or seen.add(x))]
