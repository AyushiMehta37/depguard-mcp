"""validate_upgrade end to end: approval gate and a real regression.

packaging 22 removed LegacyVersion, which the fixture project uses.
"""

import pytest

from depguard import project, validate
from depguard.errors import ApprovalRequired

from .conftest import tree_hash

pytestmark = pytest.mark.network


def test_requires_approval_then_detects_regression(fixture_copy):
    root = fixture_copy("pkg_regression")
    before = tree_hash(root)
    p = project.load(root)

    first = validate.validate(p, {"packaging": "22.0"}, None, None)
    assert first.status == "approval_required" and first.approval_token
    assert first.baseline is None  # nothing ran

    with pytest.raises(ApprovalRequired):
        validate.validate(p, {"packaging": "23.0"}, None, first.approval_token)

    second = validate.validate(p, {"packaging": "22.0"}, None, None)
    result = validate.validate(p, {"packaging": "22.0"}, None, second.approval_token)
    assert result.status == "completed"
    assert result.compatibility.application == "regressions"
    assert result.baseline.passed == 3
    failing = {c.test for c in result.newly_failing}
    assert any("test_legacy" in t for t in failing)
    assert tree_hash(root) == before
