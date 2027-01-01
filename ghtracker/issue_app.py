"""Answers the requests of an issue's page that change something: what you write, closing and reopening it, its labels,
and who it is assigned to. Those of the list's bar that labels several. And those of the form for a new issue."""

from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
from contextlib import suppress
from dataclasses import dataclass
from functools import partial

from .drafts import GENERAL_COMMENT, DraftKind, Drafts, Edit, Edited, ItemDrafts, NewIssue, Wording
from .github.command import FetchError
from .github.issue_writes import CantEdit, ChangedThere, CloseReason, IssueWrites, LabelsUnchanged, NoSuchLabel, NoSuchStatus, NotADuplicate, NotAssigned
from .github.posting import NotDone, PeopleList, PeopleUnchanged, Refused, Unread, Unreached
from .issues import IssueKey, TriageLabel
from .sending import OTHER_TAB, UNANSWERED, Keep, NotSent, Sending, not_done, not_sent, people_unchanged
from .unreadable import Unreadable

_UNREAD = "GitHub didn’t answer, and the issue couldn’t be read again. Look there before you try again."
_UNREACHED = "GitHub can’t be reached: {}"
_STATE = "state"  # Closing, reopening and the status, for Sending: the comment is GENERAL_COMMENT.
_LABELS = "labels"
_ASSIGNMENT = "assignment"
_NEW_ISSUE = "new-issue"  # In the place of an address, for Sending: there is one new issue at a time.
_NOT_AN_ISSUE = "“{}” isn’t an issue: write its number, owner/name#12, or its address on GitHub."
_CHANGED = "This changed on GitHub since you started, so nothing was sent. Replace it, or cancel."
_NOT_EDITED = "GitHub didn’t answer, and your edit can’t be found there. It may still show: look there before you save it again."
_NOT_CREATED = "GitHub didn’t answer, and the issue can’t be found there. It may be there all the same: look there before you create it again."


class NotClosed(NotSent):
    """Your comment was sent, and why the issue isn't closed, as far as can be told."""


@dataclass(kw_only=True)
class NotReplaced(NotSent):
    """What you edited changed on GitHub since you started."""

    now: Wording


