"""What you said of repositories, saved in the database: whether you follow one, and what its labels mean. Every open
issue of a followed repository is on the page. Until you say otherwise of one, you follow it when you administer it."""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from .database import Database
from .issues import Meaning, Meanings
from .model import Permission
from .unreadable import Unreadable, reason_of

_FOLLOWED, _LABELS = "followed", "labels"  # What is saved of a repository has either, or both.


@dataclass(frozen=True)
class Choice:
    """What you said of one repository."""

    repo: str  # `owner/name` as last seen.
    is_followed: bool | None  # None when you said nothing of that.
    labels: Mapping[str, Meaning | None] = field(default_factory=dict)  # What you said they mean, by name as written then.

    @property
    def meanings(self) -> Meanings:
        return Meanings({name.lower(): meaning for name, meaning in self.labels.items()})


@dataclass(frozen=True)
class Choices:
    """What you said, as read at one time."""

    by_id: Mapping[str, Choice]  # By the repository's id on GitHub.
    unreadable: tuple[Unreadable, ...] = ()  # What can't be read: as if you had said nothing of it.

    def follows(self, repo_id: str, permission: Permission) -> bool:
        choice = self.by_id.get(repo_id)
        return permission is Permission.ADMIN if choice is None or choice.is_followed is None else choice.is_followed

    def said(self) -> dict[str, bool]:
        """Whether you follow each repository you said that of, by id."""
        return {id: choice.is_followed for id, choice in self.by_id.items() if choice.is_followed is not None}

    def meanings(self, repo_id: str) -> Meanings:
        choice = self.by_id.get(repo_id)
        return choice.meanings if choice else Meanings()


class Followed:
    def __init__(self, database: Database) -> None:
        self._database = database

    def choices(self) -> Choices:
        with self._database.transaction() as db:
            rows = db.execute("SELECT id, repo, content FROM repositories ORDER BY repo").fetchall()
        choices: dict[str, Choice] = {}
        problems: list[Unreadable] = []
        for id, repo, content in rows:
            what = f"What you chose about {repo}, in {self._database.path},"
            try:
                saved = json.loads(content)
                if not isinstance(saved, dict):
                    raise TypeError(saved)
                if _FOLLOWED not in saved and _LABELS not in saved:
                    raise KeyError(_FOLLOWED)
            except (ValueError, KeyError, TypeError, RecursionError) as error:
                problems.append(Unreadable(what, reason_of(error)))
                continue
            # What can't be read of it doesn't hide the rest.
            is_followed = saved.get(_FOLLOWED)
            if _FOLLOWED in saved and not isinstance(is_followed, bool):
                problems.append(Unreadable(what, reason_of(TypeError(is_followed))))
                is_followed = None
            labels, problem = _read_labels(saved.get(_LABELS, {}))
            if problem:
                problems.append(Unreadable(f"What you said labels of {repo} mean, in {self._database.path},", reason_of(problem)))
            choices[id] = Choice(repo, is_followed, labels)
        return Choices(choices, tuple(problems))

    def choose(self, repo_id: str, repo: str, is_followed: bool) -> None:
        """In the place of what you said of following it before, if anything."""
        with self._changing(repo_id, repo) as saved:
            saved[_FOLLOWED] = is_followed

    def say(self, repo_id: str, repo: str, label: str, meaning: Meaning | None) -> None:
        """That the label of that name means that there, or nothing. What its name means anyway isn't kept."""
        with self._changing(repo_id, repo) as saved:
            before = saved.get(_LABELS)
            labels = {name: said for name, said in before.items() if name.lower() != label.lower()} if isinstance(before, dict) else {}
            if meaning is not Meaning.by_name(label):
                labels[label] = meaning.value if meaning else None
            saved[_LABELS] = labels

    @contextmanager
    def _changing(self, repo_id: str, repo: str) -> Iterator[dict[str, Any]]:
        """What is saved of that repository, to change. Once it says nothing, it isn't kept."""
        with self._database.transaction() as db:
            row = db.execute("SELECT content FROM repositories WHERE id = ?", (repo_id,)).fetchone()
            try:
                saved = json.loads(row[0]) if row else {}
            except (ValueError, RecursionError):
                saved = {}
            if not isinstance(saved, dict):
                saved = {}
            yield saved
            if not saved.get(_LABELS, True):
                del saved[_LABELS]
            if saved:
                db.execute("REPLACE INTO repositories (id, repo, content) VALUES (?, ?, ?)", (repo_id, repo, json.dumps(saved)))
            else:
                db.execute("DELETE FROM repositories WHERE id = ?", (repo_id,))

    def rename(self, names: Mapping[str, str]) -> None:
        """`names` are what GitHub calls repositories now, by id."""
        with self._database.transaction() as db:
            db.executemany("UPDATE repositories SET repo = ? WHERE id = ? AND repo <> ?", [(name, id, name) for id, name in names.items()])


def _read_labels(saved: object) -> tuple[dict[str, Meaning | None], Exception | None]:
    """What can be read of what is saved of labels, and why the rest can't, if some can't."""
    if not isinstance(saved, dict):
        return {}, TypeError(saved)
    labels: dict[str, Meaning | None] = {}
    problem: Exception | None = None
    for name, meaning in saved.items():
        try:
            labels[name] = None if meaning is None else Meaning(meaning)
        except (ValueError, TypeError) as error:
            problem = error
    return labels, problem
