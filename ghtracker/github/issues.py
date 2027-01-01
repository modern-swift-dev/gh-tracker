"""The open issues of the repositories you follow, and those elsewhere that involve you, which a fetch brings, and
Store saves. Of the first, it only reads those that changed and what is related to them, but for a full read. One that
something is done to here is read again by itself, and put there.

GitHub's search stops at 1,000 results, so those of the repositories you follow are read repository by repository."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum
from functools import partial
from itertools import batched
from typing import Any

from ..followed import Choices, Followed
from ..issues import FetchedIssues, Issue, involves, parse_issue, triage_issues
from ..triage import FollowWindow
from .command import UNREADABLE, FetchError, Gh, Problem, incomplete, joined, unreadable
from .repositories import Repository, accessible, by_id
from .store import Amendment, Download, Fetched, Saved, Store

_PAGE = 100  # As queries/issues.graphql reads them.
_AT_ONCE = 4  # Repositories read at the same time.
_SEARCH = "is:open is:issue archived:false"
_SEARCHED_AT_ONCE = 50  # Repositories named in one search.
_EVERYTHING_AFTER = timedelta(days=1).total_seconds()  # How old the last full read may be.
_OVERLAP = timedelta(minutes=5)  # GitHub can be late to show what changed: it is asked again about that long before.


class _Operation(Enum):
    """Of queries/issues.graphql."""

    REPOSITORY = "Repository"
    INVOLVED = "Involved"
    COMMENTED = "Commented"
    ONE = "One"
    CHANGED = "Changed"
    CHANGED_PULLS = "ChangedPulls"
    BY_ID = "ById"


class _Direction(Enum):
    """Which issues a page starts with, by when they were opened."""

    OLDEST_FIRST = "ASC"
    NEWEST_FIRST = "DESC"


@dataclass(frozen=True)
class _Mark:
    """How far the issues of a repository were read, or its pull requests."""

    until: datetime  # What changed there by then was. One of the dates GitHub gave, so this computer's clock doesn't matter.
    is_settled: bool  # A later fetch found nothing else then: something can change in the same second, or show late.

    @classmethod
    def parse(cls, saved: dict[str, Any]) -> _Mark:
        return cls(datetime.fromisoformat(saved["until"]), saved["is_settled"])

    def content(self) -> dict[str, Any]:
        return {"until": self.until.isoformat(), "is_settled": self.is_settled}

    def is_behind(self, changed_at: datetime) -> bool:
        return changed_at > self.until or not self.is_settled

    def moved(self, dates: Iterable[datetime]) -> _Mark:
        """Once what changed at those was read too."""
        until = max((self.until, *dates))
        return _Mark(until, until == self.until)


@dataclass(frozen=True)
class _Reading:
    """What was read of a repository you follow."""

    issues: _Mark
    pulls: _Mark  # Those that changed can close issues of any repository.
    whole_at: float | None  # When the last full read of it started, in seconds since 1970. None when it has to be read whole.

    @classmethod
    def first(cls, repository: Repository) -> _Reading:
        """Taken as settled: looking twice at each repository you follow would cost much more than it finds."""
        return cls(_Mark(repository.changed_at, True), _Mark(repository.pull_changed_at, True), None)

    @classmethod
    def parse(cls, saved: dict[str, Any]) -> _Reading:
        return cls(_Mark.parse(saved["issues"]), _Mark.parse(saved["pulls"]), saved["whole_at"])

    def content(self) -> dict[str, Any]:
        return {"issues": self.issues.content(), "pulls": self.pulls.content(), "whole_at": self.whole_at}


@dataclass(frozen=True)
class Coverage:
    """What a download says of what GitHub refused it: what shows up once it doesn't may not be new."""

    read: frozenset[str] = frozenset()  # The repositories it has ever read issues of; followed ones without an open one too.
    unread: frozenset[str] = frozenset()  # Those you follow that it refused, and that were never read.
    unnamed: int = 0  # How much more it refused without saying of which repository.
    # What you had said of following each repository when it was fetched, by id; of one you follow, once it was read.
    said: Mapping[str, bool] = field(default_factory=dict)

    def content(self) -> dict[str, Any]:
        return {"read": sorted(self.read), "unread": sorted(self.unread), "unnamed": self.unnamed, "said": dict(self.said)}

    def hid(self, repo: str, now: Coverage) -> bool:
        """Whether an issue of that repository that is there `now`, and wasn't, may have been all along."""
        return repo in self.unread or now.unnamed < self.unnamed and repo not in self.read


