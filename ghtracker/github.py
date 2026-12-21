"""Fetches your pull requests with `gh`, caching the raw JSON in build/ to spare the GitHub API."""

from __future__ import annotations

import hashlib
import json
import subprocess
import threading
import time
import traceback
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

from .model import PullRequestHistory, parse_history, parse_search, parse_teams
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
# Pull requests read per request, by id. GitHub may time out on a request reading many more.
_BATCH = 25


class FetchError(Exception):
    pass


# What reading an answer of another shape than expected raises, such as an error page instead of JSON.
_UNREADABLE = (ValueError, KeyError, TypeError, IndexError, AttributeError)


@dataclass(frozen=True)
class History:
    reviewed: tuple[PullRequestHistory, ...]  # Others' pull requests you reviewed.
    authored: tuple[PullRequestHistory, ...]  # Yours.
    teams: frozenset[str]  # Your teams, as `org/slug`.


@dataclass(frozen=True)
class Snapshot:
    viewer: str
    items: tuple[TriagedPR, ...]
    history: History | None  # None until the statistics' downloads succeed with their current query.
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
    fetch: Callable[[], bytes]
    parse: Callable[[bytes], object]  # How the file is read later: an answer it can't read isn't saved.
    query_digest: str | None  # Of the query it runs, saved next to its file; None for a download without a query.

    def run(self) -> bytes:
        try:
            output = self.fetch()
            self.parse(output)
        except _UNREADABLE as error:
            raise FetchError(f"GitHub's answer could not be read ({type(error).__name__}: {error})") from error
        return output


@dataclass(frozen=True)
class _Fetch:
    """A fetch running in the background."""

    page_saved: threading.Event = field(default_factory=threading.Event)  # The page's searches are saved.
    done: threading.Event = field(default_factory=threading.Event)


