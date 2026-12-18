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


def test_changelog_mentions():
    text = "<li>Removed <code>url_quote</code>; use urllib</li>\n<li>Fixed a bug</li>"
    mentions = breaking.changelog_mentions(text, {"werkzeug.urls.url_quote"})
    assert len(mentions) == 1 and mentions[0].matched == "url_quote"


def test_changelog_url_rewrites_github_blob():
    meta = {"project_urls": {"Changes": "https://github.com/o/r/blob/main/CHANGES.rst"}}
    assert breaking.changelog_url(meta) == "https://raw.githubusercontent.com/o/r/main/CHANGES.rst"