def coverage(saved: Saved) -> Coverage:
    content = json.loads(saved.content)
    return Coverage(frozenset(content["read"]), frozenset(content["unread"]), content["unnamed"], content["said"])


@dataclass(frozen=True)
class IssueRead:
    """One issue, read again."""

    id: str
    is_open: bool
    state_reason: str | None  # Why it is in that state, as GitHub's REST API names it.
    node: dict[str, Any]  # As a fetch saves it.
    is_whole: bool  # GitHub left nothing of it out, as it does of what an organization wants single sign-on for.

    def is_followed(self, choices: Choices) -> bool:
        """Whether its repository is one you follow."""
        issue = parse_issue(self.node)
        return choices.follows(issue.repo_id, issue.permission)


def read_one(gh: Gh, repo: str, number: int) -> IssueRead:
    """Raises FetchError, also when GitHub gives no issue, or one that can't be read."""
    owner, name = repo.split("/")
    problems: list[Problem] = []
    try:
        data, problems = gh.graphql("issues.graphql", "-f", f"operationName={_Operation.ONE.value}", "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={number}")
        node = data["repository"]["issue"]
        if node is None:
            raise FetchError(joined([problem.message for problem in problems]) or "GitHub did not say anything about it")
        state, reason = node.pop("state"), node.pop("stateReason")
        parse_issue(node)
    except UNREADABLE as error:
        why = joined([problem.message for problem in problems])  # What GitHub left out is why, if it says.
        raise (FetchError(why) if why else unreadable(error)) from error
    return IssueRead(node["id"], state == "OPEN", reason.lower() if reason else None, node, not problems)


def putting(issue: IssueRead, choices: Choices, *, is_commented: bool, is_added: bool) -> Amendment:
    """Puts it in place of the saved copies of it, or takes them out once it is closed. When `is_added`, an open one that
    wasn't saved goes with those of the repositories you follow, or else with those elsewhere. `is_commented` when you
    commented on it here."""

    def put(saved: Mapping[Download, dict[str, Any] | None]) -> Mapping[Download, dict[str, Any] | None]:
        def now(before: dict[str, Any]) -> dict[str, Any]:
            says = "youCommented" in before or is_commented
            return issue.node | ({"youCommented": is_commented or before["youCommented"]} if says else {})

        if not issue.is_open:
            return dict.fromkeys(saved)
        where = YOUR_ISSUES if issue.is_followed(choices) else ISSUES_ELSEWHERE
        adds = is_added and not any(saved.values())
        return {download: now(before or {}) if before or adds and download == where else None for download, before in saved.items()}

    return put


def _parse(fetched: Fetched) -> None:
    for node in fetched.nodes:
        parse_issue(node)


def fetched_issues(store: Store, viewer: str) -> FetchedIssues:
    """Both downloads' issues as last saved, sorted for `viewer`. Of a repository you stopped following since they were
    fetched, only those that involve you are left."""
    yours, elsewhere = store.saved(YOUR_ISSUES), store.saved(ISSUES_ELSEWHERE)
    choices = store.followed.choices()
    followed: list[Issue] = []
    others: dict[str, Issue] = {}
    for issue in map(parse_issue, yours.nodes() if yours else ()):
        if choices.follows(issue.repo_id, issue.permission):
            followed.append(issue)
        elif involves(issue, viewer):
            others[issue.id] = issue
    others |= {issue.id: issue for issue in map(parse_issue, elsewhere.nodes() if elsewhere else ())}
    issues = triage_issues(followed, viewer, others.values(), meanings=choices.meanings)
    fetched_at = min((saved.fetched_at for saved in (yours, elsewhere) if saved), default=None)
    return FetchedIssues(tuple(issues), fetched_at, bool(yours and elsewhere))


