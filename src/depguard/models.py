"""Structured responses. Every tool returns one of these so assistants get evidence, not prose."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

EvidenceSource = Literal[
    "uv",
    "pypi",
    "uv.lock",
    "requirements",
    "pyproject",
    "ast",
    "wheel",
    "changelog",
    "pytest",
    "graph",
    "depguard",
]
DependencyVerdict = Literal["compatible", "conflict", "unknown"]
ApplicationVerdict = Literal[
    "untested",
    "no_risks_found",
    "risks_found",
    "tests_passed",
    "regressions",
    "baseline_failing",
    "install_failed",
    "unknown",
]
Bump = Literal["major", "minor", "patch", "other"]


class Evidence(BaseModel):
    source: EvidenceSource
    detail: str
    ref: str | None = Field(default=None, description="Command, URL, file:line or lockfile key")


class Compatibility(BaseModel):
    """Dependency and application compatibility are reported separately on purpose."""

    dependency: DependencyVerdict = Field(
        description="Whether the resolver finds a consistent set of versions"
    )
    application: ApplicationVerdict = Field(
        description="Whether the project's own code is expected to keep working"
    )
    note: str = ""


class Package(BaseModel):
    name: str
    version: str | None
    direct: bool
    declared: str | None = Field(default=None, description="Specifier as declared, if direct")
    source: str | None = Field(default=None, description="File that declares it")
    group: str | None = None
    latest: str | None = None
    outdated: bool | None = None
    update_kind: Bump | None = None
    required_by: list[str] = Field(default_factory=list)


class ScanResult(BaseModel):
    summary: str
    project: str
    kind: Literal["uv", "requirements", "pyproject"]
    files: list[str]
    requires_python: str | None
    direct_count: int
    transitive_count: int
    outdated_count: int | None
    packages: list[Package]
    warnings: list[str] = Field(default_factory=list)
    evidence: list[Evidence] = Field(default_factory=list)


class Change(BaseModel):
    name: str
    before: str | None
    after: str | None
    kind: Literal["upgrade", "downgrade", "added", "removed"]
    bump: Bump | None = None
    requested: bool = False


class ManifestEdit(BaseModel):
    file: str
    package: str
    current: str
    required: str
    reason: str


class Blocker(BaseModel):
    package: str = Field(description="Package that imposes the constraint")
    version: str | None = None
    requires: str = Field(description="The requirement that blocks, e.g. 'werkzeug<3'")
    reason: str


class ConflictInfo(BaseModel):
    derivation: str = Field(description="uv's explanation, verbatim")
    packages_involved: list[str]
    blockers: list[Blocker] = Field(default_factory=list)


class UpgradeResult(BaseModel):
    summary: str
    requested: dict[str, str | None]
    compatibility: Compatibility
    changes: list[Change] = Field(default_factory=list)
    unrequested_changes: int = 0
    manifest_edits: list[ManifestEdit] = Field(default_factory=list)
    conflict: ConflictInfo | None = None
    lockfile_preview: str | None = Field(
        default=None, description="Resolved pins after the change (requirements style)"
    )
    evidence: list[Evidence] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    next_steps: list[str] = Field(default_factory=list)


class Constraint(BaseModel):
    parent: str
    parent_version: str | None
    specifier: str
    marker: str | None = None


class GraphResult(BaseModel):
    summary: str
    node_count: int
    edge_count: int
    package: str | None = None
    version: str | None = None
    direct: bool | None = None
    dependents: list[str] = Field(default_factory=list, description="Everything that pulls it in")
    direct_dependents: list[str] = Field(default_factory=list)
    dependencies: list[str] = Field(default_factory=list, description="Everything it pulls in")
    direct_dependencies: list[str] = Field(default_factory=list)
    paths: list[list[str]] = Field(default_factory=list, description="Paths from the project")
    constraints: list[Constraint] = Field(
        default_factory=list, description="Specifiers that parents place on the package"
    )
    adjacency: dict[str, list[str]] | None = None
    most_depended_on: list[tuple[str, int]] = Field(default_factory=list)
    evidence: list[Evidence] = Field(default_factory=list)


class VersionCheck(BaseModel):
    version: str
    compatible: bool | None
    reason: str


class CompatibleVersions(BaseModel):
    summary: str
    package: str
    current: str | None
    latest: str | None
    latest_compatible: str | None
    latest_within_declared: str | None = Field(
        default=None, description="Newest version the current manifest specifier already allows"
    )
    hold_others: bool
    checks: list[VersionCheck]
    compatibility: Compatibility
    evidence: list[Evidence] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class ConflictExplanation(BaseModel):
    summary: str
    package: str
    version: str
    conflict: bool
    blockers: list[Blocker] = Field(default_factory=list)
    suggestions: list[str] = Field(default_factory=list)
    derivation: str | None = None
    evidence: list[Evidence] = Field(default_factory=list)


class Usage(BaseModel):
    symbol: str
    location: str = Field(description="file:line relative to the project")


class BreakingFinding(BaseModel):
    kind: Literal[
        "removed_module", "removed_name", "removed_member", "signature_change", "deprecated"
    ]
    symbol: str
    severity: Literal["high", "medium", "low"]
    confidence: Literal["high", "medium", "low"]
    detail: str
    usages: list[Usage]
    evidence: list[Evidence] = Field(default_factory=list)


class ChangelogMention(BaseModel):
    line: str
    matched: str


class BreakingReport(BaseModel):
    summary: str
    package: str
    from_version: str
    to_version: str
    import_names: list[str]
    files_scanned: int
    usages_found: int
    unresolved_usages: int = Field(
        description="Usages that neither version defines statically (C extensions, dynamic attrs)"
    )
    findings: list[BreakingFinding]
    changelog_url: str | None = None
    changelog_mentions: list[ChangelogMention] = Field(default_factory=list)
    compatibility: Compatibility
    evidence: list[Evidence] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class TestOutcomeChange(BaseModel):
    test: str
    before: str
    after: str


class RunSummary(BaseModel):
    returncode: int | None
    passed: int = 0
    failed: int = 0
    errors: int = 0
    skipped: int = 0
    seconds: float = 0.0
    output_tail: str = ""


class ValidationResult(BaseModel):
    summary: str
    status: Literal["approval_required", "completed", "conflict", "install_failed"]
    approval_token: str | None = None
    approval_expires_at: str | None = None
    actions: list[str] = Field(default_factory=list, description="What will run once approved")
    compatibility: Compatibility
    baseline: RunSummary | None = None
    upgraded: RunSummary | None = None
    newly_failing: list[TestOutcomeChange] = Field(default_factory=list)
    newly_passing: list[TestOutcomeChange] = Field(default_factory=list)
    still_failing: list[str] = Field(default_factory=list)
    changes: list[Change] = Field(default_factory=list)
    evidence: list[Evidence] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class PlanStep(BaseModel):
    order: int
    packages: dict[str, str] = Field(description="package -> target version")
    bumps: dict[str, Bump]
    risk: Literal["low", "medium", "high"]
    rationale: str
    unrequested_changes: int
    manifest_edits: list[ManifestEdit] = Field(default_factory=list)


class SkippedUpgrade(BaseModel):
    package: str
    current: str | None
    latest: str | None
    best_compatible: str | None
    reason: str


class UpgradePlan(BaseModel):
    summary: str
    compatibility: Compatibility
    steps: list[PlanStep]
    skipped: list[SkippedUpgrade]
    combined_changes: list[Change] = Field(default_factory=list)
    unrequested_changes: int = 0
    up_to_date: list[str] = Field(default_factory=list)
    next_steps: list[str] = Field(default_factory=list)
    evidence: list[Evidence] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
