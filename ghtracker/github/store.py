"""Your pull requests, and what else a fetch downloads, whose raw JSON is cached in build/ to spare GitHub's API."""

from __future__ import annotations

import json
import os
import re
import threading
import time
import traceback
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any
from uuid import uuid4

from ..model import Mergeable, PullRequest, PullRequestHistory, PullRequestState, may_be_left_behind, parse_history, parse_pull_request, parse_search, parse_teams, repo_of
from ..stats import goal_weeks
from ..triage import FollowWindow, Role, TriagedPR, triage_all
from .command import UNREADABLE, FetchError, Gh, Problem, incomplete, joined, unreadable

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
# For the review goals: everyone's recently opened pull requests in the repositories you review.
_OPENED = "opened.json"
_TEAMS = "teams.json"

# Pull requests read per request, by id. GitHub may time out on a request reading many more.
_BATCH = 25
_MERGEABILITY_WAIT_SECONDS = 3.0  # GitHub works out whether a pull request can be merged once asked, in a few seconds.


@dataclass(frozen=True)
class History:
    reviewed: tuple[PullRequestHistory, ...]  # Others' pull requests you reviewed.
    authored: tuple[PullRequestHistory, ...]  # Yours.
    opened: tuple[PullRequestHistory, ...] | None  # Everyone's, recently opened in the repositories you review. None until fetched.
    teams: frozenset[str]  # Your teams, as `org/slug`.


@dataclass(frozen=True)
class Snapshot:
    viewer: str
    items: tuple[TriagedPR, ...]
    history: History | None  # None until the statistics' downloads succeed with their current query.
    fetched_at: datetime
    searched: frozenset[Role]  # Whose pull requests these are: those of a search that never succeeded are missing.
    teams: frozenset[str]  # Yours, as `org/slug`. Empty until fetched.

    def find(self, url: str) -> TriagedPR | None:
        return next((item for item in self.items if item.pr.url == url), None)


@dataclass(frozen=True)
class _File:
    """What is known of a cache file of the pull requests' and the statistics', whatever it is fetched with."""

    label: str  # The name errors give it.
    queries: tuple[str, ...] = ()  # Of queries/, those it is fetched with, if any.


_PULLS = ("pulls.graphql", "merged-base.graphql")
_HISTORY = ("history.graphql",)
_FILES = {
    "authored.json": _File("your pull requests", _PULLS),
    "review-requested.json": _File("your review requests", _PULLS),
    "involved.json": _File("pull requests you're involved in", _PULLS),
    _REVIEWED[0]: _File("your reviews (for the statistics)", _HISTORY),
    _AUTHORED_HISTORY[0]: _File("your pull requests' reviews (for the statistics)", _HISTORY),
    _OPENED: _File("the pull requests opened in the repositories you review (for the goals)", _HISTORY),
    _TEAMS: _File("your teams"),
}
_SSO_HINT = (
    " An organization requires single sign-on: run `gh auth refresh` and authorize it in the browser,"
    " or grant it under GitHub Settings > Applications > Authorized OAuth Apps > GitHub CLI. Then press Refresh."
)


@dataclass(frozen=True)
class Fetched:
    content: bytes
    problem: str | None = None  # Why GitHub left some of it out, if it did.


@dataclass(frozen=True)
class Download:
    """Something a fetch brings besides the pull requests and the statistics, saved in a file of its own. The page never
    waits for it. It succeeds or fails on its own: a failing one keeps its previous file."""

    file: str  # In the cache's folder.
    label: str  # The name errors give it: "Could not fetch <label>".
    queries: tuple[str, ...]  # Of queries/, those it is fetched with: once they change, the file isn't used until fetched again.
    fetch: Callable[[Gh, bytes | None], Fetched]  # Given what it last brought, if anything. Raises FetchError.
    parse: Callable[[bytes], object]  # How the file is read later: an answer it can't read isn't saved.


@dataclass(frozen=True)
class Saved:
    """What a download last brought."""

    content: bytes
    fetched_at: datetime


@dataclass(frozen=True)
class _Task:
    """A download, in a fetch that runs."""

    path: Path
    fetch: Callable[[], Fetched]
    parse: Callable[[bytes], object]

    def run(self) -> Fetched:
        try:
            fetched = self.fetch()
            self.parse(fetched.content)
        except UNREADABLE as error:
            raise unreadable(error) from error
        return fetched


