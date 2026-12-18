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
from .triage import Role, TriagedPR, triage_all

_SEARCH = "is:open is:pr archived:false"

# Cache file, search qualifiers and role, by priority: a pull request found by several keeps the first role.
_SEARCHES: tuple[tuple[str, str, Role], ...] = (
    ("authored.json", "author:@me", Role.AUTHOR),
    ("review-requested.json", "review-requested:@me", Role.REVIEWER),
    ("commented.json", "commenter:@me -author:@me", Role.PARTICIPANT),  # Includes code review comments.
    ("mentioned.json", "mentions:@me -author:@me", Role.PARTICIPANT),
)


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
    """The searches, cached as raw JSON; refresh_if_stale() re-fetches them once older than the TTL."""

    def __init__(self, cache_dir: Path, query_path: Path, ttl_seconds: int) -> None:
        self._paths = tuple(cache_dir / name for name, _, _ in _SEARCHES)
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
            results = [load_search(path) for path in self._paths]
            fetched_at = datetime.fromtimestamp(self._paths[0].stat().st_mtime, UTC)
        viewer = results[0].viewer
        searches = [(role, result.pull_requests) for (_, _, role), result in zip(_SEARCHES, results, strict=True)]
        return Snapshot(viewer=viewer, items=tuple(triage_all(searches, viewer)), fetched_at=fetched_at)

    def has_cache(self) -> bool:
        return all(path.exists() for path in self._paths)

    def _age_seconds(self) -> float:
        if not self.has_cache():
            return float("inf")
        oldest = min(path.stat().st_mtime for path in self._paths)
        if self._query_path.exists() and self._query_path.stat().st_mtime > oldest:
            return float("inf")  # Fetched with an older query: it may lack fields the code now reads.
        return time.time() - oldest

    def _fetch(self) -> None:
        self._paths[0].parent.mkdir(parents=True, exist_ok=True)
        with ThreadPoolExecutor(max_workers=len(_SEARCHES)) as pool:
            downloads = [pool.submit(self._download, f"{_SEARCH} {qualifiers}") for _, qualifiers, _ in _SEARCHES]
            outputs = [d.result() for d in downloads]
        # Write only once every search succeeded, so the cache never mixes two fetches.
        for path, output in zip(self._paths, outputs, strict=True):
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
