"""Fetches your pull requests with `gh`, caching the raw JSON in build/ to spare the GitHub API."""

from __future__ import annotations

import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .model import load_search
from .triage import TriagedPR, triage_all

_SEARCH = "is:open is:pr archived:false"


class FetchError(Exception):
    pass


@dataclass(frozen=True)
class Snapshot:
    viewer: str
    items: tuple[TriagedPR, ...]
    fetched_at: datetime

    def find(self, url: str) -> TriagedPR | None:
        return next((item for item in self.items if item.pr.url == url), None)


class Store:
    """The two searches, cached as raw JSON; refresh_if_stale() re-fetches them once older than the TTL."""

    def __init__(self, cache_dir: Path, query_path: Path, ttl_seconds: int) -> None:
        self._authored = cache_dir / "authored.json"
        self._review_requested = cache_dir / "review-requested.json"
        self._query_path = query_path
        self._ttl = ttl_seconds
        self._lock = threading.Lock()

    def refresh(self) -> None:
        with self._lock:
            self._fetch()

    def refresh_if_stale(self) -> None:
        with self._lock:
            if self._age_seconds() > self._ttl:
                self._fetch()

    def snapshot(self) -> Snapshot:
        """The cached data, as of the last successful fetch. Requires has_cache()."""
        with self._lock:
            authored = load_search(self._authored)
            review_requested = load_search(self._review_requested)
        items = triage_all(list(authored.pull_requests), list(review_requested.pull_requests), authored.viewer)
        fetched_at = datetime.fromtimestamp(self._authored.stat().st_mtime, UTC)
        return Snapshot(viewer=authored.viewer, items=tuple(items), fetched_at=fetched_at)

    def has_cache(self) -> bool:
        return self._authored.exists() and self._review_requested.exists()

    def _age_seconds(self) -> float:
        if not self.has_cache():
            return float("inf")
        oldest = min(self._authored.stat().st_mtime, self._review_requested.stat().st_mtime)
        return time.time() - oldest

    def _fetch(self) -> None:
        self._authored.parent.mkdir(parents=True, exist_ok=True)
        searches = ((self._authored, "author:@me"), (self._review_requested, "review-requested:@me"))
        with ThreadPoolExecutor(max_workers=len(searches)) as pool:
            downloads = [pool.submit(self._download, f"{_SEARCH} {qualifier}") for _, qualifier in searches]
            outputs = [d.result() for d in downloads]
        # Write only once both searches succeeded, so the cache never mixes two fetches.
        for (path, _), output in zip(searches, outputs, strict=True):
            tmp = path.with_suffix(".json.tmp")
            tmp.write_bytes(output)
            tmp.replace(path)

    def _download(self, search: str) -> bytes:
        command = ["gh", "api", "graphql", "--paginate", "--slurp", "-F", f"query=@{self._query_path}", "-f", f"q={search}"]
        try:
            result = subprocess.run(command, capture_output=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise FetchError(f"Could not run gh: {error}") from error
        if result.returncode != 0:
            raise FetchError(result.stderr.decode(errors="replace").strip() or f"gh exited with {result.returncode}")
        return result.stdout
