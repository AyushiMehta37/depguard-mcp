"""Breaking-change analysis.

1. Scan the project's own Python files (AST) for what it uses from the package.
2. Download the old and new distributions (never installed or imported) and build a static index
   of each one's public API: modules, names, class members, function parameters, deprecations.
3. Report only differences that touch something the project uses, with file:line evidence.
4. Add matching lines from the package's changelog when its metadata links one.
"""

from __future__ import annotations

import ast
import io
import re
import tarfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from .errors import DepGuardError
from .models import (
    BreakingFinding,
    BreakingReport,
    ChangelogMention,
    Compatibility,
    Evidence,
    Usage,
)
from .project import Project
from .pypi import PyPI
from .resolver import SKIP_DIRS

_MAX_FILES = 5000
_MAX_FILE_BYTES = 1_000_000
_MAX_USAGES_PER_FINDING = 10
_DEPRECATION_CATEGORIES = {"DeprecationWarning", "PendingDeprecationWarning", "FutureWarning"}

# ---------------------------------------------------------------- API index


@dataclass
class Member:
    kind: str  # function | class | variable | import
    params: list[str] = field(default_factory=list)
    positional: int = 0
    varargs: bool = False
    varkw: bool = False
    deprecated: bool = False
    members: dict[str, Member] = field(default_factory=dict)
    has_bases: bool = False
    line: int = 0
    target: str | None = None  # for re-exports: absolute dotted path of the original


@dataclass
class ModuleIndex:
    names: dict[str, Member] = field(default_factory=dict)
    dynamic: bool = False  # module-level __getattr__
    deprecated: bool = False


ApiIndex = dict[str, ModuleIndex]


def _is_deprecation_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    fname = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
    if fname not in {"warn", "warn_explicit", "deprecated", "warn_deprecated"}:
        return False
    if fname != "warn":
        return True
    args = list(node.args[1:2]) + [k.value for k in node.keywords if k.arg == "category"]
    for arg in args:
        name = arg.attr if isinstance(arg, ast.Attribute) else getattr(arg, "id", "")
        if name in _DEPRECATION_CATEGORIES or "Deprecat" in name:
            return True
    return False


def _deprecated(node: ast.AST) -> bool:
    for deco in getattr(node, "decorator_list", []):
        target = deco.func if isinstance(deco, ast.Call) else deco
        name = target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", "")
        if "deprecat" in name.lower():
            return True
    # Only an unconditional warning near the top counts. A warning inside an `if` usually
    # deprecates one parameter or one usage, not the whole function.
    for stmt in getattr(node, "body", [])[:6]:
        if isinstance(stmt, ast.Expr) and _is_deprecation_call(stmt.value):
            return True
    return False


def _function(node: ast.FunctionDef | ast.AsyncFunctionDef, is_method: bool) -> Member:
    a = node.args
    positional = [x.arg for x in a.posonlyargs + a.args]
    if is_method and positional and positional[0] in {"self", "cls"}:
        positional = positional[1:]
    params = positional + [x.arg for x in a.kwonlyargs]
    return Member(
        kind="function",
        params=params,
        positional=len(positional),
        varargs=a.vararg is not None,
        varkw=a.kwarg is not None,
        deprecated=_deprecated(node),
        line=node.lineno,
    )


def _class(node: ast.ClassDef) -> Member:
    members: dict[str, Member] = {}
    for stmt in node.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            members[stmt.name] = _function(stmt, is_method=True)
        elif isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            for t in targets:
                if isinstance(t, ast.Name):
                    members[t.id] = Member(kind="variable", line=stmt.lineno)
    init = members.get("__init__")
    return Member(
        kind="class",
        members=members,
        has_bases=bool(node.bases),
        deprecated=_deprecated(node) or bool(init and init.deprecated),
        params=init.params if init else [],
        positional=init.positional if init else 0,
        varargs=init.varargs if init else True,
        varkw=init.varkw if init else True,
        line=node.lineno,
    )


