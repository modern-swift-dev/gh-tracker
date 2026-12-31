"""Comments you wrote on pull requests and issues and haven't sent yet, and the issue you haven't created yet."""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Any

from .issues import TriageLabel
from .model import Place, Side, Span
from .unreadable import Unreadable, reason_of


GENERAL_COMMENT = "comment"
SUMMARY = "summary"  # Of the review.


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


@dataclass(frozen=True)
class ItemDrafts:
    """What you wrote on one pull request, or one issue: a repository never has both under one number."""

    repo: str
    number: int
    title: str = ""  # To name it once it left the page.
    comments: tuple[Draft, ...] = ()
    texts: Mapping[str, str] = field(default_factory=dict)  # The rest, by what it is for: SUMMARY, GENERAL_COMMENT, or the id of a thread you reply to.
    kind: DraftKind = DraftKind.PULL  # An issue only has a GENERAL_COMMENT.

    @property
    def unsent_comments(self) -> int:
        return len(self.comments) + len(self.texts.keys() - {SUMMARY})

    @property
    def is_empty(self) -> bool:
        return not self.comments and not self.texts


@dataclass(frozen=True)
class NewIssue:
    """The issue you wrote and haven't created yet: one at a time. One without a title and a description isn't kept:
    None stands for it."""

    repo: str  # `owner/name`, or empty until you pick one.
    title: str
    body: str
    label: TriageLabel | None


def new_issue_from(content: object) -> NewIssue | None:
    """As its file and its form have it. Raises ValueError, KeyError or TypeError when it isn't one."""
    if not isinstance(content, dict):
        raise TypeError(content)
    label = content["label"]
    repo, title, body = (_text(content[name]) for name in ("repository", "title", "description"))
    return NewIssue(repo, title, body, None if label is None else TriageLabel(label)) if title.strip() or body.strip() else None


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
                label = issue.label.value if issue.label else None
                _write_json(self._new_issue_path, {"repository": issue.repo, "title": issue.title, "description": issue.body, "label": label})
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
            return ItemDrafts(repo, number, _text(content["title"]), tuple(_draft(comment) for comment in content["comments"]), texts, kind)
        except FileNotFoundError:
            return ItemDrafts(repo, number)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as error:
            raise Unreadable(path, reason_of(error)) from error

    def _write(self, drafts: ItemDrafts) -> None:
        before = self._read(drafts.repo, drafts.number)
        self._write_file(drafts)
        if (before.is_empty, before.unsent_comments) != (drafts.is_empty, drafts.unsent_comments):
            self.on_changed()

    def _write_file(self, drafts: ItemDrafts) -> None:
        path = self._path(drafts.repo, drafts.number)
        if drafts.is_empty:
            path.unlink(missing_ok=True)
            return
        _write_json(path, {"kind": drafts.kind.value, "title": drafts.title, "texts": dict(drafts.texts), "comments": [_json(draft) for draft in drafts.comments]})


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
