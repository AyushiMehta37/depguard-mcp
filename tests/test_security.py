import os

import pytest

from depguard.errors import AccessDenied, ProjectError
from depguard.security import redact, resolve_project_path, scrubbed_env


def test_allowed_path(tmp_path):
    assert resolve_project_path(tmp_path) == tmp_path.resolve()


def test_outside_root_refused(tmp_path_factory):
    outside = tmp_path_factory.mktemp("elsewhere")
    with pytest.raises(AccessDenied):
        resolve_project_path(outside)


def test_symlink_escape_refused(tmp_path, tmp_path_factory):
    outside = tmp_path_factory.mktemp("secret")
    link = tmp_path / "link"
    link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(AccessDenied):
        resolve_project_path(link)


def test_dotdot_escape_refused(tmp_path):
    with pytest.raises(AccessDenied):
        resolve_project_path(tmp_path / ".." / "..")


def test_missing_path(tmp_path):
    with pytest.raises(ProjectError):
        resolve_project_path(tmp_path / "nope")


def test_redacts_url_credentials_and_tokens(monkeypatch):
    monkeypatch.setenv("MY_API_TOKEN", "supersecretvalue123")
    text = (
        "index https://user:hunter2@pypi.example.com/simple and ghp_abcdefghijklmnopqrstuvwxyz0123"
        " plus supersecretvalue123"
    )
    out = redact(text)
    assert "hunter2" not in out and "ghp_" not in out and "supersecretvalue123" not in out
    assert "https://***:***@pypi.example.com" in out


def test_scrubbed_env_drops_secrets(monkeypatch):
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    monkeypatch.setenv("UV_INDEX_URL", "https://example.com/simple")
    env = scrubbed_env()
    assert "AWS_SECRET_ACCESS_KEY" not in env
    assert env["UV_INDEX_URL"] == "https://example.com/simple"
    assert env["PATH"] == os.environ["PATH"]
