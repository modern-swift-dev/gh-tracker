"""What you do to issues on GitHub, under the same rules as writes.py: each write is done once it returns, and the issue
was then read again and put in the list. None of it is news to you."""

from __future__ import annotations

import json
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import dataclass
from enum import Enum
from http import HTTPStatus
from urllib.parse import quote

from ..drafts import Edit, Edited, Field, Wording, same_text
from ..issues import IssueKey, Meaning
from ..model import StatusKey
from .command import UNREADABLE, FetchError, Gh, unreadable
from .issue import IssueDetails, IsPullRequest, read_issue, read_labels
from .issues import IssueRead, putting, read_one
from .posting import Ignored, NotDone, PeopleList, PeopleUnchanged, Poster, Refused, Unanswered, change_people, find_said, look_for, newly_said, reading_after, same_words
from .store import Store


class CloseReason(Enum):
    """Why an issue is closed. Their values are GitHub's."""

    COMPLETED = "completed"
    NOT_PLANNED = "not_planned"


class NoSuchLabel(Exception):
    """The repository doesn't have them: nothing was done."""

    def __init__(self, *names: str) -> None:
        super().__init__(f"This repository has no {' and '.join(names)} label{'s' if len(names) > 1 else ''}.")


class NoLabelMeans(NoSuchLabel):
    """No label of the repository that you may put there has that meaning: nothing was done."""

    def __init__(self, meaning: Meaning) -> None:
        Exception.__init__(self, f"This repository has no label that means “{meaning.title}”.")


class NoSuchStatus(Exception):
    """The repository doesn't have it: nothing was done."""

    def __init__(self) -> None:
        super().__init__("This repository doesn’t have that status anymore.")


class NotADuplicate(Exception):
    """What you named can't be the issue it duplicates: nothing was done."""


class CantEdit(Exception):
    """You may not edit it, or it isn't there anymore: nothing was done."""


@dataclass
class ChangedThere(Exception):
    """What you are about to replace isn't what you started from anymore: nothing was done."""

    now: Wording


@dataclass(frozen=True)
class _Opened:
    """One of your latest issues in a repository."""

    id: str
    number: int
    title: str
    body: str


@dataclass
class LabelsUnchanged(Exception):
    """What was asked about these labels isn't done, as far as can be told. The rest is."""

    not_added: dict[str, NotDone]  # Why, by name.
    not_removed: dict[str, NotDone]
    added: str = ""  # The triage label that was put on, when one was set.


class NotAssigned(Exception):
    """GitHub took the request and left the assignees as they were."""


