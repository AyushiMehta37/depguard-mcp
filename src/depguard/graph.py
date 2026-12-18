"""Dependency graph built with NetworkX from a resolution."""

from __future__ import annotations

from itertools import islice

import networkx as nx
from packaging.utils import canonicalize_name

from .errors import DepGuardError
from .models import Constraint, Evidence, GraphResult
from .project import ROOT, Project
from .pypi import PyPI
from .resolver import Resolution

_MAX_ADJACENCY_NODES = 400
_MAX_PATHS = 10


def build(project: Project, resolution: Resolution) -> nx.DiGraph:
    g = nx.DiGraph()
    g.add_node(ROOT, version=None)
    for name, version in resolution.pins.items():
        g.add_node(name, version=version)
    for parent, child in resolution.edges:
        if child in g and (parent == ROOT or parent in g):
            g.add_edge(parent, child)
    for name in project.direct_names():
        if name in g:
            g.add_edge(ROOT, name)
    return g


def parent_constraints(
    g: nx.DiGraph, project: Project, name: str, pypi: PyPI | None
) -> tuple[list[Constraint], list[str]]:
    """What each parent requires of `name`: manifest specifiers and PyPI requires_dist."""
    constraints: list[Constraint] = []
    warnings: list[str] = []
    for dep in project.declared(name):
        constraints.append(
            Constraint(
                parent=f"{ROOT} ({dep.source})",
                parent_version=None,
                specifier=dep.specifier or "(any)",
                marker=dep.marker,
            )
        )
    if pypi is None:
        return constraints, warnings
    for parent in sorted(g.predecessors(name)) if name in g else []:
        if parent == ROOT:
            continue
        version = g.nodes[parent].get("version")
        if not version:
            continue
        try:
            reqs = pypi.requirements(parent, version)
        except DepGuardError as exc:
            warnings.append(f"Could not read {parent}=={version} metadata: {exc}")
            continue
        for req in reqs:
            if canonicalize_name(req.name) == name:
                marker = str(req.marker) if req.marker else None
                if marker and "extra" in marker:
                    marker = f"{marker} (only with that extra)"
                constraints.append(
                    Constraint(
                        parent=parent,
                        parent_version=version,
                        specifier=str(req.specifier) or "(any)",
                        marker=marker,
                    )
                )
    return constraints, warnings


def describe(
    project: Project, resolution: Resolution, package: str | None, pypi: PyPI | None
) -> GraphResult:
    g = build(project, resolution)
    nodes = g.number_of_nodes() - 1
    in_degree = sorted(
        ((n, g.in_degree(n)) for n in g.nodes if n != ROOT), key=lambda x: (-x[1], x[0])
    )
    evidence = [
        Evidence(
            source="uv.lock" if project.kind == "uv" else "uv",
            detail=f"{nodes} packages, {g.number_of_edges()} edges",
            ref=resolution.command,
        )
    ]
    if package is None:
        adjacency = None
        if nodes <= _MAX_ADJACENCY_NODES:
            adjacency = {n: sorted(g.successors(n)) for n in sorted(g.nodes, key=str)}
        direct = sorted(g.successors(ROOT))
        return GraphResult(
            summary=f"{len(direct)} direct and {nodes - len(direct)} transitive packages.",
            node_count=nodes,
            edge_count=g.number_of_edges(),
            direct_dependencies=direct,
            adjacency=adjacency,
            most_depended_on=[x for x in in_degree[:10] if x[1] > 1],
            evidence=evidence,
        )

    name = canonicalize_name(package)
    if name not in g:
        raise DepGuardError(f"'{package}' is not in this project's resolved dependencies.")
    dependents = sorted(n for n in nx.ancestors(g, name) if n != ROOT)
    dependencies = sorted(nx.descendants(g, name))
    paths = [
        [p for p in path if p != ROOT]
        for path in islice(nx.all_simple_paths(g, ROOT, name), _MAX_PATHS)
    ]
    constraints, warnings = parent_constraints(g, project, name, pypi)
    for c in constraints:
        evidence.append(
            Evidence(
                source="pypi" if c.parent_version else "pyproject",
                detail=f"{c.parent} requires {name}{c.specifier if c.specifier != '(any)' else ''}",
                ref=f"{c.parent}=={c.parent_version}" if c.parent_version else None,
            )
        )
    is_direct = g.has_edge(ROOT, name)
    via = "directly" if is_direct else f"through {len(g.pred[name])} parent(s)"
    summary = (
        f"{name} {g.nodes[name]['version']} is required {via}; {len(dependents)} package(s) "
        f"depend on it and it pulls in {len(dependencies)}. Upgrading it can affect: "
        f"{', '.join(dependents) or 'only your project'}."
    )
    result = GraphResult(
        summary=summary,
        node_count=nodes,
        edge_count=g.number_of_edges(),
        package=name,
        version=g.nodes[name]["version"],
        direct=is_direct,
        dependents=dependents,
        direct_dependents=sorted(p for p in g.predecessors(name) if p != ROOT),
        dependencies=dependencies,
        direct_dependencies=sorted(g.successors(name)),
        paths=paths,
        constraints=constraints,
        evidence=evidence,
    )
    if warnings:
        result.evidence.append(Evidence(source="depguard", detail="; ".join(warnings)))
    return result
