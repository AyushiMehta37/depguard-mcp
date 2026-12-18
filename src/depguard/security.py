"""Path guard, secret redaction and scrubbed subprocess environments."""

from __future__ import annotations

import os
import re
from pathlib import Path

from .config import get_settings
from .errors import AccessDenied, ProjectError

_URL_CREDS = re.compile(
    r"(?P<scheme>[a-zA-Z][a-zA-Z0-9+.-]*://)(?P<user>[^:@/\s]+):(?P<pw>[^@/\s]+)@"
)
_TOKEN_LIKE = re.compile(
    r"\b(ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|pypi-[A-Za-z0-9_-]{20,}"
    r"|AKIA[0-9A-Z]{16}|xox[abpr]-[A-Za-z0-9-]{10,}|sk-[A-Za-z0-9]{20,})\b"
)

# Variables a resolver or installer legitimately needs. Everything else is dropped.
_PASSTHROUGH = {
    "PATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMPDIR",
    "TEMP",
    "TMP",
    "SYSTEMROOT",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
}
_PASSTHROUGH_PREFIXES = ("UV_", "PIP_INDEX", "PIP_EXTRA_INDEX", "PIP_TRUSTED", "PIP_CERT")


def resolve_project_path(path: str | os.PathLike[str]) -> Path:
    """Return the real path of a project directory, or raise if it is not allowed."""
    try:
        real = Path(path).expanduser().resolve(strict=True)
    except FileNotFoundError as exc:
        raise ProjectError(f"Project path does not exist: {path}") from exc
    if not real.is_dir():
        raise ProjectError(f"Project path is not a directory: {path}")
    roots = get_settings().allowed_roots
    for root in roots:
        if real == root or real.is_relative_to(root):
            return real
    allowed = ", ".join(str(r) for r in roots)
    raise AccessDenied(
        f"{real} is outside the allowed project roots ({allowed}). "
        "Add it with --root or DEPGUARD_ALLOWED_ROOTS."
    )


def redact(text: str) -> str:
    """Remove credentials from URLs and common token formats."""
    if not text:
        return text
    text = _URL_CREDS.sub(lambda m: f"{m.group('scheme')}***:***@", text)
    text = _TOKEN_LIKE.sub("***", text)
    for key, value in os.environ.items():
        if value and len(value) >= 8 and _looks_secret(key):
            text = text.replace(value, "***")
    return text


def _looks_secret(key: str) -> bool:
    upper = key.upper()
    return any(word in upper for word in ("TOKEN", "PASSWORD", "SECRET", "API_KEY", "AUTH"))


def scrubbed_env(extra: dict[str, str] | None = None, home: str | None = None) -> dict[str, str]:
    """A minimal environment for uv and test subprocesses."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k in _PASSTHROUGH or k.startswith(_PASSTHROUGH_PREFIXES)
    }
    env["HOME"] = home or os.environ.get("HOME", "")
    env.setdefault("UV_NO_PROGRESS", "1")
    env["NO_COLOR"] = "1"
    if extra:
        env.update(extra)
    return env
