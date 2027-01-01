"""Your pull requests, and what else a fetch downloads, whose JSON is saved in the database to spare GitHub's API."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
import traceback
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence, Set
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from itertools import batched
from typing import Any
from uuid import uuid4

from ..database import Database
from ..followed import Followed
from ..model import Mergeable, PullRequest, PullRequestHistory, PullRequestState, may_be_left_behind, parse_history, parse_pull_request, parse_search, parse_teams, repo_of
from ..stats import goal_weeks
from ..triage import FollowWindow, Role, TriagedPR, triage_all
from .command import UNREADABLE, FetchError, Gh, Problem, incomplete, joined, unreadable
from .completions import ReferenceKind, SavedItem

_SEARCH = "is:open is:pr archived:false"

# Name, search qualifiers and role, by priority: a pull request found by several keeps the first role.
_SEARCHES: tuple[tuple[str, str, Role], ...] = (
    ("authored", "author:@me", Role.AUTHOR),
    ("review-requested", "review-requested:@me", Role.REVIEWER),
    # Commented on (code review comments included), mentioned in or assigned to.
    ("involved", "involves:@me -author:@me", Role.PARTICIPANT),
)
# For the review statistics: open and closed pull requests, over the widest period the page offers.
_REVIEWED = ("reviewed", "is:pr reviewed-by:@me -author:@me")
_AUTHORED_HISTORY = ("authored-history", "is:pr author:@me")
# For the review goals: everyone's recently opened pull requests in the repositories you review.
_OPENED = "opened"
_TEAMS = "teams"

# Pull requests read per request, by id. GitHub gives up after about 10 seconds, which 15 busy ones can take together.
_BATCH = 10
_SMALLER_BATCH = 5  # Of one that it gives up on.
_MERGEABILITY_WAIT_SECONDS = 3.0  # GitHub works out whether a pull request can be merged once asked, in a few seconds.
_RETRY_SECONDS = 50.0  # After a fetch that couldn't reach GitHub. Pages and the server ask every minute: the next time, then.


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

    @property
    def is_complete(self) -> bool:
        """Whether each search has data."""
        return self.searched == frozenset(Role)

    def find(self, url: str) -> TriagedPR | None:
        return next((item for item in self.items if item.pr.url == url), None)


@dataclass(frozen=True)
class _About:
    """What is known of a download, whatever it is fetched with."""

    label: str  # The name errors give it.
    queries: tuple[str, ...] = ()  # Of queries/, those it is fetched with, if any.


_PULLS = ("pulls.graphql", "merged-base.graphql")
_HISTORY = ("history.graphql",)
_OWN = {
    "authored": _About("your pull requests", _PULLS),
    "review-requested": _About("your review requests", _PULLS),
    "involved": _About("pull requests you're involved in", _PULLS),
    _REVIEWED[0]: _About("your reviews (for the statistics)", _HISTORY),
    _AUTHORED_HISTORY[0]: _About("your pull requests' reviews (for the statistics)", _HISTORY),
    _OPENED: _About("the pull requests opened in the repositories you review (for the goals)", _HISTORY),
    _TEAMS: _About("your teams"),
}
_PAGE = frozenset(name for name, _, _ in _SEARCHES)
_STATISTICS = _OWN.keys() - _PAGE
_SSO_HINT = (
    " An organization requires single sign-on: run `gh auth refresh` and authorize it in the browser,"
    " or grant it under GitHub Settings > Applications > Authorized OAuth Apps > GitHub CLI. Then press Refresh."
)


@dataclass(frozen=True)
class Fetched:
    content: bytes  # JSON.
    problem: str | None = None  # Why GitHub left some of it out, if it did.
    nodes: Sequence[dict[str, Any]] = ()  # The issues or pull requests it is about, if any, which have an `id` each and aren't in `content`.
    gone: Collection[str] | None = None  # Of those saved, the ids of the ones to forget: the others stay as they are. None for all.


@dataclass(frozen=True)
class Download:
    """Something a fetch brings besides the pull requests and the statistics. The page never waits for it. It succeeds or
    fails on its own: a failing one keeps what it last brought."""

    name: str  # In the database.
    label: str  # The name errors give it: "Could not fetch <label>".
    queries: tuple[str, ...]  # Of queries/, those it is fetched with: once they change, what it brought isn't used until fetched again.
    fetch: Callable[[Gh, Followed, Saved | None, bool], Fetched]  # Given what you follow, what it last brought, if anything, and whether to read everything again. Raises FetchError.
    parse: Callable[[Fetched], object]  # How what it brings is read later: an answer it can't read isn't saved.
    shown: Callable[[bytes], object] = lambda content: content  # Of its content, what can change what a page shows.
    notifies: bool = True  # Whether notifications can be about what it brings.


@dataclass(frozen=True)
class Saved:
    """What a download last brought."""

    content: bytes
    fetched_at: datetime
    rows: tuple[str, ...]  # Each of its nodes, as JSON.

    def nodes(self) -> list[dict[str, Any]]:
        nodes: list[dict[str, Any]] = json.loads(f"[{','.join(self.rows)}]")
        return nodes


@dataclass(frozen=True)
class _Task:
    """A download, in a fetch that runs."""

    name: str
    fetch: Callable[[], Fetched]
    parse: Callable[[Fetched], object]

    def run(self) -> Fetched:
        try:
            fetched = self.fetch()
            self.parse(fetched)
        except UNREADABLE as error:
            raise unreadable(error) from error
        return fetched


@dataclass(frozen=True)
class _Failure:
    """Of one download."""

    said: str  # Which one, and why.
    unreached: str | None = None  # What gh said, when it couldn't reach GitHub.


@dataclass(frozen=True)
class _Failures:
    """What a fetch couldn't bring."""

    unreached: str | None = None  # What gh said of one that couldn't reach GitHub, if any couldn't.
    others: str | None = None  # Which other downloads failed, and why.


