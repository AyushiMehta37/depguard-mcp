import zipfile

from depguard import breaking


def _wheel(path, files):
    with zipfile.ZipFile(path, "w") as zf:
        for name, src in files.items():
            zf.writestr(name, src)
    return path


OLD = {
    "lib/__init__.py": "from .core import run, Client\nfrom .util import helper\n",
    "lib/core.py": (
        "def run(cmd, timeout=None, shell=False):\n    pass\n\n"
        "class Client:\n    def get(self, url, verify=True):\n        pass\n"
        "    def close(self):\n        pass\n"
    ),
    "lib/util.py": "def helper():\n    pass\n",
    "lib/legacy.py": "def old():\n    pass\n",
}
NEW = {
    "lib/__init__.py": "from .core import run, Client\n",
    "lib/core.py": (
        "import warnings\n"
        "def run(cmd, timeout=None):\n"
        "    warnings.warn('use execute', DeprecationWarning)\n\n"
        "class Client:\n    def get(self, url):\n        pass\n"
    ),
    "lib/util.py": "def helper2():\n    pass\n",
}
PROJECT = """
import lib
from lib import helper
from lib.legacy import old
from lib.core import Client as C

lib.run("ls", shell=True)
c = C()
c.close()
C.close(c)
C.get(c, "u", verify=False)
helper()
old()
"""


def test_compare_finds_removals_and_signature_changes(tmp_path):
    old_idx, tops = breaking.index_distribution(_wheel(tmp_path / "lib-1.whl", OLD))
    new_idx, _ = breaking.index_distribution(_wheel(tmp_path / "lib-2.whl", NEW))
    assert tops == ["lib"]
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "app.py").write_text(PROJECT)
    usages, scanned = breaking.scan_usages(proj, ["lib"])
    assert scanned == 1
    findings, _ = breaking.compare(old_idx, new_idx, usages, ("lib-1.whl", "lib-2.whl"))
    by = {(f.kind, f.symbol): f for f in findings}
    assert ("removed_name", "lib.helper") in by
    assert ("removed_module", "lib.legacy") in by
    assert ("removed_member", "lib.core.Client.close") in by
    sig = by[("signature_change", "lib.run")]
    assert "shell" in sig.detail and sig.usages[0].location == "app.py:7"
    assert ("deprecated", "lib.run") in by
    assert any("verify" in f.detail for f in findings if f.symbol == "lib.core.Client.get")


def test_kwargs_swallowed_by_old_varkw(tmp_path):
    old = {"q/__init__.py": "def Query(default=None, **extra):\n    pass\n"}
    new = {"q/__init__.py": "def Query(default=None, *, alias=None):\n    pass\n"}
    old_idx, _ = breaking.index_distribution(_wheel(tmp_path / "q-1.whl", old))
    new_idx, _ = breaking.index_distribution(_wheel(tmp_path / "q-2.whl", new))
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "api.py").write_text("from q import Query\nQuery(None, example=1, alias='a')\n")
    usages, _ = breaking.scan_usages(proj, ["q"])
    findings, _ = breaking.compare(old_idx, new_idx, usages, ("a", "b"))
    details = [f.detail for f in findings if f.kind == "signature_change"]
    assert len(details) == 1 and "'example'" in details[0] and "**kwargs" in details[0]


def test_conditional_warning_is_not_whole_deprecation():
    src = (
        "import warnings\n"
        "def create(url, strategy=None):\n"
        "    if strategy:\n"
        "        warnings.warn('strategy is deprecated', DeprecationWarning)\n"
        "def old():\n"
        "    warnings.warn('use new', DeprecationWarning)\n"
    )
    mod = breaking.index_module(src)
    assert not mod.names["create"].deprecated and mod.names["old"].deprecated


def test_changelog_mentions():
    text = (
        "<h2>Version 3.1.0</h2>\n<li>Removed <code>url_unquote</code></li>\n"
        "<h2>Version 3.0.0</h2>\n<li>Removed <code>url_quote</code>; use urllib</li>\n"
        "<li>Fixed a bug in Werkzeug</li>\n"
        "<h2>Version 2.3.0</h2>\n<li>Deprecated <code>url_encode</code></li>\n"
    )
    symbols = {"werkzeug.urls.url_quote", "werkzeug.urls.url_unquote", "werkzeug.urls.url_encode"}
    mentions, scoped = breaking.changelog_mentions(
        text, symbols, "2.3.0", "3.0.0", ignore={"werkzeug"}
    )
    assert scoped
    assert [m.matched for m in mentions] == ["url_quote"]
    unscoped, scoped = breaking.changelog_mentions("Removed url_quote", symbols)
    assert not scoped and len(unscoped) == 1


def test_changelog_url_rewrites_github_blob():
    meta = {"project_urls": {"Changes": "https://github.com/o/r/blob/main/CHANGES.rst"}}
    assert breaking.changelog_url(meta) == "https://raw.githubusercontent.com/o/r/main/CHANGES.rst"
