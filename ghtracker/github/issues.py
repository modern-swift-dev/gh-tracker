"""The open issues of the repositories you administer, and those elsewhere that involve you, which a fetch brings, and
Store caches in build/. One that something is done to here is read again by itself, and put there.

GitHub's search stops at 1,000 results, so those of your repositories are read repository by repository."""

from __future__ import annotations

import json
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Any

from ..issues import FetchedIssues, Issue, parse_issue, triage_issues
from ..triage import FollowWindow
from .command import UNREADABLE, FetchError, Gh, Problem, incomplete, joined, unreadable
from .store import Amendment, Download, Fetched, Store

_PAGE = 100  # As queries/issues.graphql reads them.
_AT_ONCE = 4  # Repositories read at the same time.
_SEARCH = "is:open is:issue archived:false"


class _Operation(Enum):
    """Of queries/issues.graphql."""

    REPOSITORY = "Repository"
    INVOLVED = "Involved"
    COMMENTED = "Commented"
    ONE = "One"


class _Direction(Enum):
    """Which issues a page starts with, by when they were opened."""

    OLDEST_FIRST = "ASC"
    NEWEST_FIRST = "DESC"


@dataclass(frozen=True)
class _Repository:
    name: str  # `owner/name`.
    is_yours: bool  # You administer it.
    open_issues: int


@dataclass(frozen=True)
class Coverage:
    """What a download says, in its file, of what GitHub refused it: what shows up once it doesn't may not be new. A
    file saved before it said that says nothing."""

    read: frozenset[str] = frozenset()  # The repositories it has ever read issues of; yours without an open one too.
    unread: frozenset[str] = frozenset()  # Those of yours it refused, and that were never read.
    unnamed: int = 0  # How much more it refused without saying of which repository.

    def saved(self) -> dict[str, Any]:
        return {"read": sorted(self.read), "unread": sorted(self.unread), "unnamed": self.unnamed}

    def hid(self, repo: str, now: Coverage) -> bool:
        """Whether an issue of that repository that is there `now`, and wasn't, may have been all along."""
        return repo in self.unread or now.unnamed < self.unnamed and repo not in self.read


def coverage(content: bytes) -> Coverage:
    """Of what a fetch saves."""
    saved = json.loads(content)
    return Coverage(frozenset(saved.get("read", ())), frozenset(saved.get("unread", ())), saved.get("unnamed", 0))


@dataclass(frozen=True)
class IssueRead:
    """One issue, read again."""

    id: str
    is_open: bool
    state_reason: str | None  # Why it is in that state, as GitHub's REST API names it.
    is_yours: bool  # Its repository is one you administer.
    node: dict[str, Any]  # As a fetch saves it.
    is_whole: bool  # GitHub left nothing of it out, as it does of what an organization wants single sign-on for.


def read_one(gh: Gh, repo: str, number: int) -> IssueRead:
    """Raises FetchError, also when GitHub gives no issue, or one that can't be read."""
    owner, name = repo.split("/")
    problems: list[Problem] = []
    try:
        data, problems = gh.graphql("issues.graphql", "-f", f"operationName={_Operation.ONE.value}", "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={number}")
        node = data["repository"]["issue"]
        if node is None:
            raise FetchError(joined([problem.message for problem in problems]) or "GitHub did not say anything about it")
        permission = node["repository"].pop("viewerPermission")
        state, reason = node.pop("state"), node.pop("stateReason")
        parse_issue(node)
    except UNREADABLE as error:
        why = joined([problem.message for problem in problems])  # What GitHub left out is why, if it says.
        raise (FetchError(why) if why else unreadable(error)) from error
    return IssueRead(node["id"], state == "OPEN", reason.lower() if reason else None, permission == "ADMIN", node, not problems)


