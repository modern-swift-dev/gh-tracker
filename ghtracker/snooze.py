"""Pull requests you snoozed: they don't need you until there is something new for you on them."""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from .github.store import Snapshot
from .model import RollupState
from .news import Seen
from .triage import EventKind, Lane, Reasons, TriagedPR, View

_OF_COMMENTS = frozenset({Lane.AWAITING_REPLY, Lane.REPLIES})


@dataclass(frozen=True)
class Snoozed:
    """What the page showed of a pull request when you snoozed it."""

    reasons: Reasons
    commit: str  # The latest one.
    checks: RollupState | None
    seen: Seen
    answered: frozenset[str]  # The names of the comments that didn't wait for you: one that does later is new.

    @classmethod
    def of(cls, item: TriagedPR) -> Snoozed:
        answered = frozenset(event.name for event in item.events if event.kind is EventKind.COMMENT and not event.is_for_you)
        return cls(item.reasons, item.pr.head_oid, item.pr.rollup, Seen.of(item.events), answered)

    @classmethod
    def read(cls, saved: Any) -> Snoozed:
        """Raises ValueError when it isn't what `saved` gives."""
        try:
            last = {str(place): datetime.fromisoformat(at) for place, at in saved["last"].items()}
            if not all(at.tzinfo for at in last.values()):
                raise ValueError(saved)
            reasons = Reasons(frozenset(map(Lane, saved["sections"])), frozenset(map(Lane, saved["unsure"])))
            return cls(reasons, str(saved["commit"]), RollupState(saved["checks"]) if saved["checks"] else None, Seen(frozenset(map(str, saved["names"])), last), frozenset(map(str, saved["answered"])))
        except (KeyError, TypeError, AttributeError) as error:
            raise ValueError(saved) from error

    def saved(self) -> dict[str, Any]:
        return {
            "sections": sorted(lane.value for lane in self.reasons.sections), "unsure": sorted(lane.value for lane in self.reasons.unsure),
            "commit": self.commit, "checks": self.checks.value if self.checks else None, "names": sorted(self.seen.names),
            "last": {place: at.isoformat() for place, at in self.seen.last.items()}, "answered": sorted(self.answered),
        }

    def still(self, item: TriagedPR) -> Snoozed | None:
        """None once something is there that wasn't: what is gone since doesn't count, and neither do bots' comments. What
        GitHub was still working out when you snoozed it was there too."""
        waiting = [event for event in item.events if event.is_for_you and not event.by_bot]
        if item.pr.head_oid != self.commit or any(event.name in self.answered or not self.seen.has(event) for event in waiting):
            return None
        if item.reasons.unsure:
            return self
        # Once its checks have changed, only a conflict can have been there before.
        unsure = self.reasons.unsure if item.pr.rollup is self.checks else self.reasons.unsure & {Lane.NEEDS_REBASE}
        before = replace(self.reasons, unsure=unsure).completed(item.reasons)
        # No comment that waits is new: those that didn't then are bots', or were under one that was deleted.
        section = replace(item.reasons, sections=item.reasons.sections - (_OF_COMMENTS - before.sections)).first
        return None if section and section.needs_you and section is not before.first else replace(self, reasons=before)


class Snoozes:
    """Kept in a JSON file, by GitHub's id of each pull request."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()

    def snooze(self, item: TriagedPR, shown: Snoozed, items: Sequence[TriagedPR]) -> None:
        """`shown` is what you saw: what came since is new. `items` are all the ones known: snoozes of pull requests that
        aren't open anymore are forgotten."""
        known = {key for one in items for key in (one.pr.id, one.pr.url)}
        with self._lock:
            kept = {key: snoozed for key, snoozed in self._read().items() if key in known and key != item.pr.url}
            self._write(kept | {item.pr.id: shown})

    def wake(self, item: TriagedPR) -> None:
        with self._lock:
            self._write({key: snoozed for key, snoozed in self._read().items() if key not in (item.pr.id, item.pr.url)})

    def apply(self, read: Callable[[], Snapshot]) -> Snapshot:
        """What `read` gives, with the snoozed ones moved to their view's Snoozed section. Forgets the snoozes that are
        over. It reads meanwhile, so that none is taken for over by what was there before you snoozed."""
        with self._lock:
            snapshot, snoozes = read(), self._read()
            kept = dict(snoozes)
            for item in snapshot.items:
                old = kept.pop(item.pr.url, None)  # From before snoozes were kept by id.
                snoozed = kept.pop(item.pr.id, None) or (Snoozed.of(item) if old == _digest(item) else None)
                if isinstance(snoozed, Snoozed) and (still := snoozed.still(item)):
                    kept[item.pr.id] = still
                elif old and (item.reasons.unsure or not item.lane.needs_you):
                    kept[item.pr.url] = old  # It may be the same again.
            if kept != snoozes:
                self._write(kept)
        return replace(snapshot, items=tuple(
            replace(item, lane=Lane.SNOOZED if item.lane.view is View.MY_PRS else Lane.REVIEW_SNOOZED, wait=None) if item.lane.needs_you and item.pr.id in kept else item
            for item in snapshot.items
        ))

    def _read(self) -> dict[str, Snoozed | str]:
        """Those that an earlier version saved are digests, by address."""
        try:
            content = json.loads(self._path.read_text())
        except (FileNotFoundError, ValueError):  # None yet, or not readable: nothing is snoozed.
            return {}
        snoozes: dict[str, Snoozed | str] = {}
        for key, saved in content.items() if isinstance(content, dict) else ():
            try:
                snoozes[key] = saved if isinstance(saved, str) else Snoozed.read(saved)
            except ValueError:
                pass  # This one isn't readable.
        return snoozes

    def _write(self, snoozes: dict[str, Snoozed | str]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({key: snoozed if isinstance(snoozed, str) else snoozed.saved() for key, snoozed in snoozes.items()}, indent=1))
        tmp.replace(self._path)


def _digest(item: TriagedPR) -> str:
    """What an earlier version kept of a snoozed pull request. As long as it is the same, it is still snoozed."""
    asked_of_you = [
        item.lane.value,
        item.pr.head_oid,
        sorted(comment.url for comment in item.pending_comments),
        sorted(review.url for review in item.pr.latest_reviews if not review.by_bot),
        item.pr.review_timeline[-1].at.isoformat() if item.pr.review_timeline else "",
    ]
    return hashlib.sha256(json.dumps(asked_of_you).encode()).hexdigest()