def parse_repositories(content: bytes) -> tuple[str, ...]:
    """The repositories you follow, as the fetch of their issues saves them."""
    return tuple(json.loads(content)["repositories"])


def _fetch(gh: Gh, followed: Followed, before: Saved | None, is_full: bool) -> Fetched:
    """The open issues of the repositories you follow, and which those are: only the issues that changed, unless it
    `is_full`. What GitHub refuses, of one or of the list of yours, is kept as last fetched.
    Raises FetchError when the list can't be read at all, or none of the repositories."""
    started_at = time.time()
    saved = before.nodes() if before else []
    before_names = parse_repositories(before.content) if before else ()
    choices = followed.choices()
    listed, list_problems = accessible(gh)
    listed_ids = {repository.id for repository in listed}
    asked = by_id(gh, [id for id, choice in choices.by_id.items() if choice.is_followed and id not in listed_ids])
    seen = (*listed, *asked.found)
    name_of = {repository.id: repository.name for repository in seen}
    followed.rename(name_of)
    chosen = {id: name_of.get(id, choice.repo) for id, choice in choices.by_id.items()}  # The names of those you said something of.
    unfollowed = {chosen[id] for id, is_followed in choices.said().items() if not is_followed}
    repositories = [repository for repository in seen if repository.can_be_followed and choices.follows(repository.id, repository.permission)]
    refused = {chosen[id]: reasons for id, reasons in asked.refused.items()}  # Of those asked for by id.
    names = [repository.name for repository in repositories] + [name for name in refused if name in before_names]
    if list_problems and before:  # GitHub doesn't say which repositories it left out.
        known = {*name_of.values(), *unfollowed, *names}
        names += [name for name in dict.fromkeys((*before_names, *map(_repo, saved))) if name not in known]
    readings = _readings(before.content) if before else {}
    # Each issue says your permission on its repository: when that changes, which GitHub doesn't date, all are read again.
    permissions = {repository.name: repository.permission.value for repository in repositories}
    permitted = {_repo(node) for node in saved if node["repository"]["viewerPermission"] != permissions.get(_repo(node))}
    whole = [repository for repository in repositories if is_full or repository.name in permitted or _is_due(readings.get(repository.name), started_at)]
    changed = [repository for repository in repositories if repository not in whole and readings[repository.name].issues.is_behind(repository.changed_at)]
    is_everything = len(whole) == len(names)  # Whatever a pull request closes is read again too.
    with_pulls = [] if is_everything else [
        repository for repository in repositories if (reading := readings.get(repository.name)) and reading.pulls.is_behind(repository.pull_changed_at)
    ]
    with ThreadPoolExecutor(_AT_ONCE) as pool:
        issues = _FollowedIssues(gh, pool, saved, names)
        # Before any issue, so that one that is read says what they do to it.
        issues.read_pulls([(repository, readings[repository.name].pulls) for repository in with_pulls])
        issues.read_whole(whole)
        issues.read_changed([(repository, readings[repository.name].issues) for repository in changed])
        miscounted = [repository for repository in repositories if repository not in whole and issues.miscounts(repository)]
        issues.read_whole(miscounted)
        issues.read_related()
    issues.refused.update(refused)
    now_read = {name: reading for name in names if (reading := readings.get(name))}
    for repository in repositories:
        last = readings.get(repository.name) or _Reading.first(repository)
        whole_at = started_at if repository in whole else last.whole_at
        if repository.name in issues.refused and repository in (*whole, *miscounted):
            whole_at = None
        now_read[repository.name] = _Reading(
            issues.read_until(repository, last.issues, repository in whole),
            last.pulls.moved([repository.pull_changed_at]) if is_everything else issues.pulls_read_until(repository, last.pulls),
            whole_at,
        )
    previous = coverage(before) if before else Coverage()
    has_read = previous.read | {_repo(node) for node in saved} | {repository.name for repository in repositories if not repository.open_issues} | issues.answered
    has_read -= unfollowed  # Followed again, it is new to this download.
    messages = [f"{in_words(of)}: {reason}" for reason, of in issues.reasons().items()] + list_problems
    unread = (previous.unread | issues.refused.keys()) - has_read - unfollowed
    with_issues = {repository.name for repository in repositories if repository.open_issues}
    # With nothing read, it is saved again only to record one more unread repository.
    if with_issues and with_issues <= issues.failed and (before is None or unread <= previous.unread):
        raise FetchError(joined(messages) or "")
    said = {id: is_followed for id, is_followed in choices.said().items() if not is_followed or chosen[id] in has_read}
    content = {"repositories": names} | Coverage(has_read, unread, len(list_problems), said).content()
    content["readings"] = {name: reading.content() for name, reading in now_read.items()}
    return Fetched(json.dumps(content).encode(), joined(messages), issues.read_now(), issues.gone())


