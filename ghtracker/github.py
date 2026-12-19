"""Fetches your pull requests with `gh`, caching the raw JSON in build/ to spare the GitHub API."""

from __future__ import annotations

import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .model import PullRequestHistory, load_history, load_search, load_teams
from .triage import FollowWindow, Role, TriagedPR, triage_all

_SEARCH = "is:open is:pr archived:false"

# Cache file, search qualifiers and role, by priority: a pull request found by several keeps the first role.
_SEARCHES: tuple[tuple[str, str, Role], ...] = (
    ("authored.json", "author:@me", Role.AUTHOR),
    ("review-requested.json", "review-requested:@me", Role.REVIEWER),
    # Commented on (code review comments included), mentioned in or assigned to.
    ("involved.json", "involves:@me -author:@me", Role.PARTICIPANT),
)
# For the review statistics: open and closed pull requests, over the widest period the page offers.
_REVIEWED = ("reviewed.json", "is:pr reviewed-by:@me -author:@me")
_AUTHORED_HISTORY = ("authored-history.json", "is:pr author:@me")
_TEAMS = "teams.json"


class FetchError(Exception):
    pass


@dataclass(frozen=True)
class History:
    reviewed: tuple[PullRequestHistory, ...]  # Others' pull requests you reviewed.
    authored: tuple[PullRequestHistory, ...]  # Yours.
    teams: frozenset[str]  # Your teams, as `org/slug`.


@dataclass(frozen=True)
class Snapshot:
    viewer: str
    items: tuple[TriagedPR, ...]
    history: History
    fetched_at: datetime

    def find(self, url: str) -> TriagedPR | None:
        return next((item for item in self.items if item.pr.url == url), None)


# The searches' cache files, and the names errors give them.
_NAMES = {
    "authored.json": "your pull requests",
    "review-requested.json": "your review requests",
    "involved.json": "pull requests you're involved in",
    _REVIEWED[0]: "your reviews (for the statistics)",
    _AUTHORED_HISTORY[0]: "your pull requests' reviews (for the statistics)",
    _TEAMS: "your teams",
}
_SSO_HINT = (
    " An organization requires single sign-on: run `gh auth refresh` and authorize it in the browser,"
    " or grant it under GitHub Settings > Applications > Authorized OAuth Apps > GitHub CLI. Then press Refresh."
)


@dataclass(frozen=True)
class _Download:
    path: Path
    command: tuple[str, ...]


