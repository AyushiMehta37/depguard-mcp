import time

import pytest

from depguard import approvals
from depguard.errors import ApprovalRequired

REQ = {"root": "/p", "upgrades": [["flask", "3.0.0"]]}


def test_token_round_trip():
    token, _ = approvals.issue(REQ)
    approvals.verify(REQ, token)


def test_token_single_use():
    token, _ = approvals.issue(REQ)
    approvals.verify(REQ, token)
    with pytest.raises(ApprovalRequired, match="already used"):
        approvals.verify(REQ, token)


def test_token_bound_to_request():
    token, _ = approvals.issue(REQ)
    with pytest.raises(ApprovalRequired, match="does not match"):
        approvals.verify({**REQ, "upgrades": [["flask", "3.1.0"]]}, token)


def test_token_expires():
    token, _ = approvals.issue(REQ, now=time.time() - 2 * approvals.TOKEN_TTL)
    with pytest.raises(ApprovalRequired, match="expired"):
        approvals.verify(REQ, token)


def test_forged_token():
    with pytest.raises(ApprovalRequired):
        approvals.verify(REQ, f"{int(time.time()) + 100}.abcd.{'0' * 32}")
