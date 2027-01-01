"""What every write to GitHub needs: posting it, telling a refusal from a lost answer, and looking for what was asked
for when the answer is lost. Each write is done once it returns; otherwise it raises Refused or Unanswered."""

from __future__ import annotations

import json
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from typing import Any

from ..model import Said, parse_said
from .command import UNREADABLE, FetchError, Gh, unreadable

_LOOKS = 3  # How many times what was asked for is looked for, at most.
_LOOK_WAIT_SECONDS = 1.0  # GitHub can take a moment to show it.


class NotDone(Exception):
    """Why GitHub didn't do something, as far as can be told."""


class Refused(NotDone):
    """Nothing was done, for that reason: GitHub said no or, as Unreached, couldn't be reached."""

    def __init__(self, reason: str, status: int | None = None, answer: bytes = b"") -> None:
        super().__init__(reason)
        self.status = status  # Of its HTTP answer.
        self.answer = answer


class Unreached(Refused):
    """GitHub couldn't be reached at all, so nothing was sent, and nothing is to be looked for there."""


class Unanswered(NotDone):
    """GitHub's answer was lost, and what was asked for can't be found there. It may be done all the same."""


class Unread(Unanswered):
    """And what it was asked about couldn't be read again since: the page doesn't show whether it was done."""


class Ignored(NotDone):
    """GitHub took the request and left things as they were, without saying why."""


class PeopleList(Enum):
    """A list of people that you change: those assigned to an issue or a pull request, and those asked to review one. Each
    has its address under the repository's, what its body calls the logins, and what GitHub's answer calls the list."""

    ASSIGNEES = "issues/{}/assignees", "assignees", "assignees"
    REVIEWERS = "pulls/{}/requested_reviewers", "reviewers", "requested_reviewers"

    def __init__(self, address: str, sent: str, answered: str) -> None:
        self.address = address
        self.sent = sent
        self.answered = answered


@dataclass
class PeopleUnchanged(Exception):
    """What was asked about these people isn't done, as far as can be told. The rest is."""

    not_added: dict[str, NotDone]  # Why, by login.
    not_removed: dict[str, NotDone]


class Poster:
    """Posts to GitHub. Only what keeps your own writes out of notifications makes one."""

    def __init__(self, gh: Gh) -> None:
        self._gh = gh
        self.may_have_posted = False  # Whether GitHub took something given to `post`, or its answer about it was lost.

    def post(self, address: str, body: dict[str, Any], method: str = "POST") -> bytes:
        """Raises NotDone."""
        try:
            answer = self._gh.post((address,), body, method)
        except FetchError as error:
            why = _not_done(error)
            self.may_have_posted |= isinstance(why, Unanswered)
            raise why from error
        self.may_have_posted = True
        return answer

    def mutate(self, operation: str, **variables: Any) -> dict[str, Any]:
        """Runs one of the operations of queries/send.graphql. Raises NotDone."""
        try:
            return self._gh.mutate(operation, **variables)
        except FetchError as error:
            raise _not_done(error) from error
        except UNREADABLE as error:
            raise Unanswered(str(unreadable(error))) from error


@contextmanager
def reading_after(after_failure: Callable[[], bool], after_success: Callable[[], object]) -> Iterator[None]:
    """Reads again what a write changes, whatever GitHub answers. `after_failure` returns whether it could: without that,
    an unanswered write raises Unread."""
    try:
        yield
    except Unanswered as error:
        if after_failure():
            raise
        raise Unread(str(error)) from error
    except BaseException:
        after_failure()
        raise
    after_success()


def look_for[T](gh: Gh, find: Callable[[], T | None]) -> T:
    """What `find` finds of what was asked for, looked for a few times as GitHub can take a moment to show it. Raises
    Unanswered when it can't be found."""
    for attempt in range(_LOOKS):
        if attempt:
            gh.wait(_LOOK_WAIT_SECONDS)
        try:
            if found := find():
                return found
        except FetchError:
            pass
    raise Unanswered("It can't be found there.")


def change_people(
    gh: Gh, poster: Poster, which: PeopleList, repo: str, number: int, add: Sequence[str], remove: Sequence[str], read: Callable[[], Collection[str]]
) -> PeopleUnchanged | None:
    """Removes those, then adds those, by login, and leaves the others: replacing the whole list would undo what somebody
    else does meanwhile. Removing first makes room where GitHub takes only so many. `read` gives the logins on the list
    now, to look for what a lost answer was about. Returns what isn't done, if something isn't."""
    address = f"repos/{repo}/{which.address.format(number)}"

    def send(method: str, logins: Sequence[str], is_added: bool) -> dict[str, NotDone]:
        def are_so(there: Collection[str]) -> list[str]:
            """Those of `logins` that are as asked."""
            known = {login.lower() for login in there}
            return [login for login in logins if (login.lower() in known) is is_added]

        if not logins:
            return {}
        try:
            try:
                answer = poster.post(address, {which.sent: list(logins)}, method)
                done = are_so([one["login"] for one in json.loads(answer)[which.answered]])
            except (Unanswered, *UNREADABLE):
                look_for(gh, lambda: len(are_so(read())) == len(logins))
                return {}
        except NotDone as error:
            return dict.fromkeys(logins, error)
        return {login: Ignored() for login in logins if login not in done}  # It ignores, silently, what you may not do.

    not_removed = send("DELETE", remove, False)
    not_added = send("POST", add, True)
    return PeopleUnchanged(not_added, not_removed) if not_added or not_removed else None


def find_said(gh: Gh, about: str, fits: Callable[[Said], bool]) -> Said:
    """What you said on `about`, a pull request, an issue or a thread, and GitHub's answer was lost about. Raises
    Unanswered when it can't be found."""
    return look_for(gh, lambda: next(filter(fits, said_on(gh, about)), None))


def newly_said(gh: Gh, about: str) -> Callable[[Said], bool]:
    """Tells what you say there from now on from what you said before. Nothing is new when GitHub can't be read now: it
    couldn't be told apart."""
    try:
        before = {said.id for said in said_on(gh, about)}
    except FetchError:
        return lambda said: False
    return lambda said: said.id not in before


def said_on(gh: Gh, about: str) -> tuple[Said, ...]:
    """What you said last there. Raises FetchError."""
    data, _ = gh.graphql("sent.graphql", "-f", f"id={about}")
    try:
        return parse_said(data["node"])
    except UNREADABLE as error:
        raise unreadable(error) from error


def same_words(one: str, other: str) -> bool:
    """GitHub can change the spaces around a text."""
    return one.split() == other.split()


def _not_done(error: FetchError) -> NotDone:
    if error.is_unreached:
        return Unreached(str(error))
    return Refused(str(error), error.status, error.output) if error.is_refusal else Unanswered(str(error))
