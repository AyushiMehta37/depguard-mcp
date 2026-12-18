"""Resolution through uv in a temporary directory. The project itself is never written to.

- uv projects (pyproject.toml + uv.lock): `uv lock --upgrade-package` on a temp copy.
- requirements projects: `uv pip compile` with the current pins passed as preferences, so an
  upgrade moves only what it must.
- pyproject without a lock: a fresh `uv pip compile` of [project].dependencies.

A requested version is always forced (exact pin or constraint) so that uv either produces it or
explains why it cannot.
"""

from __future__ import annotations

import re
import shutil
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path

import tomlkit
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from .cache import Cache, get_cache
from .config import get_settings
from .errors import DepGuardError
from .models import Change, ManifestEdit
from .project import ROOT, Project, parse_uv_lock
from .runner import run

SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "env",
    ".env",
    "node_modules",
    "__pycache__",
    ".tox",
    ".nox",
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
    "build",
    "dist",
    "site-packages",
    ".idea",
    ".vscode",
}
_PYTHONS = [f"3.{m}" for m in range(8, 16)]
_RESOLUTION_TTL = 3600.0


@dataclass
class Resolution:
    pins: dict[str, str]
    edges: list[tuple[str, str]]
    command: str
    seconds: float
    preview: str
    manifest_edits: list[ManifestEdit] = field(default_factory=list)
    from_cache: bool = False

    def parents(self, name: str) -> list[str]:
        return sorted({p for p, c in self.edges if c == name})


@dataclass
class Conflict:
    derivation: str
    command: str
    seconds: float
    packages: list[str]
    manifest_edits: list[ManifestEdit] = field(default_factory=list)
    from_cache: bool = False


Outcome = Resolution | Conflict


def min_python(requires_python: str | None) -> str | None:
    if not requires_python:
        return None
    try:
        spec = SpecifierSet(requires_python)
    except Exception:
        return None
    for py in _PYTHONS:
        if Version(py) in spec:
            return py
    return None


def bump_kind(before: str | None, after: str | None) -> str | None:
    if not before or not after:
        return None
    try:
        a, b = Version(before), Version(after)
    except InvalidVersion:
        return "other"
    if a.major != b.major:
        return "major"
    if a.minor != b.minor:
        return "minor"
    if a.micro != b.micro:
        return "patch"
    return "other"


def _version_allowed(specifier: str, version: str) -> bool:
    if specifier.startswith("@"):
        return False
    try:
        return SpecifierSet(specifier).contains(Version(version), prereleases=True)
    except (InvalidVersion, ValueError):
        return False


def _req_string(name: str, extras: list[str], spec: str, marker: str | None) -> str:
    out = name + (f"[{','.join(extras)}]" if extras else "") + spec
    return out + (f" ; {marker}" if marker else "")


# ---------------------------------------------------------------- baseline


def baseline(project: Project) -> Outcome:
    """Current state. uv projects read uv.lock directly; others resolve once (cached)."""
    if project.kind == "uv":
        return _from_lock(project)
    return resolve(project, {})


def _from_lock(project: Project) -> Resolution:
    pins = {n: p.version for n, p in project.locked.items() if n not in project.lock_roots}
    edges: list[tuple[str, str]] = []
    for name, pkg in project.locked.items():
        parent = ROOT if name in project.lock_roots else name
        for dep, _marker in pkg.dependencies:
            if dep not in project.lock_roots:
                edges.append((parent, dep))
    preview = "\n".join(f"{n}=={v}" for n, v in sorted(pins.items()))
    return Resolution(
        pins=pins, edges=sorted(set(edges)), command="read uv.lock", seconds=0.0, preview=preview
    )


# ---------------------------------------------------------------- resolve


