"""Everything asked of GitHub, with `gh`: your pull requests, whose raw JSON is cached in build/ to spare its API, and
what you do to them there."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import threading
import time
import traceback
from collections.abc import Callable, Collection, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from http import HTTPStatus
from pathlib import Path
from typing import Any

from .drafts import Draft
from .git.command import shown_path
from .logs import end_of_step, failed_step
from .model import (
    Branch,
    Check,
    Job,
    Mergeable,
    MergeMethod,
    MergeOptions,
    MergeProgress,
    PullRequest,
    PullRequestDetails,
    PullRequestHistory,
    PullRequestState,
    RegisteredStack,
    Span,
    Verdict,
    ViewedState,
    WorkflowRun,
    parse_checks,
    parse_details,
    parse_history,
    parse_merge_options,
    parse_merge_request,
    parse_pull_request,
    parse_registered_stacks,
    parse_search,
    parse_teams,
)
from .stats import GOAL_WEEKS
from .triage import FollowWindow, Role, TriagedPR, triage, triage_all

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
_MERGE_READS = 180  # How many times the result of a merge is asked for, at most.
_RERUN_READS = 6  # How many times checks that are re-run are read, at most, until they show it.
_DETAILS_KEPT_SECONDS = 14 * 24 * 60 * 60


class FetchError(Exception):
    def __init__(self, message: str, output: bytes = b"", status: int | None = None) -> None:
        """`status` is the HTTP status of GitHub's refusal, which gh's own messages give; None when it wasn't reached."""
        super().__init__(message)
        self.output = output  # What gh printed all the same: GitHub can answer in part.
        self.status = int(match[1]) if status is None and (match := re.search(r"\bHTTP (\d{3})\b", message)) else status


# What reading an answer of another shape than expected raises, such as an error page instead of JSON.
_UNREADABLE = (ValueError, KeyError, TypeError, IndexError, AttributeError)


@dataclass(frozen=True)
class History:
    reviewed: tuple[PullRequestHistory, ...]  # Others' pull requests you reviewed.
    authored: tuple[PullRequestHistory, ...]  # Yours.
    opened: tuple[PullRequestHistory, ...]  # Everyone's, recently opened in the repositories you review.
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
class DetailedPR:
    """A pull request, with what its review page needs besides code."""

    item: TriagedPR
    details: PullRequestDetails


# The searches' cache files, and the names errors give them.
_NAMES = {
    "authored.json": "your pull requests",
    "review-requested.json": "your review requests",
    "involved.json": "pull requests you're involved in",
    _REVIEWED[0]: "your reviews (for the statistics)",
    _AUTHORED_HISTORY[0]: "your pull requests' reviews (for the statistics)",
    _OPENED: "the pull requests opened in the repositories you review (for the goals)",
    _TEAMS: "your teams",
}
_SSO_HINT = (
    " An organization requires single sign-on: run `gh auth refresh` and authorize it in the browser,"
    " or grant it under GitHub Settings > Applications > Authorized OAuth Apps > GitHub CLI. Then press Refresh."
)


@dataclass(frozen=True)
class _Fetched:
    content: bytes
    problem: str | None = None  # Why GitHub left some of it out, if it did.


