"""Comments you wrote on pull requests and issues and haven't sent yet, edits of an issue you haven't saved on GitHub, and
the issue you haven't created yet."""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Any

from .model import Place, Side, Span
from .unreadable import Unreadable, reason_of


GENERAL_COMMENT = "comment"
SUMMARY = "summary"  # Of the review.
_ISSUE_EDIT = "issue"  # In the file, beside the edits by their comment's id.


@dataclass(frozen=True)
class Draft:
    id: str  # Made up by the page.
    path: str
    span: Span | None  # None for a comment on the whole file.
    body: str
    base: str  # Where the pull request started from its base branch when it was written, and its latest commit then.
    commit: str
    code: tuple[str, ...]  # The lines it is on, as they were.


class DraftKind(Enum):
    """What the drafts are written on."""

    PULL = "pull"
    ISSUE = "issue"


class Field(Enum):
    """A text of an issue or a comment. Their values are GitHub's."""

    TITLE = "title"
    BODY = "body"


@dataclass(frozen=True)
class Wording:
    """What an issue or a comment says, the text in Markdown."""

    title: str | None  # None for a comment, which has none.
    body: str

    @property
    def fields(self) -> dict[Field, str]:
        return ({} if self.title is None else {Field.TITLE: self.title}) | {Field.BODY: self.body}


@dataclass(frozen=True)
class Edit:
    """What you are changing of an issue or a comment. One that says what it said already isn't kept: None stands for it."""

    new: Wording
    since: Wording  # What it said on GitHub when you started.

    @property
    def changes(self) -> dict[Field, str]:
        since = self.since.fields
        return {field: text for field, text in self.new.fields.items() if not same_text(field, text, since[field])}


type Edited = int | None  # What an edit is of: a comment, by its databaseId, or None for the issue itself.


def unix_lines(text: str) -> str:
    """GitHub keeps the line ends of whoever wrote a text, and a browser has only one kind."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def same_text(field: Field, one: str, other: str) -> bool:
    """Whether a field says the same with either: but for line ends and what is blank at the end, as spaces at the start
    can make a code block. Around a title they say nothing."""
    trimmed = str.strip if field is Field.TITLE else str.rstrip
    return trimmed(unix_lines(one)) == trimmed(unix_lines(other))


@dataclass(frozen=True)
class ItemDrafts:
    """What you wrote on one pull request, or one issue: a repository never has both under one number."""

    repo: str
    number: int
    title: str = ""  # To name it once it left the page.
    comments: tuple[Draft, ...] = ()
    texts: Mapping[str, str] = field(default_factory=dict)  # The rest, by what it is for: SUMMARY, GENERAL_COMMENT, or the id of a thread you reply to.
    kind: DraftKind = DraftKind.PULL  # An issue only has a GENERAL_COMMENT, and edits.
    edits: Mapping[Edited, Edit] = field(default_factory=dict)

    @property
    def unsent_comments(self) -> int:
        return len(self.comments) + len(self.texts.keys() - {SUMMARY})

    @property
    def unsent_edits(self) -> int:
        return len(self.edits)

    @property
    def is_empty(self) -> bool:
        return not self.comments and not self.texts and not self.edits


@dataclass(frozen=True)
class NewIssue:
    """The issue you wrote and haven't created yet: one at a time. One without a title and a description isn't kept:
    None stands for it."""

    repo: str  # `owner/name`, or empty until you pick one.
    title: str
    body: str
    labels: tuple[str, ...]  # Their names. Those of another repository are kept, in case you go back to it.
    assignees: tuple[str, ...] = ()  # Their logins, of that repository.


def new_issue_from(content: object) -> NewIssue | None:
    """As its file and its form have it. Raises ValueError, KeyError or TypeError when it isn't one."""
    if not isinstance(content, dict):
        raise TypeError(content)
    if "labels" in content:
        labels = content["labels"]
    else:  # One saved when you could pick a single label.
        labels = [] if content["label"] is None else [content["label"]]
    assignees = content.get("assignees", [])  # None saved before they could be picked.
    if not isinstance(labels, list) or not isinstance(assignees, list):
        raise TypeError(content)
    repo, title, body = (_text(content[name]) for name in ("repository", "title", "description"))
    return NewIssue(repo, title, body, tuple(map(_text, labels)), tuple(map(_text, assignees))) if title.strip() or body.strip() else None