def putting(issue: IssueRead, *, is_commented: bool, is_added: bool) -> Amendment:
    """Puts it in place of the saved copies of it, or takes them out once it is closed. When `is_added`, an open one that
    wasn't saved goes with your issues, or else with those elsewhere. `is_commented` when you commented on it here."""

    def put(files: Mapping[Download, bytes]) -> Mapping[Download, bytes]:
        def now(before: dict[str, Any]) -> dict[str, Any]:
            says = "youCommented" in before or is_commented
            return issue.node | ({"youCommented": is_commented or before["youCommented"]} if says else {})

        saved = {download: json.loads(content) for download, content in files.items() if download in (YOUR_ISSUES, ISSUES_ELSEWHERE)}
        is_found = any(node["id"] == issue.id for data in saved.values() for node in data["issues"])
        where = YOUR_ISSUES if issue.is_yours else ISSUES_ELSEWHERE
        after = dict(files)
        for download, data in saved.items():
            nodes = data["issues"]
            then = [now(node) if node["id"] == issue.id else node for node in nodes if node["id"] != issue.id or issue.is_open]
            if issue.is_open and is_added and not is_found and download == where:
                then.append(now({}))
            if then != nodes:
                after[download] = json.dumps(data | {"issues": then}).encode()
        return after

    return put


def parse(content: bytes) -> tuple[Issue, ...]:
    """Reads what a fetch saves."""
    return tuple(map(parse_issue, json.loads(content)["issues"]))


def fetched_issues(store: Store, viewer: str) -> FetchedIssues:
    """Both downloads' issues as last saved, sorted for `viewer`."""
    yours, elsewhere = store.saved(YOUR_ISSUES), store.saved(ISSUES_ELSEWHERE)
    issues = triage_issues(parse(yours.content) if yours else (), viewer, parse(elsewhere.content) if elsewhere else ())
    fetched_at = min((saved.fetched_at for saved in (yours, elsewhere) if saved), default=None)
    return FetchedIssues(tuple(issues), fetched_at, bool(yours and elsewhere))


def parse_repositories(content: bytes) -> tuple[str, ...]:
    """The repositories you administer, as the fetch of your issues saves them; none in a file saved before it did."""
    return tuple(json.loads(content).get("repositories", ()))


def _fetch(gh: Gh, before: bytes | None) -> Fetched:
    """Every open issue of your repositories, and which those are. What GitHub refuses, of one or of the list of them, is
    kept as last fetched.
    Raises FetchError when the list can't be read at all, or none of your repositories."""
    kept: dict[str, list[dict[str, Any]]] = {}
    for node in _saved(before):
        kept.setdefault(node["repository"]["nameWithOwner"], []).append(node)
    repositories, list_problems = _repositories(gh)
    yours = [repository for repository in repositories if repository.is_yours and repository.open_issues]
    with ThreadPoolExecutor(_AT_ONCE) as pool:
        reads = [(repository.name, pool.submit(_open_issues, gh, repository)) for repository in yours]
    nodes: list[dict[str, Any]] = []
    refused: dict[str, list[str]] = {}  # The repositories refused, by why.
    failed = 0
    previous = coverage(before) if before else Coverage()
    has_read = previous.read | kept.keys() | {repository.name for repository in repositories if repository.is_yours and not repository.open_issues}
    nothing_of: set[str] = set()  # Those refused without an issue.
    for name, future in reads:
        try:
            read, problems = future.result()
        except FetchError as error:
            read, problems, failed = [], [str(error)], failed + 1
        except UNREADABLE as error:
            read, problems, failed = [], [str(unreadable(error))], failed + 1
        if read or not problems:
            has_read |= {name}
        else:
            nothing_of.add(name)
        if problems:  # GitHub doesn't say which issues it left out.
            found = {node["id"] for node in read}
            read += [node for node in kept.get(name, []) if node["id"] not in found]
        for reason in dict.fromkeys(problems):
            refused.setdefault(reason, []).append(name)
        nodes += read
    administered = [repository.name for repository in repositories if repository.is_yours]
    if list_problems:  # Nor which repositories.
        listed = {repository.name for repository in repositories}
        nodes += [node for name, cached in kept.items() if name not in listed for node in cached]
        administered += [name for name in (parse_repositories(before) if before else ()) if name not in listed]
    messages = [f"{_named(names)}: {reason}" for reason, names in refused.items()] + list_problems
    unread = (previous.unread | nothing_of) - has_read
    # With nothing read, the file is saved again only to record one more unread repository.
    if yours and failed == len(yours) and (before is None or unread <= previous.unread):
        raise FetchError(joined(messages) or "")
    now = Coverage(has_read, unread, len(list_problems))
    return Fetched(json.dumps({"issues": nodes, "repositories": administered} | now.saved()).encode(), joined(messages))