def _import_target(modname: str, is_package: bool, node: ast.ImportFrom, name: str) -> str:
    if node.level == 0:
        return f"{node.module}.{name}" if node.module else name
    parts = modname.split(".") if modname else []
    if not is_package:
        parts = parts[:-1]
    if node.level > 1:
        parts = parts[: len(parts) - (node.level - 1)]
    base = ".".join(p for p in [*parts, node.module or ""] if p)
    return f"{base}.{name}" if base else name


def index_module(source: str, modname: str = "", is_package: bool = False) -> ModuleIndex:
    tree = ast.parse(source)
    mod = ModuleIndex()
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            mod.names[stmt.name] = _function(stmt, is_method=False)
            if stmt.name == "__getattr__":
                mod.dynamic = True
        elif isinstance(stmt, ast.ClassDef):
            mod.names[stmt.name] = _class(stmt)
        elif isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            for t in targets:
                for n in ast.walk(t):
                    if isinstance(n, ast.Name):
                        mod.names.setdefault(n.id, Member(kind="variable", line=stmt.lineno))
        elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
            for alias in stmt.names:
                if alias.name == "*":
                    mod.dynamic = True  # star re-exports cannot be tracked statically
                    continue
                local = alias.asname or alias.name.split(".")[0]
                target = (
                    _import_target(modname, is_package, stmt, alias.name)
                    if isinstance(stmt, ast.ImportFrom)
                    else None
                )
                mod.names.setdefault(local, Member(kind="import", line=stmt.lineno, target=target))
        elif isinstance(stmt, (ast.If, ast.Try)):
            # Names defined under `if TYPE_CHECKING`/try-import fallbacks still exist at runtime.
            for sub in ast.walk(stmt):
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    mod.names.setdefault(sub.name, _function(sub, is_method=False))
                elif isinstance(sub, ast.ClassDef):
                    mod.names.setdefault(sub.name, _class(sub))
                elif isinstance(sub, ast.alias) and sub.name != "*":
                    local = sub.asname or sub.name.split(".")[0]
                    mod.names.setdefault(local, Member(kind="import"))
                elif isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                    mod.names.setdefault(sub.id, Member(kind="variable"))
        elif isinstance(stmt, ast.Expr) and _is_deprecation_call(stmt.value):
            mod.deprecated = True
    return mod


def _module_name(path: str) -> str | None:
    if not path.endswith(".py"):
        return None
    parts = path[:-3].split("/")
    if parts[-1] == "__init__":
        parts = parts[:-1]
    if not parts or any(not p.isidentifier() for p in parts):
        return None
    return ".".join(parts)


def index_distribution(path: Path) -> tuple[ApiIndex, list[str]]:
    """Static API index of a wheel or sdist, plus its top-level import names."""
    files: dict[str, bytes] = {}
    if path.suffix == ".whl" or path.suffix == ".zip":
        with zipfile.ZipFile(path) as zf:
            for info in zf.infolist():
                if info.filename.endswith(".py") and info.file_size < _MAX_FILE_BYTES:
                    files[info.filename] = zf.read(info)
    elif path.name.endswith((".tar.gz", ".tgz", ".tar.bz2")):
        with tarfile.open(path) as tf:
            for member in tf.getmembers():
                if (
                    member.isfile()
                    and member.name.endswith(".py")
                    and member.size < _MAX_FILE_BYTES
                ):
                    fh = tf.extractfile(member)
                    if fh:
                        # Strip "<name>-<version>/" and an optional "src/" prefix.
                        rel = member.name.split("/", 1)[1] if "/" in member.name else member.name
                        rel = rel[4:] if rel.startswith("src/") else rel
                        files[rel] = fh.read()
    else:
        raise DepGuardError(f"Unsupported distribution format: {path.name}")

    index: ApiIndex = {}
    for rel, data in files.items():
        if (
            rel.startswith(("tests/", "test/", "docs/", "examples/", "benchmarks/"))
            or ".data/" in rel
        ):
            continue
        mod = _module_name(rel)
        if not mod:
            continue
        try:
            index[mod] = index_module(
                io.TextIOWrapper(io.BytesIO(data), "utf-8", "replace").read(),
                mod,
                rel.endswith("__init__.py"),
            )
        except (SyntaxError, ValueError):
            index[mod] = ModuleIndex(dynamic=True)
    tops = sorted({m.split(".")[0] for m in index if m and not m.startswith("_")})
    return index, tops