def _is_due(reading: _Reading | None, now: float) -> bool:
    """Whether that repository has to be read whole."""
    return reading is None or reading.whole_at is None or now - reading.whole_at > _EVERYTHING_AFTER


def _readings(content: bytes) -> dict[str, _Reading]:
    """Of each repository, by name."""
    return {name: _Reading.parse(saved) for name, saved in json.loads(content)["readings"].items()}


def _shown(content: bytes) -> object:
    return {name: value for name, value in json.loads(content).items() if name != "readings"}


@dataclass(frozen=True)
class _Pull:
    """A pull request that changed."""

    url: str
    changed_at: datetime
    closes: frozenset[str]  # The ids of the issues it says it closes, in any repository.


@dataclass(frozen=True)
class _IssueById:
    """An issue read by its id."""

    node: dict[str, Any]  # As a fetch saves it.
    is_open: bool
    blocks: frozenset[str]  # The ids of the issues it blocks.


class _FollowedIssues:
    """The issues of the repositories you follow while a fetch runs: as saved, until they are read again."""

    def __init__(self, gh: Gh, pool: ThreadPoolExecutor, saved: Sequence[dict[str, Any]], followed: Collection[str]) -> None:
        self._gh = gh
        self._pool = pool
        self._followed = followed
        self._ids = [node["id"] for node in saved]
        self._saved = {node["id"]: node for node in saved if _repo(node) in followed}
        self._now = dict(self._saved)  # The open ones, by id.
        self._read: set[str] = set()  # The ids of those GitHub answered about.
        self._found: dict[str, _IssueById] = {}  # Those read by their ids.
        self._changed: dict[str, dict[str, datetime]] = {}  # When each issue that changed did, by id, in each repository.
        self._pulls: dict[str, list[_Pull]] = {}  # The pull requests that changed, in each repository.
        self.refused: dict[str, list[str]] = {}  # The repositories it refused something of, and why.
        self.failed: set[str] = set()  # Those it answered nothing about.
        self._refused_pulls: dict[str, list[str]] = {}  # Those it refused pull requests of, and why: their issues are read.
        self.answered: set[str] = set()  # Those read whole, even if it left some issues out.
        self._is_refused = False  # Whether one of them is an issue that changed, or that is related to one.

    def read_pulls(self, asked: Sequence[tuple[Repository, _Mark]]) -> None:
        """The pull requests of each of these repositories that changed since then."""
        since = {repository.name: last.until - _OVERLAP for repository, last in asked}
        for repository, (pulls, _) in self._ask(lambda gh, repository: _changed_pulls(gh, repository, since[repository.name]), [repository for repository, _ in asked], self._refused_pulls):
            self._pulls[repository.name] = pulls or []

    def read_whole(self, repositories: Sequence[Repository]) -> None:
        """Every open issue of those."""
        for repository, (nodes, problems) in self._ask(_open_issues, repositories, self.refused):
            if nodes is None:
                self.failed.add(repository.name)
            found = {node["id"]: node for node in nodes or ()}
            if found or not problems:
                self.answered.add(repository.name)
            if not problems:  # Otherwise GitHub doesn't say which issues it left out.
                self._now = {id: node for id, node in self._now.items() if id in found or _repo(node) != repository.name}
            self._now |= found
            self._read |= found.keys()

    def read_changed(self, asked: Sequence[tuple[Repository, _Mark]]) -> None:
        """Those of each of these repositories that changed since then."""
        since = {repository.name: last.until - _OVERLAP for repository, last in asked}
        for repository, (changed, _) in self._ask(lambda gh, repository: _changed(gh, repository, since[repository.name]), [repository for repository, _ in asked], self.refused):
            if changed is None:
                self.failed.add(repository.name)
            self._changed[repository.name] = changed or {}
        self._read_by_id({id for changed in self._changed.values() for id in changed})

    def miscounts(self, repository: Repository) -> bool:
        """Whether GitHub counts another number of open issues there than are known. It counted before they were read, so as
        many more or less as have changed since can be right."""
        if repository.name in self.refused:
            return False
        found = [self._found.get(id) for id in self._changed.get(repository.name, ())]
        since = sum(issue is None or _changed_at(issue.node) > repository.changed_at for issue in found)
        return abs(sum(_repo(node) == repository.name for node in self._now.values()) - repository.open_issues) > since

    def read_related(self) -> None:
        """What is shown of an issue can change when another one does, and GitHub often doesn't say that it changed too."""
        if self._now.keys() <= self._read:
            return
        # One that isn't there anymore: GitHub still says which issues it blocks.
        self._read_by_id(self._saved.keys() - self._now.keys() - self._found.keys())
        self._read_by_id(self._related())
        self._read_by_id(self._with_old_parent())

    def _related(self) -> set[str]:
        """The parents of those that changed and the issues they block, before and after, and those that a pull request that
        changed closes, or closed."""
        changed = {id for ids in self._changed.values() for id in ids}
        changed |= {id for id in self._saved.keys() | self._read if self._saved.get(id) != self._now.get(id)}
        found = [issue for id in changed if (issue := self._found.get(id))]
        nodes = [node for id in changed for node in (self._saved.get(id), self._now.get(id)) if node] + [issue.node for issue in found]
        parents = {node["parent"]["url"] for node in nodes if node["parent"]}
        blocked = {id for issue in found for id in issue.blocks}
        blockers = {node["url"] for node in nodes}
        pulls = [pull for changed in self._pulls.values() for pull in changed]
        closed = {id for pull in pulls for id in pull.closes}
        closing = {pull.url for pull in pulls}
        return {
            id for id, node in self._unread()
            if id in blocked | closed
            or node["url"] in parents
            or any(blocker and blocker["url"] in blockers for blocker in node["blockedBy"]["nodes"])
            or any(pull and pull["url"] in closing for pull in node["closedByPullRequestsReferences"]["nodes"])
        }

    def _with_old_parent(self) -> set[str]:
        """Those that don't say of their parent what was read of it since: they have their group's title and progress."""
        nodes = [node for id, node in self._now.items() if id in self._read] + [issue.node for issue in self._found.values()]
        parents = {node["parent"]["url"]: node["parent"] for node in nodes if node["parent"]} | {node["url"]: node for node in nodes}
        return {
            id for id, node in self._unread()
            if (parent := node["parent"]) and (now := parents.get(parent["url"])) and any(now[name] != value for name, value in parent.items())
        }

    def _unread(self) -> Iterable[tuple[str, dict[str, Any]]]:
        return ((id, node) for id, node in self._now.items() if id not in self._read)

    def read_until(self, repository: Repository, last: _Mark, is_whole: bool) -> _Mark:
        """How far its issues are read now. `is_whole` when they were all read."""
        if repository.name in self.refused or not is_whole and repository.name not in self._changed:
            return last
        return self._moved(last, [repository.changed_at] if is_whole else self._changed[repository.name].values())

    def pulls_read_until(self, repository: Repository, last: _Mark) -> _Mark:
        if repository.name in self._refused_pulls or repository.name not in self._pulls:
            return last
        return self._moved(last, [pull.changed_at for pull in self._pulls[repository.name]])

    def _moved(self, last: _Mark, dates: Iterable[datetime]) -> _Mark:
        """Not when an issue was refused: what it's read for has to be found again."""
        return _Mark(last.until, False) if self._is_refused else last.moved(dates)

    def read_now(self) -> list[dict[str, Any]]:
        return [node for id, node in self._now.items() if id in self._read]

    def gone(self) -> Collection[str]:
        """The ids of those saved that were closed, deleted or aren't in a repository you follow anymore."""
        return set(self._ids) - self._now.keys()

    def reasons(self) -> dict[str, list[str]]:
        """Why GitHub refused something, with the repositories."""
        names: dict[str, list[str]] = {}
        for name, problems in (*self.refused.items(), *self._refused_pulls.items()):
            for reason in dict.fromkeys(problems):
                if name not in names.setdefault(reason, []):
                    names[reason].append(name)
        return names

    def _ask[T](self, read: Callable[[Gh, Repository], tuple[T, list[str]]], repositories: Sequence[Repository], refused: dict[str, list[str]]) -> Iterable[tuple[Repository, tuple[T | None, list[str]]]]:
        """Each with what it read, if anything, once they all are. Notes in `refused` what GitHub did."""

        def tried(repository: Repository) -> tuple[T | None, list[str]]:
            try:
                return read(self._gh, repository)
            except FetchError as error:
                return None, [str(error)]
            except UNREADABLE as error:
                return None, [str(unreadable(error))]

        answers = list(zip(repositories, self._pool.map(tried, repositories), strict=True))
        for repository, (_, problems) in answers:
            if problems:
                refused.setdefault(repository.name, []).extend(problems)
        return answers

    def _read_by_id(self, ids: Collection[str]) -> None:
        batches = list(batched(sorted(ids), _PAGE))
        for batch, (found, problems) in zip(batches, self._pool.map(partial(_by_id, self._gh), batches), strict=True):
            self._found |= found
            if problems:
                self._is_refused = True
                for repo in {self._repo_of(id) for id in batch if id not in found}:
                    self.refused.setdefault(repo, []).extend(problems)
            for id, issue in found.items():
                self._read.add(id)
                self._now.pop(id, None)
                if issue.is_open and _repo(issue.node) in self._followed:
                    self._now[id] = issue.node

    def _repo_of(self, id: str) -> str:
        """Of one that is saved, or that changed."""
        return _repo(self._saved[id]) if id in self._saved else next(repo for repo, changed in self._changed.items() if id in changed)


