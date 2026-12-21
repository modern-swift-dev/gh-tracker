"""Pull requests you snoozed: they don't need you until there is something new for you on them."""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Iterable, Sequence
from dataclasses import replace
from pathlib import Path

from .triage import Lane, TriagedPR, View


class Snoozes:
    """Kept in a JSON file: each snoozed pull request's URL, with a digest of what was asked of you then. It's
    snoozed as long as the same is asked."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()

    def snooze(self, item: TriagedPR, items: Sequence[TriagedPR]) -> None:
        """`items` are all the ones known: snoozes of pull requests that aren't open anymore are forgotten."""
        open_urls = {known.pr.url for known in items}
        with self._lock:
            kept = {url: digest for url, digest in self._read().items() if url in open_urls}
            self._write(kept | {item.pr.url: _digest(item)})

    def wake(self, url: str) -> None:
        with self._lock:
            self._write({kept: digest for kept, digest in self._read().items() if kept != url})

    def apply(self, items: Iterable[TriagedPR]) -> list[TriagedPR]:
        """Moves the snoozed ones to their view's Snoozed section."""
        with self._lock:
            snoozed = self._read()
        return [
            replace(item, lane=Lane.SNOOZED if item.lane.view is View.MY_PRS else Lane.REVIEW_SNOOZED, wait=None)
            if item.pr.url in snoozed and item.lane.needs_you and snoozed[item.pr.url] == _digest(item)
            else item
            for item in items
        ]

    def _read(self) -> dict[str, str]:
        try:
            content = json.loads(self._path.read_text())
        except (FileNotFoundError, ValueError):  # None yet, or not readable: nothing is snoozed.
            return {}
        return content if isinstance(content, dict) else {}

    def _write(self, snoozed: dict[str, str]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(snoozed, indent=1))
        tmp.replace(self._path)


def _digest(item: TriagedPR) -> str:
    """Changes with its section, a push, a comment waiting for you, a review, or a new request to review. Not with
    GitHub's own "updated" time, which a bot's comment or a label moves too."""
    asked_of_you = [
        item.lane.value,
        item.pr.head_oid,
        sorted(comment.url for comment in item.pending_comments),
        sorted(review.url for review in item.pr.latest_reviews if not review.by_bot),
        item.pr.review_timeline[-1].at.isoformat() if item.pr.review_timeline else "",
    ]
    return hashlib.sha256(json.dumps(asked_of_you).encode()).hexdigest()