def resolve(
    project: Project,
    upgrades: dict[str, str | None],
    hold_others: bool = False,
    python_version: str | None = None,
) -> Outcome:
    """Resolve with the requested upgrades. A version of None means "newest allowed"."""
    upgrades = {canonicalize_name(k): v for k, v in upgrades.items()}
    settings = get_settings()
    cache = get_cache()
    key = Cache.key(
        "resolve-v1",
        project.kind,
        {k: v.decode("utf-8", "replace") for k, v in project.file_bytes().items()},
        sorted(upgrades.items(), key=lambda kv: kv[0]),
        hold_others,
        python_version,
    )
    cached = cache.get(key)
    if cached is not None:
        return _load_outcome(cached)

    held: dict[str, str] = {}
    if hold_others:
        base = baseline(project)
        if isinstance(base, Conflict):
            raise DepGuardError("The current dependencies do not resolve; fix that first.")
        held = {n: v for n, v in base.pins.items() if n not in upgrades}

    if project.kind == "uv":
        with tempfile.TemporaryDirectory(prefix="depguard-") as tmp:
            outcome = _resolve_uv(project, Path(tmp), upgrades, held, settings.resolve_timeout)
    else:
        outcome = _resolve_with_relaxation(
            project, upgrades, held, python_version, settings.resolve_timeout
        )
    cache.set(key, _dump_outcome(outcome), _RESOLUTION_TTL)
    return outcome


def _finish(result, project: Project, edits: list[ManifestEdit], parse) -> Outcome:
    text = result.stderr + "\n" + result.stdout
    if result.ok:
        res = parse()
        res.command = result.command
        res.seconds = result.seconds
        res.manifest_edits = edits + res.manifest_edits
        return res
    if "No solution found" in text or "unsatisfiable" in text:
        derivation = _clean_derivation(result.stderr or result.stdout)
        return Conflict(
            derivation=derivation,
            command=result.command,
            seconds=result.seconds,
            packages=_packages_in(derivation, project),
            manifest_edits=edits,
        )
    tail = "\n".join(text.strip().splitlines()[-15:])
    raise DepGuardError(f"uv failed (exit {result.returncode}) running `{result.command}`:\n{tail}")


def _clean_derivation(text: str) -> str:
    lines = [ln.rstrip() for ln in text.strip().splitlines() if ln.strip()]
    lines = [ln for ln in lines if not ln.lstrip().startswith(("Resolved ", "Using CPython"))]
    return "\n".join(lines)[:4000]


_PKG_IN_TEXT = re.compile(
    r"(?<![\w.-])([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?\s*(?:==|>=|<=|!=|~=|<|>|\{)"
)
_ALL_OF = re.compile(r"all (?:versions )?of ([A-Za-z0-9][A-Za-z0-9._-]*)")


def _packages_in(derivation: str, project: Project) -> list[str]:
    names = {canonicalize_name(m) for m in _PKG_IN_TEXT.findall(derivation)}
    names |= {canonicalize_name(m) for m in _ALL_OF.findall(derivation)}
    names.discard("python")
    if project.project_name:
        names.discard(canonicalize_name(project.project_name))
    return sorted(names)


# uv project ---------------------------------------------------------------


def _copy_tree(src: Path, dst: Path) -> None:
    def ignore(_dir: str, names: list[str]) -> set[str]:
        return {n for n in names if n in SKIP_DIRS}

    shutil.copytree(src, dst, ignore=ignore, dirs_exist_ok=True, symlinks=True)


def _needs_full_copy(project: Project) -> bool:
    data = project.pyproject or {}
    proj = data.get("project") or {}
    uv_tool = (data.get("tool") or {}).get("uv") or {}
    if proj.get("dynamic") or uv_tool.get("workspace"):
        return True
    for src in (uv_tool.get("sources") or {}).values():
        entries = src if isinstance(src, list) else [src]
        if any(isinstance(e, dict) and ("path" in e or "workspace" in e) for e in entries):
            return True
    return False