def _fetch_elsewhere(gh: Gh, followed: Followed, before: Saved | None, is_full: bool) -> Fetched:
    """The open issues that involve you, updated within the widest period the page offers: it narrows them. Those of the
    repositories you own are left to YOUR_ISSUES, as they would fill up the search's 1,000 results, but for those you said
    not to follow. What GitHub refuses is kept as last fetched. It always reads everything again. Raises FetchError."""
    previous = before.nodes() if before else []
    has_read = coverage(before).read if before else frozenset()
    since = (datetime.now(UTC) - timedelta(days=FollowWindow.widest())).date().isoformat()
    involving = f"{_SEARCH} involves:@me updated:>={since}"
    nodes, problems = _search(gh, _Operation.INVOLVED, f"{_SEARCH} involves:@me -user:@me updated:>={since}")
    unfollowed = sorted(choice.repo for choice in followed.choices().by_id.values() if choice.is_followed is False)
    for repos in batched(unfollowed, _SEARCHED_AT_ONCE):
        found_there, more_problems = _search(gh, _Operation.INVOLVED, " ".join([involving, *(f"repo:{repo}" for repo in repos)]))
        nodes += found_there
        problems += more_problems
    nodes = list({node["id"]: node for node in nodes}.values())
    if problems:  # GitHub doesn't say which issues it left out.
        found = {node["id"] for node in nodes}
        nodes += [node for node in previous if node["id"] not in found]
    now = Coverage(has_read | {node["repository"]["nameWithOwner"] for node in nodes}, unnamed=len(problems))
    problems += _mark_commented(gh, nodes, previous)
    return Fetched(json.dumps(now.content()).encode(), joined(problems), nodes)


