"""Comments you wrote on pull requests and haven't sent yet."""

from __future__ import annotations

import json
import threading
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .review import Place, Side, Span


@dataclass(frozen=True)
class Draft:
    id: str  # Made up by the page.
    path: str
    span: Span | None  # None for a comment on the whole file.
    body: str
    base: str  # Where the pull request started from its base branch when it was written, and its latest commit then.
    commit: str
    code: tuple[str, ...]  # The lines it is on, as they were.


@dataclass(frozen=True)
class PullDrafts:
    """What you wrote on one pull request."""

    repo: str
    number: int
    title: str = ""  # To name it once it left the page.
    summary: str = ""
    comments: tuple[Draft, ...] = ()

    @property
    def is_empty(self) -> bool:
        return not self.comments and not self.summary.strip()


class Drafts:
    """Kept in a JSON file for each pull request, until you delete or send them."""

    def __init__(self, folder: Path) -> None:
        self._folder = folder
        self._lock = threading.Lock()

    def of(self, repo: str, number: int) -> PullDrafts:
        with self._lock:
            return self._read(repo, number)

    def all(self) -> list[PullDrafts]:
        with self._lock:
            return [self._read(f"{path.parts[-3]}/{path.parts[-2]}", int(path.stem)) for path in sorted(self._folder.glob("*/*/*.json"))]

    def save(self, repo: str, number: int, title: str, draft: Draft) -> None:
        """In the place of the one with the same id, if there is one."""
        with self._lock:
            drafts = self._read(repo, number)
            comments = drafts.comments if any(kept.id == draft.id for kept in drafts.comments) else (*drafts.comments, draft)
            self._write(replace(drafts, title=title or drafts.title, comments=tuple(draft if kept.id == draft.id else kept for kept in comments)))

    def save_summary(self, repo: str, number: int, title: str, summary: str) -> None:
        with self._lock:
            drafts = self._read(repo, number)
            self._write(replace(drafts, title=title or drafts.title, summary=summary))

    def delete(self, repo: str, number: int, id: str) -> None:
        with self._lock:
            drafts = self._read(repo, number)
            self._write(replace(drafts, comments=tuple(kept for kept in drafts.comments if kept.id != id)))

    def forget_sent(self, repo: str, number: int, sent: Sequence[Draft]) -> None:
        """Deletes those comments and the summary. One you changed while it was sent is kept."""
        with self._lock:
            drafts = self._read(repo, number)
            self._write(replace(drafts, summary="", comments=tuple(kept for kept in drafts.comments if kept not in sent)))

    def _path(self, repo: str, number: int) -> Path:
        return self._folder / repo / f"{number}.json"

    def _read(self, repo: str, number: int) -> PullDrafts:
        try:
            content = json.loads(self._path(repo, number).read_text())
        except FileNotFoundError:
            return PullDrafts(repo, number)
        return PullDrafts(repo, number, content["title"], content["summary"], tuple(_draft(comment) for comment in content["comments"]))

    def _write(self, drafts: PullDrafts) -> None:
        path = self._path(drafts.repo, drafts.number)
        if drafts.is_empty:
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"title": drafts.title, "summary": drafts.summary, "comments": [_json(draft) for draft in drafts.comments]}, indent=1))
        tmp.replace(path)


def _json(draft: Draft) -> dict[str, Any]:
    lines = {"start": place_json(draft.span.start), "end": place_json(draft.span.end)} if draft.span else None
    return {"id": draft.id, "path": draft.path, "lines": lines, "body": draft.body, "base": draft.base, "commit": draft.commit, "code": draft.code}


def _draft(content: dict[str, Any]) -> Draft:
    return Draft(content["id"], content["path"], span_from(content["lines"]), content["body"], content["base"], content["commit"], tuple(content["code"]))


def place_json(place: Place) -> dict[str, str | int]:
    return {"side": place.side.value, "line": place.line}


def span_from(content: dict[str, Any] | None) -> Span | None:
    """Raises ValueError, KeyError or TypeError when it isn't one."""
    if content is None:
        return None
    start, end = (Place(Side(content[at]["side"]), int(content[at]["line"])) for at in ("start", "end"))
    return Span(start, end)
