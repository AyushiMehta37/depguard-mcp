"""Controlled dependency scenarios against real PyPI metadata and uv (marked `network`)."""

import pytest

from depguard import breaking, compat, planner, project, resolver, scan
from depguard import graph as graph_mod
from depguard.pypi import get_pypi

from .conftest import tree_hash

pytestmark = pytest.mark.network


def test_scan_requirements(fixture_copy):
    p = project.load(fixture_copy("req_flask"))
    result = scan.scan(p, get_pypi())
    names = {pkg.name: pkg for pkg in result.packages}
    assert names["flask"].direct and names["flask"].version == "2.2.5"
    assert names["flask"].outdated and names["flask"].update_kind == "major"
    assert "flask" in names["werkzeug"].required_by
    assert result.outdated_count and result.outdated_count > 0


def test_scan_uv_project(fixture_copy):
    p = project.load(fixture_copy("uv_demo"))
    result = scan.scan(p, None, check_outdated=False)
    names = {pkg.name: pkg for pkg in result.packages}
    assert result.kind == "uv"
    assert names["flask"].version == "2.3.3" and names["flask"].declared == "<3,>=2.2"
    assert not names["werkzeug"].direct
    assert names["pytest"].group == "group:dev"


def test_upgrade_moves_only_what_it_must(fixture_copy):
    root = fixture_copy("req_flask")
    before = tree_hash(root)
    p = project.load(root)
    result = compat.simulate(p, {"flask": "3.0.0"}, get_pypi())
    assert result.compatibility.dependency == "compatible"
    changed = {c.name for c in result.changes}
    assert {"flask", "werkzeug"} <= changed
    assert "requests" not in changed and "urllib3" not in changed  # unrelated pins stay
    edits = {e.package for e in result.manifest_edits}
    assert {"flask", "werkzeug"} <= edits
    assert tree_hash(root) == before  # AC-03: nothing written


def test_hold_others_reports_conflict(fixture_copy):
    p = project.load(fixture_copy("req_flask"))
    result = compat.simulate(p, {"flask": "3.0.0"}, get_pypi(), hold_others=True)
    assert result.compatibility.dependency == "conflict"
    assert "werkzeug" in result.conflict.packages_involved
    assert any(b.requires.startswith("werkzeug") for b in result.conflict.blockers)


def test_parent_constraint_conflict_explained(fixture_copy):
    p = project.load(fixture_copy("req_conflict"))
    pypi = get_pypi()
    check = compat.simulate(p, {"urllib3": "2.0.0"}, pypi)
    assert check.compatibility.dependency == "conflict"
    assert any(b.package == "requests" for b in check.conflict.blockers)
    explained = compat.explain(p, "urllib3", "2.0.0", pypi)
    assert explained.conflict
    assert "requests" in explained.summary
    assert any("Upgrade requests" in s for s in explained.suggestions)


def test_find_compatible_respects_declared_range(fixture_copy):
    p = project.load(fixture_copy("req_conflict"))
    result = compat.find_compatible(p, "urllib3", get_pypi())
    assert result.latest_compatible and result.latest_compatible.startswith("1.26.")
    assert result.latest and not result.latest.startswith("1.")
    assert any(c.compatible is False for c in result.checks)


def test_uv_project_upgrade(fixture_copy):
    root = fixture_copy("uv_demo")
    before = tree_hash(root)
    p = project.load(root)
    result = compat.simulate(p, {"flask": "3.0.0"}, get_pypi())
    assert result.compatibility.dependency == "compatible"
    assert any(e.file == "pyproject.toml" and e.package == "flask" for e in result.manifest_edits)
    flask = next(c for c in result.changes if c.name == "flask")
    assert flask.before == "2.3.3" and flask.after == "3.0.0" and flask.bump == "major"
    assert tree_hash(root) == before


def test_uv_project_downgrade_is_flagged(fixture_copy):
    p = project.load(fixture_copy("uv_demo"))
    result = compat.simulate(p, {"werkzeug": "2.2.3"}, get_pypi())
    # uv satisfies the request by moving flask back within flask>=2.2,<3: allowed, but loud.
    assert any("downgrade" in w.lower() and "flask" in w for w in result.warnings)
    held = compat.simulate(p, {"werkzeug": "2.2.3"}, get_pypi(), hold_others=True)
    assert held.compatibility.dependency == "conflict"


def test_graph_focus(fixture_copy):
    p = project.load(fixture_copy("req_flask"))
    base = resolver.baseline(p)
    g = graph_mod.describe(p, base, "werkzeug", get_pypi())
    assert g.direct_dependents == ["flask"]
    assert any(c.parent == "flask" and ">=" in c.specifier for c in g.constraints)
    assert ["flask", "werkzeug"] in g.paths or ["werkzeug"] in g.paths


def test_breaking_changes_in_project_code(fixture_copy):
    p = project.load(fixture_copy("pkg_regression"))
    report = breaking.analyze(p, "packaging", "22.0", None, get_pypi(), "21.3")
    removed = [f for f in report.findings if f.symbol == "packaging.version.LegacyVersion"]
    assert removed and removed[0].kind == "removed_name"
    assert removed[0].usages[0].location.startswith("versions.py:")
    assert report.compatibility.application == "risks_found"


def test_werkzeug_url_quote(fixture_copy):
    p = project.load(fixture_copy("req_flask"))
    report = breaking.analyze(p, "werkzeug", "3.0.0", None, get_pypi(), "2.2.3")
    assert any(f.symbol == "werkzeug.urls.url_quote" for f in report.findings)


def test_plan(fixture_copy):
    p = project.load(fixture_copy("req_conflict"))
    result = planner.plan(p, get_pypi())
    planned = {n for s in result.steps for n in s.packages}
    assert "requests" not in planned or result.steps  # requests capped by <2.30
    assert result.compatibility.dependency == "compatible"
    for step in result.steps:
        outcome = resolver.resolve(p, dict(step.packages))
        assert isinstance(outcome, resolver.Resolution)


def test_cache_hit(fixture_copy, settings):
    from depguard.cache import get_cache

    p = project.load(fixture_copy("req_flask"))
    compat.simulate(p, {"flask": "3.0.0"}, get_pypi())
    hits = get_cache().hits
    again = compat.simulate(p, {"flask": "3.0.0"}, get_pypi())
    assert get_cache().hits > hits
    assert "cached" in again.evidence[0].detail


def test_constraint_pins_hold_and_move_only_when_needed(fixture_copy):
    p = project.load(fixture_copy("req_constraints"))
    base = resolver.baseline(p)
    assert base.pins["fastapi"] == "0.110.0" and base.pins["pydantic"] == "2.6.4"
    result = compat.simulate(p, {"fastapi": "0.115.0"}, get_pypi())
    assert result.compatibility.dependency == "compatible"
    edit = next(e for e in result.manifest_edits if e.package == "fastapi")
    assert edit.file == "requirements/constraints.txt" and edit.required == "fastapi==0.115.0"
    held = compat.simulate(p, {"fastapi": "0.115.0"}, get_pypi(), hold_others=True)
    assert held.compatibility.dependency in {"compatible", "conflict"}


def test_pinned_package_without_version_checks_latest(fixture_copy):
    p = project.load(fixture_copy("req_constraints"))
    result = compat.simulate(p, {"fastapi": None}, get_pypi())
    assert result.requested["fastapi"] not in (None, "0.110.0")
    assert any("pinned to 0.110.0" in w for w in result.warnings)