# ---------------------------------------------------------------- usage scan


@dataclass
class ProjectUsage:
    symbol: str
    file: str
    line: int
    kwargs: list[str] = field(default_factory=list)
    positional: int = 0
    called: bool = False


def scan_usages(root: Path, import_names: list[str]) -> tuple[list[ProjectUsage], int]:
    """Every use of the given top-level packages in the project's Python files."""
    tops = set(import_names)
    usages: list[ProjectUsage] = []
    count = 0
    for path in _python_files(root):
        count += 1
        try:
            source = path.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(source)
        except (SyntaxError, ValueError, OSError):
            continue
        rel = str(path.relative_to(root))
        usages += _scan_tree(tree, rel, tops)
        if count >= _MAX_FILES:
            break
    return usages, count


def _python_files(root: Path):
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            entries = sorted(current.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.is_symlink():
                continue
            if entry.is_dir():
                if entry.name not in SKIP_DIRS and not entry.name.startswith("."):
                    stack.append(entry)
            elif entry.suffix == ".py" and entry.stat().st_size < _MAX_FILE_BYTES:
                yield entry


def _dotted(node: ast.AST) -> list[str] | None:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return list(reversed(parts))
    return None


def _scan_tree(tree: ast.AST, rel: str, tops: set[str]) -> list[ProjectUsage]:
    aliases: dict[str, str] = {}
    out: list[ProjectUsage] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name.split(".")[0] in tops:
                    if a.asname:
                        aliases[a.asname] = a.name
                    else:
                        aliases[a.name.split(".")[0]] = a.name.split(".")[0]
                    out.append(ProjectUsage(a.name, rel, node.lineno))
        elif (
            isinstance(node, ast.ImportFrom)
            and node.module
            and node.level == 0
            and node.module.split(".")[0] in tops
        ):
            for a in node.names:
                if a.name == "*":
                    out.append(ProjectUsage(node.module, rel, node.lineno))
                    continue
                full = f"{node.module}.{a.name}"
                aliases[a.asname or a.name] = full
                out.append(ProjectUsage(full, rel, node.lineno))
    if not aliases:
        return out
    calls: dict[int, ast.Call] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            calls[id(node.func)] = node
    seen_attr_nodes: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Attribute, ast.Name)) or id(node) in seen_attr_nodes:
            continue
        parts = _dotted(node)
        if not parts or parts[0] not in aliases:
            continue
        # Mark inner nodes so a.b.c is recorded once, not as a.b too.
        inner = node.value if isinstance(node, ast.Attribute) else None
        while isinstance(inner, ast.Attribute):
            seen_attr_nodes.add(id(inner))
            inner = inner.value
        if isinstance(node, ast.Name) and id(node) not in calls:
            continue  # bare name use is already recorded by its import
        symbol = ".".join([aliases[parts[0]], *parts[1:]])
        call = calls.get(id(node))
        out.append(
            ProjectUsage(
                symbol,
                rel,
                node.lineno,
                kwargs=[k.arg for k in call.keywords if k.arg] if call else [],
                positional=len(call.args) if call else 0,
                called=call is not None,
            )
        )
    return out


# ---------------------------------------------------------------- compare


def _lookup(index: ApiIndex, symbol: str) -> tuple[str | None, list[str]]:
    """Longest module prefix of `symbol` present in the index, and the remaining attributes."""
    parts = symbol.split(".")
    for i in range(len(parts), 0, -1):
        mod = ".".join(parts[:i])
        if mod in index:
            return mod, parts[i:]
    return None, parts


def _member(index: ApiIndex, mod: str, attrs: list[str], depth: int = 0) -> Member | str | None:
    """Member for attrs in module; 'unknown' when static analysis cannot tell."""
    m = index[mod]
    if not attrs:
        return Member(kind="module", deprecated=m.deprecated)
    first = m.names.get(attrs[0])
    if first is None:
        return "unknown" if m.dynamic else None
    if first.kind == "import" and first.target and depth < 5:
        # Follow re-exports such as `from .core import run` to the real definition.
        target_mod, rest = _lookup(index, ".".join([first.target, *attrs[1:]]))
        if target_mod is None:
            return "unknown"  # re-exported from another distribution
        if target_mod != mod or rest != attrs:
            return _member(index, target_mod, rest, depth + 1)
    if len(attrs) == 1:
        return first
    if first.kind == "class":
        sub = first.members.get(attrs[1])
        if sub is None:
            return "unknown" if first.has_bases else None
        return sub if len(attrs) == 2 else "unknown"
    return "unknown"


