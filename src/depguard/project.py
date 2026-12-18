"""Dependency discovery: requirements files, pyproject.toml (PEP 621, groups) and uv.lock."""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

from .errors import ProjectError

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover
    import tomli as tomllib

ProjectKind = Literal["uv", "requirements", "pyproject"]
ROOT = "<project>"


@dataclass
class DirectDep:
    name: str
    raw: str
    specifier: str
    extras: list[str]
    marker: str | None
    source: str
    group: str
    line: int | None = None

    @property
    def exact_pin(self) -> str | None:
        """The version if the specifier is a single '==X' pin."""
        spec = self.specifier.strip()
        if spec.startswith("==") and "," not in spec and "*" not in spec:
            return spec[2:].strip()
        return None


@dataclass
class LockedPackage:
    name: str
    version: str
    dependencies: list[tuple[str, str | None]]  # (name, marker)


@dataclass
class Project:
    root: Path
    kind: ProjectKind
    files: list[str]
    direct: list[DirectDep]
    requires_python: str | None
    project_name: str | None = None
    locked: dict[str, LockedPackage] = field(default_factory=dict)
    lock_roots: list[str] = field(default_factory=list)
    requirements_file: Path | None = None
    pyproject: dict[str, Any] | None = None
    warnings: list[str] = field(default_factory=list)
    constraints: list[DirectDep] = field(default_factory=list)  # from -c files

    def direct_names(self) -> set[str]:
        return {d.name for d in self.direct}

    def declared(self, name: str) -> list[DirectDep]:
        """Declarations and constraint-file lines for a package."""
        name = canonicalize_name(name)
        return [d for d in self.direct + self.constraints if d.name == name]

    def file_bytes(self) -> dict[str, bytes]:
        """Content of every dependency file, used for cache keys."""
        return {f: (self.root / f).read_bytes() for f in self.files if (self.root / f).is_file()}


def _parse_requirement(raw: str, source: str, group: str, line: int | None) -> DirectDep | None:
    try:
        req = Requirement(raw)
    except InvalidRequirement:
        return None
    return DirectDep(
        name=canonicalize_name(req.name),
        raw=raw,
        specifier=str(req.specifier) if not req.url else f"@ {req.url}",
        extras=sorted(req.extras),
        marker=str(req.marker) if req.marker else None,
        source=source,
        group=group,
        line=line,
    )


def _option_value(line: str) -> str:
    """Value of '-r x', '-rx', '--requirement x' or '--requirement=x'."""
    if line.startswith("--"):
        rest = line.split("=", 1)[1] if "=" in line.split()[0] else line.split(None, 1)[1]
    else:
        rest = line[2:]
    return rest.strip()


def parse_requirements_file(
    path: Path, root: Path, seen: set[Path] | None = None, group: str = "requirements"
) -> tuple[list[DirectDep], list[str], list[Path]]:
    """Parse a pip requirements file, following -r includes and -c constraint files inside the
    project. Lines from constraint files get group "constraint"."""
    seen = seen or set()
    real = path.resolve()
    if real in seen:
        return [], [], []
    seen.add(real)
    deps: list[DirectDep] = []
    warnings: list[str] = []
    files = [real]
    rel = str(real.relative_to(root)) if real.is_relative_to(root) else str(real)
    lines = real.read_text(encoding="utf-8", errors="replace").splitlines()
    buffer = ""
    for number, line in enumerate(lines, start=1):
        line = buffer + line.split(" #", 1)[0].strip()
        if line.endswith("\\"):
            buffer = line[:-1] + " "
            continue
        buffer = ""
        if not line or line.startswith("#"):
            continue
        if line.startswith(("-r", "--requirement", "-c", "--constraint")):
            is_constraint = line.startswith(("-c", "--constraint"))
            target = _option_value(line)
            inc = (real.parent / target.strip()).resolve()
            if not inc.is_relative_to(root):
                warnings.append(f"{rel}:{number}: include {target} is outside the project; skipped")
                continue
            if inc.exists():
                d, w, f = parse_requirements_file(
                    inc, root, seen, "constraint" if is_constraint else group
                )
                deps += d
                warnings += w
                files += f
            else:
                warnings.append(f"{rel}:{number}: {target} does not exist; skipped")
            continue
        if line.startswith("-"):
            if line.startswith(("-e ", "--editable")):
                warnings.append(f"{rel}:{number}: editable install skipped: {line}")
            elif line.startswith(("--index-url", "-i ", "--extra-index-url", "--find-links")):
                continue  # uv reads index settings from its own config and env
            else:
                warnings.append(f"{rel}:{number}: option ignored: {line.split()[0]}")
            continue
        line = line.split(" --hash", 1)[0].strip()
        dep = _parse_requirement(line, rel, group, number)
        if dep is None:
            warnings.append(f"{rel}:{number}: could not parse '{line}'")
        else:
            deps.append(dep)
    return deps, warnings, files


