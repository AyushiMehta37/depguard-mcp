"""Upgrade planning: newest compatible versions for outdated direct dependencies, in safe steps."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from packaging.version import InvalidVersion, Version

from . import compat, resolver
from .errors import DepGuardError
from .models import (
    Compatibility,
    Evidence,
    ManifestEdit,
    PlanStep,
    SkippedUpgrade,
    UpgradePlan,
)
from .project import Project
from .pypi import PyPI
from .resolver import Conflict, Resolution, bump_kind

_RANK = {"patch": 0, "other": 0, "minor": 1, "major": 2}


def _latest_map(names: list[str], pypi: PyPI) -> dict[str, str | None]:
    def one(name: str) -> tuple[str, str | None]:
        try:
            return name, pypi.latest(name)
        except DepGuardError:
            return name, None

    with ThreadPoolExecutor(max_workers=8) as pool:
        return dict(pool.map(one, names))


def plan(
    project: Project,
    pypi: PyPI,
    include_major: bool = True,
    packages: list[str] | None = None,
    max_packages: int = 25,
) -> UpgradePlan:
    base = compat._require_baseline(project)
    warnings = list(project.warnings) + resolver.drift(project, base)
    direct = sorted(n for n in project.direct_names() if n in base.pins)
    if packages:
        wanted = {p.lower().replace("_", "-") for p in packages}
        direct = [n for n in direct if n in wanted]
    latest = _latest_map(direct, pypi)

    outdated: list[tuple[str, str, str]] = []
    up_to_date: list[str] = []
    for name in direct:
        cur, new = base.pins[name], latest.get(name)
        try:
            if new and Version(new) > Version(cur):
                outdated.append((name, cur, new))
            else:
                up_to_date.append(name)
        except InvalidVersion:
            warnings.append(f"Cannot compare versions for {name} ({cur} vs {new}).")
    if len(outdated) > max_packages:
        warnings.append(
            f"{len(outdated)} outdated packages; planning the first {max_packages}. "
            "Pass packages=[...] to choose."
        )
        outdated = outdated[:max_packages]

    # Per package: newest version that resolves on its own.
    targets: dict[str, str] = {}
    skipped: list[SkippedUpgrade] = []
    single_changes: dict[str, int] = {}
    edits: dict[str, list[ManifestEdit]] = {}
    evidence: list[Evidence] = []

    def evaluate(item: tuple[str, str, str]):
        name, cur, new = item
        if not include_major and bump_kind(cur, new) == "major":
            versions = [
                v for v in pypi.versions(name) if v.major == Version(cur).major and v > Version(cur)
            ]
            if not versions:
                return name, cur, new, None, None, "only a major upgrade is available"
            new = str(versions[-1])
        outcome = resolver.resolve(project, {name: new})
        if isinstance(outcome, Resolution):
            return name, cur, new, new, outcome, None
        found = compat.find_compatible(project, name, pypi, max_checks=5)
        best = found.latest_compatible
        if best and best != cur:
            outcome = resolver.resolve(project, {name: best})
            if isinstance(outcome, Resolution):
                return name, cur, new, best, outcome, None
        return name, cur, new, None, None, found.checks[0].reason if found.checks else "conflict"

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(evaluate, outdated))
    for name, cur, new, best, outcome, reason in results:
        if best is None:
            skipped.append(
                SkippedUpgrade(
                    package=name,
                    current=cur,
                    latest=new,
                    best_compatible=None,
                    reason=reason or "conflict",
                )
            )
            continue
        if best != latest.get(name):
            skipped.append(
                SkippedUpgrade(
                    package=name,
                    current=cur,
                    latest=latest.get(name),
                    best_compatible=best,
                    reason=f"latest {latest.get(name)} conflicts; planning {best} instead",
                )
            )
        targets[name] = best
        changes = resolver.diff(base, outcome, {name})
        single_changes[name] = sum(1 for c in changes if not c.requested)
        edits[name] = outcome.manifest_edits
        evidence.append(
            Evidence(
                source="uv",
                detail=f"{name}=={best} resolves alone, {single_changes[name]} other change(s)",
                ref=outcome.command,
            )
        )

    # Combine: lowest risk first, keep each addition only if everything still resolves.
    order = sorted(
        targets,
        key=lambda n: (
            _RANK.get(bump_kind(base.pins[n], targets[n]) or "other", 0),
            single_changes[n],
            n,
        ),
    )
    accepted: dict[str, str] = {}
    combined: Resolution | None = None
    all_at_once = resolver.resolve(project, dict(targets)) if targets else None
    if isinstance(all_at_once, Resolution):
        accepted, combined = dict(targets), all_at_once
    else:
        for name in order:
            trial = {**accepted, name: targets[name]}
            outcome = resolver.resolve(project, trial)
            if isinstance(outcome, Resolution):
                accepted, combined = trial, outcome
            else:
                skipped.append(
                    SkippedUpgrade(
                        package=name,
                        current=base.pins[name],
                        latest=latest.get(name),
                        best_compatible=targets[name],
                        reason="resolves alone but not together with the earlier steps; "
                        "upgrade it separately later",
                    )
                )

    steps: list[PlanStep] = []
    low = {
        n: v for n, v in accepted.items() if _RANK.get(bump_kind(base.pins[n], v) or "other", 0) < 2
    }
    if low:
        steps.append(
            PlanStep(
                order=1,
                packages=low,
                bumps={n: bump_kind(base.pins[n], v) or "other" for n, v in low.items()},
                risk="low",
                rationale="Patch and minor upgrades that resolve together. Semantic versioning "
                "suggests no breaking changes, but run validate_upgrade to confirm.",
                unrequested_changes=sum(single_changes[n] for n in low),
                manifest_edits=[e for n in low for e in edits[n]],
            )
        )
    for name in [n for n in order if n in accepted and n not in low]:
        steps.append(
            PlanStep(
                order=len(steps) + 1,
                packages={name: accepted[name]},
                bumps={name: "major"},
                risk="high" if single_changes[name] > 3 else "medium",
                rationale=f"Major upgrade of {name}: run check_breaking_changes and "
                "validate_upgrade before applying. Kept as its own step so a failure is "
                "easy to isolate.",
                unrequested_changes=single_changes[name],
                manifest_edits=edits[name],
            )
        )

    combined_changes = resolver.diff(base, combined, set(accepted)) if combined else []
    unrequested = sum(1 for c in combined_changes if not c.requested)
    if not outdated:
        summary = "All direct dependencies are already at their latest versions."
    else:
        summary = (
            f"{len(outdated)} direct dependencies are outdated; {len(accepted)} can be upgraded "
            f"together in {len(steps)} step(s), changing {unrequested} other package(s). "
            f"{len([s for s in skipped if s.best_compatible is None])} cannot move yet."
        )
    next_steps = [
        f"check_breaking_changes for {n}" for s in steps if s.risk != "low" for n in s.packages
    ]
    if accepted:
        next_steps.append("validate_upgrade with the step's packages before applying it.")
    return UpgradePlan(
        summary=summary,
        compatibility=Compatibility(
            dependency="compatible" if combined or not outdated else "conflict",
            application="untested",
            note="The plan is resolver-verified. Application compatibility needs "
            "check_breaking_changes and validate_upgrade.",
        ),
        steps=steps,
        skipped=skipped,
        combined_changes=combined_changes,
        unrequested_changes=unrequested,
        up_to_date=up_to_date,
        next_steps=next_steps,
        evidence=evidence,
        warnings=warnings,
    )


__all__ = ["Conflict", "plan"]
