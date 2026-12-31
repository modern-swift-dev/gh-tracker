"""Answers the requests of an issue's page that change something: what you write, and closing and reopening it."""

from __future__ import annotations

from collections.abc import Callable, Collection
from dataclasses import dataclass
from functools import partial

from .drafts import GENERAL_COMMENT, DraftKind, Drafts
from .github.command import FetchError
from .github.issue_writes import CloseReason, IssueWrites
from .github.posting import NotDone, Refused, Unread
from .sending import OTHER_TAB, UNANSWERED, Keep, NotSent, Sending, not_sent

_UNREAD = "GitHub didn’t answer, and the issue couldn’t be read again. Look there before you try again."
_UNREACHED = "GitHub can’t be reached: {}"
_STATE = "state"  # Closing and reopening, for Sending: the comment is GENERAL_COMMENT.


@dataclass(frozen=True)
class IssueKey:
    repo: str  # `owner/name`
    number: int

    @property
    def url(self) -> str:
        return f"https://github.com/{self.repo}/issues/{self.number}"


class NotClosed(NotSent):
    """Your comment was sent, and why the issue isn't closed, as far as can be told."""


class Issues:
    def __init__(self, writes: IssueWrites, drafts: Drafts) -> None:
        self._writes = writes
        self._drafts = drafts
        self._sending = Sending()

    def written(self, key: IssueKey) -> str:
        """The comment you haven't sent yet, or empty. Raises Unreadable, as does everything here that saves or sends
        what you write."""
        return self._drafts.of(key.repo, key.number).texts.get(GENERAL_COMMENT, "")

    def save_text(self, key: IssueKey, title: str, text: str, was: Collection[str]) -> None:
        """Keeps your comment, in the place of one of `was`. Raises NotSent when there is another."""
        if not self._keep(key, title)(text, was):
            raise NotSent(OTHER_TAB)

    def comment(self, key: IssueKey, title: str, body: str, was: Collection[str]) -> None:
        """Sends your comment, saved in the place of one of `was`. Raises NotSent, and keeps it."""
        self._sending.say(key.url, GENERAL_COMMENT, body, was, self._keep(key, title), partial(self._send, key))

    def close(self, key: IssueKey, title: str, reason: CloseReason, body: str, was: Collection[str]) -> None:
        """Closes it, after sending `body` as a comment if it isn't empty. Raises NotSent when the issue stays open with
        nothing sent, and NotClosed when the comment was sent all the same."""
        with self._sending.once_at_a_time(key.url, _STATE):
            close = partial(self._writes.close, key.repo, key.number, reason)
            if not body.strip():
                self._change(close)
                return
            self.comment(key, title, body, was)
            try:
                close()
            except Refused as error:
                raise NotClosed(f"Your comment was sent, but the issue isn’t closed: GitHub refused it: {error}") from error
            except FetchError as error:
                raise NotClosed(f"Your comment was sent, but the issue isn’t closed: {_UNREACHED.format(error)}") from error
            except Unread as error:
                raise NotClosed("Your comment was sent. GitHub didn’t answer about closing the issue, and it couldn’t be read again. Look there before you try again.") from error
            except NotDone as error:
                raise NotClosed("Your comment was sent. GitHub didn’t answer about closing the issue. What you see now is what it has: try again if that isn’t what you asked for.") from error

    def reopen(self, key: IssueKey) -> None:
        """Raises NotSent."""
        with self._sending.once_at_a_time(key.url, _STATE):
            self._change(partial(self._writes.reopen, key.repo, key.number))

    def _keep(self, key: IssueKey, title: str) -> Keep:
        return lambda text, was: self._drafts.save_text(key.repo, key.number, title, GENERAL_COMMENT, text, was, DraftKind.ISSUE)

    def _send(self, key: IssueKey, body: str) -> None:
        """Raises NotDone or NotSent."""
        try:
            self._writes.comment(key.repo, key.number, body)
        except FetchError as error:
            raise NotSent(_UNREACHED.format(error)) from error

    def _change(self, change: Callable[[], None]) -> None:
        """Raises NotSent."""
        try:
            change()
        except FetchError as error:
            raise NotSent(_UNREACHED.format(error)) from error
        except NotDone as error:
            raise not_sent(error, _UNREAD if isinstance(error, Unread) else UNANSWERED) from error