@dataclass(frozen=True)
class _Download:
    path: Path
    fetch: Callable[[], _Fetched]
    parse: Callable[[bytes], object]  # How the file is read later: an answer it can't read isn't saved.
    query_digest: str | None  # Of the query it runs, saved next to its file; None for a download without a query.

    def run(self) -> _Fetched:
        try:
            fetched = self.fetch()
            self.parse(fetched.content)
        except _UNREADABLE as error:
            raise _unreadable(error) from error
        return fetched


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

    mergeability_wait_seconds = 3.0  # GitHub works out whether a pull request can be merged once asked, in a few seconds.
    rerun_wait_seconds = 1.0  # Checks can still show as failed for a moment after they are re-run.

    merge_wait_seconds = 1.0  # A merge takes a few seconds, and GitHub then takes another two to rebase what is left of a stack.

    def __init__(self, cache_dir: Path, queries_dir: Path, ttl_seconds: int, long_lived_branches: frozenset[str] = frozenset()) -> None:
        self._paths = tuple(cache_dir / name for name, _, _ in _SEARCHES)
        self._reviewed_path = cache_dir / _REVIEWED[0]
        self._authored_path = cache_dir / _AUTHORED_HISTORY[0]
        self._opened_path = cache_dir / _OPENED
        self._teams_path = cache_dir / _TEAMS
        self._search_query = queries_dir / "search.graphql"
        self._pulls_query = queries_dir / "pulls.graphql"
        self._history_query = queries_dir / "history.graphql"
        self._review_query = queries_dir / "review.graphql"
        self._viewed_query = queries_dir / "viewed.graphql"
        self._checks_query = queries_dir / "checks.graphql"
        self._merge_query = queries_dir / "merge.graphql"
        self._send_queries = queries_dir / "send.graphql"
        self._details_dir = cache_dir / "details"
        self._ttl = ttl_seconds
        self._long_lived_branches = long_lived_branches
        self._parse_search = partial(parse_search, long_lived_branches=long_lived_branches)
        self._files_lock = threading.Lock()  # Readers never see a half-written set of the page's or the statistics' files.
        self._merged: set[str] = set()  # The ids of those merged here: a fetch that started before still finds them open.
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
            self.on_fetched()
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
            results = [self._parse_search(path.read_bytes()) if self._usable(path) else None for path in self._paths]
            teams = parse_teams(self._teams_path.read_bytes()) if self._usable(self._teams_path) else frozenset()
            history = (
                History(
                    reviewed=parse_history(self._reviewed_path.read_bytes()) if self._usable(self._reviewed_path) else (),
                    authored=parse_history(self._authored_path.read_bytes()) if self._usable(self._authored_path) else (),
                    opened=parse_history(self._opened_path.read_bytes()) if self._usable(self._opened_path) else (),
                    teams=teams,
                )
                if self._ready(self._history_paths())
                else None
            )
            fetched_at = self.fetched_at()
        assert fetched_at is not None, "snapshot() requires has_cache()"
        viewer = next(result.viewer for result in results if result is not None)
        searches = [(role, [pr for pr in result.pull_requests if pr.id not in self._merged] if result else []) for (_, _, role), result in zip(_SEARCHES, results, strict=True)]
        searched = frozenset(role for (_, _, role), result in zip(_SEARCHES, results, strict=True) if result)
        return Snapshot(viewer=viewer, items=tuple(triage_all(searches, viewer, teams)), history=history, fetched_at=fetched_at, searched=searched, teams=teams)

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
        return (self._reviewed_path, self._authored_path, self._opened_path, self._teams_path)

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
        done, then sets page_saved, then the statistics' downloads, then the one for the goals: the others say in
        which repositories you review. Returns what failed, if anything.

        Last, it reads again the pull requests GitHub was still working out the mergeability of."""
        self._paths[0].parent.mkdir(parents=True, exist_ok=True)
        # Others' pull requests you only took part in, and the statistics' history: the widest period; the page narrows it.
        since = (datetime.now(UTC) - timedelta(days=FollowWindow.widest())).date().isoformat()
        pulls = _digest(self._pulls_query) if self._pulls_query.exists() else None
        history = _digest(self._history_query) if self._history_query.exists() else None
        downloads = [
            _Download(
                path,
                partial(self._pulls, path, f"{_SEARCH} {qualifiers}" + (f" updated:>={since}" if role is Role.PARTICIPANT else "")),
                self._parse_search,
                pulls,
            )
            for path, (_, qualifiers, role) in zip(self._paths, _SEARCHES, strict=True)
        ]
        downloads += [
            _Download(self._reviewed_path, partial(self._history, f"{_REVIEWED[1]} updated:>={since}"), parse_history, history),
            _Download(self._authored_path, partial(self._history, f"{_AUTHORED_HISTORY[1]} updated:>={since}"), parse_history, history),
            _Download(self._teams_path, self._teams, parse_teams, None),
        ]
        page = len(self._paths)
        with ThreadPoolExecutor(max_workers=len(downloads)) as pool:
            futures = [pool.submit(d.run) for d in downloads]
            errors = self._save(downloads[:page], futures[:page])
            page_saved.set()
            if self.has_cache():
                self.on_page_saved()
            errors += self._save(downloads[page:], futures[page:])
            if self._usable(self._reviewed_path):
                opened = _Download(self._opened_path, self._opened, parse_history, history)
                errors += self._save([opened], [pool.submit(opened.run)])
        self._reread_unknown_mergeability()
        if not errors:
            return None
        message = " ".join(e if e.endswith(".") else e + "." for e in errors)
        return message + (_SSO_HINT if "SAML" in message or "single sign-on" in message.lower() else "")

    def _save(self, downloads: list[_Download], futures: list[Future[_Fetched]]) -> list[str]:
        """Waits for the downloads and saves those that succeed, with their query's digest. Returns what failed."""
        results: list[_Fetched | None] = []
        errors: list[str] = []
        for download, future in zip(downloads, futures, strict=True):
            name = _NAMES[download.path.name]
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
            for download, result in zip(downloads, results, strict=True):
                if result is not None:
                    _write(download.path, result.content)
                    if download.query_digest is not None:
                        _digest_path(download.path).write_text(download.query_digest)
                elif self._outdated(download.path):
                    download.path.unlink()  # Can't be read anymore: better shown as missing, with the error.
        return errors

    def _pulls(self, path: Path, search: str) -> _Fetched:
        """Finds the pull requests, then reads them by id, as JSON for parse_search. GitHub charges a search for all
        it could return for each of its results, found or not; reading by id is charged only for those found.
        One that is found but can't be read is kept as last fetched."""
        pages, problems = self._search(self._search_query, search)
        ids = [node["id"] for page in pages for node in page["search"]["nodes"] if node]  # Non-PR hits are empty.
        nodes, more_problems = self._read(ids)
        if len(nodes) < len(ids):
            nodes = self._cached_nodes(path) | nodes
        content = {"viewer": pages[0]["viewer"]["login"], "pullRequests": [nodes[pr_id] for pr_id in ids if pr_id in nodes]}
        return _Fetched(json.dumps(content).encode(), _joined(problems + more_problems))

    def _history(self, search: str) -> _Fetched:
        pages, problems = self._search(self._history_query, search)
        return _Fetched(json.dumps(pages).encode(), _joined(problems))

    def _opened(self) -> _Fetched:
        """The pull requests opened in the repositories you reviewed in, or are asked to, since the first of the goals'
        weeks. One search per repository: GitHub finds at most 1,000 pull requests per search."""
        repos = {pr.repo for pr in parse_history(self._reviewed_path.read_bytes())}
        for path, (_, _, role) in zip(self._paths, _SEARCHES, strict=True):
            if role is Role.REVIEWER:
                repos |= {node["repository"]["nameWithOwner"] for node in self._cached_nodes(path).values()}
        since = (datetime.now(UTC) - timedelta(weeks=GOAL_WEEKS + 1)).date().isoformat()  # This week began up to a week ago.
        pages: list[dict[str, Any]] = []
        problems: list[str] = []
        for repo in sorted(repos):
            repo_pages, repo_problems = self._search(self._history_query, f"is:pr repo:{repo} created:>={since}")
            pages += repo_pages
            problems += repo_problems
        return _Fetched(json.dumps(pages).encode(), _joined(problems))

    def _teams(self) -> _Fetched:
        return _Fetched(self._download(("gh", "api", "user/teams", "--paginate", "--slurp")))

    def reread(self, ids: Sequence[str]) -> None:
        """Reads those pull requests again and puts them in place of their cached copies. The cache's age stays that
        of its last fetch. Raises FetchError, also when only some could be read."""
        try:
            nodes, problems = self._read(ids)
            for node in nodes.values():
                parse_pull_request(node)
        except _UNREADABLE as error:
            raise _unreadable(error) from error
        with self._files_lock:
            for path in self._paths:
                if not self._usable(path):
                    continue
                data = json.loads(path.read_bytes())
                if any(node["id"] in nodes for node in data["pullRequests"]):
                    data["pullRequests"] = [nodes.get(node["id"], node) for node in data["pullRequests"]]
                    _write(path, json.dumps(data).encode(), modified_at=path.stat().st_mtime)
        if not nodes.keys() >= set(ids):
            raise FetchError(_joined(problems) or "it left some of them out")

    def read_details(self, repo: str, number: int) -> DetailedPR:
        """Reads one pull request for its review page, on the list or not, open or not. Raises FetchError."""
        owner, name = repo.split("/")
        data, _ = self._graphql(self._review_query, "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={number}")
        try:
            node = data["repository"]["pullRequest"]
            content: dict[str, Any] = {"queries": self._details_digest(), "details": node, "unlisted": None}
            if self.snapshot().find(_url(repo, number)) is None:
                nodes, problems = self._read([node["id"]])
                if not nodes:
                    raise FetchError(_joined(problems) or "GitHub did not say anything about it")
                content["unlisted"] = nodes[node["id"]]
            detailed = self._detailed(repo, number, content)
        except _UNREADABLE as error:
            raise _unreadable(error) from error
        path = self._details_path(repo, number)
        with self._files_lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            _write(path, json.dumps(content).encode())
        return detailed

    def cached_details(self, repo: str, number: int) -> DetailedPR | None:
        """The pull request as last read by read_details, if it was."""
        try:
            content = json.loads(self._details_path(repo, number).read_bytes())
            return self._detailed(repo, number, content) if content["queries"] == self._details_digest() else None
        except (OSError, *_UNREADABLE):
            return None

    def prune_details(self, urls: Collection[str], now: float) -> None:
        """Forgets the pull requests read by read_details over two weeks ago, but for those at `urls`."""
        for path in self._details_dir.glob("*/*/*.json"):
            repo, number = path.parent.relative_to(self._details_dir), path.stem
            if now - path.stat().st_mtime > _DETAILS_KEPT_SECONDS and _url(str(repo), int(number)) not in urls:
                path.unlink()

    def _detailed(self, repo: str, number: int, content: dict[str, Any]) -> DetailedPR:
        details = parse_details(content["details"])
        snapshot = self.snapshot()
        item = snapshot.find(_url(repo, number))
        if item is None:
            pr = parse_pull_request(content["unlisted"], self._long_lived_branches)
            item = triage(pr, Role.AUTHOR if pr.author_login == snapshot.viewer else Role.PARTICIPANT, snapshot.viewer)
        return DetailedPR(item, details)

    def _details_path(self, repo: str, number: int) -> Path:
        return self._details_dir / repo / f"{number}.json"

    def _details_digest(self) -> str:
        return "".join(_digest(query) for query in (self._review_query, self._pulls_query) if query.exists())

    def ask_to_review_again(self, pr: PullRequest, logins: Sequence[str]) -> None:
        """Asks those reviewers for another review of the pull request, on GitHub. Raises FetchError."""
        reviewers = (arg for login in logins for arg in ("-f", f"reviewers[]={login}"))
        self._download(("gh", "api", "--method", "POST", f"repos/{pr.repo}/pulls/{pr.number}/requested_reviewers", *reviewers))
        try:
            self.reread([pr.id])
        except FetchError:
            pass  # They were asked all the same: the next fetch shows it.

    def send_review(self, repo: str, number: int, pr_id: str, verdict: Verdict, summary: str, commit: str, comments: Sequence[Draft]) -> None:
        """Reviews that commit of the pull request, on GitHub, with those comments. Raises FetchError when nothing was sent."""
        on_files = [draft for draft in comments if draft.span is None]
        on_lines = [(draft, draft.span) for draft in comments if draft.span]
        if on_files:
            self._send_in_steps(pr_id, verdict, summary, commit, on_files, on_lines)
        else:
            lines = [
                {"path": draft.path, "body": draft.body, "side": span.end.side.value, "line": span.end.line}
                | ({"start_side": span.start.side.value, "start_line": span.start.line} if span.start != span.end else {})
                for draft, span in on_lines
            ]
            review = {"commit_id": commit, "event": verdict.value, "body": summary, "comments": lines}
            self._post((f"repos/{repo}/pulls/{number}/reviews",), review)
        try:
            self._took_part(pr_id)
            self.read_details(repo, number)
        except FetchError:
            pass  # It was sent all the same: the next fetch shows it.

    def _send_in_steps(self, pr_id: str, verdict: Verdict, summary: str, commit: str, on_files: Sequence[Draft], on_lines: Sequence[tuple[Draft, Span]]) -> None:
        """Through a pending review, which only you see until it is submitted. It is deleted if a step fails."""
        threads = [
            {"path": draft.path, "body": draft.body, "side": span.end.side.value, "line": span.end.line}
            | ({"startSide": span.start.side.value, "startLine": span.start.line} if span.start != span.end else {})
            for draft, span in on_lines
        ]
        review = self._mutate("Start", pull=pr_id, commit=commit, threads=threads)["addPullRequestReview"]["pullRequestReview"]["id"]
        try:
            for draft in on_files:
                added = self._mutate("CommentOnFile", review=review, path=draft.path, body=draft.body)["addPullRequestReviewThread"]
                if added["thread"] is None:
                    raise FetchError(f"It didn't take the comment on {shown_path(draft.path)}.")
            self._mutate("Submit", review=review, event=verdict.value, body=summary)
        except FetchError as error:
            try:
                self._mutate("Discard", review=review)
            except FetchError as also:
                raise FetchError(f"{error} The review it started is still pending there, as it couldn't be deleted: {also}") from error
            raise

    def _mutate(self, operation: str, **variables: Any) -> dict[str, Any]:
        """Runs one of the operations of queries/send.graphql. Raises FetchError."""
        answer: dict[str, Any] = json.loads(self._post(("graphql",), {"query": self._send_queries.read_text(), "operationName": operation, "variables": variables}))["data"]
        return answer

    def _post(self, address: tuple[str, ...], body: dict[str, Any], method: str = "POST") -> bytes:
        """Raises FetchError, with GitHub's reason."""
        try:
            return self._download(("gh", "api", "--method", method, *address, "--input", "-"), json.dumps(body).encode())
        except FetchError as error:
            raise FetchError(_refusal(error), error.output, error.status) from error

    def reply(self, repo: str, number: int, pr_id: str, comment: int, body: str) -> None:
        """Answers in the thread that comment started. Raises FetchError when GitHub refuses."""
        self._post((f"repos/{repo}/pulls/{number}/comments/{comment}/replies",), {"body": body})
        self._reread_after_change(pr_id)

    def comment(self, repo: str, number: int, pr_id: str, body: str) -> None:
        """Adds a general comment. Raises FetchError when GitHub refuses."""
        self._post((f"repos/{repo}/issues/{number}/comments",), {"body": body})
        self._reread_after_change(pr_id)

    def resolve(self, pr_id: str, thread: str, is_resolved: bool) -> None:
        """Marks a thread as resolved or not. Raises FetchError when GitHub refuses."""
        self._mutate("Resolve" if is_resolved else "Unresolve", thread=thread)
        self._reread_after_change(pr_id)

    def viewed(self, repo: str, number: int) -> dict[str, ViewedState]:
        """Whether you marked each file of the pull request as viewed, by path. Asks GitHub each time. Raises FetchError."""
        owner, name = repo.split("/")
        states: dict[str, ViewedState] = {}
        after: tuple[str, ...] = ()
        while True:
            data, _ = self._graphql(self._viewed_query, "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={number}", *after)
            try:
                files = data["repository"]["pullRequest"]["files"]
                states |= {node["path"]: ViewedState(node["viewerViewedState"]) for node in files["nodes"]}
                if not files["pageInfo"]["hasNextPage"]:
                    return states
                after = ("-f", f"after={files['pageInfo']['endCursor']}")
            except _UNREADABLE as error:
                raise _unreadable(error) from error

    def mark_viewed(self, pr_id: str, path: str, is_viewed: bool) -> None:
        """Raises FetchError when GitHub refuses."""
        self._mutate("MarkViewed" if is_viewed else "UnmarkViewed", pull=pr_id, path=path)

    def checks(self, pr_id: str) -> tuple[Check, ...]:
        """Every check of the pull request's latest commit. Asks GitHub each time. Raises FetchError."""
        checks: list[Check] = []
        after: tuple[str, ...] = ()
        while True:
            data, _ = self._graphql(self._checks_query, "-f", f"id={pr_id}", *after)
            try:
                checks += parse_checks(data["node"])
                rollup = data["node"]["commits"]["nodes"][0]["commit"]["statusCheckRollup"]
                if rollup is None or not rollup["contexts"]["pageInfo"]["hasNextPage"]:
                    return tuple(checks)
                after = ("-f", f"after={rollup['contexts']['pageInfo']['endCursor']}")
            except _UNREADABLE as error:
                raise _unreadable(error) from error

    def why_it_failed(self, repo: str, job_id: int) -> str:
        """The end of the log of a GitHub Actions job's failed step. Raises FetchError, which says why there is none."""
        no_step = FetchError("None of its steps failed, so no log says why it did.")
        try:
            job = json.loads(self._download(("gh", "api", f"repos/{repo}/actions/jobs/{job_id}")))
            step, has_steps = failed_step(job), bool(job["steps"])
        except FetchError as error:
            raise FetchError(f"GitHub doesn’t let you read this check: {_refusal(error)}" if error.status else str(error)) from error
        except _UNREADABLE as error:
            raise _unreadable(error) from error
        if step is None and has_steps:
            raise no_step
        try:
            log = self._download(("gh", "api", "--allow-escape-sequences", f"repos/{repo}/actions/jobs/{job_id}/logs"))
        except FetchError as error:
            if error.status is None:
                raise _not_downloaded(error) from error
            if error.status == HTTPStatus.GONE:  # GitHub forgets its steps too.
                raise FetchError("GitHub deleted this log: it only keeps them for some time.") from error
            raise no_step if step is None else FetchError(f"GitHub doesn’t let you read this log: {_refusal(error)}") from error
        if step is None:
            raise no_step
        return end_of_step(log, step)

    def rerun_failed_jobs(self, repo: str, run: WorkflowRun) -> None:
        """Raises FetchError when GitHub refuses."""
        self._post((f"repos/{repo}/actions/runs/{run.id}/rerun-failed-jobs",), {})

    def reread_after_rerun(self, pr_id: str, failed: Collection[Job]) -> None:
        """Reads the pull request again once GitHub shows new jobs in place of those that failed, or after a few seconds:
        it shows none at first. When that fails, the next fetch does it."""
        old, waited_for = {job.id for job in failed}, {(job.run.id, job.name) for job in failed}
        try:
            for _ in range(_RERUN_READS):
                if waited_for <= {(check.job.run.id, check.job.name) for check in self.checks(pr_id) if check.job and check.job.id not in old}:
                    break
                time.sleep(self.rerun_wait_seconds)
            self.reread([pr_id])
        except FetchError:
            pass

    def reread_settled(self, ids: Sequence[str]) -> None:
        """Like reread, but gives GitHub time to work out whether they can be merged. Raises FetchError."""
        self.reread(ids)
        self._reread_unknown_mergeability(ids)

    def merge_options(self, pr: PullRequest) -> MergeOptions:
        """Asks GitHub each time. Raises FetchError."""
        data, _ = self._graphql(self._merge_query, "-f", f"id={pr.id}", "-f", f"branch={pr.head_ref}")
        try:
            return parse_merge_options(data["node"], pr.head_ref, self._long_lived_branches)
        except _UNREADABLE as error:
            raise _unreadable(error) from error

    def registered_stack(self, repo: str, number: int) -> RegisteredStack | None:
        """The stack that GitHub knows with that pull request. Raises FetchError."""
        try:
            return parse_registered_stacks(self._download(("gh", "api", f"repos/{repo}/stacks?pull_request={number}")))
        except FetchError as error:
            if error.status == HTTPStatus.NOT_FOUND:
                return None
            raise
        except _UNREADABLE as error:
            raise _unreadable(error) from error

    def register_stack(self, repo: str, pulls: Sequence[int]) -> int:
        """Makes a stack of those pull requests, bottom first, which others see too. It takes two at least, and changes
        nothing else. Returns its number. Raises FetchError when GitHub refuses."""
        try:
            return int(json.loads(self._post((f"repos/{repo}/stacks",), {"pull_requests": pulls}))["number"])
        except _UNREADABLE as error:
            raise _unreadable(error) from error

    def add_to_stack(self, repo: str, stack: int, pulls: Sequence[int]) -> None:
        """On top of it. Raises FetchError when GitHub refuses."""
        self._post((f"repos/{repo}/stacks/{stack}/add",), {"pull_requests": pulls})

    def unstack(self, repo: str, stack: int) -> None:
        """Makes GitHub forget that stack. Its pull requests stay as they are. Raises FetchError when GitHub refuses."""
        self._post((f"repos/{repo}/stacks/{stack}/unstack",), {})

    def merge(self, repo: str, number: int, head: str, method: MergeMethod) -> bool:
        """Merges the pull request, with those under it in its registered stack, if `head` is still its latest commit.
        Whether it is known to be done: False when GitHub didn't say after a while, or its answer was lost. Raises
        FetchError when GitHub refuses: nothing is merged then."""
        address = f"repos/{repo}/pulls/{number}/merge-async"  # The usual way refuses those that are in a stack, even alone.
        try:
            answer = self._post((address,), {"sha": head, "merge_method": method.value.lower(), "merge_action": "direct_merge"}, "PUT")
        except FetchError as error:
            if error.status is None or error.status >= HTTPStatus.INTERNAL_SERVER_ERROR:
                return False
            if error.status != HTTPStatus.CONFLICT:
                raise
            answer = error.output  # It is being merged already.
        try:
            request = parse_merge_request(answer)
        except _UNREADABLE:
            return False
        id = request.id
        for _ in range(_MERGE_READS):
            if request.progress is MergeProgress.MERGED:
                return True
            if request.progress is MergeProgress.FAILED or id is None:
                raise FetchError(request.message)
            time.sleep(self.merge_wait_seconds)
            try:
                request = parse_merge_request(self._download(("gh", "api", f"{address}/{id}")))
            except (FetchError, *_UNREADABLE):
                pass  # It goes on all the same.
        return False

    def show_merged(self, merged: Sequence[PullRequest], left: Sequence[PullRequest]) -> None:
        """Takes the merged ones off the list, and reads again those that were stacked on them. When that fails, the next
        fetch does it."""
        self._merged |= {pr.id for pr in merged}
        try:
            self.reread_settled([pr.id for pr in (*merged, *left)])
        except FetchError:
            pass

    def delete_branch(self, branch: Branch, head: str) -> None:
        """Only if `head` is still its latest commit. Raises FetchError when GitHub refuses."""
        self._mutate("DeleteBranch", repository=branch.repository_id, branch=f"refs/heads/{branch.name}", head=head)

    def _reread_after_change(self, pr_id: str) -> None:
        """For its row on the list. When that fails, the next fetch does it."""
        try:
            self.reread([pr_id])
        except FetchError:
            pass

    def _took_part(self, pr_id: str) -> None:
        """Reads a pull request you just reviewed again, and moves it from those that ask for your review to those you
        take part in, as GitHub does. Raises FetchError."""
        nodes, _ = self._read([pr_id])
        with self._files_lock:
            for path, (_, _, role) in zip(self._paths, _SEARCHES, strict=True):
                if not self._usable(path):
                    continue
                data = json.loads(path.read_bytes())
                found = {node["id"]: node for node in data["pullRequests"]}
                if role is Role.AUTHOR and pr_id in found:
                    found |= nodes
                    nodes = {}  # Your own stays there.
                elif role is Role.REVIEWER:
                    found.pop(pr_id, None)
                elif role is Role.PARTICIPANT:
                    found |= nodes
                data["pullRequests"] = list(found.values())
                _write(path, json.dumps(data).encode(), modified_at=path.stat().st_mtime)

    def _reread_unknown_mergeability(self, among: Collection[str] | None = None) -> None:
        """GitHub starts working out whether a pull request can be merged when asked, and answers UNKNOWN meanwhile.
        `among` is the ids of those that matter; None for all."""
        nodes = [node for path in self._paths for node in self._cached_nodes(path).values() if among is None or node["id"] in among]
        open_nodes = [n for n in nodes if n["state"] == PullRequestState.OPEN and not n["mergeQueueEntry"]]  # Queued ones stay UNKNOWN.
        ids = {n["id"] for n in open_nodes if n["mergeable"] == Mergeable.UNKNOWN}
        if not ids:
            return
        time.sleep(self.mergeability_wait_seconds)
        try:
            self.reread(sorted(ids))
        except FetchError:
            pass  # Their merge status says it isn't known yet; the next fetch asks again.

    def _cached_nodes(self, path: Path) -> dict[str, dict[str, Any]]:
        """A page's search's pull requests as last fetched, by id."""
        return {node["id"]: node for node in json.loads(path.read_bytes())["pullRequests"]} if self._usable(path) else {}

    def _read(self, ids: Sequence[str]) -> tuple[dict[str, dict[str, Any]], list[str]]:
        """The pull requests that could be read, by id, and why others couldn't."""
        nodes: dict[str, dict[str, Any]] = {}
        problems: list[str] = []
        for start in range(0, len(ids), _BATCH):
            batch = ids[start : start + _BATCH]
            data, batch_problems = self._graphql(self._pulls_query, *(arg for pr_id in batch for arg in ("-f", f"ids[]={pr_id}")))
            nodes |= {pr_id: node for pr_id, node in zip(batch, data["nodes"], strict=True) if node}
            problems += batch_problems
        return nodes, problems

    def _search(self, query: Path, search: str) -> tuple[list[dict[str, Any]], list[str]]:
        """Every page of the search's results, and why some are missing."""
        pages: list[dict[str, Any]] = []
        problems: list[str] = []
        cursor: tuple[str, ...] = ()
        while True:
            data, page_problems = self._graphql(query, "-f", f"q={search}", *cursor)
            pages.append(data)
            problems += page_problems
            page_info = data["search"]["pageInfo"]
            if not page_info["hasNextPage"]:
                return pages, problems
            cursor = ("-f", f"endCursor={page_info['endCursor']}")

    def _graphql(self, query: Path, *variables: str) -> tuple[dict[str, Any], list[str]]:
        """The query's data, and GitHub's errors about what it left out: one organization requiring single sign-on
        doesn't hide the others' pull requests. Raises FetchError when there is nothing to use."""
        try:
            output = self._download(("gh", "api", "graphql", "-F", f"query=@{query}", *variables))
        except FetchError as error:
            try:
                answer = json.loads(error.output)
                data, problems = answer["data"], [str(e["message"]) for e in answer["errors"]]
            except _UNREADABLE:
                raise error from None
            if not data or None in data.values():
                raise
            return data, problems
        data = json.loads(output)["data"]
        return data, []

    @staticmethod
    def _download(command: tuple[str, ...], stdin: bytes | None = None) -> bytes:
        try:
            result = subprocess.run(command, capture_output=True, input=stdin, timeout=120)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise FetchError(f"Could not run gh: {error}") from error
        if result.returncode != 0:
            message = result.stderr.decode(errors="replace").strip() or f"gh exited with {result.returncode}"
            raise FetchError(message, result.stdout)
        return result.stdout