class Store:
    """The searches, cached as raw JSON. Readers get the cache at once; it is re-fetched in the background once
    older than the TTL. Each download succeeds or fails on its own: a failing one keeps its previous file."""

    def __init__(self, cache_dir: Path, queries_dir: Path, ttl_seconds: int) -> None:
        self._paths = tuple(cache_dir / name for name, _, _ in _SEARCHES)
        self._reviewed_path = cache_dir / _REVIEWED[0]
        self._authored_path = cache_dir / _AUTHORED_HISTORY[0]
        self._teams_path = cache_dir / _TEAMS
        self._pulls_query = queries_dir / "pulls.graphql"
        self._history_query = queries_dir / "history.graphql"
        self._ttl = ttl_seconds
        self._fetch_lock = threading.Lock()  # One fetch at a time.
        self._files_lock = threading.Lock()  # Readers never see a half-written set of files.
        self._state_lock = threading.Lock()  # Guards the fields below.
        self._in_background = False
        self._failed_at = float("-inf")
        self._last_error: str | None = None

    @property
    def last_error(self) -> str | None:
        """Which downloads failed in the last fetch, and why; None when all of them succeeded."""
        return self._last_error

    @property
    def is_refreshing(self) -> bool:
        return self._in_background or self._fetch_lock.locked()

    def refresh(self) -> None:
        """Fetches now; failures go to last_error. If a fetch is already running, waits for it instead of starting another."""
        if not self._fetch_lock.acquire(blocking=False):
            with self._fetch_lock:
                return
        try:
            self._last_error = self._fetch()
            if self._last_error:
                self._failed_at = time.time()
        finally:
            self._fetch_lock.release()

    def refresh_in_background_if_stale(self) -> bool:
        """Starts a fetch in the background once the cache is older than the TTL; True while one runs.

        After a failed fetch, waits a TTL before trying again on its own, so a page reloading itself
        when the fetch ends does not retry in a loop. Refresh still tries at once.
        """
        with self._state_lock:
            if self.is_refreshing:
                return True
            if self._age_seconds() <= self._ttl or time.time() - self._failed_at <= self._ttl:
                return False
            self._in_background = True
        threading.Thread(target=self._refresh_in_background, daemon=True).start()
        return True

    def _refresh_in_background(self) -> None:
        try:
            self.refresh()
        finally:
            with self._state_lock:
                self._in_background = False

    def snapshot(self) -> Snapshot:
        """The cached data, as of each download's last success; a download that never succeeded counts as empty.
        Requires has_cache()."""
        with self._files_lock:
            results = [load_search(path) if path.exists() else None for path in self._paths]
            history = History(
                reviewed=load_history(self._reviewed_path) if self._reviewed_path.exists() else (),
                authored=load_history(self._authored_path) if self._authored_path.exists() else (),
                teams=load_teams(self._teams_path) if self._teams_path.exists() else frozenset(),
            )
            fetched_at = self.fetched_at()
        assert fetched_at is not None, "snapshot() requires has_cache()"
        viewer = next(result.viewer for result in results if result is not None)
        searches = [(role, result.pull_requests if result else ()) for (_, _, role), result in zip(_SEARCHES, results, strict=True)]
        return Snapshot(viewer=viewer, items=tuple(triage_all(searches, viewer)), history=history, fetched_at=fetched_at)

    def fetched_at(self) -> datetime | None:
        """When the oldest data shown was fetched, to the second; None before any fetch succeeded."""
        times = [path.stat().st_mtime for path in self._all_paths() if path.exists()]
        return datetime.fromtimestamp(int(min(times)), UTC) if times else None

    def has_cache(self) -> bool:
        """Whether there is something to show: one of the page's searches succeeded once, and nothing was
        fetched with an older query (it may lack fields the code now reads, so it has to be fetched again first)."""
        return any(path.exists() for path in self._paths) and not any(self._outdated(path) for path in self._all_paths())

    def _all_paths(self) -> tuple[Path, ...]:
        return (*self._paths, self._reviewed_path, self._authored_path, self._teams_path)

    def _outdated(self, path: Path) -> bool:
        """Whether the file was fetched with an older version of its query."""
        query = self._pulls_query if path in self._paths else self._history_query if path != self._teams_path else None
        return query is not None and path.exists() and query.exists() and query.stat().st_mtime > path.stat().st_mtime

    def _age_seconds(self) -> float:
        if not self.has_cache() or not all(path.exists() for path in self._all_paths()):
            return float("inf")
        return time.time() - min(path.stat().st_mtime for path in self._all_paths())

    def _fetch(self) -> str | None:
        """Runs every download at once and saves those that succeed. Returns what failed, if anything."""
        self._paths[0].parent.mkdir(parents=True, exist_ok=True)
        # Others' pull requests you only took part in, and the statistics' history: the widest period; the page narrows it.
        since = (datetime.now(UTC) - timedelta(days=FollowWindow.widest())).date().isoformat()
        downloads = [
            _Download(path, self._graphql(self._pulls_query, f"{_SEARCH} {qualifiers}" + (f" updated:>={since}" if role is Role.PARTICIPANT else "")))
            for path, (_, qualifiers, role) in zip(self._paths, _SEARCHES, strict=True)
        ]
        downloads += [
            _Download(self._reviewed_path, self._graphql(self._history_query, f"{_REVIEWED[1]} updated:>={since}")),
            _Download(self._authored_path, self._graphql(self._history_query, f"{_AUTHORED_HISTORY[1]} updated:>={since}")),
            _Download(self._teams_path, ("gh", "api", "user/teams", "--paginate", "--slurp")),
        ]
        with ThreadPoolExecutor(max_workers=len(downloads)) as pool:
            futures = [pool.submit(self._download, d.command) for d in downloads]
        outputs: list[bytes] = []
        errors: list[str] = []
        for download, future in zip(downloads, futures, strict=True):
            try:
                outputs.append(future.result())
            except FetchError as error:
                outputs.append(b"")
                errors.append(f"Could not fetch {_NAMES[download.path.name]}: {error}")
        with self._files_lock:
            for download, output in zip(downloads, outputs, strict=True):
                if output:
                    tmp = download.path.with_suffix(".json.tmp")
                    tmp.write_bytes(output)
                    tmp.replace(download.path)
                elif self._outdated(download.path):
                    download.path.unlink()  # Can't be read anymore: better shown as missing, with the error.
        if not errors:
            return None
        message = " ".join(e if e.endswith(".") else e + "." for e in errors)
        return message + (_SSO_HINT if "SAML" in message or "single sign-on" in message.lower() else "")

    @staticmethod
    def _graphql(query: Path, search: str) -> tuple[str, ...]:
        return ("gh", "api", "graphql", "--paginate", "--slurp", "-F", f"query=@{query}", "-f", f"q={search}")

    @staticmethod
    def _download(command: tuple[str, ...]) -> bytes:
        try:
            result = subprocess.run(command, capture_output=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise FetchError(f"Could not run gh: {error}") from error
        if result.returncode != 0:
            raise FetchError(result.stderr.decode(errors="replace").strip() or f"gh exited with {result.returncode}")
        return result.stdout