def _resolve_uv(
    project: Project,
    work: Path,
    upgrades: dict[str, str | None],
    held: dict[str, str],
    timeout: float,
) -> Outcome:
    if _needs_full_copy(project):
        _copy_tree(project.root, work)
    else:
        for name in ("pyproject.toml", "uv.lock", "uv.toml", ".python-version"):
            if (project.root / name).is_file():
                shutil.copy2(project.root / name, work / name)

    doc = tomlkit.parse((work / "pyproject.toml").read_text(encoding="utf-8"))
    edits: list[ManifestEdit] = []
    constraints: list[str] = []
    for name, version in upgrades.items():
        if version is None:
            continue
        if not _force_in_pyproject(doc, name, version, edits):
            constraints.append(f"{name}=={version}")
    constraints += [f"{n}=={v}" for n, v in held.items()]
    if constraints:
        tool = doc.setdefault("tool", tomlkit.table())
        uv_tool = tool.setdefault("uv", tomlkit.table())
        existing = list(uv_tool.get("constraint-dependencies", []))
        uv_tool["constraint-dependencies"] = existing + constraints
    (work / "pyproject.toml").write_text(tomlkit.dumps(doc), encoding="utf-8")

    args = [get_settings().uv_bin, "lock", "--no-progress"]
    for name in upgrades:
        args += ["--upgrade-package", name]
    result = run(args, cwd=work, timeout=timeout)

    def parse() -> Resolution:
        locked, roots, _ = parse_uv_lock(work / "uv.lock")
        tmp_project = Project(
            root=work,
            kind="uv",
            files=[],
            direct=[],
            requires_python=None,
            locked=locked,
            lock_roots=roots,
        )
        return _from_lock(tmp_project)

    return _finish(result, project, edits, parse)


def _force_in_pyproject(doc, name: str, version: str, edits: list[ManifestEdit]) -> bool:
    """Pin `name` to `version` wherever pyproject declares it. Returns False if undeclared."""
    found = False
    arrays = []
    proj = doc.get("project") or {}
    if "dependencies" in proj:
        arrays.append(proj["dependencies"])
    for items in (proj.get("optional-dependencies") or {}).values():
        arrays.append(items)
    for items in (doc.get("dependency-groups") or {}).values():
        arrays.append(items)
    for array in arrays:
        for i, raw in enumerate(list(array)):
            if not isinstance(raw, str):
                continue
            try:
                req = Requirement(raw)
            except Exception:
                continue
            if canonicalize_name(req.name) != name:
                continue
            found = True
            spec = str(req.specifier)
            if not _version_allowed(spec or ">=0", version):
                edits.append(
                    ManifestEdit(
                        file="pyproject.toml",
                        package=name,
                        current=raw,
                        required=_req_string(
                            req.name,
                            sorted(req.extras),
                            f">={version}",
                            str(req.marker) if req.marker else None,
                        ),
                        reason=f"declared specifier '{spec}' excludes {version}",
                    )
                )
            array[i] = _req_string(
                req.name,
                sorted(req.extras),
                f"=={version}",
                str(req.marker) if req.marker else None,
            )
    return found


# requirements / pyproject without lock ----------------------------------


_MAX_RELAX_ROUNDS = 5


def _resolve_with_relaxation(
    project: Project,
    upgrades: dict[str, str | None],
    held: dict[str, str],
    python_version: str | None,
    timeout: float,
) -> Outcome:
    """Keep every exact pin; when uv reports a conflict, free only the pins it names.

    This gives the smallest set of moved pins that uv can find, and records why each moved.
    """
    pinned = {d.name for d in project.direct + project.constraints if d.exact_pin} - set(upgrades)
    relaxed: set[str] = set()
    outcome: Outcome | None = None
    for _ in range(_MAX_RELAX_ROUNDS):
        with tempfile.TemporaryDirectory(prefix="depguard-") as tmp:
            outcome = _resolve_compile(
                project, Path(tmp), upgrades, held, python_version, timeout, relaxed
            )
        if isinstance(outcome, Resolution) or held:
            break
        culprits = (set(outcome.packages) & pinned) - relaxed
        if not culprits:
            break
        relaxed |= culprits
    assert outcome is not None
    if isinstance(outcome, Resolution) and relaxed:
        for edit in outcome.manifest_edits:
            if edit.package in relaxed:
                edit.reason = "pin conflicts with the requested upgrade (named by uv), so it moves"
    return outcome


