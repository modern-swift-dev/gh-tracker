"""The open pull requests of the repositories you follow that nobody has picked up, which a fetch brings, and Store
saves. A repository is only read again when one of its pull requests changed, but for a full read.

Nobody has picked one up when it isn't a draft, yours or a bot's, nobody is asked to review it or assigned to it, and no
person but its author reviewed it."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime
from enum import Enum
from functools import partial
from itertools import batched
from typing import Any

from ..followed import Followed
from ..model import ActorKind, Permission, UnpickedPull, parse_actor, parse_unpicked
from ..typed_json import from_json, to_json
from .command import UNREADABLE, FetchError, Gh, incomplete, joined, unreadable
from .repositories import Repository, accessible, by_id
from .store import Download, Fetched, Saved, Store

_AT_ONCE = 4  # Repositories read at the same time.
_SIZED_AT_ONCE = 50  # Pull requests whose line counts one request asks for.


class _Operation(Enum):
    """Of queries/unpicked.graphql."""

    PAGE = "Page"
    SIZES = "Sizes"


@dataclass(frozen=True)
class _Read:
    """What was read of one repository."""

    id: str
    permission: Permission  # Yours there.
    changed_at: datetime  # When one of its pull requests last did, as GitHub said then.
    is_settled: bool  # A later fetch found nothing else then: something can change in the same second, or show late.
    has_more: bool  # It has more open pull requests than were read.


@dataclass(frozen=True)
class _Content:
    """What the download saves besides the pull requests."""

    repositories: Mapping[str, _Read]  # By name.


@dataclass(frozen=True)
class _Page:
    """What was read of a repository now."""

    seen: frozenset[str]  # The ids of those that were read whole.
    unpicked: tuple[dict[str, Any], ...]  # Those among them that nobody has picked up, without their line counts.
    has_more: bool
    problems: tuple[str, ...]  # Why some, or all, are missing.
    is_read: bool = True  # Not when GitHub gave nothing of it.


@dataclass(frozen=True)
class UnpickedPulls:
    """Those that the page lists, as last saved."""

    pulls: tuple[UnpickedPull, ...]  # Updated last first.
    more: frozenset[str]  # The repositories that have more open pull requests than were read.
    fetched_at: datetime | None  # None until a fetch of them succeeds.


NO_UNPICKED = UnpickedPulls((), frozenset(), None)


def unpicked_pulls(store: Store) -> UnpickedPulls:
    """Of the repositories you follow now: those of one you stopped following since they were fetched are left out."""
    saved = store.saved(UNPICKED_PULLS)
    if saved is None:
        return NO_UNPICKED
    choices = store.followed.choices()
    followed = {name: read for name, read in _content(saved.content).repositories.items() if choices.follows(read.id, read.permission)}
    pulls = [pull for pull in map(parse_unpicked, saved.nodes()) if pull.repo in followed]
    pulls.sort(key=lambda pull: pull.updated_at, reverse=True)
    return UnpickedPulls(tuple(pulls), frozenset(name for name, read in followed.items() if read.has_more), saved.fetched_at)


def _content(content: bytes) -> _Content:
    return from_json(_Content, json.loads(content))


def _parse(fetched: Fetched) -> None:
    _content(fetched.content)
    for node in fetched.nodes:
        parse_unpicked(node)


def _shown(content: bytes) -> object:
    return {name: (read.permission, read.has_more) for name, read in _content(content).repositories.items()}


def _fetch(gh: Gh, followed: Followed, before: Saved | None, is_full: bool) -> Fetched:
    """Reads the repositories you follow whose pull requests changed, or all of them when it `is_full`. What GitHub refuses,
    of one or of the list of yours, is kept as last fetched. Raises FetchError when the list can't be read at all, or GitHub
    can't be reached."""
    previous = {node["id"]: node for node in before.nodes()} if before else {}
    last = _content(before.content).repositories if before else {}
    choices = followed.choices()
    listed, problems = accessible(gh)
    listed_ids = {repository.id for repository in listed}
    asked = by_id(gh, [id for id, is_followed in choices.said().items() if is_followed and id not in listed_ids])
    seen = (*listed, *asked.found)
    seen_ids = {repository.id for repository in seen}
    reads: dict[str, _Read] = {}
    changed: list[Repository] = []
    for repository in seen:
        if not (repository.can_be_followed and choices.follows(repository.id, repository.permission)):
            continue
        read = last.get(repository.name)
        if read:
            reads[repository.name] = replace(read, permission=repository.permission)
        if is_full or not (read and read.is_settled and read.changed_at == repository.pull_changed_at):
            changed.append(repository)
    for name, read in last.items():  # Those that GitHub didn't say anything of, which it didn't say it doesn't have either.
        if read.id not in seen_ids and (problems or read.id in asked.refused) and choices.follows(read.id, read.permission):
            reads[name] = read
    with ThreadPoolExecutor(_AT_ONCE) as pool:
        pages = dict(zip((repository.name for repository in changed), pool.map(partial(_page, gh), changed), strict=True))
    nodes = {id: node for id, node in previous.items() if (name := _repo(node)) in reads and name not in pages}
    for repository in changed:
        page = pages[repository.name]
        # What is refused is kept, and so is what an incomplete answer doesn't have: it may be what GitHub left out.
        if page.problems:
            nodes |= {id: node for id, node in previous.items() if _repo(node) == repository.name and id not in page.seen}
        nodes |= {node["id"]: node | {"repository": {"nameWithOwner": repository.name}} for node in page.unpicked}
        if page.is_read:
            read = last.get(repository.name)
            is_settled = not page.problems and read is not None and read.changed_at == repository.pull_changed_at
            reads[repository.name] = _Read(repository.id, repository.permission, repository.pull_changed_at, is_settled, page.has_more)
    unsized, size_problems = _add_sizes(gh, list(nodes.values()), {} if is_full else previous)
    for node in unsized:  # Kept as it was last, if it was there, and read again the next time.
        name, id = _repo(node), node["id"]
        if id in previous:
            nodes[id] = previous[id]
        else:
            del nodes[id]
        reads[name] = replace(reads[name], is_settled=False)
    messages = [f"{choices.by_id[id].repo}: {reason}" for id, reasons in asked.refused.items() for reason in reasons]
    messages += [f"{name}: {reason}" for name, page in pages.items() for reason in page.problems]
    content = json.dumps(to_json(_Content(reads))).encode()
    # Always in the same order: otherwise what is saved again would look like something else.
    return Fetched(content, joined(messages + problems + size_problems), [nodes[id] for id in sorted(nodes)])