def _refusal(error: FetchError) -> str:
    """Why GitHub refused what was sent, which gh only says in part."""
    try:
        answer = json.loads(error.output)
        reasons = [reason if isinstance(reason, str) else str(reason["message"]) for reason in answer.get("errors", ())]
        return ". ".join(reasons) or str(answer.get("message") or answer["details"]["message"])
    except _UNREADABLE:
        return str(error)


def _not_downloaded(error: FetchError) -> FetchError:
    """GitHub sends logs from another address, which gh gives with a key to the log: only its host is shown."""
    if "unknown flag" in str(error):
        return FetchError("Reading why a check failed takes gh 2.97 or later: update it, then try again.")
    match = re.match(r'\w+ "https://([\w.-]+)[^"]*": (.*)', str(error), re.DOTALL)
    host, reason = (match[1], match[2]) if match else ("*.blob.core.windows.net", str(error))
    return FetchError(
        f"The log couldn’t be downloaded from {host}: {reason.rstrip('.')}. A firewall such as Little Snitch can block that address while the rest of GitHub works: "
        "allow *.blob.core.windows.net."
    )


def _unreadable(error: Exception) -> FetchError:
    return FetchError(f"GitHub's answer could not be read ({type(error).__name__}: {error})")


def _url(repo: str, number: int) -> str:
    return f"https://github.com/{repo}/pull/{number}"


def _joined(problems: list[str]) -> str | None:
    """Each problem once, and only the first few: a whole batch can fail for the same reason."""
    return "; ".join(list(dict.fromkeys(problems))[:3]) or None


def _write(path: Path, content: bytes, modified_at: float | None = None) -> None:
    """Replaces the file at once, so it's never seen half-written."""
    tmp = path.with_suffix(".json.tmp")
    tmp.write_bytes(content)
    if modified_at is not None:
        os.utime(tmp, (modified_at, modified_at))
    tmp.replace(path)


def _digest(query: Path) -> str:
    return hashlib.sha256(query.read_bytes()).hexdigest()


def _digest_path(path: Path) -> Path:
    """Where the digest of the query that fetched the file is saved: `authored.json` -> `authored.query.sha256`."""
    return path.with_suffix(".query.sha256")
