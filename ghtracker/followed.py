"""What you said of repositories, saved in the database: whether you follow one. Every open issue of a followed repository
is on the page. Until you say otherwise of one, you follow it when you administer it."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass

from .database import Database
from .model import Permission
from .unreadable import Unreadable, reason_of


@dataclass(frozen=True)
class Choice:
    """What you said of one repository."""

    repo: str  # `owner/name` as last seen.
    is_followed: bool


@dataclass(frozen=True)
class Choices:
    """What you said, as read at one time."""

    by_id: Mapping[str, Choice]  # By the repository's id on GitHub.
    unreadable: tuple[Unreadable, ...] = ()  # Those that can't be read: as if you had said nothing.

    def follows(self, repo_id: str, permission: Permission) -> bool:
        choice = self.by_id.get(repo_id)
        return choice.is_followed if choice else permission is Permission.ADMIN

    def said(self) -> dict[str, bool]:
        """Whether you follow each repository you said something of, by id."""
        return {id: choice.is_followed for id, choice in self.by_id.items()}


class Followed:
    def __init__(self, database: Database) -> None:
        self._database = database

    def choices(self) -> Choices:
        with self._database.transaction() as db:
            rows = db.execute("SELECT id, repo, content FROM repositories ORDER BY repo").fetchall()
        choices: dict[str, Choice] = {}
        problems: list[Unreadable] = []
        for id, repo, content in rows:
            try:
                is_followed = json.loads(content)["followed"]
                if not isinstance(is_followed, bool):
                    raise TypeError(is_followed)
            except (ValueError, KeyError, TypeError, RecursionError) as error:
                problems.append(Unreadable(f"What you chose about {repo}, in {self._database.path},", reason_of(error)))
            else:
                choices[id] = Choice(repo, is_followed)
        return Choices(choices, tuple(problems))

    def choose(self, repo_id: str, repo: str, is_followed: bool) -> None:
        """In the place of what you said of it before, if anything."""
        with self._database.transaction() as db:
            db.execute("REPLACE INTO repositories (id, repo, content) VALUES (?, ?, ?)", (repo_id, repo, json.dumps({"followed": is_followed})))

    def rename(self, names: Mapping[str, str]) -> None:
        """`names` are what GitHub calls repositories now, by id."""
        with self._database.transaction() as db:
            db.executemany("UPDATE repositories SET repo = ? WHERE id = ? AND repo <> ?", [(name, id, name) for id, name in names.items()])
