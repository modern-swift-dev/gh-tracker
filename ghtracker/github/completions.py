"""What typing `#` or `@` in a box suggests: the issues, pull requests and people of its repository. And who a picker of
assignees or reviewers offers. Asked of GitHub as you go, and only the page keeps it. When GitHub can't be reached, `#` and
`@` suggest those of what is saved."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from ..model import ActorKind, Person, PullRequestState, StateReason, parse_person
from .command import UNREADABLE, FetchError, Gh, Problem, joined, unreadable

_NO_SUCH_NUMBER = "Could not resolve to an issue or pull request"
_NUMBER = re.compile(r"[0-9]{1,9}")  # GitHub takes no number that is longer.
_WORD = re.compile(r"\w+")
_ACTIVE_FOR = timedelta(days=30)  # After opening, commenting, reviewing or committing.
_ASKED_AT_ONCE = 10  # Logins GitHub heeds in one question about who can be assigned,
_QUESTIONS = 10  # and how many of those queries/completions.graphql asks together.


class CompletionKind(StrEnum):
    PEOPLE = "people"  # After `@`.
    REFERENCES = "references"  # After `#`.
    ASSIGNABLE = "assignable"  # In a picker of assignees or reviewers.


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


@dataclass(frozen=True)
class SavedItem:
    """What is saved of an issue or a pull request of one repository, as one of queries/ read it."""

    kind: ReferenceKind
    number: int
    node: dict[str, Any]


def saved_people(items: Iterable[SavedItem], number: int | None) -> Completions[Person]:
    """Who wrote or is assigned in those, but for bots: in the conversation `number` first, then the latest first. They are
    all that can be told without GitHub, which the page narrows to what you type."""
    people: dict[str, Person] = {}
    for item in sorted(items, key=lambda item: (item.number == number, _updated_at(item)), reverse=True):
        for node in _people_in(item.node):
            person = parse_person(node)
            if person.login not in people or person.name:  # Not everything saved names them.
                people[person.login] = person
    return Completions(tuple(people.values()), True)


def saved_references(items: Iterable[SavedItem]) -> Completions[Reference]:
    """Those, the ones changed last first, each as it was saved last. The page narrows them to what you type."""
    found: dict[int, Reference] = {}
    for item in sorted(items, key=_updated_at, reverse=True):
        if item.number not in found and "title" in item.node:  # What a review page needs besides has none.
            found[item.number] = _saved_reference(item)
    return Completions(tuple(found.values()), True)


def read_people(gh: Gh, repo: str, number: int | None, text: str, now: datetime) -> Completions[Person]:
    """Without `text`, those of the conversation `number`, then those active in the repository lately, the last one first;
    else all who can be mentioned that `text` finds. Raises FetchError."""
    try:
        return _found_people(gh, "Mentionable", "mentionableUsers", repo, text) if text else _active(gh, repo, number, now - _ACTIVE_FOR)
    except UNREADABLE as error:
        raise unreadable(error) from error


def read_assignable(gh: Gh, repo: str, text: str, now: datetime) -> Completions[Person]:
    """Without `text`, those active in the repository lately who can be assigned there, the last one first; else all who
    can be assigned that `text` finds. Raises FetchError."""
    try:
        return _found_people(gh, "Assignable", "assignableUsers", repo, text) if text else _active_assignable(gh, repo, now - _ACTIVE_FOR)
    except UNREADABLE as error:
        raise unreadable(error) from error


def _found_people(gh: Gh, operation: str, connection: str, repo: str, text: str) -> Completions[Person]:
    users = _ask_repository(gh, operation, repo, "-f", f"q={text}")[connection]
    return Completions(tuple(parse_person(node) for node in users["nodes"] if node), _is_all(users))


def _active_assignable(gh: Gh, repo: str, since: datetime) -> Completions[Person]:
    """The 100 active last, at most."""
    active = _active(gh, repo, None, since).found[: _ASKED_AT_ONCE * _QUESTIONS]
    if not active:
        return Completions((), False)
    logins = [person.login for person in active]
    asked = [part for at in range(_QUESTIONS) for part in ("-f", f"l{at}={','.join(logins[at * _ASKED_AT_ONCE:(at + 1) * _ASKED_AT_ONCE])}")]
    answers = _ask_repository(gh, "CanBeAssigned", repo, *asked).values()
    assignable = {node["login"].lower() for answer in answers for node in answer["nodes"] if node}  # Anybody, for no login.
    return Completions(tuple(person for person in active if person.login.lower() in assignable), False)


def _active(gh: Gh, repo: str, number: int | None, since: datetime) -> Completions[Person]:
    after = ("-f", f"since={since.isoformat(timespec='seconds')}")
    with ThreadPoolExecutor() as pool:
        in_issues = pool.submit(_ask_repository, gh, "InIssues", repo, *after)
        in_pulls = pool.submit(_ask_repository, gh, "InPulls", repo)
        in_commits = pool.submit(_ask_repository, gh, "InCommits", repo, *after)
        in_conversation = pool.submit(_ask_repository, gh, "InConversation", repo, "-F", f"number={number}") if number is not None else None
    done = [
        (said["createdAt"], said["author"])
        for opened in (*in_issues.result()["issues"]["nodes"], *in_pulls.result()["pullRequests"]["nodes"])
        for said in (opened, *opened["comments"]["nodes"], *opened.get("reviews", {"nodes": ()})["nodes"])
    ]
    if branch := in_commits.result()["defaultBranchRef"]:  # None without a commit.
        done += [(commit["committedDate"], commit["author"]["user"]) for commit in branch["target"]["history"]["nodes"]]
    dated = [(datetime.fromisoformat(when), who) for when, who in done if who]  # No longer on GitHub, or a bot.
    latest = sorted((one for one in dated if one[0] >= since), key=lambda one: one[0], reverse=True)
    conversation = (in_conversation.result()["issueOrPullRequest"] if in_conversation else None) or {"participants": {"nodes": ()}}
    people = {node["login"]: parse_person(node) for node in (*conversation["participants"]["nodes"], *(who for _, who in latest))}
    return Completions(tuple(people.values()), False)  # Others can be mentioned too.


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


def _updated_at(item: SavedItem) -> datetime:
    return datetime.fromisoformat(item.node["updatedAt"])


def _people_in(node: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Those an issue or a pull request names: who wrote it or in it, and who is assigned."""
    said = [node, *(one for name in ("comments", "reviews", "latestOpinionatedReviews") for one in _nodes(node, name))]
    said += [comment for thread in _nodes(node, "reviewThreads") for comment in _nodes(thread, "comments")]
    yield from (author for one in said if (author := one.get("author")) and author["__typename"] == ActorKind.USER)
    yield from _nodes(node, "assignees")


def _nodes(node: dict[str, Any], connection: str) -> list[dict[str, Any]]:
    """Of a connection, if it was read, but for those GitHub refused."""
    return [one for one in (node.get(connection) or {}).get("nodes", ()) if one]


def _saved_reference(item: SavedItem) -> Reference:
    """The lists only have open issues, and don't say so."""
    node = item.node
    if item.kind is ReferenceKind.PULL:
        return _reference({"__typename": "PullRequest", "number": item.number, "title": node["title"], "pullState": node["state"], "isDraft": node["isDraft"]})
    return _reference({"__typename": "Issue", "number": item.number, "title": node["title"], "state": node.get("state", "OPEN"), "stateReason": node.get("stateReason")})


def _ask(gh: Gh, operation: str, *variables: str) -> tuple[dict[str, Any], list[Problem]]:
    return gh.graphql("completions.graphql", "-f", f"operationName={operation}", *variables)


def _ask_repository(gh: Gh, operation: str, repo: str, *variables: str) -> dict[str, Any]:
    owner, name = repo.split("/")
    repository: dict[str, Any] = _ask(gh, operation, "-f", f"owner={owner}", "-f", f"name={name}", *variables)[0]["repository"]
    return repository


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
