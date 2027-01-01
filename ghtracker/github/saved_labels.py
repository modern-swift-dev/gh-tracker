"""The labels of each repository as last read, saved in the database: the pickers offer those when GitHub can't be
reached."""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime

from ..database import Database
from .command import UNREADABLE, Gh
from .issue import RepositoryLabel, read_labels


@dataclass(frozen=True)
class SavedLabels:
    """What was last read of a repository's labels."""

    labels: tuple[RepositoryLabel, ...] | None  # None when you may not label issues there.
    read_at: datetime


class Labels:
    def __init__(self, gh: Gh, database: Database) -> None:
        self._gh = gh
        self._database = database

    def read(self, repo: str) -> tuple[RepositoryLabel, ...] | None:
        """Asks GitHub, as read_labels does, and saves what it says. Raises FetchError."""
        labels = read_labels(self._gh, repo)
        content = json.dumps(None if labels is None else [asdict(label) for label in labels])
        with self._database.transaction() as db:
            db.execute("REPLACE INTO labels (repo, read_at, content) VALUES (?, ?, ?)", (repo, time.time(), content))
        return labels

    def saved(self, repo: str) -> SavedLabels | None:
        """None when they were never read."""
        with self._database.transaction() as db:
            row = db.execute("SELECT content, read_at FROM labels WHERE repo = ?", (repo,)).fetchone()
        if row is None:
            return None
        try:
            saved = json.loads(row[0])
            labels = None if saved is None else tuple(RepositoryLabel(**label) for label in saved)
        except UNREADABLE:
            return None
        return SavedLabels(labels, datetime.fromtimestamp(row[1], UTC))
