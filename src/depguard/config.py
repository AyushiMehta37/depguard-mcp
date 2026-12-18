"""Runtime settings, read once from the environment and CLI flags."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


def _default_cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "depguard"


@dataclass
class Settings:
    allowed_roots: list[Path] = field(default_factory=list)
    cache_dir: Path = field(default_factory=_default_cache_dir)
    pypi_url: str = "https://pypi.org"
    http_timeout: float = 20.0
    resolve_timeout: float = 180.0
    test_timeout: float = 900.0
    metadata_ttl: float = 3600.0
    uv_bin: str = "uv"

    @classmethod
    def from_env(cls, roots: list[str] | None = None) -> Settings:
        raw_roots = list(roots or [])
        env_roots = os.environ.get("DEPGUARD_ALLOWED_ROOTS", "")
        raw_roots += [r for r in env_roots.split(os.pathsep) if r.strip()]
        if not raw_roots:
            raw_roots = [os.getcwd()]
        return cls(
            allowed_roots=[Path(r).expanduser().resolve() for r in raw_roots],
            cache_dir=Path(os.environ["DEPGUARD_CACHE_DIR"]).expanduser()
            if os.environ.get("DEPGUARD_CACHE_DIR")
            else _default_cache_dir(),
            pypi_url=os.environ.get("DEPGUARD_PYPI_URL", "https://pypi.org").rstrip("/"),
            http_timeout=_env_float("DEPGUARD_HTTP_TIMEOUT", 20.0),
            resolve_timeout=_env_float("DEPGUARD_RESOLVE_TIMEOUT", 180.0),
            test_timeout=_env_float("DEPGUARD_TEST_TIMEOUT", 900.0),
            metadata_ttl=_env_float("DEPGUARD_METADATA_TTL", 3600.0),
            uv_bin=os.environ.get("DEPGUARD_UV", "uv"),
        )


_settings: Settings | None = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings.from_env()
    return _settings


def set_settings(settings: Settings) -> None:
    global _settings
    _settings = settings