def compare(
    old: ApiIndex, new: ApiIndex, usages: list[ProjectUsage], dist_names: tuple[str, str]
) -> tuple[list[BreakingFinding], int]:
    findings: dict[tuple[str, str], BreakingFinding] = {}
    unresolved = 0
    old_ref, new_ref = dist_names

    def add(kind, symbol, severity, confidence, detail, usage, evidence):
        key = (kind, symbol)
        if key not in findings:
            findings[key] = BreakingFinding(
                kind=kind,
                symbol=symbol,
                severity=severity,
                confidence=confidence,
                detail=detail,
                usages=[],
                evidence=evidence,
            )
        f = findings[key]
        loc = f"{usage.file}:{usage.line}"
        if len(f.usages) < _MAX_USAGES_PER_FINDING and all(u.location != loc for u in f.usages):
            f.usages.append(Usage(symbol=usage.symbol, location=loc))

    for use in usages:
        old_mod, old_attrs = _lookup(old, use.symbol)
        if old_mod is None:
            unresolved += 1
            continue
        old_member = _member(old, old_mod, old_attrs)
        if old_member in (None, "unknown"):
            unresolved += 1
            continue  # the old version did not define it statically either
        new_mod, new_attrs = _lookup(new, use.symbol)
        if new_mod is None or (new_mod != old_mod and len(new_mod) < len(old_mod)):
            moved = _find_elsewhere(new, use.symbol.split(".")[-1])
            add(
                "removed_module",
                old_mod,
                "high",
                "high",
                f"Module {old_mod} no longer exists in the new version"
                + (f"; a '{use.symbol.split('.')[-1]}' exists in {moved}" if moved else ""),
                use,
                [
                    Evidence(source="wheel", detail=f"{old_mod} present", ref=old_ref),
                    Evidence(source="wheel", detail=f"{old_mod} absent", ref=new_ref),
                ],
            )
            continue
        new_member = _member(new, new_mod, new_attrs)
        target = ".".join([old_mod, *old_attrs])
        # A module with __getattr__ may still serve the name dynamically: report it, but say so.
        dynamic_gap = (
            new_member == "unknown"
            and len(new_attrs) == 1
            and new[new_mod].dynamic
            and new_attrs[0] not in new[new_mod].names
        )
        if new_member is None or dynamic_gap:
            leaf = old_attrs[-1] if old_attrs else old_mod
            moved = _find_elsewhere(new, leaf)
            kind = "removed_member" if len(old_attrs) > 1 else "removed_name"
            confidence = "high" if kind == "removed_name" else "medium"
            note = ""
            if dynamic_gap:
                confidence = "low"
                note = f" (statically; {new_mod} defines __getattr__ and may still provide it)"
            add(
                kind,
                target,
                "high",
                confidence,
                f"{target} was removed{note}"
                + (f"; '{leaf}' now exists in {moved}" if moved else ""),
                use,
                [
                    Evidence(source="wheel", detail=f"defined in {old_mod}", ref=old_ref),
                    Evidence(source="wheel", detail=f"not defined in {new_mod}", ref=new_ref),
                ],
            )
            continue
        if new_member == "unknown":
            continue
        if isinstance(new_member, Member) and isinstance(old_member, Member):
            if new_member.deprecated and not old_member.deprecated:
                add(
                    "deprecated",
                    target,
                    "low",
                    "medium",
                    f"{target} is newly deprecated in the new version",
                    use,
                    [Evidence(source="wheel", detail="deprecation marker", ref=new_ref)],
                )
            if use.called and new_member.kind in {"function", "class"}:
                problems = _signature_problems(old_member, new_member, use)
                for problem in problems:
                    add(
                        "signature_change",
                        target,
                        "medium",
                        "medium",
                        problem,
                        use,
                        [
                            Evidence(
                                source="wheel",
                                detail=f"params {old_member.params} -> {new_member.params}",
                                ref=new_ref,
                            )
                        ],
                    )
    order = {"high": 0, "medium": 1, "low": 2}
    return sorted(findings.values(), key=lambda f: (order[f.severity], f.symbol)), unresolved


