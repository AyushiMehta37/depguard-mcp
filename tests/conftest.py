from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path

import pytest

from depguard import cache, pypi
from depguard.config import Settings, set_settings

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="session")
def cache_dir(tmp_path_factory) -> Path:
    shared = os.environ.get("DEPGUARD_TEST_CACHE")
    return Path(shared) if shared else tmp_path_factory.mktemp("depguard-cache")


@pytest.fixture(autouse=True)
def settings(tmp_path, cache_dir) -> Settings:
    s = Settings(allowed_roots=[FIXTURES.resolve(), tmp_path.resolve()], cache_dir=cache_dir)
    set_settings(s)
    cache.reset_cache()
    pypi.reset_pypi()
    yield s
    cache.reset_cache()
    pypi.reset_pypi()


@pytest.fixture
def fixture_copy(tmp_path):
    """Copy a fixture project into tmp_path so tests can never alter the originals."""

    def make(name: str) -> Path:
        dst = tmp_path / name
        shutil.copytree(FIXTURES / name, dst)
        return dst.resolve()

    return make


def tree_hash(root: Path) -> str:
    h = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.is_file():
            h.update(str(path.relative_to(root)).encode())
            h.update(path.read_bytes())
    return h.hexdigest()