def _fetch_elsewhere(gh: Gh, before: bytes | None) -> Fetched:
    """The open issues that involve you, updated within the widest period the page offers: it narrows them. Those of the
    repositories you own are left to YOUR_ISSUES, as they would fill up the search's 1,000 results. What GitHub refuses
    is kept as last fetched. Raises FetchError."""
    previous = _saved(before)
    has_read = coverage(before).read if before else frozenset()
    since = (datetime.now(UTC) - timedelta(days=FollowWindow.widest())).date().isoformat()
    nodes, problems = _search(gh, _Operation.INVOLVED, f"{_SEARCH} involves:@me -user:@me updated:>={since}")
    if problems:  # GitHub doesn't say which issues it left out.
        found = {node["id"] for node in nodes}
        nodes += [node for node in previous if node["id"] not in found]
    now = Coverage(has_read | {node["repository"]["nameWithOwner"] for node in nodes}, unnamed=len(problems))
    problems += _mark_commented(gh, nodes, previous)
    return Fetched(json.dumps({"issues": nodes} | now.saved()).encode(), joined(problems))


def _saved(content: bytes | None) -> list[dict[str, Any]]:
    """The issues a fetch saved, if any."""
    return json.loads(content)["issues"] if content else []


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


def _repositories(gh: Gh) -> tuple[list[_Repository], list[str]]:
    """Those you may administer that can have issues, and why some are left out."""
    repositories: list[_Repository] = []
    problems: list[str] = []
    cursor: tuple[str, ...] = ()
    while True:
        data, page_problems = gh.graphql("repositories.graphql", *cursor)
        page = data["viewer"]["repositories"]
        lacking = incomplete(page_problems, "viewer", "repositories", "nodes")
        repositories += [
            _Repository(node["nameWithOwner"], node["viewerPermission"] == "ADMIN", node["issues"]["totalCount"])
            for index, node in enumerate(page["nodes"]) if node and index not in lacking
        ]
        problems += [problem.message for problem in page_problems]
        if not page["pageInfo"]["hasNextPage"]:
            return repositories, problems
        cursor = ("-f", f"endCursor={page['pageInfo']['endCursor']}")


def _open_issues(gh: Gh, repository: _Repository) -> tuple[list[dict[str, Any]], list[str]]:
    """The repository's open issues, and why some are missing. More than a page of them is read from both ends at once,
    which takes about half the time, until the ends meet: an issue read by both then, whatever opened or closed meanwhile.
    Raises FetchError."""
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


def _page(gh: Gh, repo: str, direction: _Direction, cursor: tuple[str, ...]) -> tuple[dict[str, Any], list[str]]:
    """The `issues` of one page, with None for those that weren't read whole, and why. Raises FetchError."""
    owner, name = repo.split("/")
    data, problems = gh.graphql(
        "issues.graphql", "-f", f"operationName={_Operation.REPOSITORY.value}", "-f", f"owner={owner}", "-f", f"name={name}", "-f", f"direction={direction.value}", *cursor
    )
    issues = data["repository"]["issues"]
    if issues is None:
        raise FetchError(joined([problem.message for problem in problems]) or "GitHub did not say anything about its issues")
    for index in incomplete(problems, "repository", "issues", "nodes"):
        issues["nodes"][index] = None
    return issues, [problem.message for problem in problems]


def _named(names: list[str]) -> str:
    """`a`, `a and b`, or `a, b and 3 others`: a whole organization can be refused."""
    if len(names) > 3:
        return f"{names[0]}, {names[1]} and {len(names) - 2} others"
    return " and ".join([", ".join(names[:-1]), names[-1]] if len(names) > 1 else names)


YOUR_ISSUES = Download("your-issues.json", "your issues", ("repositories.graphql", "issues.graphql"), _fetch, parse)
ISSUES_ELSEWHERE = Download("involving-issues.json", "issues elsewhere that involve you", ("issues.graphql",), _fetch_elsewhere, parse)