def parse_pyproject(path: Path) -> tuple[dict[str, Any], list[DirectDep], list[str]]:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ProjectError(f"pyproject.toml is not valid TOML: {exc}") from exc
    deps: list[DirectDep] = []
    warnings: list[str] = []
    project = data.get("project") or {}
    for raw in project.get("dependencies") or []:
        dep = _parse_requirement(raw, "pyproject.toml", "main", None)
        if dep:
            deps.append(dep)
        else:
            warnings.append(f"pyproject.toml: could not parse dependency '{raw}'")
    for extra, items in (project.get("optional-dependencies") or {}).items():
        for raw in items:
            dep = _parse_requirement(raw, "pyproject.toml", f"extra:{extra}", None)
            if dep:
                deps.append(dep)
    groups = dict(data.get("dependency-groups") or {})
    legacy_dev = ((data.get("tool") or {}).get("uv") or {}).get("dev-dependencies")
    if legacy_dev:
        groups.setdefault("dev", legacy_dev)
    for group, items in groups.items():
        for raw in items:
            if isinstance(raw, dict):  # {include-group = "..."}
                continue
            dep = _parse_requirement(raw, "pyproject.toml", f"group:{group}", None)
            if dep:
                deps.append(dep)
    return data, deps, warnings


def parse_uv_lock(path: Path) -> tuple[dict[str, LockedPackage], list[str], str | None]:
    """Return locked packages, the project's own (root) package names and requires-python."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ProjectError(f"uv.lock is not valid TOML: {exc}") from exc
    locked: dict[str, LockedPackage] = {}
    roots: list[str] = []
    for pkg in data.get("package") or []:
        name = canonicalize_name(pkg["name"])
        source = pkg.get("source") or {}
        deps: list[tuple[str, str | None]] = []
        for dep in pkg.get("dependencies") or []:
            deps.append((canonicalize_name(dep["name"]), dep.get("marker")))
        for table in ("optional-dependencies", "dev-dependencies"):
            for items in (pkg.get(table) or {}).values():
                for dep in items:
                    deps.append((canonicalize_name(dep["name"]), dep.get("marker")))
        if any(k in source for k in ("editable", "virtual")) or source.get("directory") == ".":
            roots.append(name)
        if name in locked:  # forked resolution: keep every edge, report the highest version
            locked[name].dependencies += deps
            continue
        locked[name] = LockedPackage(
            name=name, version=str(pkg.get("version", "")), dependencies=deps
        )
    return locked, roots, data.get("requires-python")


def _find_requirements(root: Path) -> Path | None:
    for candidate in ("requirements.txt", "requirements/base.txt", "requirements/main.txt"):
        if (root / candidate).is_file():
            return root / candidate
    found = sorted(root.glob("requirements*.txt"))
    return found[0] if found else None


def load(root: Path) -> Project:
    """Read every dependency file at the project root into one model."""
    pyproject_path = root / "pyproject.toml"
    lock_path = root / "uv.lock"
    req_path = _find_requirements(root)
    files: list[str] = []
    warnings: list[str] = []
    pyproject: dict[str, Any] | None = None
    requires_python: str | None = None
    project_name: str | None = None

    if pyproject_path.is_file():
        pyproject, py_deps, w = parse_pyproject(pyproject_path)
        warnings += w
        files.append("pyproject.toml")
        proj = pyproject.get("project") or {}
        requires_python = proj.get("requires-python")
        project_name = proj.get("name")
    else:
        py_deps = []

    if lock_path.is_file() and pyproject and pyproject.get("project"):
        locked, lock_roots, lock_python = parse_uv_lock(lock_path)
        files.append("uv.lock")
        if (pyproject.get("tool") or {}).get("uv", {}).get("workspace"):
            warnings.append(
                "uv workspace detected: members are resolved together, but only the root "
                "pyproject.toml is listed as declaring dependencies."
            )
        return Project(
            root=root,
            kind="uv",
            files=files,
            direct=py_deps,
            requires_python=requires_python or lock_python,
            project_name=project_name,
            locked=locked,
            lock_roots=lock_roots,
            pyproject=pyproject,
            warnings=warnings,
        )

    if req_path is not None:
        all_deps, w, req_files = parse_requirements_file(req_path, root)
        warnings += w
        files += [str(f.relative_to(root)) for f in req_files]
        req_deps = [d for d in all_deps if d.group != "constraint"]
        constraints = [d for d in all_deps if d.group == "constraint"]
        locked = {d.name: LockedPackage(d.name, d.exact_pin, []) for d in all_deps if d.exact_pin}
        unpinned = [d.name for d in req_deps if not d.exact_pin and d.name not in locked]
        if unpinned:
            warnings.append(
                f"{len(unpinned)} requirement(s) are ranges with no lock or pin "
                f"({', '.join(unpinned[:6])}{'...' if len(unpinned) > 6 else ''}): the baseline is "
                "today's newest allowed versions, which may differ from what is deployed. "
                "'Outdated' is measured against that baseline."
            )
        if py_deps:
            warnings.append(
                "Both pyproject.toml and a requirements file exist; resolution uses "
                f"{req_path.name} and pyproject dependencies are listed for reference only."
            )
        return Project(
            root=root,
            kind="requirements",
            files=files,
            direct=req_deps,
            requires_python=requires_python,
            project_name=project_name,
            locked=locked,
            requirements_file=req_path,
            pyproject=pyproject,
            warnings=warnings,
            constraints=constraints,
        )

    if pyproject is not None and pyproject.get("project"):
        warnings.append(
            "No lockfile found: the baseline is a fresh resolution of pyproject.toml, "
            "which may differ from what is installed."
        )
        return Project(
            root=root,
            kind="pyproject",
            files=files,
            direct=py_deps,
            requires_python=requires_python,
            project_name=project_name,
            pyproject=pyproject,
            warnings=warnings,
        )

    raise ProjectError(
        f"No requirements.txt, pyproject.toml [project] table or uv.lock found in {root}."
    )