def _page(gh: Gh, repository: Repository) -> _Page:
    """The open pull requests updated last there, as many as one page has. Raises FetchError when GitHub can't be reached."""
    owner, name = repository.name.split("/")
    try:
        data, problems = gh.graphql("unpicked.graphql", "-f", f"operationName={_Operation.PAGE.value}", "-f", f"owner={owner}", "-f", f"name={name}")
        page = data["repository"]["pullRequests"]
        lacking = incomplete(problems, "repository", "pullRequests", "nodes")
        whole = [node for index, node in enumerate(page["nodes"]) if node and index not in lacking]
        return _Page(
            frozenset(node["id"] for node in whole), tuple(filter(_is_unpicked, whole)),
            page["pageInfo"]["hasNextPage"], tuple(problem.message for problem in problems),
        )
    except FetchError as error:
        if error.is_unreached:
            raise  # The others would fail too, and each can take a while.
        return _Page(frozenset(), (), False, (str(error),), is_read=False)
    except UNREADABLE as error:
        return _Page(frozenset(), (), False, (str(unreadable(error)),), is_read=False)


def _is_unpicked(node: dict[str, Any]) -> bool:
    author = parse_actor(node["author"])
    if node["isDraft"] or node["viewerDidAuthor"] or (author and author.is_bot) or node["assignees"]["totalCount"]:
        return False
    # Nobody can be asked but a bot, on which nobody waits. One you can't see isn't said to be anything.
    if any((request["requestedReviewer"] or {}).get("__typename") != ActorKind.BOT for request in node["reviewRequests"]["nodes"]):
        return False
    reviewers = (parse_actor(review["author"]) for review in node["latestReviews"]["nodes"])
    # A deleted account may have been a person's.
    return all(reviewer and (reviewer.is_bot or (author and reviewer.login == author.login)) for reviewer in reviewers)


def _add_sizes(gh: Gh, nodes: Sequence[dict[str, Any]], previous: Mapping[str, dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    """Puts its line counts on each of `nodes` that hasn't them: from `previous` when it wasn't updated since, or else from
    GitHub, which takes long enough to work them out that they are only asked for those that are listed. Returns those that
    are still without, and why. Raises FetchError when GitHub can't be reached."""
    unsized: list[dict[str, Any]] = []
    for node in nodes:
        if "additions" not in node:
            known = previous.get(node["id"])
            if known and known["updatedAt"] == node["updatedAt"]:
                node |= {name: known[name] for name in ("additions", "deletions")}
            else:
                unsized.append(node)
    left: list[dict[str, Any]] = []
    problems: list[str] = []
    for batch in batched(unsized, _SIZED_AT_ONCE):
        try:
            sizes, more = _sizes(gh, (node["id"] for node in batch))
        except FetchError as error:
            if error.is_unreached:
                raise
            sizes, more = {}, [str(error)]
        for node in batch:
            if size := sizes.get(node["id"]):
                node |= size
            else:
                left.append(node)
        problems += more
    return left, problems


def _sizes(gh: Gh, ids: Iterable[str]) -> tuple[dict[str, dict[str, int]], list[str]]:
    """The line counts of those pull requests, by id, and why some are missing. Raises FetchError."""
    data, problems = gh.graphql("unpicked.graphql", "-f", f"operationName={_Operation.SIZES.value}", *(arg for id in ids for arg in ("-f", f"ids[]={id}")))
    try:
        lacking = incomplete(problems, "nodes")
        found = {node["id"]: {name: node[name] for name in ("additions", "deletions")} for index, node in enumerate(data["nodes"]) if node and index not in lacking}
    except UNREADABLE as error:
        raise unreadable(error) from error
    return found, [problem.message for problem in problems]


def _repo(node: dict[str, Any]) -> str:
    name: str = node["repository"]["nameWithOwner"]
    return name


UNPICKED_PULLS = Download(
    "unpicked-pulls", "the pull requests nobody is reviewing", ("repositories.graphql", "unpicked.graphql"), _fetch, _parse, _shown, notifies=False,
)