def _resolve_compile(
    project: Project,
    work: Path,
    upgrades: dict[str, str | None],
    held: dict[str, str],
    python_version: str | None,
    timeout: float,
    relaxed: set[str] | None = None,
) -> Outcome:
    relaxed = relaxed or set()
    edits: list[ManifestEdit] = []
    lines: list[str] = []
    direct_main = [d for d in project.direct if project.kind == "requirements" or d.group == "main"]
    declared = {d.name for d in direct_main}
    for dep in direct_main:
        forced = upgrades.get(dep.name)
        if forced:
            if dep.exact_pin != forced and not (
                not dep.exact_pin and _version_allowed(dep.specifier or ">=0", forced)
            ):
                edits.append(
                    ManifestEdit(
                        file=dep.source,
                        package=dep.name,
                        current=dep.raw,
                        required=_req_string(dep.name, dep.extras, f"=={forced}", dep.marker)
                        if dep.exact_pin
                        else _req_string(dep.name, dep.extras, f">={forced}", dep.marker),
                        reason=f"declared '{dep.specifier}' does not allow {forced}",
                    )
                )
            lines.append(_req_string(dep.name, dep.extras, f"=={forced}", dep.marker))
        elif dep.exact_pin and dep.name in relaxed:
            lines.append(_req_string(dep.name, dep.extras, "", dep.marker))  # pin -> preference
        else:
            lines.append(dep.raw)
    (work / "requirements.in").write_text("\n".join(lines) + "\n", encoding="utf-8")

    prefs = {n: p.version for n, p in project.locked.items() if p.version}
    (work / "requirements.txt").write_text(
        "".join(f"{n}=={v}\n" for n, v in sorted(prefs.items())), encoding="utf-8"
    )
    constraints = [f"{n}=={v}" for n, v in upgrades.items() if v and n not in declared]
    constraints += [f"{n}=={v}" for n, v in held.items()]
    for con in project.constraints:  # lines from the project's own -c files
        forced = upgrades.get(con.name)
        if forced:
            if not _version_allowed(con.specifier or ">=0", forced):
                edits.append(
                    ManifestEdit(
                        file=con.source,
                        package=con.name,
                        current=con.raw,
                        required=_req_string(
                            con.name,
                            [],
                            f"=={forced}" if con.exact_pin else f">={forced}",
                            con.marker,
                        ),
                        reason=f"constraint '{con.specifier}' does not allow {forced}",
                    )
                )
            continue
        if (con.exact_pin and con.name in relaxed) or con.name in held:
            continue
        constraints.append(_req_string(con.name, [], con.specifier, con.marker))

    py = python_version or min_python(project.requires_python)
    args = [
        get_settings().uv_bin,
        "pip",
        "compile",
        "requirements.in",
        "-o",
        "requirements.txt",
        "--universal",
        "--annotation-style",
        "line",
        "--no-header",
        "--no-progress",
        "--quiet",
    ]
    if py:
        args += ["--python-version", py]
    if constraints:
        (work / "constraints.txt").write_text("\n".join(constraints) + "\n", encoding="utf-8")
        args += ["-c", "constraints.txt"]
    for name, version in upgrades.items():
        if version is None:
            args += ["--upgrade-package", name]
    result = run(args, cwd=work, timeout=timeout)

    def parse() -> Resolution:
        text = (work / "requirements.txt").read_text(encoding="utf-8")
        res = parse_compiled(text)
        if project.kind == "requirements":
            for dep in direct_main:
                after = res.pins.get(dep.name)
                if dep.exact_pin and after and after != dep.exact_pin and dep.name not in upgrades:
                    res.manifest_edits.append(
                        ManifestEdit(
                            file=dep.source,
                            package=dep.name,
                            current=dep.raw,
                            required=_req_string(dep.name, dep.extras, f"=={after}", dep.marker),
                            reason="pinned version must move for the requested upgrade",
                        )
                    )
                elif (
                    dep.name in upgrades and upgrades[dep.name] is None and dep.exact_pin and after
                ) and after != dep.exact_pin:
                    res.manifest_edits.append(
                        ManifestEdit(
                            file=dep.source,
                            package=dep.name,
                            current=dep.raw,
                            required=_req_string(dep.name, dep.extras, f"=={after}", dep.marker),
                            reason="requested upgrade",
                        )
                    )
            for con in project.constraints:
                after = res.pins.get(con.name)
                if con.exact_pin and after and after != con.exact_pin and con.name not in upgrades:
                    res.manifest_edits.append(
                        ManifestEdit(
                            file=con.source,
                            package=con.name,
                            current=con.raw,
                            required=_req_string(con.name, [], f"=={after}", con.marker),
                            reason="constraint pin must move for the requested upgrade",
                        )
                    )
        return res

    return _finish(result, project, edits, parse)