@dataclass(frozen=True)
class _Reread:
    node: dict[str, Any]
    asked_at: float


# Puts what was read again in what `others` saved: given what each of them holds, returns what it holds then.
type Amendment = Callable[[Mapping[Download, bytes]], Mapping[Download, bytes]]


@dataclass(frozen=True)
class Asked:
    """When something was asked of GitHub, to put in what `others` saved."""

    fetch: _Fetch | None  # The one that ran then, if any.
    at: float


@dataclass(frozen=True)
class _Amended:
    change: Amendment
    asked_at: float


@dataclass(frozen=True)
class _Fetch:
    """A fetch running in the background."""

    page_saved: threading.Event = field(default_factory=threading.Event)  # The page's searches are saved.
    done: threading.Event = field(default_factory=threading.Event)
    # It may have read these before. The files' lock guards both.
    reread: dict[str, _Reread] = field(default_factory=dict)  # The pull requests read again since it started, by id.
    reviewed: set[str] = field(default_factory=set)  # The ids of those among them that you reviewed.
    amended: dict[str, _Amended] = field(default_factory=dict)  # What `others` may have read before too, by id.


class Store:
    """The searches, cached as raw JSON. Readers get the cache at once; it is re-fetched in the background once
    older than the TTL. Each download succeeds or fails on its own: a failing one keeps its previous file.

    Each file is saved with a digest of the query that fetched it. One fetched with another version of its query
    may lack fields the code now reads, so it is not used until fetched again."""

    def __init__(self, gh: Gh, cache_dir: Path, ttl_seconds: int, long_lived_branches: frozenset[str] = frozenset(), others: tuple[Download, ...] = ()) -> None:
        self.gh = gh
        self._others = {cache_dir / other.file: other for other in others}
        self._files = {cache_dir / name: file for name, file in _FILES.items()} | {path: _File(other.label, other.queries) for path, other in self._others.items()}
        self._paths = tuple(cache_dir / name for name, _, _ in _SEARCHES)
        self._reviewed_path = cache_dir / _REVIEWED[0]
        self._authored_path = cache_dir / _AUTHORED_HISTORY[0]
        self._opened_path = cache_dir / _OPENED
        self._teams_path = cache_dir / _TEAMS
        self._ttl = ttl_seconds
        self._long_lived_branches = long_lived_branches
        self._parse_search = partial(parse_search, long_lived_branches=long_lived_branches)
        self._files_lock = threading.Lock()  # Readers never see a half-written set of the page's or the statistics' files.
        self._merged: set[str] = set()  # The ids of those merged here: a fetch that started before still finds them open.
        self._stamp = ""
        self.mark_changed()
        self._state_lock = threading.Lock()  # Guards the fields below.
        self._running: _Fetch | None = None  # One fetch at a time.
        self._failed_at = float("-inf")
        self._last_error: str | None = None
        self.on_page_saved: Callable[[], None] = lambda: None  # Called in a fetch once the page's pull requests are saved.
        self.on_fetched: Callable[[], None] = lambda: None  # Called at the end of a fetch, whatever failed.

    @property
    def last_error(self) -> str | None:
        """Which downloads failed in the last fetch, and why; None when all of them succeeded."""
        return self._last_error

    @property
    def stamp(self) -> str:
        """Another one after each change to what the list shows, and after a restart. Read it before what it is about: at
        worst, a page then takes what it has for outdated."""
        return self._stamp

    def mark_changed(self) -> None:
        """Pages left open are then behind."""
        self._stamp = uuid4().hex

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
        is_same = False
        try:
            before = self._brought()
            self._last_error = self._fetch(fetch.page_saved)
            self.on_fetched()
            is_same = self._brought() == before
        except Exception as error:  # A bug, or a full disk: shown in the page rather than lost with this thread.
            traceback.print_exc()
            self._last_error = f"The fetch stopped unexpectedly ({type(error).__name__}: {error})."
        finally:
            if self._last_error:
                self._failed_at = time.time()
            with self._state_lock:
                if not is_same:
                    self.mark_changed()  # First: once no fetch runs, a page that is behind can tell.
                self._running = None
            fetch.page_saved.set()
            fetch.done.set()

    def _brought(self) -> tuple[str, datetime | None, list[bytes]]:
        """What the last fetches did. The same again after one that failed the way the one before it did, and found nothing new:
        what has digits in it, such as a request's ID or a port, is another one each time."""
        with self._files_lock:
            brought = [path for path in self._files if self._usable(path)]
            return re.sub(r"\S*\d\S*", "", self._last_error or ""), _oldest(brought), [path.read_bytes() for path in brought]

    def snapshot(self) -> Snapshot:
        """The cached data, as of each download's last success; a download that never succeeded counts as empty.
        Requires has_cache()."""
        with self._files_lock:
            results = [self._parse_search(path.read_bytes()) if self._usable(path) else None for path in self._paths]
            teams = parse_teams(self._teams_path.read_bytes()) if self._usable(self._teams_path) else frozenset()
            history = (
                History(
                    reviewed=parse_history(self._reviewed_path.read_bytes()) if self._usable(self._reviewed_path) else (),
                    authored=parse_history(self._authored_path.read_bytes()) if self._usable(self._authored_path) else (),
                    opened=parse_history(self._opened_path.read_bytes()) if self._usable(self._opened_path) else None,
                    teams=teams,
                )
                if self._ready(self._history_paths())
                else None
            )
            fetched_at = self._fetched_at()
        assert fetched_at is not None, "snapshot() requires has_cache()"
        viewer = next(result.viewer for result in results if result is not None)
        searches = [(role, [pr for pr in result.pull_requests if pr.id not in self._merged] if result else []) for (_, _, role), result in zip(_SEARCHES, results, strict=True)]
        searched = frozenset(role for (_, _, role), result in zip(_SEARCHES, results, strict=True) if result)
        return Snapshot(viewer=viewer, items=tuple(triage_all(searches, viewer, teams)), history=history, fetched_at=fetched_at, searched=searched, teams=teams)

    def _fetched_at(self) -> datetime | None:
        """When the oldest pull requests and statistics shown were fetched; None before any fetch succeeded."""
        return _oldest([path for path in (*self._paths, *self._history_paths()) if self._usable(path)])

    def saved(self, download: Download) -> Saved | None:
        """What one of `others` last brought; None until it succeeds with its current queries, and for one not among them."""
        path = next((path for path, other in self._others.items() if other == download), None)
        if path is None:
            return None
        with self._files_lock:
            fetched_at = _oldest([path] if self._usable(path) else [])
            return Saved(path.read_bytes(), fetched_at) if fetched_at else None

    def has_cache(self) -> bool:
        """Whether the page can be shown: one of its searches succeeded once, and none is outdated.
        The statistics may still be missing (Snapshot.history)."""
        return self._ready(self._paths)

    def _ready(self, paths: tuple[Path, ...]) -> bool:
        """Whether one of the downloads succeeded once, and none is outdated."""
        return any(path.exists() for path in paths) and not any(self._outdated(path) for path in paths)

    def _history_paths(self) -> tuple[Path, ...]:
        return (self._reviewed_path, self._authored_path, self._opened_path, self._teams_path)

    def _usable(self, path: Path) -> bool:
        return path.exists() and not self._outdated(path)

    def _digest(self, path: Path) -> str | None:
        """Of the queries the file is fetched with; None for one fetched without a query, or when they are missing."""
        return self.gh.digest(*self._files[path].queries) or None

    def _outdated(self, path: Path) -> bool:
        """Whether the file was fetched with another version of its queries (or before digests were saved)."""
        now = self._digest(path)
        if now is None or not path.exists():
            return False
        digest = _digest_path(path)
        return not digest.exists() or digest.read_text() != now

    def _age_seconds(self) -> float:
        if not all(self._usable(path) for path in self._files):
            return float("inf")
        return time.time() - min(path.stat().st_mtime for path in self._files)

    def _fetch(self, page_saved: threading.Event) -> str | None:
        """Runs every download at once and saves those that succeed: the page's searches as soon as they are all
        done, then sets page_saved, then the statistics' downloads, then the one for the goals: the others say in
        which repositories you review, and last the others. Returns what failed, if anything.

        Last, it reads again the pull requests GitHub was still working out the mergeability of."""
        self._paths[0].parent.mkdir(parents=True, exist_ok=True)
        # Others' pull requests you only took part in, and the statistics' history: the widest period; the page narrows it.
        since = (datetime.now(UTC) - timedelta(days=FollowWindow.widest())).date().isoformat()
        downloads = [
            _Task(
                path,
                partial(self._pulls, path, f"{_SEARCH} {qualifiers}" + (f" updated:>={since}" if role is Role.PARTICIPANT else "")),
                self._parse_search,
            )
            for path, (_, qualifiers, role) in zip(self._paths, _SEARCHES, strict=True)
        ]
        downloads += [
            _Task(self._reviewed_path, partial(self._history, self._reviewed_path, f"{_REVIEWED[1]} updated:>={since}"), parse_history),
            _Task(self._authored_path, partial(self._history, self._authored_path, f"{_AUTHORED_HISTORY[1]} updated:>={since}"), parse_history),
            _Task(self._teams_path, self._teams, parse_teams),
        ]
        others = [_Task(path, partial(other.fetch, self.gh, saved.content if saved else None), other.parse) for path, other in self._others.items() for saved in (self.saved(other),)]
        page = len(self._paths)
        with ThreadPoolExecutor(max_workers=len(downloads) + len(others)) as pool:
            futures = [pool.submit(d.run) for d in downloads]
            other_futures = [pool.submit(other.run) for other in others]
            errors = self._save(downloads[:page], futures[:page])
            page_saved.set()
            if self.has_cache():
                self.on_page_saved()
            errors += self._save(downloads[page:], futures[page:])
            if self._usable(self._reviewed_path):
                opened = _Task(self._opened_path, self._opened, parse_history)
                errors += self._save([opened], [pool.submit(opened.run)])
            errors += self._save(others, other_futures)
        self._reread_unknown_mergeability()
        if not errors:
            return None
        message = " ".join(e if e.endswith(".") else e + "." for e in errors)
        return message + (_SSO_HINT if "SAML" in message or "single sign-on" in message.lower() else "")

    def _save(self, downloads: list[_Task], futures: list[Future[Fetched]]) -> list[str]:
        """Waits for the downloads and saves those that succeed, with their queries' digest. Returns what failed."""
        digests = [self._digest(download.path) for download in downloads]
        results: list[Fetched | None] = []
        errors: list[str] = []
        for download, future in zip(downloads, futures, strict=True):
            name = self._files[download.path].label
            try:
                fetched = future.result()
            except FetchError as error:
                results.append(None)
                errors.append(f"Could not fetch {name}: {error}")
            else:
                results.append(fetched)
                if fetched.problem:
                    errors.append(f"Could not fetch all {name}: {fetched.problem}")
        with self._files_lock:
            for download, digest, result in zip(downloads, digests, results, strict=True):
                if result is not None:
                    write(download.path, result.content)
                    if digest is not None:
                        write(_digest_path(download.path), digest.encode())
                elif self._outdated(download.path):
                    download.path.unlink()  # Can't be read anymore: better shown as missing, with the error.
            if fetch := self._running:
                self._put({pr_id: reread.node for pr_id, reread in fetch.reread.items()}, fetch.reviewed)
                self._amend([amended.change for amended in fetch.amended.values()])
        return errors

    def _pulls(self, path: Path, search: str) -> Fetched:
        """Finds the pull requests, then reads them by id, as JSON for parse_search. GitHub charges a search for all
        it could return for each of its results, found or not; reading by id is charged only for those found.
        One that is found but can't be read is kept as last fetched. So is one that an incomplete search didn't find:
        it may be among those GitHub refused, which it doesn't name."""
        pages, problems = self._search("search.graphql", search)
        ids = [node["id"] for page in pages for node in page["search"]["nodes"] if node]  # Non-PR hits are empty.
        viewer = pages[0]["viewer"]["login"]
        if problems:
            ids += [pr_id for pr_id in self._cached_nodes(path) if pr_id not in ids]  # Read too: they may be closed.
        nodes, more_problems = self.read(ids, viewer)
        if len(nodes) < len(ids):  # One that another search found the last time is cached there.
            nodes = {pr_id: node for cached in (*self._paths, path) for pr_id, node in self._cached_nodes(cached).items()} | nodes
        content = {"viewer": viewer, "pullRequests": [nodes[pr_id] for pr_id in ids if pr_id in nodes]}
        return Fetched(json.dumps(content).encode(), joined(problems + more_problems))

    def _history(self, path: Path, search: str) -> Fetched:
        pages, problems = self._search("history.graphql", search)
        if problems:
            pages.append(_not_found(self._cached_histories(path), pages))
        return Fetched(json.dumps(pages).encode(), joined(problems))

    def _cached_histories(self, path: Path) -> list[dict[str, Any]]:
        """A statistics' search's pull requests as last fetched."""
        return [node for page in json.loads(path.read_bytes()) for node in page["search"]["nodes"] if node] if self._usable(path) else []

    def _opened(self) -> Fetched:
        """The pull requests opened in the repositories you reviewed in, or are asked to, before this week and since a
        week before the goals' weeks, when some of those reviewed in them were opened: the same ones all week. One search
        per repository: GitHub finds at most 1,000 pull requests per search. What one that failed, or was incomplete,
        didn't find is kept as last fetched. Raises FetchError when all failed."""
        repos = {pr.repo for pr in parse_history(self._reviewed_path.read_bytes())}
        for path, (_, _, role) in zip(self._paths, _SEARCHES, strict=True):
            if role is Role.REVIEWER:
                repos |= {node["repository"]["nameWithOwner"] for node in self._cached_nodes(path).values()}
        start, end = goal_weeks(datetime.now(UTC))
        opened = f"{start - timedelta(weeks=1, days=1)}..{end}"  # A day more on both sides: GitHub's days are in UTC.
        cached = self._cached_histories(self._opened_path)
        pages: list[dict[str, Any]] = []
        problems: list[str] = []
        failed = 0
        for repo in sorted(repos):
            try:
                repo_pages, repo_problems = self._search("history.graphql", f"is:pr repo:{repo} created:{opened}")
            except FetchError as error:
                repo_pages, repo_problems = [], [str(error)]
                failed += 1
            if repo_problems:
                repo_pages.append(_not_found([node for node in cached if repo_of(node["url"]) == repo], repo_pages))
            pages += repo_pages
            problems += repo_problems
        if repos and failed == len(repos):
            raise FetchError(joined(problems) or "")
        return Fetched(json.dumps(pages).encode(), joined(problems))

    def _teams(self) -> Fetched:
        return Fetched(self.gh.run(("gh", "api", "user/teams", "--paginate", "--slurp")))

    def reread(self, ids: Sequence[str], in_fetch: bool = False) -> None:
        """Reads those pull requests again and puts them in place of their cached copies. The cache's age stays that
        of its last fetch. Raises FetchError, also when only some could be read. A fetch marks what it changed itself."""
        fetch, asked_at = self._running, time.monotonic()
        try:
            nodes, problems = self.read(ids, self._viewer())
            for node in nodes.values():
                parse_pull_request(node)
        except UNREADABLE as error:
            raise unreadable(error) from error
        with self._files_lock:
            if self._put(self._latest(fetch, nodes, asked_at)) and not in_fetch:
                self.mark_changed()
        if not nodes.keys() >= set(ids):
            raise FetchError(joined(problems) or "it left some of them out")

    def reread_settled(self, ids: Sequence[str]) -> None:
        """Like reread, but gives GitHub time to work out whether they can be merged. Raises FetchError."""
        self.reread(ids)
        self._reread_unknown_mergeability(ids)

    def _reread_unknown_mergeability(self, among: Collection[str] | None = None) -> None:
        """GitHub starts working out whether a pull request can be merged when asked, and answers UNKNOWN meanwhile.
        `among` is the ids of those that matter; None for all, in a fetch."""
        nodes = [node for path in self._paths for node in self._cached_nodes(path).values() if among is None or node["id"] in among]
        open_nodes = [n for n in nodes if n["state"] == PullRequestState.OPEN and not n["mergeQueueEntry"]]  # Queued ones stay UNKNOWN.
        ids = {n["id"] for n in open_nodes if n["mergeable"] == Mergeable.UNKNOWN}
        if not ids:
            return
        self.gh.wait(_MERGEABILITY_WAIT_SECONDS)
        try:
            self.reread(sorted(ids), in_fetch=among is None)
        except FetchError:
            pass  # Their merge status says it isn't known yet; the next fetch asks again.

    def took_part(self, pr_id: str) -> None:
        """Reads a pull request you just reviewed again, and moves it from those that ask for your review to those you
        take part in, as GitHub does. Raises FetchError."""
        fetch, asked_at = self._running, time.monotonic()
        nodes, problems = self.read([pr_id], self._viewer())
        if not nodes:
            raise FetchError(joined(problems) or "it left it out")
        with self._files_lock:
            if fetch:
                fetch.reviewed.add(pr_id)
            if self._put(self._latest(fetch, nodes, asked_at), {pr_id}):
                self.mark_changed()

    def _latest(self, fetch: _Fetch | None, nodes: dict[str, dict[str, Any]], asked_at: float) -> dict[str, dict[str, Any]]:
        """What was asked for last about those pull requests. It is kept for the end of `fetch`, the one that ran at
        `asked_at`, if any. Requires _files_lock."""
        if fetch is None:
            return nodes
        for pr_id, node in nodes.items():
            if pr_id not in fetch.reread or fetch.reread[pr_id].asked_at <= asked_at:
                fetch.reread[pr_id] = _Reread(node, asked_at)
        return {pr_id: fetch.reread[pr_id].node for pr_id in nodes}

    def _put(self, nodes: Mapping[str, dict[str, Any]], reviewed: Collection[str] = ()) -> bool:
        """Puts those in place of their cached copies, and those you just reviewed among the ones you take part in. The
        cache's age stays the same. Returns whether anything changed. Requires _files_lock."""
        is_changed = False
        moved = {pr_id: nodes[pr_id] for pr_id in reviewed}
        for path, (_, _, role) in zip(self._paths, _SEARCHES, strict=True):
            if not self._usable(path):
                continue
            data = json.loads(path.read_bytes())
            found = {node["id"]: nodes.get(node["id"], node) for node in data["pullRequests"]}
            if role is Role.AUTHOR:
                moved = {pr_id: node for pr_id, node in moved.items() if pr_id not in found}  # Your own stay there.
            elif role is Role.REVIEWER:
                found = {pr_id: node for pr_id, node in found.items() if pr_id not in moved}
            elif role is Role.PARTICIPANT:
                found |= moved
            if (pulls := list(found.values())) != data["pullRequests"]:
                write(path, json.dumps(data | {"pullRequests": pulls}).encode(), modified_at=path.stat().st_mtime)
                is_changed = True
        return is_changed

    def ask(self) -> Asked:
        """Call it before asking GitHub for what goes to put_in_saved."""
        return Asked(self._running, time.monotonic())

    def put_in_saved(self, about: str, change: Amendment, asked: Asked) -> None:
        """Puts what was read again, about what has that id, in what `others` saved, as reread does for pull requests: each
        file's age stays, the list is marked as changed only if something did, and what was asked for last wins over what
        a fetch that runs brings."""
        with self._files_lock:
            if fetch := asked.fetch:
                if about not in fetch.amended or fetch.amended[about].asked_at <= asked.at:
                    fetch.amended[about] = _Amended(change, asked.at)
                change = fetch.amended[about].change
            if self._amend([change]):
                self.mark_changed()

    def _amend(self, changes: Sequence[Amendment]) -> bool:
        """Returns whether anything changed. Requires _files_lock."""
        paths = {other: path for path, other in self._others.items() if self._usable(path)}
        before = {other: path.read_bytes() for other, path in paths.items()}
        after: Mapping[Download, bytes] = before
        for change in changes:
            after = change(after)
        changed = [other for other, content in after.items() if content != before[other]]
        for other in changed:
            write(paths[other], after[other], modified_at=paths[other].stat().st_mtime)
        return bool(changed)

    def forget(self, merged: Iterable[PullRequest]) -> None:
        """Takes those that were merged off the list for good."""
        self._merged |= {pr.id for pr in merged}
        self.mark_changed()

    def _cached_nodes(self, path: Path) -> dict[str, dict[str, Any]]:
        """A page's search's pull requests as last fetched, by id."""
        return {node["id"]: node for node in json.loads(path.read_bytes())["pullRequests"]} if self._usable(path) else {}

    def _viewer(self) -> str:
        """Requires has_cache()."""
        return next(str(json.loads(path.read_bytes())["viewer"]) for path in self._paths if self._usable(path))

    def read(self, ids: Sequence[str], viewer: str) -> tuple[dict[str, dict[str, Any]], list[str]]:
        """The pull requests that could be read, by id, and why others couldn't. `viewer` is your login."""
        nodes: dict[str, dict[str, Any]] = {}
        problems: list[str] = []
        for start in range(0, len(ids), _BATCH):
            batch = ids[start : start + _BATCH]
            data, batch_problems = self.gh.graphql("pulls.graphql", *(arg for pr_id in batch for arg in ("-f", f"ids[]={pr_id}")), "-f", f"viewer={viewer}")
            lacking = incomplete(batch_problems, "nodes")
            nodes |= {pr_id: node for index, (pr_id, node) in enumerate(zip(batch, data["nodes"], strict=True)) if node and index not in lacking}
            problems += [problem.message for problem in batch_problems]
        left = [pr_id for pr_id, node in nodes.items() if may_be_left_behind(node, self._long_lived_branches)]
        for start in range(0, len(left), _BATCH):
            batch = left[start : start + _BATCH]
            try:
                data, batch_problems = self.gh.graphql("merged-base.graphql", *(arg for pr_id in batch for arg in ("-f", f"ids[]={pr_id}")))
                lacking = incomplete(batch_problems, "nodes")
                bases = [node and node["baseRef"] if index not in lacking else None for index, node in enumerate(data["nodes"])]
            except FetchError as error:
                bases, batch_problems = [None] * len(batch), [Problem(str(error), ())]
            for pr_id, base in zip(batch, bases, strict=True):
                if batch_problems and not (base and base["target"] and base["associatedPullRequests"]):
                    del nodes[pr_id]  # Without it, it would be offered to be merged, maybe into a merged branch.
                else:
                    nodes[pr_id]["mergedBase"] = base
            problems += [problem.message for problem in batch_problems]
        return nodes, problems

    def _search(self, query: str, search: str) -> tuple[list[dict[str, Any]], list[str]]:
        """Every page of the search's results, with None for those that weren't read whole, and why some are missing."""
        pages: list[dict[str, Any]] = []
        problems: list[str] = []
        cursor: tuple[str, ...] = ()
        while True:
            data, page_problems = self.gh.graphql(query, "-f", f"q={search}", *cursor)
            for index in incomplete(page_problems, "search", "nodes"):
                data["search"]["nodes"][index] = None
            pages.append(data)
            problems += [problem.message for problem in page_problems]
            page_info = data["search"]["pageInfo"]
            if not page_info["hasNextPage"]:
                return pages, problems
            cursor = ("-f", f"endCursor={page_info['endCursor']}")


def _not_found(cached: Iterable[dict[str, Any]], pages: list[dict[str, Any]]) -> dict[str, Any]:
    """Those of the cached pull requests that a search's pages don't have, as another page."""
    found = {node["url"] for page in pages for node in page["search"]["nodes"] if node}
    return {"search": {"nodes": [node for node in cached if node["url"] not in found]}}


def _oldest(paths: Iterable[Path]) -> datetime | None:
    """When the first of those files was fetched, to the second; None without any."""
    times = [path.stat().st_mtime for path in paths]
    return datetime.fromtimestamp(int(min(times)), UTC) if times else None


def write(path: Path, content: bytes, modified_at: float | None = None) -> None:
    """Replaces the file at once, so it's never seen half-written."""
    tmp = path.with_suffix(".json.tmp")
    tmp.write_bytes(content)
    if modified_at is not None:
        os.utime(tmp, (modified_at, modified_at))
    tmp.replace(path)


def _digest_path(path: Path) -> Path:
    """Where the digest of the queries that fetched the file is saved: `authored.json` -> `authored.query.sha256`."""
    return path.with_suffix(".query.sha256")
