"""The labels of each repository as last read, saved in the database: the pickers and the settings page offer those when
GitHub can't be reached."""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime

from ..database import Database
from ..model import Permission
from .command import UNREADABLE, Gh
from .issue import RepositoryLabel, RepositoryLabels, read_labels


@dataclass(frozen=True)
class SavedLabels:
    """What was last read of a repository's labels."""

    repo: str  # `owner/name` as asked for then.
    labels: RepositoryLabels
    read_at: datetime


class Labels:
    def __init__(self, gh: Gh, database: Database) -> None:
        self._gh = gh
        self._database = database

    def read(self, repo: str) -> RepositoryLabels:
        """Asks GitHub, as read_labels does, and saves what it says. Raises FetchError."""
        labels = read_labels(self._gh, repo)
        content = json.dumps({"id": labels.repo_id, "permission": labels.permission.value, "labels": [asdict(label) for label in labels.all]})
        with self._database.transaction() as db:
            db.execute("REPLACE INTO labels (repo, read_at, content) VALUES (?, ?, ?)", (repo, time.time(), content))
        return labels

    def saved(self, repo: str) -> SavedLabels | None:
        """None when they were never read."""
        with self._database.transaction() as db:
            row = db.execute("SELECT repo, content, read_at FROM labels WHERE repo = ?", (repo,)).fetchone()
        return None if row is None else _saved(*row)

    def all_saved(self) -> list[SavedLabels]:
        """Those of each repository, once, by name."""
        with self._database.transaction() as db:
            rows = db.execute("SELECT repo, content, read_at FROM labels ORDER BY read_at").fetchall()
        found = {saved.labels.repo_id: saved for row in rows if (saved := _saved(*row))}  # A renamed one was read under both.
        return sorted(found.values(), key=lambda saved: saved.repo.lower())


def _saved(repo: str, content: str, read_at: float) -> SavedLabels | None:
    """None when it isn't what read saves, as what an earlier version did."""
    try:
        saved = json.loads(content)
        labels = RepositoryLabels(saved["id"], Permission(saved["permission"]), tuple(RepositoryLabel(**label) for label in saved["labels"]))
    except UNREADABLE:
        return None
    return SavedLabels(repo, labels, datetime.fromtimestamp(read_at, UTC))