class IssueWrites:
    """Every write raises NotDone, and FetchError when the issue can't be read first: nothing was done then."""

    def __init__(
        self, gh: Gh, store: Store, acting_on: Callable[[Collection[str], bool], AbstractContextManager[None]],
        keeping_snoozed: Callable[[str, Callable[[], IssueRead]], AbstractContextManager[None]],
        opening: Callable[[str], AbstractContextManager[Callable[[str], None]]],
    ) -> None:
        """`acting_on` as for Writes. `keeping_snoozed` is put around each write, with the issue's id and what gives it as it
        was read last. `opening` is put around creating one, as Watch.opening."""
        self._gh = gh
        self._store = store
        self._acting_on = acting_on
        self._keeping_snoozed = keeping_snoozed
        self._opening = opening
        self._last_read: dict[str, IssueRead] = {}  # By id.
        self._acted: set[str] = set()  # The ids of those something was done to here: they're on the list once open.
        self._commented: set[str] = set()  # And of those you commented on here, which a search can take a while to say.

    def create(self, repo: str, title: str, body: str, labels: Sequence[str], assignees: Sequence[str]) -> tuple[int, dict[str, NotDone]]:
        """Returns its number, and why each of `assignees` that isn't assigned to it, as far as can be told, isn't.
        Creates no label: raises NoSuchLabel."""
        names = _spelled(labels, self._labels_of(repo)) if labels else []
        before = {issue.id for issue in self._latest(repo)}

        def is_it(issue: _Opened) -> bool:
            return issue.id not in before and same_words(issue.title, title) and same_words(issue.body, body)

        with self._opening(repo) as opened:
            assigned: list[str] | None = None  # Those GitHub says it has, once it does.
            try:
                asked = {"title": title, "body": body, "labels": names} | ({"assignees": list(assignees)} if assignees else {})
                answer = json.loads(Poster(self._gh).post(f"repos/{repo}/issues", asked))
                id, number = str(answer["node_id"]), int(answer["number"])
                if assignees:
                    assigned = [one["login"] for one in answer["assignees"]]
            except (Unanswered, *UNREADABLE):
                found_there = look_for(self._gh, lambda: next(filter(is_it, self._latest(repo)), None))
                id, number = found_there.id, found_there.number
            opened(id)
            self._acted.add(id)
            with self._acting_on([id], False):
                self._read_again(repo, number)
        return number, self._not_assigned(repo, number, assignees, assigned)

    def comment(self, repo: str, number: int, body: str) -> None:
        with self._writing(repo, number) as (github, issue):
            is_new = newly_said(self._gh, issue.id)
            try:
                github.post(f"repos/{repo}/issues/{number}/comments", {"body": body})
            except Unanswered:
                find_said(self._gh, issue.id, lambda said: is_new(said) and same_words(said.body, body))
            self._commented.add(issue.id)
            self._acted.add(issue.id)

    def edit(self, repo: str, number: int, about: Edited, edit: Edit) -> None:
        """Writes the texts you changed, and no other. Raises CantEdit, and ChangedThere when one of them isn't as it was on
        GitHub. It has no conditional write: what changes there between the check and the write is overwritten."""
        with self._writing(repo, number) as (github, issue):
            there = self._wording(repo, number, about)
            if there is None:
                raise CantEdit("GitHub doesn’t let you edit this issue." if about is None else "This comment can’t be edited anymore: it was deleted, or GitHub doesn’t let you.")
            current, since = there.fields, edit.since.fields
            # What GitHub has already is done.
            new = {field: text for field, text in edit.changes.items() if not same_text(field, text, current[field])}
            if any(not same_text(field, current[field], since[field]) for field in new):
                raise ChangedThere(there)
            if new:
                address = f"repos/{repo}/issues/{number}" if about is None else f"repos/{repo}/issues/comments/{about}"
                try:
                    github.post(address, {field.value: text for field, text in new.items()}, "PATCH")
                except Unanswered:
                    look_for(self._gh, lambda: self._found_saying(repo, number, about, new))
            self._acted.add(issue.id)

    def close(self, repo: str, number: int, reason: CloseReason) -> None:
        self._set_state(repo, number, reason)

    def reopen(self, repo: str, number: int) -> None:
        self._set_state(repo, number, None)

    def set_status(self, repo: str, number: int, status_id: str, original: IssueKey | None) -> None:
        """Gives it that status of its repository, which closes or reopens it when the status calls for it. `original` is
        the issue it duplicates, for the status that says it does. Raises NoSuchStatus and NotADuplicate."""
        found = self._details(repo, number)
        status = next((one for one in found.statuses if one.id == status_id), None)
        if status is None:
            raise NoSuchStatus
        original_id = self._original_id(original, found.id) if status.key is StatusKey.DUPLICATE else None
        with self._writing(repo, number) as (github, issue):
            try:
                github.mutate("SetStatus", issue=issue.id, status=status.id, **({"duplicate": original_id} if original_id else {}))
            except Unanswered:
                look_for(self._gh, lambda: self._found_with_status(repo, number, status.id, original_id))
            self._acted.add(issue.id)

    def set_triage_label(self, repo: str, number: int, meaning: Meaning) -> None:
        """Puts the repository's first label that means that in the place of every other triage label, and leaves the
        other labels. Creates none: raises NoLabelMeans. Raises LabelsUnchanged when it was added and others stayed."""
        own = read_labels(self._gh, repo)
        meanings = self._store.followed.choices().meanings(own.repo_id)
        name = meanings.first(meaning, (label.name for label in own.to_put_on))
        if name is None:
            raise NoLabelMeans(meaning)
        found = self._details(repo, number)
        with self._writing(repo, number) as (github, issue):
            self._add_labels(github, repo, number, [name])
            self._acted.add(issue.id)
            others = [other.name for other in found.labels if other.name.lower() != name.lower() and meanings.of(other.name)]
            kept = self._remove_labels(github, repo, number, others)
        if kept:
            raise LabelsUnchanged({}, kept, name)

    def change_labels(self, repo: str, number: int, add: Sequence[str], remove: Sequence[str]) -> None:
        """Adds and removes those, by name in whichever capitals, and leaves the other labels. Creates none: raises
        NoSuchLabel, and changes nothing, when the repository hasn't one of them. Raises LabelsUnchanged."""
        own = self._labels_of(repo)
        added, removed = _spelled(add, own), _spelled(remove, own)
        not_added: dict[str, NotDone] = {}
        with self._writing(repo, number) as (github, issue):
            if added:
                try:
                    self._add_labels(github, repo, number, added)
                except NotDone as error:
                    not_added = dict.fromkeys(added, error)
            not_removed = self._remove_labels(github, repo, number, removed)
            if len(not_added) < len(added) or len(not_removed) < len(removed):
                self._acted.add(issue.id)
        if not_added or not_removed:
            raise LabelsUnchanged(not_added, not_removed)

    def change_assignees(self, repo: str, number: int, add: Sequence[str], remove: Sequence[str]) -> None:
        """Adds and removes those, by login, and leaves the others. Raises PeopleUnchanged."""
        with self._writing(repo, number) as (github, issue):
            unchanged = self._change_assignees(github, repo, number, add, remove)
            if not unchanged or len(unchanged.not_added) < len(add) or len(unchanged.not_removed) < len(remove):
                self._acted.add(issue.id)
        if unchanged:
            raise unchanged

    def assign_yourself(self, repo: str, number: int, assigned: bool) -> None:
        """Adds you to its assignees, or removes you. Raises NotAssigned."""
        viewer = self._details(repo, number).viewer
        with self._writing(repo, number) as (github, issue):
            if unchanged := self._change_assignees(github, repo, number, [viewer] if assigned else [], [] if assigned else [viewer]):
                [why] = (unchanged.not_added | unchanged.not_removed).values()
                if isinstance(why, Ignored):
                    raise NotAssigned(f"GitHub didn’t {'assign' if assigned else 'unassign'} you. You may not be allowed to in this repository.")
                raise why
            self._acted.add(issue.id)

    def _change_assignees(self, github: Poster, repo: str, number: int, add: Sequence[str], remove: Sequence[str]) -> PeopleUnchanged | None:
        return change_people(self._gh, github, PeopleList.ASSIGNEES, repo, number, add, remove, lambda: self._assigned(repo, number))

    def _not_assigned(self, repo: str, number: int, asked: Sequence[str], assigned: Sequence[str] | None) -> dict[str, NotDone]:
        """Of those asked for a new issue. Without `assigned`, as the answer was lost, the issue is read."""
        if not asked:
            return {}
        if assigned is None:
            try:
                assigned = self._assigned(repo, number)
            except FetchError as error:
                return dict.fromkeys(asked, Unanswered(str(error)))
        known = {login.lower() for login in assigned}
        return {login: Ignored() for login in asked if login.lower() not in known}

    def _original_id(self, original: IssueKey | None, duplicate_id: str) -> str:
        """Of the issue that the one with `duplicate_id` duplicates. Raises NotADuplicate."""
        if original is None:
            raise NotADuplicate("Say which issue this one duplicates.")
        name = f"{original.repo}#{original.number}"
        try:
            found = read_issue(self._gh, original.repo, original.number)
        except FetchError as error:
            if error.status == HTTPStatus.NOT_FOUND:
                raise NotADuplicate(f"{name} isn’t an issue on GitHub, or you can’t see it.") from error
            raise NotADuplicate(f"{name} can’t be read: {error}") from error
        if isinstance(found, IsPullRequest):
            raise NotADuplicate(f"{found.repo}#{found.number} is a pull request, not an issue.")
        if found.id == duplicate_id:
            raise NotADuplicate("An issue can’t be a duplicate of itself.")
        return found.id

    def _latest(self, repo: str) -> tuple[_Opened, ...]:
        """Your last 20 issues there, newest first. Raises FetchError."""
        owner, name = repo.split("/")
        viewer = self._store.snapshot().viewer
        data, _ = self._gh.graphql("opened.graphql", "-f", f"owner={owner}", "-f", f"name={name}", "-f", f"viewer={viewer}")
        try:
            return tuple(_Opened(node["id"], node["number"], node["title"], node["body"]) for node in data["repository"]["issues"]["nodes"] if node)
        except UNREADABLE as error:
            raise unreadable(error) from error

    def _labels_of(self, repo: str) -> dict[str, str]:
        """The names of the repository's labels, as it writes them, by their lower case. Raises FetchError."""
        return {label.name.lower(): label.name for label in read_labels(self._gh, repo).to_put_on}

    def _add_labels(self, github: Poster, repo: str, number: int, names: list[str]) -> None:
        """All at once. GitHub would create one that the repository hasn't. Raises NotDone."""
        try:
            github.post(f"repos/{repo}/issues/{number}/labels", {"labels": names})
        except Unanswered:
            look_for(self._gh, lambda: self._found_with_labels(repo, number, names, True))

    def _remove_labels(self, github: Poster, repo: str, number: int, names: list[str]) -> dict[str, NotDone]:
        """One by one: replacing the whole list would undo what somebody does to another label meanwhile. Returns why
        each of those that stayed did."""
        kept: dict[str, NotDone] = {}
        for name in names:
            try:
                self._remove_label(github, repo, number, name)
            except NotDone as error:
                kept[name] = error
        return kept

    def _remove_label(self, github: Poster, repo: str, number: int, name: str) -> None:
        """Raises NotDone."""
        try:
            github.post(f"repos/{repo}/issues/{number}/labels/{quote(name, safe='')}", {}, "DELETE")
        except Unanswered:
            look_for(self._gh, lambda: self._found_with_labels(repo, number, [name], False))
        except Refused as error:
            if error.status != HTTPStatus.NOT_FOUND:  # It was gone already.
                raise

    def _details(self, repo: str, number: int) -> IssueDetails:
        """As its page reads it. Raises FetchError."""
        found = read_issue(self._gh, repo, number)
        if isinstance(found, IsPullRequest):
            raise FetchError(f"{found.repo}#{found.number} is a pull request, not an issue.")
        return found

    def _wording(self, repo: str, number: int, about: Edited) -> Wording | None:
        """What the issue says, or a comment of it, when you can edit it. Raises FetchError."""
        issue = self._details(repo, number)
        if about is None:
            return Wording(issue.title, issue.body) if issue.can_update else None
        return next((Wording(None, comment.body) for comment in issue.own_comments if comment.id == about), None)

    def _found_saying(self, repo: str, number: int, about: Edited, texts: dict[Field, str]) -> Wording | None:
        """The issue's or the comment's, when it says those texts. Raises FetchError."""
        there = self._wording(repo, number, about)
        return there if there and all(same_text(field, there.fields[field], text) for field, text in texts.items()) else None

    def _found_with_labels(self, repo: str, number: int, names: list[str], there: bool) -> IssueDetails | None:
        """The issue, when it has all of those labels or, unless `there`, none. Raises FetchError."""
        issue = self._details(repo, number)
        on_it = {label.name.lower() for label in issue.labels}
        return issue if all((name.lower() in on_it) == there for name in names) else None

    def _assigned(self, repo: str, number: int) -> list[str]:
        """The logins of those assigned to it. Raises FetchError."""
        return [person.login for person in self._details(repo, number).assignees]

    def _found_with_status(self, repo: str, number: int, status_id: str, original_id: str | None) -> IssueDetails | None:
        """The issue, when it has that status and, with `original_id`, is a duplicate of that one. Raises FetchError."""
        issue = self._details(repo, number)
        if issue.status is None or issue.status.id != status_id:
            return None
        return issue if original_id is None or issue.duplicate_of and issue.duplicate_of.id == original_id else None

    def _set_state(self, repo: str, number: int, reason: CloseReason | None) -> None:
        """Closes it for that reason, or reopens it without one."""
        state = {"state": "closed" if reason else "open", "state_reason": _state_reason(reason)}
        with self._writing(repo, number) as (github, issue):
            try:
                github.post(f"repos/{repo}/issues/{number}", state, "PATCH")
            except Unanswered:
                look_for(self._gh, lambda: self._found_as(repo, number, reason))
            self._acted.add(issue.id)

    def _found_as(self, repo: str, number: int, reason: CloseReason | None) -> IssueRead | None:
        """The issue, when it was closed for that reason, or reopened without one. Raises FetchError."""
        issue = self._reread(repo, number)
        return issue if (issue.is_open, issue.state_reason) == (reason is None, _state_reason(reason)) else None

    @contextmanager
    def _writing(self, repo: str, number: int) -> Iterator[tuple[Poster, IssueRead]]:
        """The way to post anything about it. It is read first, in two tries, for its id and so that what happened to it
        since the last fetch doesn't pass for what you do, and again whatever GitHub answers, until what was posted shows.
        Raises FetchError when it can't be read first, and Unread when neither the write nor the reading after it was
        answered."""
        try:
            issue = self._reread(repo, number)
        except FetchError:
            issue = self._reread(repo, number)
        poster = Poster(self._gh)

        def read_what_was_done() -> None:
            if poster.may_have_posted:
                self._read_again(repo, number, issue.node["updatedAt"])
            else:
                self._try_reread(repo, number)

        with self._acting_on([issue.id], False), self._keeping_snoozed(issue.id, lambda: self._last_read[issue.id]):
            with reading_after(lambda: self._try_reread(repo, number), read_what_was_done):
                yield poster, issue

    def _reread(self, repo: str, number: int) -> IssueRead:
        """Reads it and, when GitHub left nothing out, puts it in the list: else the list keeps the last whole copy. Raises
        FetchError."""
        asked = self._store.ask()
        issue = read_one(self._gh, repo, number)
        if issue.is_whole:
            choices = self._store.followed.choices()
            self._store.put_in_saved(issue.id, putting(issue, choices, is_commented=issue.id in self._commented, is_added=issue.id in self._acted), asked)
        self._last_read[issue.id] = issue
        return issue

    def _read_again(self, repo: str, number: int, before: str | None = None) -> None:
        """Reads it after a write that worked, a few times at most: until GitHub answers and, with `before`, the issue's
        `updatedAt` isn't that one anymore, as it can take a moment to show what it took. The next fetch does the rest."""

        def shown() -> IssueRead | None:
            issue = self._reread(repo, number)
            return issue if issue.node["updatedAt"] != before else None

        with suppress(Unanswered):
            look_for(self._gh, shown)

    def _try_reread(self, repo: str, number: int) -> bool:
        """Returns whether it could: when that fails, the next fetch does it."""
        try:
            self._reread(repo, number)
        except FetchError:
            return False
        return True


def _state_reason(reason: CloseReason | None) -> str:
    """GitHub's word for why an issue is closed, or, without a reason, open again."""
    return reason.value if reason else "reopened"


def _spelled(names: Sequence[str], own: dict[str, str]) -> list[str]:
    """Those as the repository writes them, each once; `own` are its labels by their lower case. Raises NoSuchLabel for
    those it hasn't."""
    if missing := [name for name in names if name.lower() not in own]:
        raise NoSuchLabel(*missing)
    return list(dict.fromkeys(own[name.lower()] for name in names))
