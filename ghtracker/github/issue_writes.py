"""What you do to issues on GitHub, under the same rules as writes.py: each write is done once it returns, and the issue
was then read again and put in the list. None of it is news to you."""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator
from contextlib import AbstractContextManager, contextmanager
from enum import Enum

from .command import FetchError, Gh
from .issues import IssueRead, putting, read_one
from .posting import Poster, Unanswered, find_said, look_for, newly_said, reading_after, same_words
from .store import Store


class CloseReason(Enum):
    """Why an issue is closed. Their values are GitHub's."""

    COMPLETED = "completed"
    NOT_PLANNED = "not_planned"


class IssueWrites:
    """Every write raises NotDone, and FetchError when the issue can't be read first: nothing was done then."""

    def __init__(self, gh: Gh, store: Store, acting_on: Callable[[Collection[str], bool], AbstractContextManager[None]]) -> None:
        """`acting_on` as for Writes."""
        self._gh = gh
        self._store = store
        self._acting_on = acting_on
        self._acted: set[str] = set()  # The ids of those something was done to here: they're on the list once open.
        self._commented: set[str] = set()  # And of those you commented on here, which a search can take a while to say.

    def comment(self, repo: str, number: int, body: str) -> None:
        with self._writing(repo, number) as (github, issue):
            is_new = newly_said(self._gh, issue.id)
            try:
                github.post(f"repos/{repo}/issues/{number}/comments", {"body": body})
            except Unanswered:
                find_said(self._gh, issue.id, lambda said: is_new(said) and same_words(said.body, body))
            self._commented.add(issue.id)
            self._acted.add(issue.id)

    def close(self, repo: str, number: int, reason: CloseReason) -> None:
        self._set_state(repo, number, is_open=False, reason=reason.value)

    def reopen(self, repo: str, number: int) -> None:
        self._set_state(repo, number, is_open=True, reason="reopened")

    def _set_state(self, repo: str, number: int, is_open: bool, reason: str) -> None:
        with self._writing(repo, number) as (github, issue):
            try:
                github.post(f"repos/{repo}/issues/{number}", {"state": "open" if is_open else "closed", "state_reason": reason}, "PATCH")
            except Unanswered:
                look_for(self._gh, lambda: self._found_as(repo, number, is_open, reason))
            self._acted.add(issue.id)

    def _found_as(self, repo: str, number: int, is_open: bool, reason: str) -> IssueRead | None:
        """The issue, when it has that state for that reason. Raises FetchError."""
        issue = self._reread(repo, number)
        return issue if (issue.is_open, issue.state_reason) == (is_open, reason) else None

    @contextmanager
    def _writing(self, repo: str, number: int) -> Iterator[tuple[Poster, IssueRead]]:
        """The way to post anything about it. It is read first, in two tries, for its id and so that what happened to it
        since the last fetch doesn't pass for what you do, and again whatever GitHub answers. Raises FetchError when it
        can't be read first, and Unread when neither the write nor the reading after it was answered."""
        try:
            issue = self._reread(repo, number)
        except FetchError:
            issue = self._reread(repo, number)
        with self._acting_on([issue.id], False), reading_after(lambda: self._try_reread(repo, number), lambda: self._try_reread(repo, number)):
            yield Poster(self._gh), issue

    def _reread(self, repo: str, number: int) -> IssueRead:
        """Reads it and puts it in the list. Raises FetchError."""
        asked = self._store.ask()
        issue = read_one(self._gh, repo, number)
        self._store.put_in_saved(issue.id, putting(issue, is_commented=issue.id in self._commented, is_added=issue.id in self._acted), asked)
        return issue

    def _try_reread(self, repo: str, number: int) -> bool:
        """Returns whether it could: when that fails, the next fetch does it."""
        try:
            self._reread(repo, number)
        except FetchError:
            return False
        return True
