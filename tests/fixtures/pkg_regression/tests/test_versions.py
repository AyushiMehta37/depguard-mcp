import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def test_is_newer():
    from versions import is_newer

    assert is_newer("2.0", "1.9")


def test_strict():
    from versions import strict

    assert str(strict("1.2.3")) == "1.2.3"


def test_legacy():
    from versions import legacy

    assert str(legacy("not-a-version")) == "not-a-version"