class Drafts:
    """Kept in a JSON file for each pull request and issue, and one for the new issue, until you delete or send them.
    Everything but `all` raises Unreadable when that file is damaged, and leaves it as it is."""

    def __init__(self, folder: Path) -> None:
        self._folder = folder
        self._new_issue_path = folder / "new-issue.json"
        self._lock = threading.Lock()
        self.on_changed: Callable[[], None] = lambda: None  # Called when what the list says of them changed.

    def of(self, repo: str, number: int) -> ItemDrafts:
        with self._lock:
            return self._read(repo, number)

    def move(self, repo: str, number: int, to_repo: str, to_number: int) -> None:
        """Takes what you wrote on an issue along when GitHub now has it elsewhere. Nothing moves when there is something
        written there already, or when the file can't be read."""
        with self._lock:
            path, to = self._path(repo, number), self._path(to_repo, to_number)
            if to.exists() or not path.exists():
                return
            try:
                self._read(repo, number)
            except Unreadable:
                return
            to.parent.mkdir(parents=True, exist_ok=True)
            path.rename(to)
            self.on_changed()

    def all(self) -> tuple[list[ItemDrafts], list[Unreadable]]:
        """And the files that can't be read."""
        found: list[ItemDrafts] = []
        problems: list[Unreadable] = []
        with self._lock:
            for path in sorted(self._folder.glob("*/*/*.json")):
                try:
                    if not re.fullmatch(r"[1-9][0-9]*", path.stem):
                        raise Unreadable(path, "Its name isn’t the number of a pull request.")
                    found.append(self._read(f"{path.parts[-3]}/{path.parts[-2]}", int(path.stem)))
                except Unreadable as problem:
                    problems.append(problem)
            try:
                self._read_new_issue()
            except Unreadable as problem:
                problems.append(problem)
        return found, problems

    def new_issue(self) -> NewIssue | None:
        with self._lock:
            return self._read_new_issue()

    def save_new_issue(self, issue: NewIssue | None, was: Collection[NewIssue | None]) -> bool:
        """None deletes it. Only when what is there is one of `was`, or that one. Returns whether it is there now."""
        with self._lock:
            saved = self._read_new_issue()
            if saved != issue and saved not in was:
                return False
            if issue is None:
                self._new_issue_path.unlink(missing_ok=True)
            else:
                _write_json(self._new_issue_path, {"repository": issue.repo, "title": issue.title, "description": issue.body, "labels": issue.labels, "assignees": issue.assignees})
            if (saved is None) != (issue is None):
                self.on_changed()
            return True

    def _read_new_issue(self) -> NewIssue | None:
        try:
            return new_issue_from(json.loads(self._new_issue_path.read_text()))
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as error:
            raise Unreadable(self._new_issue_path, reason_of(error)) from error

    def save(self, repo: str, number: int, title: str, draft: Draft) -> None:
        """In the place of the one with the same id, if there is one."""
        with self._lock:
            drafts = self._read(repo, number)
            comments = drafts.comments if any(kept.id == draft.id for kept in drafts.comments) else (*drafts.comments, draft)
            self._write(replace(drafts, title=title or drafts.title, comments=tuple(draft if kept.id == draft.id else kept for kept in comments)))

    def save_text(self, repo: str, number: int, title: str, about: str, text: str, was: Collection[str], kind: DraftKind = DraftKind.PULL) -> bool:
        """An empty one is deleted. Only when what is there is one of `was`, or that text. Returns whether it is there now."""
        with self._lock:
            drafts = self._read(repo, number)
            if not is_known_text(drafts.texts.get(about, ""), was, text):
                return False
            texts = {kept: other for kept, other in drafts.texts.items() if kept != about} | ({about: text} if text.strip() else {})
            self._write(replace(drafts, title=title or drafts.title, texts=texts, kind=kind))
            return True

    def save_edit(self, repo: str, number: int, title: str, about: Edited, edit: Edit | None, was: Collection[Edit | None]) -> bool:
        """Of an issue or a comment there. None deletes it. Only when what is there is one of `was`, or that one. Returns
        whether it is there now."""
        with self._lock:
            drafts = self._read(repo, number)
            saved = drafts.edits.get(about)
            if saved != edit and saved not in was:
                return False
            edits = {kept: other for kept, other in drafts.edits.items() if kept != about} | ({about: edit} if edit else {})
            self._write(replace(drafts, title=title or drafts.title, edits=edits, kind=DraftKind.ISSUE))
            return True

    def delete(self, repo: str, number: int, id: str) -> None:
        with self._lock:
            drafts = self._read(repo, number)
            self._write(replace(drafts, comments=tuple(kept for kept in drafts.comments if kept.id != id)))

    def forget_sent(self, repo: str, number: int, summary: str, sent: Sequence[Draft]) -> None:
        """Deletes that summary and those comments. One that isn't as it was sent is kept."""
        with self._lock:
            drafts = self._read(repo, number)
            self._write(replace(drafts, texts={about: text for about, text in drafts.texts.items() if (about, text) != (SUMMARY, summary)}, comments=tuple(kept for kept in drafts.comments if kept not in sent)))

    def _path(self, repo: str, number: int) -> Path:
        """Where they are, in whichever capitals: GitHub ignores them, and an address can have others than the list."""
        return next(self._folder.glob(f"{repo}/{number}.json", case_sensitive=False), self._folder / repo / f"{number}.json")

    def _read(self, repo: str, number: int) -> ItemDrafts:
        """Raises Unreadable for a damaged file: taken for an empty one, the next save would overwrite what is left of it."""
        path = self._path(repo, number)
        try:
            content = json.loads(path.read_text())
            texts = {about: _text(text) for about, text in content["texts"].items()}
            kind = DraftKind(content.get("kind", DraftKind.PULL.value))  # Those saved before issues had any don't say.
            edits: dict[Edited, Edit] = {}
            for key, saved in content.get("edits", {}).items():  # Files saved before there were any don't have it.
                about = None if key == _ISSUE_EDIT else int(key)
                if edit := edit_from(saved, about):
                    edits[about] = edit
            return ItemDrafts(repo, number, _text(content["title"]), tuple(_draft(comment) for comment in content["comments"]), texts, kind, edits)
        except FileNotFoundError:
            return ItemDrafts(repo, number)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as error:
            raise Unreadable(path, reason_of(error)) from error

    def _write(self, drafts: ItemDrafts) -> None:
        before = self._read(drafts.repo, drafts.number)
        self._write_file(drafts)
        if (before.is_empty, before.unsent_comments, before.unsent_edits) != (drafts.is_empty, drafts.unsent_comments, drafts.unsent_edits):
            self.on_changed()

    def _write_file(self, drafts: ItemDrafts) -> None:
        path = self._path(drafts.repo, drafts.number)
        if drafts.is_empty:
            path.unlink(missing_ok=True)
            return
        edits = {_ISSUE_EDIT if about is None else str(about): edit_json(edit) for about, edit in drafts.edits.items()}
        content = {"kind": drafts.kind.value, "title": drafts.title, "texts": dict(drafts.texts), "comments": [_json(draft) for draft in drafts.comments]}
        _write_json(path, content | ({"edits": edits} if edits else {}))


