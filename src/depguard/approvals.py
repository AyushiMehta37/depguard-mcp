"""One-time approval tokens for actions with side effects (installing packages, running tests).

A token is bound to a fingerprint of the exact request and expires. The signing key lives only in
this server process, so a token cannot be forged or reused for a different request.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from datetime import datetime, timezone
from typing import Any

from .errors import ApprovalRequired

TOKEN_TTL = 600.0
_KEY = secrets.token_bytes(32)
_used: set[str] = set()


def fingerprint(request: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(request, sort_keys=True, default=str).encode()).hexdigest()


def issue(request: dict[str, Any], now: float | None = None) -> tuple[str, str]:
    expires = int((now or time.time()) + TOKEN_TTL)
    nonce = secrets.token_hex(8)
    token = f"{expires}.{nonce}.{_sign(request, expires, nonce)}"
    when = datetime.fromtimestamp(expires, tz=timezone.utc).isoformat()
    return token, when


def _sign(request: dict[str, Any], expires: int, nonce: str) -> str:
    payload = f"{fingerprint(request)}.{expires}.{nonce}".encode()
    return hmac.new(_KEY, payload, hashlib.sha256).hexdigest()[:32]


def verify(request: dict[str, Any], token: str, now: float | None = None) -> None:
    try:
        expires_s, nonce, sig = token.split(".", 2)
        expires = int(expires_s)
    except ValueError as exc:
        raise ApprovalRequired("The approval token is malformed. Request a new one.") from exc
    if (now or time.time()) > expires:
        raise ApprovalRequired("The approval token has expired. Request a new one.")
    if not hmac.compare_digest(_sign(request, expires, nonce), sig):
        raise ApprovalRequired(
            "The approval token does not match this request (arguments changed, or it was issued "
            "by another server process). Request a new one."
        )
    if token in _used:
        raise ApprovalRequired("This approval token was already used. Request a new one.")
    _used.add(token)