@dataclass(frozen=True)
class _Reread:
    node: dict[str, Any]
    asked_at: float


# Puts an issue that was read again in what `others` saved: given the copy that each of them has, if any, returns those
# they have then.
type Amendment = Callable[[Mapping[Download, dict[str, Any] | None]], Mapping[Download, dict[str, Any] | None]]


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
    """A fetch running in the background, or the one that follows it."""

    is_full: bool  # It reads everything again, changed or not.
    page_saved: threading.Event = field(default_factory=threading.Event)  # The page's searches are saved.
    done: threading.Event = field(default_factory=threading.Event)
    # It may have read these before. A transaction guards them.
    reread: dict[str, _Reread] = field(default_factory=dict)  # The pull requests read again since it started, by id.
    reviewed: set[str] = field(default_factory=set)  # The ids of those among them that you reviewed.
    amended: dict[str, _Amended] = field(default_factory=dict)  # What `others` may have read before too, by id.


class Store:
    """The searches, saved as JSON. Readers get what is saved at once; it is re-fetched in the background once
    older than the TTL. Each download succeeds or fails on its own: a failing one keeps what it last brought.

    Each is saved with a digest of the query that fetched it. One fetched with another version of its query
    may lack fields the code now reads, so it is not used until fetched again."""

    def __init__(self, gh: Gh, database: Database, ttl_seconds: int, long_lived_branches: frozenset[str] = frozenset(), others: tuple[Download, ...] = ()) -> None:
        self.gh = gh
        self._database = database
        self.followed = Followed(database)
        self._others = {other.name: other for other in others}
        self._downloads = _OWN | {other.name: _About(other.label, other.queries) for other in others}
        self._ttl = ttl_seconds
        self._long_lived_branches = long_lived_branches
        self._merged: set[str] = set()  # The ids of those merged here: a fetch that started before still finds them open.
        self._stamp = self._rows_stamp = ""
        self.mark_changed()
        self._state_lock = threading.Lock()  # Guards the fields below.
        self._running: _Fetch | None = None  # One fetch at a time.
        self._next: _Fetch | None = None  # The full one to start once that one ends, if any.
        self._failed_at = float("-inf")
        self._failures = _Failures()  # Of the last fetch.
        self._left: set[str] = set()  # Those of `others` that a full fetch couldn't read at all: the next one tries again. Only a fetch uses it.
        self.on_page_saved: Callable[[], None] = lambda: None  # Called in a fetch once the page's pull requests are saved.
        self.on_fetched: Callable[[], None] = lambda: None  # Called at the end of a fetch, whatever failed.

    @property
    def last_error(self) -> str | None:
        """Which downloads failed in the last fetch, and why, but for those that couldn't reach GitHub; None without any."""
        return self._failures.others

    @property
    def unreached(self) -> str | None:
        """What gh said when the last fetch couldn't reach GitHub; None when it did."""
        return self._failures.unreached

    @property
    def brought_everything(self) -> bool:
        """Whether nothing failed in the last fetch, for whatever reason: what it didn't bring isn't known to be gone."""
        return self._failures == _Failures()

    @property
    def stamp(self) -> str:
        """Another one after each change to what the list shows, and after a restart. Read it before what it is about: at
        worst, a page then takes what it has for outdated."""
        return self._stamp

    @property
    def rows_stamp(self) -> str:
        """As `stamp`, but also another one as soon as a running fetch saves something else: rows asked for later would then
        not come from what the page was made from."""
        return self._rows_stamp

    def fetch_every(self, seconds: int) -> None:
        """Counts from the last fetch."""
        with self._state_lock:
            self._ttl = seconds

    def mark_changed(self) -> None:
        """Pages left open are then behind."""
        self._stamp = uuid4().hex
        self._mark_rows_changed()

    def _mark_rows_changed(self) -> None:
        self._rows_stamp = uuid4().hex

    @property
    def is_refreshing(self) -> bool:
        return self._running is not None

    def refresh(self) -> None:
        """Reads everything again, changed or not; failures go to last_error and unreached. If a fetch is running that
        does, waits for it instead. After one that doesn't, another follows."""
        with self._state_lock:
            if self._running is None:
                fetch = self._start_locked(_Fetch(is_full=True))
            elif self._running.is_full:
                fetch = self._running
            else:
                fetch = self._next = self._next if self._next and self._next.is_full else _Fetch(is_full=True)
        fetch.done.wait()

    def fetch_again(self) -> None:
        """Starts a fetch in the background, or has one follow the one that runs, which may have started before what you
        just chose."""
        with self._state_lock:
            if self._running is None:
                self._start_locked(_Fetch(is_full=False))
            else:
                self._next = self._next or _Fetch(is_full=False)

    def refresh_page_first(self) -> None:
        """Fetches now, or waits for the fetch that runs, but returns once the page's searches are saved; the statistics'
        downloads go on in the background. If none of the page's searches could be saved, waits for the end, so last_error
        and unreached say why."""
        with self._state_lock:
            fetch = self._running or self._start_locked(_Fetch(is_full=False))
        fetch.page_saved.wait()
        if not self.has_cache():
            fetch.done.wait()

    def refresh_in_background_if_stale(self) -> bool:
        """Starts a fetch in the background once the cache is older than the TTL; True while one runs.

        After a failed fetch, waits a TTL before trying again on its own, so a page reloading itself
        when the fetch ends does not retry in a loop. Refresh still tries at once. After one that couldn't reach GitHub,
        tries again about a minute later, however old the data is.
        """
        with self._state_lock:
            if self._running is not None:
                return True
            if self.unreached is not None:
                if time.time() - self._failed_at < _RETRY_SECONDS:
                    return False
            elif self._age_seconds() <= self._ttl or time.time() - self._failed_at <= self._ttl:
                return False
            self._start_locked(_Fetch(is_full=False))
        return True

    def _start_locked(self, fetch: _Fetch) -> _Fetch:
        """Starts it in the background. Requires _state_lock and no running fetch."""
        self._running = fetch
        threading.Thread(target=self._run, args=(fetch,), daemon=True, name="fetch").start()
        return fetch

    def _run(self, fetch: _Fetch) -> None:
        is_same = False
        try:
            before = self._brought()
            self._failures = self._fetch(fetch)
            self.on_fetched()
            is_same = self._brought() == before
        except Exception as error:  # A bug, or a full disk: shown in the page rather than lost with this thread.
            traceback.print_exc()
            self._failures = _Failures(others=f"The fetch stopped unexpectedly ({type(error).__name__}: {error}).")
        finally:
            if not self.brought_everything:
                self._failed_at = time.time()
            with self._state_lock:
                if not is_same:
                    self._stamp = uuid4().hex  # First: once no fetch runs, a page that is behind can tell. The rows were marked as they changed.
                self._running = None
                if self._next:
                    self._start_locked(self._next)
                    self._next = None
            fetch.page_saved.set()
            fetch.done.set()

    def _brought(self) -> tuple[bool, str, datetime | None, list[tuple[object, tuple[str, ...]]]]:
        """What the last fetches did. The same again after one that failed the way the one before it did, and found nothing new:
        what has digits in it, such as a request's ID or a port, is another one each time. Why GitHub couldn't be reached
        can be in other words each time too, and the list doesn't say it."""
        with self._database.transaction() as db:
            brought = {name: saved for name in self._downloads if (saved := self._read(db, name))}
        return self.unreached is not None, re.sub(r"\S*\d\S*", "", self.last_error or ""), _oldest(brought.values()), self._shown(brought)

    def _shown(self, saved: Mapping[str, Saved]) -> list[tuple[object, tuple[str, ...]]]:
        """What of those downloads can change what a page shows."""
        return [(self._others[name].shown(found.content) if name in self._others else found.content, found.rows) for name, found in saved.items()]

    def _listed(self, db: sqlite3.Connection, names: Iterable[str]) -> list[tuple[object, tuple[str, ...]]]:
        """Of those among them that the rows of the list are made from."""
        listed = _PAGE | {_TEAMS} | self._others.keys()
        return self._shown({name: saved for name in names if name in listed and (saved := self._read(db, name))})

    def snapshot(self) -> Snapshot:
        """What is saved, as of each download's last success; a download that never succeeded counts as empty.
        Requires has_cache()."""
        with self._database.transaction() as db:
            saved = {name: self._read(db, name) for name in _OWN}
            has_history = self._ready(db, _STATISTICS)
        searches = [(role, parse_search(json.loads(found.content)["viewer"], found.nodes(), self._long_lived_branches)) for name, _, role in _SEARCHES if (found := saved[name])]
        teams = parse_teams(found.content) if (found := saved[_TEAMS]) else frozenset()
        history = (
            History(
                reviewed=parse_history(found.content) if (found := saved[_REVIEWED[0]]) else (),
                authored=parse_history(found.content) if (found := saved[_AUTHORED_HISTORY[0]]) else (),
                opened=parse_history(found.content) if (found := saved[_OPENED]) else None,
                teams=teams,
            )
            if has_history
            else None
        )
        fetched_at = _oldest(found for found in saved.values() if found)
        assert fetched_at is not None and searches, "snapshot() requires has_cache()"
        viewer = searches[0][1].viewer
        pulls = [(role, [pr for pr in result.pull_requests if pr.id not in self._merged]) for role, result in searches]
        return Snapshot(viewer=viewer, items=tuple(triage_all(pulls, viewer, teams)), history=history, fetched_at=fetched_at, searched=frozenset(role for role, _ in searches), teams=teams)

    def saved(self, download: Download) -> Saved | None:
        """What one of `others` last brought; None until it succeeds with its current queries, and for one not among them."""
        return self._last(download.name) if self._others.get(download.name) == download else None

    def saved_pulls(self, repo: str) -> list[SavedItem]:
        """The pull requests of that repository that the page's searches saved."""
        nodes = [node for name, _, _ in _SEARCHES for node in self._cached_nodes(name).values()]
        return [SavedItem(ReferenceKind.PULL, node["number"], node) for node in nodes if node["repository"]["nameWithOwner"].lower() == repo.lower()]

    def read_at(self) -> float:
        """When GitHub last gave one of what notifications are about, in seconds since 1970; 0 before it did."""
        with self._database.transaction() as db:
            usable = self._usable(db)
        told = (*_PAGE, *(name for name, other in self._others.items() if other.notifies))
        return max((usable[name] for name in told if name in usable), default=0.0)

    def has_cache(self) -> bool:
        """Whether the page can be shown: one of its searches succeeded once, and none is outdated.
        The statistics may still be missing (Snapshot.history)."""
        with self._database.transaction() as db:
            return self._ready(db, _PAGE)

    def _ready(self, db: sqlite3.Connection, names: Set[str]) -> bool:
        """Whether one of the downloads succeeded once, and none is outdated."""
        return bool(names & self._usable(db).keys()) and not names & self._outdated(db)

    def _usable(self, db: sqlite3.Connection) -> dict[str, float]:
        """When each download last succeeded, but for the outdated ones."""
        outdated = self._outdated(db)
        return {name: fetched_at for name, fetched_at in db.execute("SELECT name, fetched_at FROM downloads") if name in self._downloads and name not in outdated}

    def _outdated(self, db: sqlite3.Connection) -> set[str]:
        """Those last fetched with another version of their queries."""
        return {name for name, digest in db.execute("SELECT name, digest FROM downloads") if name in self._downloads and self._digest(name) not in ("", digest)}

    def _digest(self, name: str) -> str:
        """Of the queries it is fetched with; empty for one fetched without a query, or when they are missing."""
        return self.gh.digest(*self._downloads[name].queries)

    def _last(self, name: str) -> Saved | None:
        with self._database.transaction() as db:
            return self._read(db, name)

    def _read(self, db: sqlite3.Connection, name: str) -> Saved | None:
        """What it last brought, if that can be used."""
        fetched_at = self._usable(db).get(name)
        if fetched_at is None:
            return None
        (content,) = db.execute("SELECT content FROM downloads WHERE name = ?", (name,)).fetchone()
        rows = tuple(row for (row,) in db.execute("SELECT content FROM nodes WHERE download = ? ORDER BY rowid", (name,)))
        return Saved(content, datetime.fromtimestamp(int(fetched_at), UTC), rows)

    def _age_seconds(self) -> float:
        with self._database.transaction() as db:
            usable = self._usable(db)
        return time.time() - min(usable.values()) if usable.keys() == self._downloads.keys() else float("inf")

    def _fetch(self, fetch: _Fetch) -> _Failures:
        """Runs every download at once and saves those that succeed: the page's searches as soon as they are all
        done, then sets fetch.page_saved, then the statistics' downloads, then the one for the goals: the others say in
        which repositories you review, and last the others. Returns what failed.

        Last, it reads again the pull requests GitHub was still working out the mergeability of."""
        # Others' pull requests you only took part in, and the statistics' history: the widest period; the page narrows it.
        since = (datetime.now(UTC) - timedelta(days=FollowWindow.widest())).date().isoformat()
        downloads = [
            _Task(name, partial(self._pulls, name, f"{_SEARCH} {qualifiers}" + (f" updated:>={since}" if role is Role.PARTICIPANT else "")), _parse_pulls)
            for name, qualifiers, role in _SEARCHES
        ]
        downloads += [
            *(_Task(name, partial(self._history, name, f"{search} updated:>={since}"), _parse_opened) for name, search in (_REVIEWED, _AUTHORED_HISTORY)),
            _Task(_TEAMS, self._teams, lambda fetched: parse_teams(fetched.content)),
        ]
        full = set(self._others) if fetch.is_full else self._left
        others = [_Task(name, partial(other.fetch, self.gh, self.followed, self._last(name), name in full), other.parse) for name, other in self._others.items()]
        page = len(_SEARCHES)
        with ThreadPoolExecutor(max_workers=len(downloads) + len(others)) as pool:
            futures = [pool.submit(d.run) for d in downloads]
            other_futures = [pool.submit(other.run) for other in others]
            failures = self._save(downloads[:page], futures[:page])
            fetch.page_saved.set()
            if self.has_cache() and not any(failure.unreached for failure in failures):  # It would ask GitHub in vain.
                self.on_page_saved()
            failures += self._save(downloads[page:], futures[page:])
            if reviewed := self._last(_REVIEWED[0]):
                opened = _Task(_OPENED, partial(self._opened, reviewed), _parse_opened)
                failures += self._save([opened], [pool.submit(opened.run)])
            failures += self._save(others, other_futures)
            self._left = {other.name for other, future in zip(others, other_futures, strict=True) if other.name in full and future.exception()}
        self._reread_unknown_mergeability()
        unreached = next((failure.unreached for failure in failures if failure.unreached), None)
        errors = [failure.said for failure in failures if not failure.unreached]
        if not errors:
            return _Failures(unreached)
        message = " ".join(e if e.endswith(".") else e + "." for e in errors)
        return _Failures(unreached, message + (_SSO_HINT if "SAML" in message or "single sign-on" in message.lower() else ""))

    def _save(self, downloads: list[_Task], futures: list[Future[Fetched]]) -> list[_Failure]:
        """Waits for the downloads and saves those that succeed, with their queries' digest. Returns what failed."""
        digests = [self._digest(download.name) for download in downloads]
        results: list[Fetched | None] = []
        failures: list[_Failure] = []
        for download, future in zip(downloads, futures, strict=True):
            label = self._downloads[download.name].label
            try:
                fetched = future.result()
            except FetchError as error:
                results.append(None)
                failures.append(_Failure(f"Could not fetch {label}: {error}", str(error) if error.is_unreached else None))
            else:
                results.append(fetched)
                if fetched.problem:  # GitHub was reached, whatever the problem says.
                    failures.append(_Failure(f"Could not fetch all {label}: {fetched.problem}"))
        names = [download.name for download in downloads]
        with self._database.transaction() as db:
            before = self._listed(db, names)
            outdated = self._outdated(db)
            for download, digest, result in zip(downloads, digests, results, strict=True):
                if result is not None or download.name in outdated:  # Can't be read anymore: better shown as missing, with the error.
                    db.execute("DELETE FROM downloads WHERE name = ?", (download.name,))
                    if result is None or result.gone is None or download.name in outdated:
                        db.execute("DELETE FROM nodes WHERE download = ?", (download.name,))
                if result is not None:
                    db.execute("INSERT INTO downloads (name, digest, fetched_at, content) VALUES (?, ?, ?, ?)", (download.name, digest, time.time(), result.content))
                    for id in result.gone or ():
                        _put_node(db, download.name, id, None)
                    for node in result.nodes:
                        _put_node(db, download.name, node["id"], node)
            if fetch := self._running:
                self._put(db, {pr_id: reread.node for pr_id, reread in fetch.reread.items()}, fetch.reviewed)
                for id, amended in fetch.amended.items():
                    self._amend(db, id, amended.change)
            if self._listed(db, names) != before:
                self._mark_rows_changed()  # Before others can read it.
        return failures

    def _pulls(self, name: str, search: str) -> Fetched:
        """Finds the pull requests, then reads them by id, for parse_search. GitHub charges a search for all
        it could return for each of its results, found or not; reading by id is charged only for those found.
        One that is found but can't be read is kept as last fetched. So is one that an incomplete search didn't find:
        it may be among those GitHub refused, which it doesn't name."""
        pages, problems = self._search("search.graphql", search)
        ids = [node["id"] for page in pages for node in page["search"]["nodes"] if node]  # Non-PR hits are empty.
        viewer = pages[0]["viewer"]["login"]
        if problems:
            ids += [pr_id for pr_id in self._cached_nodes(name) if pr_id not in ids]  # Read too: they may be closed.
        nodes, more_problems = self.read(ids, viewer)
        if len(nodes) < len(ids):  # One that another search found the last time is cached there.
            nodes = {pr_id: node for cached in (*(search[0] for search in _SEARCHES), name) for pr_id, node in self._cached_nodes(cached).items()} | nodes
        return Fetched(json.dumps({"viewer": viewer}).encode(), joined(problems + more_problems), [nodes[pr_id] for pr_id in ids if pr_id in nodes])

    def _history(self, name: str, search: str) -> Fetched:
        pages, problems = self._search("history.graphql", search)
        if problems:
            pages.append(_not_found(_histories(self._last(name)), pages))
        return Fetched(json.dumps(pages).encode(), joined(problems))

    def _opened(self, reviewed: Saved) -> Fetched:
        """The pull requests opened in the repositories you reviewed in, or are asked to, before this week and since a
        week before the goals' weeks, when some of those reviewed in them were opened: the same ones all week. One search
        per repository: GitHub finds at most 1,000 pull requests per search. What one that failed, or was incomplete,
        didn't find is kept as last fetched. Raises FetchError when all failed."""
        repos = {pr.repo for pr in parse_history(reviewed.content)}
        for name, _, role in _SEARCHES:
            if role is Role.REVIEWER:
                repos |= {node["repository"]["nameWithOwner"] for node in self._cached_nodes(name).values()}
        start, end = goal_weeks(datetime.now(UTC))
        opened = f"{start - timedelta(weeks=1, days=1)}..{end}"  # A day more on both sides: GitHub's days are in UTC.
        cached = _histories(self._last(_OPENED))
        pages: list[dict[str, Any]] = []
        problems: list[str] = []
        failed = 0
        for repo in sorted(repos):
            try:
                repo_pages, repo_problems = self._search("history.graphql", f"is:pr repo:{repo} created:{opened}")
            except FetchError as error:
                if error.is_unreached:
                    raise  # The others would fail too, and each can take a while.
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
        with self._database.transaction() as db:
            if self._put(db, self._latest(fetch, nodes, asked_at)):
                if in_fetch:
                    self._mark_rows_changed()
                else:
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
        nodes = [node for name, _, _ in _SEARCHES for node in self._cached_nodes(name).values() if among is None or node["id"] in among]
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
        with self._database.transaction() as db:
            if fetch:
                fetch.reviewed.add(pr_id)
            if self._put(db, self._latest(fetch, nodes, asked_at), {pr_id}):
                self.mark_changed()

    def _latest(self, fetch: _Fetch | None, nodes: dict[str, dict[str, Any]], asked_at: float) -> dict[str, dict[str, Any]]:
        """What was asked for last about those pull requests. It is kept for the end of `fetch`, the one that ran at
        `asked_at`, if any. Call it in a transaction."""
        if fetch is None:
            return nodes
        for pr_id, node in nodes.items():
            if pr_id not in fetch.reread or fetch.reread[pr_id].asked_at <= asked_at:
                fetch.reread[pr_id] = _Reread(node, asked_at)
        return {pr_id: fetch.reread[pr_id].node for pr_id in nodes}

    def _put(self, db: sqlite3.Connection, nodes: Mapping[str, dict[str, Any]], reviewed: Collection[str] = ()) -> bool:
        """Puts those in place of their cached copies, and those you just reviewed among the ones you take part in. The
        cache's age stays the same. Returns whether anything changed."""
        is_changed = False
        moved = {pr_id: nodes[pr_id] for pr_id in reviewed}
        usable = self._usable(db)
        for name, _, role in _SEARCHES:
            if name not in usable:
                continue
            found = {pr_id: nodes[pr_id] for (pr_id,) in db.execute("SELECT id FROM nodes WHERE download = ?", (name,)) if pr_id in nodes}
            gone: Collection[str] = ()
            if role is Role.AUTHOR:
                moved = {pr_id: node for pr_id, node in moved.items() if pr_id not in found}  # Your own stay there.
            elif role is Role.REVIEWER:
                gone = found.keys() & moved.keys()
            elif role is Role.PARTICIPANT:
                found |= moved
            for pr_id, node in found.items():
                is_changed |= _put_node(db, name, pr_id, None if pr_id in gone else node)
        return is_changed

    def ask(self) -> Asked:
        """Call it before asking GitHub for what goes to put_in_saved."""
        return Asked(self._running, time.monotonic())

    def put_in_saved(self, about: str, change: Amendment, asked: Asked) -> None:
        """Puts what was read again, about what has that id, in what `others` saved, as reread does for pull requests: each
        download's age stays, the list is marked as changed only if something did, and what was asked for last wins over what
        a fetch that runs brings."""
        with self._database.transaction() as db:
            if fetch := asked.fetch:
                if about not in fetch.amended or fetch.amended[about].asked_at <= asked.at:
                    fetch.amended[about] = _Amended(change, asked.at)
                change = fetch.amended[about].change
            if self._amend(db, about, change):
                self.mark_changed()

    def _amend(self, db: sqlite3.Connection, id: str, change: Amendment) -> bool:
        """Returns whether anything changed."""
        usable = self._usable(db)
        before: dict[Download, dict[str, Any] | None] = {}
        for name, other in self._others.items():
            if name in usable:
                row = db.execute("SELECT content FROM nodes WHERE download = ? AND id = ?", (name, id)).fetchone()
                before[other] = json.loads(row[0]) if row else None
        # All of them, whatever changed.
        return any([_put_node(db, other.name, id, node) for other, node in change(before).items()])

    def forget(self, merged: Iterable[PullRequest]) -> None:
        """Takes those that were merged off the list for good."""
        self._merged |= {pr.id for pr in merged}
        self.mark_changed()

    def _cached_nodes(self, name: str) -> dict[str, dict[str, Any]]:
        """A page's search's pull requests as last fetched, by id."""
        return {node["id"]: node for node in saved.nodes()} if (saved := self._last(name)) else {}

    def _viewer(self) -> str:
        """Requires has_cache()."""
        return next(str(json.loads(saved.content)["viewer"]) for name, _, _ in _SEARCHES if (saved := self._last(name)))

    def read(self, ids: Sequence[str], viewer: str) -> tuple[dict[str, dict[str, Any]], list[str]]:
        """The pull requests that could be read, by id, and why others couldn't. `viewer` is your login."""
        nodes: dict[str, dict[str, Any]] = {}
        problems: list[str] = []
        for batch in batched(ids, _BATCH):
            try:
                found, messages = self._read_batch(batch, viewer)
            except FetchError as error:
                if not (error.is_given_up and nodes):  # When it gives up on the first ones already, it may on all of them.
                    raise
                found, messages = {}, [str(error)]
            nodes |= found
            problems += messages
        left = [pr_id for pr_id, node in nodes.items() if may_be_left_behind(node, self._long_lived_branches)]
        for batch in batched(left, _BATCH):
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

    def _read_batch(self, ids: Sequence[str], viewer: str) -> tuple[dict[str, dict[str, Any]], list[str]]:
        """Like read, in one request, and in smaller ones for those that GitHub gives up on together. Raises FetchError when
        it gives up on all of them."""
        nodes: dict[str, dict[str, Any]] = {}
        problems: list[Problem] = []
        try:
            data, problems = self.gh.graphql("pulls.graphql", *(arg for pr_id in ids for arg in ("-f", f"ids[]={pr_id}")), "-f", f"viewer={viewer}")
            lacking = incomplete(problems, "nodes")
            nodes = {pr_id: node for index, (pr_id, node) in enumerate(zip(ids, data["nodes"], strict=True)) if node and index not in lacking}
            is_cut_short = any(problem.is_too_much for problem in problems)
        except FetchError as error:
            if not error.is_given_up or len(ids) <= _SMALLER_BATCH:
                raise
            is_cut_short = True
        left = [pr_id for pr_id in ids if pr_id not in nodes]
        if not is_cut_short or not left or len(ids) <= _SMALLER_BATCH:
            return nodes, [problem.message for problem in problems]
        messages: list[str] = []
        gave_up: FetchError | None = None
        for smaller in batched(left, _SMALLER_BATCH):
            try:
                found, more = self._read_batch(smaller, viewer)
            except FetchError as error:
                if not error.is_given_up:
                    raise
                gave_up, found, more = error, {}, [str(error)]
            nodes |= found
            messages += more
        if gave_up and not nodes:
            raise gave_up
        return nodes, messages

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


