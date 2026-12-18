"""PyPI JSON API client with caching, timeouts and retries.

Only package names and versions are sent. Project source never leaves the machine.
"""

from __future__ import annotations

import hashlib
import time
from pathlib import Path
from typing import Any

import httpx
from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from .cache import Cache, get_cache
from .config import get_settings
from .errors import NetworkError

_VERSION_TTL = 7 * 24 * 3600.0
_MAX_DOWNLOAD = 150 * 1024 * 1024


class PyPI:
    def __init__(self, cache: Cache | None = None) -> None:
        settings = get_settings()
        self.base = settings.pypi_url
        self.timeout = settings.http_timeout
        self.ttl = settings.metadata_ttl
        self.cache = cache or get_cache()
        self.download_dir = settings.cache_dir / "dists"
        self._client: httpx.Client | None = None

    @property
    def client(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(
                timeout=self.timeout,
                follow_redirects=True,
                headers={
                    "User-Agent": "depguard-mcp (+https://github.com/AyushiMehta37/depguard-mcp)"
                },
            )
        return self._client

    def _get_json(self, url: str, what: str) -> dict[str, Any]:
        last: Exception | None = None
        for attempt in range(3):
            try:
                resp = self.client.get(url)
            except httpx.TimeoutException as exc:
                last = exc
            except httpx.HTTPError as exc:
                last = exc
            else:
                if resp.status_code == 404:
                    raise NetworkError(f"{what} was not found on {self.base}.")
                if resp.status_code >= 500:
                    last = NetworkError(f"{self.base} returned HTTP {resp.status_code}")
                elif resp.status_code != 200:
                    raise NetworkError(f"{self.base} returned HTTP {resp.status_code} for {what}.")
                else:
                    return resp.json()
            time.sleep(0.5 * (attempt + 1))
        raise NetworkError(f"Could not reach {self.base} for {what}: {last}")

    def project(self, name: str) -> dict[str, Any]:
        """Trimmed project metadata: latest info plus a per-release summary."""
        name = canonicalize_name(name)
        key = Cache.key("pypi-project", self.base, name)
        cached = self.cache.get(key)
        if cached is not None:
            return cached
        data = self._get_json(f"{self.base}/pypi/{name}/json", f"Package '{name}'")
        releases: dict[str, dict[str, Any]] = {}
        for ver, files in (data.get("releases") or {}).items():
            if not files:
                continue
            releases[ver] = {
                "yanked": all(f.get("yanked") for f in files),
                "requires_python": next(
                    (f.get("requires_python") for f in files if f.get("requires_python")), None
                ),
                "upload_time": min((f.get("upload_time") or "") for f in files),
            }
        info = data.get("info") or {}
        trimmed = {
            "name": info.get("name") or name,
            "version": info.get("version"),
            "requires_python": info.get("requires_python"),
            "requires_dist": info.get("requires_dist") or [],
            "project_urls": info.get("project_urls") or {},
            "home_page": info.get("home_page"),
            "releases": releases,
        }
        self.cache.set(key, trimmed, self.ttl)
        return trimmed

    def version_info(self, name: str, version: str) -> dict[str, Any]:
        """Metadata and files for one release. Releases are immutable, so this caches long."""
        name = canonicalize_name(name)
        key = Cache.key("pypi-version", self.base, name, version)
        cached = self.cache.get(key)
        if cached is not None:
            return cached
        data = self._get_json(f"{self.base}/pypi/{name}/{version}/json", f"'{name}=={version}'")
        info = data.get("info") or {}
        trimmed = {
            "requires_dist": info.get("requires_dist") or [],
            "requires_python": info.get("requires_python"),
            "project_urls": info.get("project_urls") or {},
            "yanked": bool(info.get("yanked")),
            "files": [
                {
                    "filename": f.get("filename"),
                    "url": f.get("url"),
                    "packagetype": f.get("packagetype"),
                    "sha256": (f.get("digests") or {}).get("sha256"),
                    "size": f.get("size") or 0,
                }
                for f in data.get("urls") or []
            ],
        }
        self.cache.set(key, trimmed, _VERSION_TTL)
        return trimmed

    def versions(self, name: str, include_prereleases: bool = False) -> list[Version]:
        """Released, non-yanked versions in ascending order."""
        out: list[Version] = []
        for ver, meta in self.project(name)["releases"].items():
            if meta.get("yanked"):
                continue
            try:
                v = Version(ver)
            except InvalidVersion:
                continue
            if v.is_prerelease and not include_prereleases:
                continue
            out.append(v)
        return sorted(out)

    def release_requires_python(self, name: str, version: str) -> str | None:
        meta = self.project(name)["releases"].get(version)
        return meta.get("requires_python") if meta else None

    def latest(self, name: str) -> str | None:
        vs = self.versions(name)
        return str(vs[-1]) if vs else None

    def requirements(self, name: str, version: str) -> list[Requirement]:
        out = []
        for raw in self.version_info(name, version)["requires_dist"]:
            try:
                out.append(Requirement(raw))
            except InvalidRequirement:
                continue
        return out

    def download(self, url: str, filename: str, sha256: str | None) -> Path:
        """Download a distribution file into the cache (no install, no execution)."""
        self.download_dir.mkdir(parents=True, exist_ok=True)
        dest = self.download_dir / Path(filename).name
        if dest.exists() and (not sha256 or _sha256(dest) == sha256):
            return dest
        tmp = dest.with_suffix(dest.suffix + ".part")
        try:
            with self.client.stream("GET", url) as resp:
                if resp.status_code != 200:
                    raise NetworkError(f"Download of {filename} failed: HTTP {resp.status_code}")
                size = 0
                with tmp.open("wb") as fh:
                    for chunk in resp.iter_bytes():
                        size += len(chunk)
                        if size > _MAX_DOWNLOAD:
                            raise NetworkError(f"{filename} is larger than the download limit.")
                        fh.write(chunk)
        except httpx.HTTPError as exc:
            tmp.unlink(missing_ok=True)
            raise NetworkError(f"Download of {filename} failed: {exc}") from exc
        if sha256 and _sha256(tmp) != sha256:
            tmp.unlink(missing_ok=True)
            raise NetworkError(f"Checksum mismatch for {filename}; refusing to use it.")
        tmp.replace(dest)
        return dest

    def fetch_text(self, url: str, max_bytes: int = 2_000_000) -> str:
        key = Cache.key("text", url)
        cached = self.cache.get(key)
        if cached is not None:
            return cached
        try:
            resp = self.client.get(url)
        except httpx.HTTPError as exc:
            raise NetworkError(f"Could not fetch {url}: {exc}") from exc
        if resp.status_code != 200:
            raise NetworkError(f"Could not fetch {url}: HTTP {resp.status_code}")
        text = resp.content[:max_bytes].decode("utf-8", errors="replace")
        self.cache.set(key, text, self.ttl)
        return text


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


_pypi: PyPI | None = None


def get_pypi() -> PyPI:
    global _pypi
    if _pypi is None:
        _pypi = PyPI()
    return _pypi


def reset_pypi() -> None:
    global _pypi
    _pypi = None