_COMPILED = re.compile(r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?==(?P<ver>[^\s;#]+)")


def parse_compiled(text: str) -> Resolution:
    pins: dict[str, str] = {}
    edges: set[tuple[str, str]] = set()
    for line in text.splitlines():
        m = _COMPILED.match(line.strip())
        if not m:
            continue
        name = canonicalize_name(m.group("name"))
        ver = m.group("ver")
        if name not in pins or Version(ver) > Version(pins[name]):
            pins[name] = ver
        if "# via" in line:
            for parent in line.split("# via", 1)[1].split(","):
                parent = parent.strip()
                if not parent:
                    continue
                if parent.startswith("-r"):
                    edges.add((ROOT, name))
                elif not parent.startswith("-"):
                    edges.add((canonicalize_name(parent.split()[0]), name))
    return Resolution(pins=pins, edges=sorted(edges), command="", seconds=0.0, preview=text.strip())


# ---------------------------------------------------------------- diff + cache


def drift(project: Project, base: Resolution) -> list[str]:
    """Pins in the manifest that the resolver could not keep (an inconsistent manifest)."""
    out = []
    for dep in project.direct + project.constraints:
        pin = dep.exact_pin
        got = base.pins.get(dep.name)
        if pin and got and pin != got and (project.kind != "pyproject" or dep.group == "main"):
            out.append(
                f"{dep.source}: {dep.name}=={pin} does not resolve together with the other pins; "
                f"the resolver needs {dep.name}=={got}. Your manifest is inconsistent."
            )
    return out


def diff(before: Resolution, after: Resolution, requested: set[str]) -> list[Change]:
    changes: list[Change] = []
    for name in sorted(set(before.pins) | set(after.pins)):
        b, a = before.pins.get(name), after.pins.get(name)
        if b == a:
            continue
        if b is None:
            kind = "added"
        elif a is None:
            kind = "removed"
        else:
            try:
                kind = "upgrade" if Version(a) > Version(b) else "downgrade"
            except InvalidVersion:
                kind = "upgrade"
        changes.append(
            Change(
                name=name,
                before=b,
                after=a,
                kind=kind,
                bump=bump_kind(b, a),
                requested=name in requested,
            )
        )
    return changes


def _dump_outcome(outcome: Outcome) -> dict:
    data = asdict(outcome)
    data["manifest_edits"] = [e.model_dump() for e in outcome.manifest_edits]
    data["type"] = "resolution" if isinstance(outcome, Resolution) else "conflict"
    return data


def _load_outcome(data: dict) -> Outcome:
    data = dict(data)
    kind = data.pop("type")
    data["manifest_edits"] = [ManifestEdit(**e) for e in data.get("manifest_edits", [])]
    data["from_cache"] = True
    if kind == "resolution":
        data["edges"] = [tuple(e) for e in data["edges"]]
        return Resolution(**data)
    return Conflict(**data)