def _histories(saved: Saved | None) -> list[dict[str, Any]]:
    """A statistics' search's pull requests as last fetched."""
    return [node for page in json.loads(saved.content) for node in page["search"]["nodes"] if node] if saved else []


def _parse_pulls(fetched: Fetched) -> None:
    parse_search(json.loads(fetched.content)["viewer"], fetched.nodes)


def _parse_opened(fetched: Fetched) -> None:
    parse_history(fetched.content)


def _put_node(db: sqlite3.Connection, download: str, id: str, node: dict[str, Any] | None) -> bool:
    """In the place of the copy saved with that download, or else after the others. None takes it out. Returns whether
    anything changed."""
    row = db.execute("SELECT content FROM nodes WHERE download = ? AND id = ?", (download, id)).fetchone()
    if node == (json.loads(row[0]) if row else None):
        return False
    if node is None:
        db.execute("DELETE FROM nodes WHERE download = ? AND id = ?", (download, id))
    else:
        db.execute(
            "INSERT INTO nodes (download, id, content) VALUES (?, ?, ?) ON CONFLICT (download, id) DO UPDATE SET content = excluded.content",
            (download, id, json.dumps(node)),
        )
    return True


def _oldest(saved: Iterable[Saved]) -> datetime | None:
    """When the first of those was fetched; None without any."""
    return min((one.fetched_at for one in saved), default=None)