def edit_from(content: object, about: Edited) -> Edit | None:
    """As its file and its form have it. Raises ValueError, KeyError or TypeError when it isn't one of `about`."""
    if not isinstance(content, dict):
        raise TypeError(content)
    edit = Edit(_wording(content, about), _wording(content["since"], about))
    return edit if edit.changes else None


def edit_json(edit: Edit) -> dict[str, Any]:
    return wording_json(edit.new) | {"since": wording_json(edit.since)}


def wording_json(wording: Wording) -> dict[str, str | None]:
    return {"title": wording.title, "body": wording.body}


def _wording(content: dict[str, Any], about: Edited) -> Wording:
    title = content["title"]
    if (title is None) != (about is not None):
        raise ValueError(content)
    return Wording(None if title is None else _text(title), _text(content["body"]))


def _write_json(path: Path, content: dict[str, Any]) -> None:
    """Replaces the file at once, so it's never seen half-written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(content, indent=1))
    tmp.replace(path)


def is_known_text(saved: str, was: Collection[str], text: str) -> bool:
    """Whether what is saved is one of the texts a page can have saved, or the one it saves now. All empty ones are alike:
    there is none."""
    return saved in {known if known.strip() else "" for known in (*was, text)}


def _json(draft: Draft) -> dict[str, Any]:
    lines = {"start": place_json(draft.span.start), "end": place_json(draft.span.end)} if draft.span else None
    return {"id": draft.id, "path": draft.path, "lines": lines, "body": draft.body, "base": draft.base, "commit": draft.commit, "code": draft.code}


def _draft(content: dict[str, Any]) -> Draft:
    id, path, body, base, commit = (_text(content[name]) for name in ("id", "path", "body", "base", "commit"))
    return Draft(id, path, span_from(content["lines"]), body, base, commit, tuple(map(_text, content["code"])))


def _text(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError(value)
    return value


def place_json(place: Place) -> dict[str, str | int]:
    return {"side": place.side.value, "line": place.line}


def span_from(content: dict[str, Any] | None) -> Span | None:
    """Raises ValueError, KeyError or TypeError when it isn't one."""
    if content is None:
        return None
    start, end = (Place(Side(content[at]["side"]), int(content[at]["line"])) for at in ("start", "end"))
    return Span(start, end)