def _mark_commented(gh: Gh, nodes: list[dict[str, Any]], previous: list[dict[str, Any]]) -> list[str]:
    """Says, on those that mention you, whether you commented: beyond the few comments read, only a search tells. Returns
    why it may have missed some, which then stay as last fetched. Raises FetchError."""
    found, problems = _search(gh, _Operation.COMMENTED, f"{_SEARCH} commenter:@me mentions:@me")
    commented = {node["id"] for node in found}
    if problems:
        commented |= {node["id"] for node in previous if node.get("youCommented")}
    for node in nodes:
        node["youCommented"] = node["id"] in commented
    return problems


def _search(gh: Gh, operation: _Operation, search: str) -> tuple[list[dict[str, Any]], list[str]]:
    """Every issue the search finds, read whole, and why some are missing. Raises FetchError."""
    nodes: dict[str, dict[str, Any]] = {}  # A page can repeat one of the page before.
    problems: list[str] = []
    cursor: tuple[str, ...] = ()
    while True:
        data, page_problems = gh.graphql("issues.graphql", "-f", f"operationName={operation.value}", "-f", f"q={search}", *cursor)
        page = data["search"]
        lacking = incomplete(page_problems, "search", "nodes")
        nodes |= {node["id"]: node for index, node in enumerate(page["nodes"]) if node and index not in lacking}
        problems += [problem.message for problem in page_problems]
        if not page["pageInfo"]["hasNextPage"]:
            return list(nodes.values()), problems
        cursor = ("-f", f"endCursor={page['pageInfo']['endCursor']}")


