"""Pull requests and issues you snoozed: they don't need you until there is something new for you on them."""

from __future__ import annotations

import hashlib
import json
import threading
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Generic, TypeVar

from .github.store import Snapshot
from .issues import FetchedIssues, IssueSection, TriagedIssue, in_page_order
from .model import Actor, RollupState
from .news import Seen
from .triage import Event, EventKind, Lane, Reasons, TriagedPR, View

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
            reasons = Reasons(frozenset(map(Lane, saved["sections"])), frozenset(map(Lane, saved["unsure"])))
            return cls(reasons, str(saved["commit"]), RollupState(saved["checks"]) if saved["checks"] else None, _read_seen(saved), frozenset(map(str, saved["answered"])))
        except (KeyError, TypeError, AttributeError) as error:
            raise ValueError(saved) from error

    def saved(self) -> dict[str, Any]:
        return {
            "sections": sorted(lane.value for lane in self.reasons.sections), "unsure": sorted(lane.value for lane in self.reasons.unsure),
            "commit": self.commit, "checks": self.checks.value if self.checks else None, **_saved_seen(self.seen), "answered": sorted(self.answered),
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


@dataclass(frozen=True)
class SnoozedIssue:
    """What the page showed of an issue when you snoozed it."""

    sections: frozenset[IssueSection]  # Those it had a reason to be in: Awaiting your reply when something waited, and the one without it.
    seen: Seen
    blocked: bool

    @classmethod
    def of(cls, item: TriagedIssue) -> SnoozedIssue:
        waited = {IssueSection.AWAITING_REPLY} if item.pending_comments else set()
        return cls(frozenset(waited | {item.section_without_comments}), Seen.of(comment_events(item)), item.is_blocked)

    @classmethod
    def read(cls, saved: Any) -> SnoozedIssue:
        """Raises ValueError when it isn't what `saved` gives."""
        try:
            if not isinstance(saved["blocked"], bool):
                raise ValueError(saved)
            return cls(frozenset(map(IssueSection, saved["sections"])), _read_seen(saved), saved["blocked"])
        except (KeyError, TypeError, AttributeError) as error:
            raise ValueError(saved) from error

    def saved(self) -> dict[str, Any]:
        return {"sections": sorted(section.value for section in self.sections), **_saved_seen(self.seen), "blocked": self.blocked}

    def still(self, item: TriagedIssue) -> SnoozedIssue | None:
        """None once there is something new for you: a comment that waits and wasn't there, or didn't wait then, another
        section that needs you, or no open blocker where there was one."""
        nothing_waited = IssueSection.AWAITING_REPLY not in self.sections
        # One that is older than those read then was there, though its name wasn't seen.
        if any(event.is_for_you and (not self.seen.has(event) or nothing_waited and event.name in self.seen.names) for event in comment_events(item)):
            return None
        section = item.section_without_comments
        if section.needs_you and section not in self.sections or self.blocked and not item.is_blocked:
            return None
        return replace(self, blocked=item.is_blocked)

    def accepting(self, before: TriagedIssue, after: TriagedIssue) -> SnoozedIssue:
        """Once you changed it: the section and blocked state it has now are accepted, and so is what waits only because of
        what you did. A comment that wasn't there before you did isn't."""
        there = {event.name for event in comment_events(before)} | {""}  # The description, which has that name, always was.
        now = SnoozedIssue.of(after)
        return SnoozedIssue(self.sections | now.sections, self.seen | Seen.of(event for event in comment_events(after) if event.name in there), now.blocked)


def comment_events(item: TriagedIssue) -> list[Event]:
    """The comments read there, and the description when it waits for you."""
    issue = item.issue
    waiting = {comment.url for comment in item.pending_comments}

    def event(place: str, url: str, at: datetime, author: Actor | None) -> Event:
        # Named by what follows the issue's address, which stays when the repository is renamed.
        return Event(
            EventKind.COMMENT, url.removeprefix(issue.url), place, at,
            is_for_you=url in waiting, by_bot=author is not None and author.is_bot, text=f"Comment by @{author.login if author else 'ghost'}",
        )

    said = [event("conversation", comment.url, comment.created_at, comment.author) for comment in issue.comments]
    return said + ([event("description", issue.url, issue.created_at, issue.author)] if issue.url in waiting else [])


_Entry = TypeVar("_Entry")


class _File(Generic[_Entry]):
    """Snoozes in a JSON file, by key. Hold `lock` from reading it to writing it."""

    def __init__(self, path: Path, load: Callable[[Any], _Entry], dump: Callable[[_Entry], Any]) -> None:
        """`load` raises ValueError for what `dump` didn't give."""
        self._path = path
        self._load = load
        self._dump = dump
        self.lock = threading.Lock()

    def read(self) -> dict[str, _Entry]:
        try:
            content = json.loads(self._path.read_text())
        except (FileNotFoundError, ValueError):  # None yet, or not readable: nothing is snoozed.
            return {}
        entries: dict[str, _Entry] = {}
        for key, saved in content.items() if isinstance(content, dict) else ():
            try:
                entries[key] = self._load(saved)
            except ValueError:
                pass  # This one isn't readable.
        return entries

    def write(self, entries: dict[str, _Entry]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({key: self._dump(entry) for key, entry in entries.items()}, indent=1))
        tmp.replace(self._path)


def _load_pull(saved: Any) -> Snoozed | str:
    """Those that an earlier version saved are digests, by address."""
    return saved if isinstance(saved, str) else Snoozed.read(saved)


def _dump_pull(snoozed: Snoozed | str) -> Any:
    return snoozed if isinstance(snoozed, str) else snoozed.saved()


class Snoozes:
    """Kept in a JSON file, by GitHub's id of each pull request."""

    def __init__(self, path: Path) -> None:
        self._file = _File(path, _load_pull, _dump_pull)

    def snooze(self, item: TriagedPR, shown: Snoozed, items: Sequence[TriagedPR]) -> None:
        """`shown` is what you saw: what came since is new. `items` are all the ones known: snoozes of pull requests that
        aren't open anymore are forgotten."""
        known = {key for one in items for key in (one.pr.id, one.pr.url)}
        with self._file.lock:
            kept = {key: snoozed for key, snoozed in self._file.read().items() if key in known and key != item.pr.url}
            self._file.write(kept | {item.pr.id: shown})

    def wake(self, item: TriagedPR) -> None:
        with self._file.lock:
            self._file.write({key: snoozed for key, snoozed in self._file.read().items() if key not in (item.pr.id, item.pr.url)})

    def apply(self, read: Callable[[], Snapshot]) -> Snapshot:
        """What `read` gives, with the snoozed ones moved to their view's Snoozed section. Forgets the snoozes that are
        over. It reads meanwhile, so that none is taken for over by what was there before you snoozed."""
        with self._file.lock:
            snapshot, snoozes = read(), self._file.read()
            kept = dict(snoozes)
            for item in snapshot.items:
                old = kept.pop(item.pr.url, None)  # From before snoozes were kept by id.
                snoozed = kept.pop(item.pr.id, None) or (Snoozed.of(item) if old == _digest(item) else None)
                if isinstance(snoozed, Snoozed) and (still := snoozed.still(item)):
                    kept[item.pr.id] = still
                elif old and (item.reasons.unsure or not item.lane.needs_you):
                    kept[item.pr.url] = old  # It may be the same again.
            if kept != snoozes:
                self._file.write(kept)
        return replace(snapshot, items=tuple(
            replace(item, lane=Lane.SNOOZED if item.lane.view is View.MY_PRS else Lane.REVIEW_SNOOZED, wait=None) if item.lane.needs_you and item.pr.id in kept else item
            for item in snapshot.items
        ))


class IssueSnoozes:
    """Kept in a JSON file of their own, by GitHub's id of each issue."""

    def __init__(self, path: Path) -> None:
        self._file = _File(path, SnoozedIssue.read, SnoozedIssue.saved)
        self._changing: Counter[str] = Counter()  # What is being done to each, by id. Guarded by the file's lock.

    def snooze(self, item: TriagedIssue, shown: SnoozedIssue, fetched: FetchedIssues) -> None:
        """`shown` is what you saw: what came since is new. Snoozes of issues that aren't open anymore are forgotten, when
        `fetched` can tell."""
        known = {one.issue.id for one in fetched.issues}
        with self._file.lock:
            kept = {key: snoozed for key, snoozed in self._file.read().items() if key in known or not fetched.is_complete}
            self._file.write(kept | {item.issue.id: shown})

    def wake(self, item: TriagedIssue) -> None:
        with self._file.lock:
            self._file.write({key: snoozed for key, snoozed in self._file.read().items() if key != item.issue.id})

    @contextmanager
    def keeping(self, issue_id: str, read: Callable[[], TriagedIssue]) -> Iterator[None]:
        """Around what you do to an issue, so that it doesn't bring a snoozed one back. `read` gives it as it is, before
        and after. A snooze that others ended before stays over, and nothing more is accepted when what you do fails."""
        if issue_id not in self._file.read():
            yield
            return
        before = read()
        with self._file.lock:
            snoozes = self._file.read()
            if snoozed := snoozes.pop(issue_id, None):
                still = snoozed.still(before)
                self._file.write(snoozes | ({issue_id: still} if still else {}))
            self._changing[issue_id] += 1  # Until it is accepted, what you do must not look like something new.
        try:
            yield
            after = read()
            with self._file.lock:
                snoozes = self._file.read()
                if snoozed := snoozes.get(issue_id):
                    self._file.write(snoozes | {issue_id: snoozed.accepting(before, after)})
        finally:
            with self._file.lock:
                self._changing[issue_id] -= 1

    def apply(self, read: Callable[[], FetchedIssues]) -> FetchedIssues:
        """What `read` gives, with the snoozed ones moved to Snoozed. Forgets the snoozes that are over. It reads
        meanwhile, so that none is taken for over by what was there before you snoozed."""
        with self._file.lock:
            fetched, snoozes = read(), self._file.read()
            kept = dict(snoozes)
            for item in fetched.issues:
                if not self._changing[item.issue.id] and (snoozed := kept.pop(item.issue.id, None)) and (still := snoozed.still(item)):
                    kept[item.issue.id] = still
            if kept != snoozes:
                self._file.write(kept)
        return replace(fetched, issues=tuple(in_page_order(
            replace(item, section=IssueSection.SNOOZED) if item.section.needs_you and item.issue.id in kept else item
            for item in fetched.issues
        )))


def _read_seen(saved: Any) -> Seen:
    """Raises ValueError, KeyError, TypeError or AttributeError when it isn't what _saved_seen gives."""
    last = {str(place): datetime.fromisoformat(at) for place, at in saved["last"].items()}
    if not all(at.tzinfo for at in last.values()):
        raise ValueError(saved)
    return Seen(frozenset(map(str, saved["names"])), last)


def _saved_seen(seen: Seen) -> dict[str, Any]:
    return {"names": sorted(seen.names), "last": {place: at.isoformat() for place, at in seen.last.items()}}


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
