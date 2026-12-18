import pytest

from depguard import project
from depguard.errors import ProjectError
from depguard.project import ROOT
from depguard.resolver import bump_kind, diff, min_python, parse_compiled

from .conftest import FIXTURES


def test_requirements_with_include(tmp_path):
    (tmp_path / "base.txt").write_text("requests==2.31.0  # pinned\n")
    (tmp_path / "requirements.txt").write_text(
        "-r base.txt\n"
        "flask[async]>=2.2,<3 ; python_version >= '3.8'\n"
        "-e ./local\n"
        "--index-url https://example.com/simple\n"
        "numpy==1.26.4 \\\n    --hash=sha256:abc\n"
    )
    p = project.load(tmp_path)
    assert p.kind == "requirements"
    names = {d.name: d for d in p.direct}
    assert names["requests"].exact_pin == "2.31.0"
    assert names["flask"].extras == ["async"] and names["flask"].marker
    assert names["numpy"].exact_pin == "1.26.4"
    assert any("editable" in w for w in p.warnings)
    assert set(p.files) == {"requirements.txt", "base.txt"}


def test_pyproject_groups(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="x"\nversion="1"\nrequires-python=">=3.11"\n'
        'dependencies=["httpx>=0.27"]\n'
        '[project.optional-dependencies]\ncli=["rich"]\n'
        '[dependency-groups]\ndev=["pytest", {include-group = "lint"}]\nlint=["ruff"]\n'
    )
    p = project.load(tmp_path)
    assert p.kind == "pyproject"
    groups = {d.name: d.group for d in p.direct}
    assert groups == {
        "httpx": "main",
        "rich": "extra:cli",
        "pytest": "group:dev",
        "ruff": "group:lint",
    }
    assert min_python(p.requires_python) == "3.11"


def test_uv_lock():
    p = project.load(FIXTURES / "uv_demo")
    assert p.kind == "uv"
    assert "uv-demo" in p.lock_roots
    assert p.locked["flask"].version == "2.3.3"
    assert ("werkzeug", None) in p.locked["flask"].dependencies


def test_no_dependency_files(tmp_path):
    with pytest.raises(ProjectError):
        project.load(tmp_path)


def test_parse_compiled_and_diff():
    before = parse_compiled(
        "flask==2.2.5              # via -r requirements.in\n"
        "werkzeug==2.2.3           # via flask\n"
        "colorama==0.4.6 ; sys_platform == 'win32'  # via click\n"
    )
    assert before.pins == {"flask": "2.2.5", "werkzeug": "2.2.3", "colorama": "0.4.6"}
    assert (ROOT, "flask") in before.edges and ("flask", "werkzeug") in before.edges
    after = parse_compiled(
        "flask==3.0.0  # via -r requirements.in\nwerkzeug==3.0.1  # via flask\n"
        "blinker==1.9.0  # via flask\n"
    )
    changes = {c.name: c for c in diff(before, after, {"flask"})}
    assert changes["flask"].bump == "major" and changes["flask"].requested
    assert changes["blinker"].kind == "added"
    assert changes["colorama"].kind == "removed"


def test_bump_kind():
    assert bump_kind("1.2.3", "1.2.4") == "patch"
    assert bump_kind("1.2.3", "1.3.0") == "minor"
    assert bump_kind("1.2.3", "2.0.0") == "major"


def test_constraint_files(tmp_path):
    (tmp_path / "requirements").mkdir()
    (tmp_path / "requirements" / "constraints.txt").write_text("fastapi==0.110.0\nruff==0.5.0\n")
    (tmp_path / "requirements" / "base.txt").write_text(
        "-c constraints.txt\nfastapi>=0.100\nhttpx>=0.27\n"
    )
    p = project.load(tmp_path)
    assert {d.name for d in p.direct} == {"fastapi", "httpx"}
    assert {c.name: c.exact_pin for c in p.constraints} == {"fastapi": "0.110.0", "ruff": "0.5.0"}
    assert p.locked["fastapi"].version == "0.110.0"
    assert [d.source for d in p.declared("fastapi")] == [
        "requirements/base.txt",
        "requirements/constraints.txt",
    ]
    assert any("httpx" in w and "ranges" in w for w in p.warnings)
    assert "requirements/constraints.txt" in p.files