def _open_issues(gh: Gh, repository: Repository) -> tuple[list[dict[str, Any]], list[str]]:
    """The repository's open issues, and why some are missing. More than a page of them is read from both ends at once,
    which takes about half the time, until the ends meet: an issue read by both then, whatever opened or closed meanwhile.
    Raises FetchError."""
    if not repository.open_issues:
        return [], []
    directions = tuple(_Direction) if repository.open_issues > _PAGE else (_Direction.OLDEST_FIRST,)
    cursors: dict[_Direction, tuple[str, ...]] = {direction: () for direction in directions}
    seen: dict[_Direction, set[str]] = {direction: set() for direction in directions}
    nodes: dict[str, dict[str, Any]] = {}
    problems: list[str] = []
    with ThreadPoolExecutor(len(directions)) as pool:
        while True:
            pages = pool.map(lambda direction: _page(gh, repository.name, direction, cursors[direction]), directions)
            is_over = False
            for direction, (page, page_problems) in zip(directions, pages, strict=True):
                for node in filter(None, page["nodes"]):
                    nodes[node["id"]] = node
                    seen[direction].add(node["id"])
                problems += page_problems
                if page["pageInfo"]["hasNextPage"]:
                    cursors[direction] = ("-f", f"endCursor={page['pageInfo']['endCursor']}")
                else:
                    is_over = True  # This end has read them all.
            if is_over or len(directions) > 1 and set.intersection(*seen.values()):
                return list(nodes.values()), problems


def _changed(gh: Gh, repository: Repository, since: datetime) -> tuple[dict[str, datetime], list[str]]:
    """When each issue there that changed since then did, by id, and why some are missing. One that changes meanwhile comes
    again on a later page. Raises FetchError."""
    changed: dict[str, datetime] = {}
    problems: list[str] = []
    cursor: tuple[str, ...] = ()
    while True:
        page, page_problems = _of_repository(gh, _Operation.CHANGED, repository.name, "-f", f"since={since:%Y-%m-%dT%H:%M:%SZ}", *cursor)
        changed |= {node["id"]: _changed_at(node) for node in page["nodes"] if node}
        problems += page_problems
        if not page["pageInfo"]["hasNextPage"]:
            return changed, problems
        cursor = ("-f", f"endCursor={page['pageInfo']['endCursor']}")