def _signature_problems(old: Member, new: Member, use: ProjectUsage) -> list[str]:
    problems = []
    for kw in use.kwargs:
        if kw in new.params or new.varkw:
            continue
        if kw in old.params:
            problems.append(f"keyword argument '{kw}' is no longer accepted")
        elif old.varkw:
            problems.append(
                f"keyword argument '{kw}' was accepted through **kwargs before; the new version "
                "has no **kwargs and no parameter of that name"
            )
    if (
        use.positional > new.positional
        and not new.varargs
        and use.positional <= max(old.positional, use.positional)
        and (old.varargs or use.positional <= old.positional)
    ):
        problems.append(
            f"called with {use.positional} positional argument(s); new version accepts "
            f"{new.positional}"
        )
    return problems


def _find_elsewhere(index: ApiIndex, name: str) -> str | None:
    hits = [mod for mod, m in index.items() if name in m.names and m.names[name].kind != "import"]
    return sorted(hits, key=len)[0] if hits else None


# ---------------------------------------------------------------- changelog

_CHANGELOG_KEYS = (
    "changelog",
    "changes",
    "release notes",
    "releasenotes",
    "history",
    "news",
    "what's new",
    "whatsnew",
)
_BREAKING_WORDS = re.compile(r"remov|deprecat|renam|breaking|no longer|drop", re.IGNORECASE)
_TAGS = re.compile(r"<[^>]+>")


def changelog_url(meta: dict[str, Any]) -> str | None:
    for key, url in (meta.get("project_urls") or {}).items():
        if any(k in key.lower() for k in _CHANGELOG_KEYS):
            if "github.com" in url and "/blob/" in url:
                url = url.replace("github.com", "raw.githubusercontent.com").replace("/blob/", "/")
            return url
    return None


_HEADING_VERSION = re.compile(r"(?<![\w.])v?(\d+\.\d+(?:\.\d+)?(?:[abrc]+\d+)?)(?![\w.])")


def _section_version(line: str) -> Version | None:
    """The version a changelog heading names (short line with a version number), if any."""
    if len(line) > 80:
        return None
    m = _HEADING_VERSION.search(line)
    if not m:
        return None
    try:
        return Version(m.group(1))
    except InvalidVersion:
        return None


def changelog_mentions(
    text: str,
    symbols: set[str],
    from_version: str | None = None,
    to_version: str | None = None,
    ignore: set[str] | None = None,
) -> tuple[list[ChangelogMention], bool]:
    """Breaking-sounding lines that name a used symbol, limited to releases after
    from_version up to to_version when the changelog has version headings.
    Returns the mentions and whether the scan was limited to that range."""
    text = _TAGS.sub(" ", text)
    ignore = {x.lower() for x in (ignore or set())}
    leaves = {s.split(".")[-1] for s in symbols}
    leaves = {x for x in leaves if len(x) >= 4 and x.lower() not in ignore}
    lines = [" ".join(raw.split()) for raw in text.splitlines()]
    lo = Version(from_version) if from_version else None
    hi = Version(to_version) if to_version else None
    sections = [_section_version(line) for line in lines]
    scoped = bool(lo and hi and any(v is not None and lo < v <= hi for v in sections))
    current: Version | None = None
    out: list[ChangelogMention] = []
    for line, heading in zip(lines, sections, strict=True):
        if heading is not None:
            current = heading
            continue
        if scoped and (current is None or not (lo < current <= hi)):
            continue
        if not line or not _BREAKING_WORDS.search(line):
            continue
        for leaf in leaves:
            if re.search(rf"\b{re.escape(leaf)}\b", line):
                out.append(ChangelogMention(line=line[:240], matched=leaf))
                break
        if len(out) >= 20:
            break
    return out, scoped


# ---------------------------------------------------------------- entry point