class Store:
    """The searches, cached as raw JSON. Readers get the cache at once; it is re-fetched in the background once
    older than the TTL. Each download succeeds or fails on its own: a failing one keeps its previous file.

    Each file is saved with a digest of the query that fetched it. One fetched with another version of its query
    may lack fields the code now reads, so it is not used until fetched again."""

    def __init__(self, cache_dir: Path, queries_dir: Path, ttl_seconds: int) -> None:
        self._paths = tuple(cache_dir / name for name, _, _ in _SEARCHES)
        self._reviewed_path = cache_dir / _REVIEWED[0]
        self._authored_path = cache_dir / _AUTHORED_HISTORY[0]
        self._teams_path = cache_dir / _TEAMS
        self._search_query = queries_dir / "search.graphql"
        self._pulls_query = queries_dir / "pulls.graphql"
        self._history_query = queries_dir / "history.graphql"
        self._ttl = ttl_seconds
        self._files_lock = threading.Lock()  # Readers never see a half-written set of the page's or the statistics' files.
        self._state_lock = threading.Lock()  # Guards the fields below.
        self._running: _Fetch | None = None  # One fetch at a time.
        self._failed_at = float("-inf")
        self._last_error: str | None = None

    @property
    def last_error(self) -> str | None:
        """Which downloads failed in the last fetch, and why; None when all of them succeeded."""
        return self._last_error

    @property
    def is_refreshing(self) -> bool:
        return self._running is not None

    def refresh(self) -> None:
        """Fetches now; failures go to last_error. If a fetch is already running, waits for it instead of starting another."""
        self._start().done.wait()

    def refresh_page_first(self) -> None:
        """Like refresh, but returns once the page's searches are saved; the statistics' downloads go on in the
        background. If none of the page's searches could be saved, waits for the end, so last_error says why."""
        fetch = self._start()
        fetch.page_saved.wait()
        if not self.has_cache():
            fetch.done.wait()

    def refresh_in_background_if_stale(self) -> bool:
        """Starts a fetch in the background once the cache is older than the TTL; True while one runs.

        After a failed fetch, waits a TTL before trying again on its own, so a page reloading itself
        when the fetch ends does not retry in a loop. Refresh still tries at once.
        """
        with self._state_lock:
            if self._running is not None:
                return True
            if self._age_seconds() <= self._ttl or time.time() - self._failed_at <= self._ttl:
                return False
            self._start_locked()
        return True

    def _start(self) -> _Fetch:
        """The running fetch, or a new one."""
        with self._state_lock:
            return self._running or self._start_locked()

    def _start_locked(self) -> _Fetch:
        """Starts a fetch in the background. Requires _state_lock and no running fetch."""
        fetch = self._running = _Fetch()
        threading.Thread(target=self._run, args=(fetch,), daemon=True).start()
        return fetch

    def _run(self, fetch: _Fetch) -> None:
        try:
            self._last_error = self._fetch(fetch.page_saved)
        except Exception as error:  # A bug, or a full disk: shown in the page rather than lost with this thread.
            traceback.print_exc()
            self._last_error = f"The fetch stopped unexpectedly ({type(error).__name__}: {error})."
        finally:
            if self._last_error:
                self._failed_at = time.time()
            with self._state_lock:
                self._running = None
            fetch.page_saved.set()
            fetch.done.set()

    def snapshot(self) -> Snapshot:
        """The cached data, as of each download's last success; a download that never succeeded counts as empty.
        Requires has_cache()."""
        with self._files_lock:
            results = [parse_search(path.read_bytes()) if self._usable(path) else None for path in self._paths]
            teams = parse_teams(self._teams_path.read_bytes()) if self._usable(self._teams_path) else frozenset()
            history = (
                History(
                    reviewed=parse_history(self._reviewed_path.read_bytes()) if self._usable(self._reviewed_path) else (),
                    authored=parse_history(self._authored_path.read_bytes()) if self._usable(self._authored_path) else (),
                    teams=teams,
                )
                if self._ready(self._history_paths())
                else None
            )
            fetched_at = self.fetched_at()
        assert fetched_at is not None, "snapshot() requires has_cache()"
        viewer = next(result.viewer for result in results if result is not None)
        searches = [(role, result.pull_requests if result else ()) for (_, _, role), result in zip(_SEARCHES, results, strict=True)]
        return Snapshot(viewer=viewer, items=tuple(triage_all(searches, viewer, teams)), history=history, fetched_at=fetched_at)

    def fetched_at(self) -> datetime | None:
        """When the oldest data shown was fetched, to the second; None before any fetch succeeded."""
        times = [path.stat().st_mtime for path in self._all_paths() if self._usable(path)]
        return datetime.fromtimestamp(int(min(times)), UTC) if times else None

    def has_cache(self) -> bool:
        """Whether the page can be shown: one of its searches succeeded once, and none is outdated.
        The statistics may still be missing (Snapshot.history)."""
        return self._ready(self._paths)

    def _ready(self, paths: tuple[Path, ...]) -> bool:
        """Whether one of the downloads succeeded once, and none is outdated."""
        return any(path.exists() for path in paths) and not any(self._outdated(path) for path in paths)

    def _all_paths(self) -> tuple[Path, ...]:
        return (*self._paths, *self._history_paths())

    def _history_paths(self) -> tuple[Path, ...]:
        return (self._reviewed_path, self._authored_path, self._teams_path)

    def _usable(self, path: Path) -> bool:
        return path.exists() and not self._outdated(path)

    def _query(self, path: Path) -> Path | None:
        """The query the file is fetched with; None for one fetched without a query."""
        return self._pulls_query if path in self._paths else None if path == self._teams_path else self._history_query

    def _outdated(self, path: Path) -> bool:
        """Whether the file was fetched with another version of its query (or before digests were saved)."""
        query = self._query(path)
        if query is None or not path.exists() or not query.exists():
            return False
        digest = _digest_path(path)
        return not digest.exists() or digest.read_text() != _digest(query)

    def _age_seconds(self) -> float:
        if not all(self._usable(path) for path in self._all_paths()):
            return float("inf")
        return time.time() - min(path.stat().st_mtime for path in self._all_paths())

    def _fetch(self, page_saved: threading.Event) -> str | None:
        """Runs every download at once and saves those that succeed: the page's searches as soon as they are all
        done, then sets page_saved, then the statistics' downloads. Returns what failed, if anything."""
        self._paths[0].parent.mkdir(parents=True, exist_ok=True)
        # Others' pull requests you only took part in, and the statistics' history: the widest period; the page narrows it.
        since = (datetime.now(UTC) - timedelta(days=FollowWindow.widest())).date().isoformat()
        pulls = _digest(self._pulls_query) if self._pulls_query.exists() else None
        history = _digest(self._history_query) if self._history_query.exists() else None
        downloads = [
            _Download(path, partial(self._pulls, f"{_SEARCH} {qualifiers}" + (f" updated:>={since}" if role is Role.PARTICIPANT else "")), parse_search, pulls)
            for path, (_, qualifiers, role) in zip(self._paths, _SEARCHES, strict=True)
        ]
        downloads += [
            _Download(self._reviewed_path, partial(self._download, self._graphql(self._history_query, f"{_REVIEWED[1]} updated:>={since}")), parse_history, history),
            _Download(self._authored_path, partial(self._download, self._graphql(self._history_query, f"{_AUTHORED_HISTORY[1]} updated:>={since}")), parse_history, history),
            _Download(self._teams_path, partial(self._download, ("gh", "api", "user/teams", "--paginate", "--slurp")), parse_teams, None),
        ]
        page = len(self._paths)
        with ThreadPoolExecutor(max_workers=len(downloads)) as pool:
            futures = [pool.submit(d.run) for d in downloads]
            errors = self._save(downloads[:page], futures[:page])
            page_saved.set()
            errors += self._save(downloads[page:], futures[page:])
        if not errors:
            return None
        message = " ".join(e if e.endswith(".") else e + "." for e in errors)
        return message + (_SSO_HINT if "SAML" in message or "single sign-on" in message.lower() else "")

    def _save(self, downloads: list[_Download], futures: list[Future[bytes]]) -> list[str]:
        """Waits for the downloads and saves those that succeed, with their query's digest. Returns what failed."""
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
                    if download.query_digest is not None:
                        _digest_path(download.path).write_text(download.query_digest)
                elif self._outdated(download.path):
                    download.path.unlink()  # Can't be read anymore: better shown as missing, with the error.
        return errors

    def _pulls(self, search: str) -> bytes:
        """Finds the pull requests, then reads them by id, as JSON for parse_search. GitHub charges a search for all
        it could return for each of its results, found or not; reading by id is charged only for those found."""
        pages: list[dict[str, Any]] = json.loads(self._download(self._graphql(self._search_query, search)))
        ids = [node["id"] for page in pages for node in page["data"]["search"]["nodes"] if node]  # Non-PR hits are empty.
        pull_requests: list[dict[str, Any]] = []
        for start in range(0, len(ids), _BATCH):
            ids_args = (arg for pr_id in ids[start : start + _BATCH] for arg in ("-f", f"ids[]={pr_id}"))
            response = json.loads(self._download(("gh", "api", "graphql", "-F", f"query=@{self._pulls_query}", *ids_args)))
            pull_requests += (node for node in response["data"]["nodes"] if node)  # Null when deleted since the search.
        return json.dumps({"viewer": pages[0]["data"]["viewer"]["login"], "pullRequests": pull_requests}).encode()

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


def _digest(query: Path) -> str:
    return hashlib.sha256(query.read_bytes()).hexdigest()


def _digest_path(path: Path) -> Path:
    """Where the digest of the query that fetched the file is saved: `authored.json` -> `authored.query.sha256`."""
    return path.with_suffix(".query.sha256")