def _changed_pulls(gh: Gh, repository: Repository, since: datetime) -> tuple[list[_Pull], list[str]]:
    """Its pull requests that changed since then, and why some are missing. Raises FetchError."""
    changed: list[_Pull] = []
    problems: list[str] = []
    cursor: tuple[str, ...] = ()
    while True:
        page, page_problems = _of_repository(gh, _Operation.CHANGED_PULLS, repository.name, *cursor, what="pullRequests")
        pulls = [_Pull(node["url"], _changed_at(node), frozenset(issue["id"] for issue in node["closingIssuesReferences"]["nodes"] if issue)) for node in page["nodes"] if node]
        found = [pull for pull in pulls if pull.changed_at >= since]
        changed += found
        problems += page_problems
        if not page["pageInfo"]["hasNextPage"] or len(found) < len(pulls):  # They come from the last one that changed on.
            return changed, problems
        cursor = ("-f", f"endCursor={page['pageInfo']['endCursor']}")


def _by_id(gh: Gh, ids: Sequence[str]) -> tuple[dict[str, _IssueById], list[str]]:
    """Those issues, by id, a page of them at most, and why GitHub refused some. One that was deleted is only missing: it goes
    once the number of open issues says so."""
    try:
        data, problems = gh.graphql("issues.graphql", "-f", f"operationName={_Operation.BY_ID.value}", *(arg for id in ids for arg in ("-f", f"ids[]={id}")))
    except FetchError as error:
        return {}, [str(error)]
    lacking = incomplete(problems, "nodes")
    found = {id: _issue_by_id(node) for at, (id, node) in enumerate(zip(ids, data["nodes"], strict=True)) if node and at not in lacking}
    return found, [problem.message for problem in problems if not problem.is_not_found]


def _issue_by_id(node: dict[str, Any]) -> _IssueById:
    state, blocks = node.pop("state"), node.pop("blocking")
    return _IssueById(node, state == "OPEN", frozenset(blocked["id"] for blocked in blocks["nodes"] if blocked))


def _page(gh: Gh, repo: str, direction: _Direction, cursor: tuple[str, ...]) -> tuple[dict[str, Any], list[str]]:
    """One page of its open ones, as _of_repository gives it. Raises FetchError."""
    return _of_repository(gh, _Operation.REPOSITORY, repo, "-f", f"direction={direction.value}", *cursor)


def _of_repository(gh: Gh, operation: _Operation, repo: str, *variables: str, what: str = "issues") -> tuple[dict[str, Any], list[str]]:
    """One page of its issues, or of `what` else the operation reads, with None for those that weren't read whole, and why. Raises FetchError."""
    owner, name = repo.split("/")
    data, problems = gh.graphql("issues.graphql", "-f", f"operationName={operation.value}", "-f", f"owner={owner}", "-f", f"name={name}", *variables)
    page = data["repository"][what]
    if page is None:
        raise FetchError(joined([problem.message for problem in problems]) or "GitHub did not say anything about it")
    for index in incomplete(problems, "repository", what, "nodes"):
        page["nodes"][index] = None
    return page, [problem.message for problem in problems]


def _changed_at(node: dict[str, Any]) -> datetime:
    return datetime.fromisoformat(node["updatedAt"])


def _repo(node: dict[str, Any]) -> str:
    name: str = node["repository"]["nameWithOwner"]
    return name


def in_words(names: list[str]) -> str:
    """`a`, `a and b`, or `a, b and 3 others`: a whole organization can be refused."""
    if len(names) > 3:
        return f"{names[0]}, {names[1]} and {len(names) - 2} others"
    return " and ".join([", ".join(names[:-1]), names[-1]] if len(names) > 1 else names)


YOUR_ISSUES = Download("your-issues", "your issues", ("repositories.graphql", "issues.graphql"), _fetch, _parse, _shown)
ISSUES_ELSEWHERE = Download("involving-issues", "issues elsewhere that involve you", ("issues.graphql",), _fetch_elsewhere, _parse)
