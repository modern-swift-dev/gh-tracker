"""Repositories, as queries/repositories.graphql reads them: those a fetch reads the issues of, and those the settings page
offers to follow."""

from __future__ import annotations

from collections.abc import Collection
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from itertools import batched
from typing import Any

from ..model import Permission
from .command import UNREADABLE, FetchError, Gh, incomplete, unreadable

_BEFORE_ALL = datetime(2000, 1, 1, tzinfo=UTC)  # Any issue.
_BY_ID_AT_ONCE = 100  # As GitHub takes them.


class _Operation(Enum):
    """Of queries/repositories.graphql."""

    ACCESSIBLE = "Accessible"
    CONTRIBUTED = "Contributed"
    BY_ID = "ById"
    NAMED = "Named"


@dataclass(frozen=True)
class Repository:
    id: str
    name: str  # `owner/name`.
    permission: Permission  # Yours there.
    open_issues: int
    changed_at: datetime  # When one of its issues last did, open or closed.
    pull_changed_at: datetime  # When one of its pull requests did.
    is_archived: bool
    has_issues: bool  # They aren't turned off.

    @property
    def can_be_followed(self) -> bool:
        return self.has_issues and not self.is_archived


@dataclass(frozen=True)
class Offered:
    """What the settings page offers to follow."""

    repositories: tuple[Repository, ...]  # Those that can be, by name.
    missing: frozenset[str]  # The ids of those asked for that GitHub didn't give.
    problems: tuple[str, ...]  # Why GitHub left some out, if it did.


@dataclass(frozen=True)
class ById:
    """What asking for repositories by their ids gave."""

    found: tuple[Repository, ...]
    refused: dict[str, list[str]]  # Why GitHub refused some, by id. One it doesn't know is only missing.


def accessible(gh: Gh) -> tuple[list[Repository], list[str]]:
    """Those you may access through your account that can have issues, and why some are left out. Raises FetchError."""
    return _listed(gh, _Operation.ACCESSIBLE, "repositories")


def contributed(gh: Gh) -> tuple[list[Repository], list[str]]:
    """Those you contributed to lately, and why some are left out. Raises FetchError."""
    return _listed(gh, _Operation.CONTRIBUTED, "repositoriesContributedTo")


def by_id(gh: Gh, ids: Collection[str]) -> ById:
    found: list[Repository] = []
    refused: dict[str, list[str]] = {}
    for batch in batched(sorted(ids), _BY_ID_AT_ONCE):
        try:
            data, problems = gh.graphql("repositories.graphql", "-f", f"operationName={_Operation.BY_ID.value}", *(arg for id in batch for arg in ("-f", f"ids[]={id}")))
            lacking = incomplete(problems, "nodes")
            nodes = data["nodes"]
            found += [_repository(node) for at, node in enumerate(nodes) if node and at not in lacking]
            said = [problem.message for problem in problems if not problem.is_not_found]
            if said:
                refused |= {id: said for at, (id, node) in enumerate(zip(batch, nodes, strict=True)) if not node or at in lacking}
        except FetchError as error:
            refused |= {id: [str(error)] for id in batch}
        except UNREADABLE as error:
            refused |= {id: [str(unreadable(error))] for id in batch}
    return ById(tuple(found), refused)


def named(gh: Gh, repo: str) -> Repository:
    """The one called `owner/name`. Raises FetchError, also when there is none that you can see."""
    owner, name = repo.split("/")
    data, problems = gh.graphql("repositories.graphql", "-f", f"operationName={_Operation.NAMED.value}", "-f", f"owner={owner}", "-f", f"name={name}")
    try:
        return _repository(data["repository"])
    except UNREADABLE as error:
        if problems:
            raise FetchError(problems[0].message) from error
        raise unreadable(error) from error


def offered(gh: Gh, followed: Collection[str]) -> Offered:
    """Those you may access, those you contributed to lately and those `followed`, by id. Raises FetchError when those you
    may access can't be read."""
    with ThreadPoolExecutor(1) as pool:  # Each takes seconds.
        contributing = pool.submit(contributed, gh)
        mine, problems = accessible(gh)
        try:
            others, more = contributing.result()
        except FetchError as error:
            others, more = [], [str(error)]
    known = {repository.id: repository for repository in (*mine, *others)}
    asked = by_id(gh, [id for id in followed if id not in known])
    known |= {repository.id: repository for repository in asked.found}
    problems += more + [reason for reasons in asked.refused.values() for reason in reasons]
    shown = sorted((repository for repository in known.values() if repository.can_be_followed), key=lambda repository: repository.name.lower())
    return Offered(tuple(shown), frozenset(followed) - known.keys(), tuple(dict.fromkeys(problems)))


def _listed(gh: Gh, operation: _Operation, connection: str) -> tuple[list[Repository], list[str]]:
    repositories: list[Repository] = []
    problems: list[str] = []
    cursor: tuple[str, ...] = ()
    while True:
        data, page_problems = gh.graphql("repositories.graphql", "-f", f"operationName={operation.value}", *cursor)
        try:
            page = data["viewer"][connection]
            lacking = incomplete(page_problems, "viewer", connection, "nodes")
            repositories += [_repository(node) for index, node in enumerate(page["nodes"]) if node and index not in lacking]
            problems += [problem.message for problem in page_problems]
            if not page["pageInfo"]["hasNextPage"]:
                return repositories, problems
            cursor = ("-f", f"endCursor={page['pageInfo']['endCursor']}")
        except UNREADABLE as error:
            raise unreadable(error) from error


def _repository(node: dict[str, Any]) -> Repository:
    changed_at, pull_changed_at = (
        max((datetime.fromisoformat(last["updatedAt"]) for last in node[latest]["nodes"]), default=_BEFORE_ALL) for latest in ("latest", "latestPull")
    )
    return Repository(
        node["id"], node["nameWithOwner"], Permission(node["viewerPermission"]), node["issues"]["totalCount"],
        changed_at, pull_changed_at, node["isArchived"], node["hasIssuesEnabled"],
    )