class Issues:
    def __init__(self, writes: IssueWrites, drafts: Drafts) -> None:
        self._writes = writes
        self._drafts = drafts
        self._sending = Sending()

    def new_issue(self) -> NewIssue | None:
        """The one you haven't created yet. Raises Unreadable."""
        return self._drafts.new_issue()

    def save_new_issue(self, issue: NewIssue | None, was: Collection[NewIssue | None]) -> None:
        """Keeps it, in the place of one of `was`. Raises NotSent when there is another."""
        if not self._drafts.save_new_issue(issue, was):
            raise NotSent(OTHER_TAB)

    def create(self, issue: NewIssue | None, was: Collection[NewIssue | None], labels: Sequence[str]) -> tuple[IssueKey, str]:
        """Creates it with those labels and its assignees, saved in the place of one of `was`, and forgets it once it is
        created. Returns it, and who isn't assigned to it and why, empty when all are. Raises NotSent, and keeps it."""
        with self._sending.once_at_a_time(_NEW_ISSUE, _NEW_ISSUE):
            self.save_new_issue(issue, was)
            if issue is None or not issue.title.strip():
                raise NotSent("Write a title first.")
            if not issue.repo:
                raise NotSent("Choose a repository.")
            try:
                number, unassigned = self._writes.create(issue.repo, issue.title, issue.body, labels, issue.assignees)
            except NoSuchLabel as error:
                raise NotSent(str(error)) from error
            except FetchError as error:
                raise NotSent(_UNREACHED.format(error)) from error
            except NotDone as error:
                raise not_sent(error, _NOT_CREATED) from error
            with suppress(Unreadable):  # It was created: only what is saved got damaged meanwhile, and the page says so.
                self._drafts.save_new_issue(None, (issue,))
            problem = people_unchanged(PeopleList.ASSIGNEES, PeopleUnchanged(unassigned, {}))
            return IssueKey(issue.repo, number), problem

    def drafts(self, key: IssueKey) -> ItemDrafts:
        """What you wrote there and haven't sent. Raises Unreadable, as does everything here that saves or sends what you
        write."""
        return self._drafts.of(key.repo, key.number)

    def save_text(self, key: IssueKey, title: str, text: str, was: Collection[str]) -> None:
        """Keeps your comment, in the place of one of `was`. Raises NotSent when there is another."""
        if not self._keep(key, title)(text, was):
            raise NotSent(OTHER_TAB)

    def save_edit(self, key: IssueKey, title: str, about: Edited, edit: Edit | None, was: Collection[Edit | None]) -> None:
        """Keeps your edit, in the place of one of `was`. Raises NotSent when there is another."""
        if not self._drafts.save_edit(key.repo, key.number, title, about, edit, was):
            raise NotSent(OTHER_TAB)

    def edit(self, key: IssueKey, title: str, about: Edited, edit: Edit | None, was: Collection[Edit | None]) -> None:
        """Saves your edit on GitHub, kept in the place of one of `was`, and forgets it once it is there. Raises NotSent,
        and NotReplaced, and keeps it."""
        with self._sending.once_at_a_time(key.url, f"edit {about}"):
            self.save_edit(key, title, about, edit, was)
            if edit is None:
                return
            if edit.new.title is not None and not edit.new.title.strip():
                raise NotSent("A title can’t be emptied.")
            if about is not None and not edit.new.body.strip():
                raise NotSent("A comment can’t be emptied.")
            try:
                self._writes.edit(key.repo, key.number, about, edit)
            except CantEdit as error:
                raise NotSent(str(error)) from error
            except ChangedThere as error:
                raise NotReplaced(_CHANGED, now=error.now) from error
            except FetchError as error:
                raise NotSent(_UNREACHED.format(error)) from error
            except NotDone as error:
                raise not_sent(error, _NOT_EDITED) from error
            with suppress(Unreadable):  # It was sent: only what is saved got damaged meanwhile, and the page says so.
                self._drafts.save_edit(key.repo, key.number, title, about, None, (edit,))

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
            except (FetchError, Unreached) as error:
                raise NotClosed(f"Your comment was sent, but the issue isn’t closed: {_UNREACHED.format(error)}") from error
            except Refused as error:
                raise NotClosed(f"Your comment was sent, but the issue isn’t closed: GitHub refused it: {error}") from error
            except Unread as error:
                raise NotClosed("Your comment was sent. GitHub didn’t answer about closing the issue, and it couldn’t be read again. Look there before you try again.") from error
            except NotDone as error:
                raise NotClosed("Your comment was sent. GitHub didn’t answer about closing the issue. What you see now is what it has: try again if that isn’t what you asked for.") from error

    def reopen(self, key: IssueKey) -> None:
        """Raises NotSent."""
        with self._sending.once_at_a_time(key.url, _STATE):
            self._change(partial(self._writes.reopen, key.repo, key.number))

    def set_status(self, key: IssueKey, status_id: str, duplicate: str) -> None:
        """Gives it that status. `duplicate` is what you typed of the issue it duplicates, empty for a status that asks for
        none. Raises NotSent."""
        original = IssueKey.typed(duplicate, key.repo)
        if original is None and duplicate.strip():
            raise NotSent(_NOT_AN_ISSUE.format(duplicate.strip()))
        with self._sending.once_at_a_time(key.url, _STATE):
            try:
                self._change(partial(self._writes.set_status, key.repo, key.number, status_id, original))
            except (NoSuchStatus, NotADuplicate) as error:
                raise NotSent(str(error)) from error

    def set_triage_label(self, key: IssueKey, label: TriageLabel) -> None:
        """Raises NotSent."""
        with self._sending.once_at_a_time(key.url, _LABELS):
            try:
                self._change(partial(self._writes.set_triage_label, key.repo, key.number, label))
            except NoSuchLabel as error:
                raise NotSent(str(error)) from error
            except LabelsUnchanged as error:
                raise NotSent(" ".join([f"{label.value} was added.", *not_done(error.not_removed, "remove", "removing")])) from error

    def change_labels(self, key: IssueKey, add: Sequence[str], remove: Sequence[str]) -> None:
        """Adds and removes those. Raises NotSent."""
        with self._sending.once_at_a_time(key.url, _LABELS):
            try:
                self._change(partial(self._writes.change_labels, key.repo, key.number, add, remove))
            except NoSuchLabel as error:
                raise NotSent(str(error)) from error
            except LabelsUnchanged as error:
                raise NotSent(" ".join([*not_done(error.not_added, "add", "adding"), *not_done(error.not_removed, "remove", "removing")])) from error

    def change_assignees(self, key: IssueKey, add: Sequence[str], remove: Sequence[str]) -> None:
        """Adds and removes those, by login. Raises NotSent."""
        with self._sending.once_at_a_time(key.url, _ASSIGNMENT):
            try:
                self._change(partial(self._writes.change_assignees, key.repo, key.number, add, remove))
            except PeopleUnchanged as error:
                raise NotSent(people_unchanged(PeopleList.ASSIGNEES, error)) from error

    def assign_yourself(self, key: IssueKey, assigned: bool) -> None:
        """Assigns it to you, or unassigns you. Raises NotSent."""
        with self._sending.once_at_a_time(key.url, _ASSIGNMENT):
            try:
                self._change(partial(self._writes.assign_yourself, key.repo, key.number, assigned))
            except NotAssigned as error:
                raise NotSent(str(error)) from error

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