def _pick_dist(files: list[dict[str, Any]]) -> dict[str, Any] | None:
    wheels = [f for f in files if f["filename"].endswith(".whl")]
    pure = [f for f in wheels if f["filename"].endswith("-none-any.whl")]
    if pure:
        return pure[0]
    if wheels:
        return sorted(wheels, key=lambda f: f["size"])[0]
    sdists = [f for f in files if f["packagetype"] == "sdist"]
    return sdists[0] if sdists else None


def _load_index(pypi: PyPI, name: str, version: str) -> tuple[ApiIndex, list[str], str]:
    info = pypi.version_info(name, version)
    dist = _pick_dist(info["files"])
    if dist is None:
        raise DepGuardError(f"No downloadable distribution for {name}=={version}.")
    path = pypi.download(dist["url"], dist["filename"], dist.get("sha256"))
    index, tops = index_distribution(path)
    return index, tops, dist["filename"]


def analyze(
    project: Project,
    name: str,
    to_version: str,
    from_version: str | None,
    pypi: PyPI,
    current: str | None,
) -> BreakingReport:
    name = canonicalize_name(name)
    from_version = from_version or current
    if not from_version:
        raise DepGuardError(f"{name} is not installed; pass from_version explicitly.")
    old_index, old_tops, old_file = _load_index(pypi, name, from_version)
    new_index, new_tops, new_file = _load_index(pypi, name, to_version)
    import_names = sorted(set(old_tops) | set(new_tops))
    if not import_names:
        raise DepGuardError(f"Could not find Python modules in {old_file}.")
    usages, files_scanned = scan_usages(project.root, import_names)
    findings, unresolved = compare(old_index, new_index, usages, (old_file, new_file))

    warnings: list[str] = []
    mentions: list[ChangelogMention] = []
    url = changelog_url(pypi.version_info(name, to_version)) or changelog_url(pypi.project(name))
    if url and usages:
        try:
            mentions, scoped = changelog_mentions(
                pypi.fetch_text(url),
                {u.symbol for u in usages},
                from_version,
                to_version,
                ignore={name, *import_names},
            )
            if not scoped:
                warnings.append(
                    "Changelog has no version headings DepGuard could read; mentions may come "
                    "from any release."
                )
        except DepGuardError as exc:
            warnings.append(f"Changelog not read: {exc}")
    elif not url:
        warnings.append("The package metadata links no changelog.")

    risky = [f for f in findings if f.severity in {"high", "medium"}]
    if not usages:
        summary = f"Your code does not import {', '.join(import_names)}; no direct API risk found."
        verdict = "no_risks_found"
    elif risky:
        top = "; ".join(f"{f.symbol} ({f.kind}, {len(f.usages)} use(s))" for f in risky[:5])
        summary = (
            f"{len(risky)} breaking change(s) in {name} {from_version} -> {to_version} affect "
            f"your code: {top}."
        )
        verdict = "risks_found"
    else:
        dep = len(findings)
        summary = (
            f"No removed or changed APIs among the {len(usages)} uses of {name} found in your code"
            + (f"; {dep} deprecation warning(s)." if dep else ".")
        )
        verdict = "no_risks_found"
    if mentions:
        summary += f" The changelog mentions {len(mentions)} of the symbols you use."
    return BreakingReport(
        summary=summary,
        package=name,
        from_version=from_version,
        to_version=to_version,
        import_names=import_names,
        files_scanned=files_scanned,
        usages_found=len(usages),
        unresolved_usages=unresolved,
        findings=findings,
        changelog_url=url,
        changelog_mentions=mentions,
        compatibility=Compatibility(
            dependency="unknown",
            application=verdict,
            note="Static analysis of both versions' source and your code. Dynamic access, "
            "C extensions and behaviour changes are not covered; run validate_upgrade to test.",
        ),
        evidence=[
            Evidence(source="wheel", detail=f"{len(old_index)} modules indexed", ref=old_file),
            Evidence(source="wheel", detail=f"{len(new_index)} modules indexed", ref=new_file),
            Evidence(
                source="ast",
                detail=f"{files_scanned} project files scanned, "
                f"{len(usages)} uses of {', '.join(import_names)}",
            ),
        ],
        warnings=warnings,
    )
