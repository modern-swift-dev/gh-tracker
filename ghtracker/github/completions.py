"""What typing `#` or `@` in a box suggests: the issues, pull requests and people of its repository. Asked of GitHub as you
type, and only the page keeps it."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from ..model import PullRequestState, StateReason
from .command import UNREADABLE, FetchError, Gh, Problem, joined, unreadable

_NO_SUCH_NUMBER = "Could not resolve to an issue or pull request"
_NUMBER = re.compile(r"[0-9]{1,9}")  # GitHub takes no number that is longer.
_WORD = re.compile(r"\w+")


class CompletionKind(StrEnum):
    PEOPLE = "people"  # After `@`.
    REFERENCES = "references"  # After `#`.


class ReferenceKind(StrEnum):
    ISSUE = "issue"
    PULL = "pull"


class ReferenceState(StrEnum):
    OPEN = "open"
    COMPLETED = "completed"  # An issue closed as done.
    NOT_PLANNED = "not_planned"  # Closed without being done, as a duplicate too.
    DRAFT = "draft"
    MERGED = "merged"
    CLOSED = "closed"  # A pull request that wasn't merged.


@dataclass(frozen=True)
class Person:
    login: str
    name: str  # Empty without one.


@dataclass(frozen=True)
class Reference:
    """An issue or a pull request, to name by its number."""

    number: int
    title: str
    kind: ReferenceKind
    state: ReferenceState


@dataclass(frozen=True)
class Completions[T]:
    found: tuple[T, ...]
    is_all: bool  # Whether GitHub has no more of what was asked for.


def read_people(gh: Gh, repo: str, number: int | None, text: str) -> Completions[Person]:
    """Who can be mentioned: those `text` finds, or all, those of the conversation `number` first. Raises FetchError."""
    owner, name = repo.split("/")
    is_numbered = number is not None and not text
    try:
        data, _ = _ask(
            gh, "People", "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"first={10 if text else 100}", "-F", f"number={number if is_numbered else 0}",
            "-F", f"isNumbered={str(is_numbered).lower()}", *(("-f", f"q={text}") if text else ()),
        )
        repository = data["repository"]
        conversation = (repository.get("issueOrPullRequest") or {}).get("participants")
        connections = [connection for connection in (conversation, repository["mentionableUsers"]) if connection]
        people = {node["login"]: Person(node["login"], node["name"] or "") for connection in connections for node in connection["nodes"] if node}
        return Completions(tuple(people.values()), _is_all(*connections))
    except UNREADABLE as error:
        raise unreadable(error) from error


def read_references(gh: Gh, repo: str, text: str) -> Completions[Reference]:
    """Without `text`, those changed last, newest first; of digits, the one with that number; else those with the words of
    `text` in their title. Raises FetchError."""
    try:
        if not text:
            return _recent(gh, repo)
        if _NUMBER.fullmatch(text):
            return _numbered(gh, repo, int(text))
        return _titled(gh, repo, _WORD.findall(text.lower()))
    except UNREADABLE as error:
        raise unreadable(error) from error


def _recent(gh: Gh, repo: str) -> Completions[Reference]:
    owner, name = repo.split("/")
    data, _ = _ask(gh, "Recent", "-f", f"owner={owner}", "-f", f"name={name}")
    connections = [data["repository"][kind] for kind in ("issues", "pullRequests")]
    nodes = sorted((node for connection in connections for node in connection["nodes"] if node), key=lambda node: datetime.fromisoformat(node["updatedAt"]), reverse=True)
    return Completions(tuple(map(_reference, nodes)), _is_all(*connections))


def _numbered(gh: Gh, repo: str, number: int) -> Completions[Reference]:
    owner, name = repo.split("/")
    data, problems = _ask(gh, "Numbered", "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={number}")
    node = data["repository"]["issueOrPullRequest"]
    if node is not None:
        return Completions((_reference(node),), True)
    if not problems or not all(problem.message.startswith(_NO_SUCH_NUMBER) for problem in problems):
        raise FetchError(joined([problem.message for problem in problems]) or "GitHub did not say anything about it")
    return Completions((), True)


def _titled(gh: Gh, repo: str, words: Sequence[str]) -> Completions[Reference]:
    # Only words, in lower case: what you type is never a qualifier or an operator of the search.
    if not words:
        return Completions((), True)
    data, _ = _ask(gh, "Titled", "-f", f"q=repo:{repo} in:title {' '.join(words)}")
    search = data["search"]
    return Completions(tuple(_reference(node) for node in search["nodes"] if node), _is_all(search))


def _ask(gh: Gh, operation: str, *variables: str) -> tuple[dict[str, Any], list[Problem]]:
    return gh.graphql("completions.graphql", "-f", f"operationName={operation}", *variables)


def _is_all(*connections: dict[str, Any]) -> bool:
    return not any(connection["pageInfo"]["hasNextPage"] for connection in connections)


def _reference(node: dict[str, Any]) -> Reference:
    if node["__typename"] == "PullRequest":
        kind, state = ReferenceKind.PULL, PullRequestState(node["pullState"])
        if state is PullRequestState.OPEN:
            shown = ReferenceState.DRAFT if node["isDraft"] else ReferenceState.OPEN
        else:
            shown = ReferenceState.MERGED if state is PullRequestState.MERGED else ReferenceState.CLOSED
    else:
        kind = ReferenceKind.ISSUE
        if node["state"] == "OPEN":
            shown = ReferenceState.OPEN
        elif StateReason(node["stateReason"]) in (StateReason.NOT_PLANNED, StateReason.DUPLICATE):
            shown = ReferenceState.NOT_PLANNED
        else:
            shown = ReferenceState.COMPLETED
    return Reference(node["number"], node["title"], kind, shown)
