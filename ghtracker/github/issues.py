"""The open issues of the repositories you administer, which a fetch brings, and Store caches in build/.

GitHub's search stops at 1,000 results, so they are read repository by repository."""

from __future__ import annotations

import json
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from enum import Enum
from typing import Any

from ..issues import Issue, parse_issue
from .command import UNREADABLE, FetchError, Gh, incomplete, joined, unreadable
from .store import Download, Fetched

_PAGE = 100  # As queries/issues.graphql reads them.
_AT_ONCE = 4  # Repositories read at the same time.


class _Direction(Enum):
    """Which issues a page starts with, by when they were opened."""

    OLDEST_FIRST = "ASC"
    NEWEST_FIRST = "DESC"


@dataclass(frozen=True)
class _Repository:
    name: str  # `owner/name`.
    is_yours: bool  # You administer it.
    open_issues: int


def parse(content: bytes) -> tuple[Issue, ...]:
    """Reads what a fetch saves."""
    return tuple(map(parse_issue, json.loads(content)["issues"]))


def _fetch(gh: Gh, before: bytes | None) -> Fetched:
    """Every open issue of your repositories. What GitHub refuses, of one or of the list of them, is kept as last fetched.
    Raises FetchError when the list can't be read at all, or none of your repositories."""
    kept: dict[str, list[dict[str, Any]]] = {}
    for node in json.loads(before)["issues"] if before else []:
        kept.setdefault(node["repository"]["nameWithOwner"], []).append(node)
    repositories, list_problems = _repositories(gh)
    yours = [repository for repository in repositories if repository.is_yours and repository.open_issues]
    with ThreadPoolExecutor(_AT_ONCE) as pool:
        reads = [(repository.name, pool.submit(_open_issues, gh, repository)) for repository in yours]
    nodes: list[dict[str, Any]] = []
    refused: dict[str, list[str]] = {}  # The repositories refused, by why.
    failed = 0
    for name, future in reads:
        try:
            read, problems = future.result()
        except FetchError as error:
            read, problems, failed = [], [str(error)], failed + 1
        except UNREADABLE as error:
            read, problems, failed = [], [str(unreadable(error))], failed + 1
        if problems:  # GitHub doesn't say which issues it left out.
            found = {node["id"] for node in read}
            read += [node for node in kept.get(name, []) if node["id"] not in found]
        for reason in dict.fromkeys(problems):
            refused.setdefault(reason, []).append(name)
        nodes += read
    if list_problems:  # Nor which repositories.
        listed = {repository.name for repository in repositories}
        nodes += [node for name, cached in kept.items() if name not in listed for node in cached]
    messages = [f"{_named(names)}: {reason}" for reason, names in refused.items()] + list_problems
    if yours and failed == len(yours):
        raise FetchError(joined(messages) or "")
    return Fetched(json.dumps({"issues": nodes}).encode(), joined(messages))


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
    data, problems = gh.graphql("issues.graphql", "-f", f"owner={owner}", "-f", f"name={name}", "-f", f"direction={direction.value}", *cursor)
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
