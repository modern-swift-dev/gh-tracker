"""Pull requests and issues you snoozed: they don't need you until there is something new for you on them, or the time you
picked comes."""

from __future__ import annotations

import json
import threading
from collections import Counter
from collections.abc import Callable, Collection, Iterator, Mapping, Set
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from enum import Enum
from typing import Any, Generic, TypeVar, assert_never

from .database import Database
from .github.store import Snapshot
from .issues import FetchedIssues, IssueSection, TriagedIssue, in_page_order
from .model import Actor, RollupState
from .news import Seen
from .stats import WORKDAY_END, WORKDAY_START
from .triage import Event, EventKind, Lane, Reasons, TriagedPR, View
from .unreadable import Unreadable, reason_of

_OF_COMMENTS = frozenset({Lane.AWAITING_REPLY, Lane.REPLIES})
_LATER_HOURS = 3
LAST_LATER_TODAY = WORKDAY_END.replace(hour=WORKDAY_END.hour - _LATER_HOURS)  # After it, later today would be past the workday.
_START = f"{WORKDAY_START.hour}:{WORKDAY_START:%M}"


class Until(Enum):
    """What you pick when you snooze. Whatever it is, something new for you ends the snooze. Declaration order is display
    order."""

    SOMETHING_NEW = "something-new"
    LATER_TODAY = "later-today"
    TOMORROW = "tomorrow"
    NEXT_WEEK = "next-week"
    DAY = "day"

    @property
    def title(self) -> str:
        return _UNTIL_TEXT[self][0]

    @property
    def meaning(self) -> str:
        return _UNTIL_TEXT[self][1]


_UNTIL_TEXT: dict[Until, tuple[str, str]] = {
    Until.SOMETHING_NEW: ("Until something new", "However long that takes"),
    Until.LATER_TODAY: ("Later today", f"In {_LATER_HOURS} hours"),
    Until.TOMORROW: ("Tomorrow", f"At {_START}"),
    Until.NEXT_WEEK: ("Next week", f"On Monday at {_START}"),
    Until.DAY: ("Pick a day…", f"At {_START} on that day"),
}


class TooLate(Exception):
    """Why what you picked can't be anymore."""


def _now() -> datetime:
    return datetime.now(UTC)


def end_of(until: Until, day: str) -> datetime | None:
    """When a snooze that starts now ends at the latest, by this Mac's clock that day; None for no time. `day` is the one
    picked, for Until.DAY. Raises ValueError when it isn't one, and TooLate."""
    now = _now().astimezone().replace(second=0, microsecond=0)
    today = now.date()
    match until:
        case Until.SOMETHING_NEW:
            return None
        case Until.LATER_TODAY:
            if now.time() > LAST_LATER_TODAY:
                raise TooLate("It’s too late for later today: pick another time.")
            return now.astimezone(UTC) + timedelta(hours=_LATER_HOURS)
        case Until.TOMORROW:
            return _start_of(today + timedelta(days=1))
        case Until.NEXT_WEEK:
            return _start_of(today + timedelta(days=7 - today.weekday()))
        case Until.DAY:
            picked = date.fromisoformat(day)
            if picked < today or picked == today and now.time() >= WORKDAY_START:
                raise TooLate(f"{_START} on that day is past: pick a later one.")
            return _start_of(picked)
        case _:
            assert_never(until)


def _start_of(day: date) -> datetime:
    """When the workday starts then, also on a day whose clocks change."""
    return datetime.combine(day, WORKDAY_START).astimezone()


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


class _Kind(Enum):
    """What is snoozed."""

    PULL = "pull"
    ISSUE = "issue"


_Entry = TypeVar("_Entry", bound=Snoozed | SnoozedIssue)


@dataclass(frozen=True)
class _Snooze(Generic[_Entry]):
    shown: _Entry
    until: datetime | None  # When it ends at the latest, if at a time.


class _Rows(Generic[_Entry]):
    """The snoozes of one kind in the database, by GitHub's id. Hold `lock` from reading them to changing them."""

    def __init__(self, database: Database, kind: _Kind, load: Callable[[Any], _Entry]) -> None:
        """`load` raises ValueError for what `saved` didn't give."""
        self._database = database
        self._kind = kind
        self._load = load
        self.lock = threading.Lock()

    def read(self) -> tuple[dict[str, _Snooze[_Entry]], list[Unreadable]]:
        """And those that can't be read. One whose time came is neither: it is over, and only SnoozeTimes still has it."""
        with self._database.transaction() as db:
            rows = db.execute(
                "SELECT id, repo, number, content, until FROM snoozes WHERE kind = ? AND (until IS NULL OR until > ?) ORDER BY repo, number", (self._kind.value, _now().timestamp())
            ).fetchall()
        snoozes: dict[str, _Snooze[_Entry]] = {}
        problems: list[Unreadable] = []
        for id, repo, number, content, until in rows:
            try:
                snoozes[id] = _Snooze(self._load(json.loads(content)), None if until is None else datetime.fromtimestamp(until, UTC))
            except (ValueError, RecursionError) as error:
                problems.append(Unreadable(f"Your snooze of {repo}#{number}, in {self._database.path},", reason_of(error)))
        return snoozes, problems

    def add(self, id: str, repo: str, number: int, entry: _Entry, until: datetime | None) -> None:
        """In the place of the one that is there, if any."""
        with self._database.transaction() as db:
            db.execute(
                "REPLACE INTO snoozes (id, kind, repo, number, content, until) VALUES (?, ?, ?, ?, ?, ?)",
                (id, self._kind.value, repo, number, json.dumps(entry.saved()), until.timestamp() if until else None),
            )

    def change(self, id: str, entry: _Entry | None) -> None:
        """One that is there, whose time stays. None deletes it."""
        with self._database.transaction() as db:
            if entry:
                db.execute("UPDATE snoozes SET content = ? WHERE id = ?", (json.dumps(entry.saved()), id))
            else:
                db.execute("DELETE FROM snoozes WHERE id = ?", (id,))

    def forget_others(self, known: Collection[str]) -> None:
        with self._database.transaction() as db:
            ids = [id for (id,) in db.execute("SELECT id FROM snoozes WHERE kind = ?", (self._kind.value,)) if id not in known]
            db.executemany("DELETE FROM snoozes WHERE id = ?", [(id,) for id in ids])


class SnoozeTimes:
    """When the snoozes of both kinds end at the latest. One whose time came stays here until Watch has told that it did: a
    server that stops before that tells it once it runs again."""

    def __init__(self, database: Database) -> None:
        self._database = database
        self._asked_at = _now()

    def came(self) -> bool:
        """Whether the time of one came since this was last asked: the list then shows something else."""
        with self._database.transaction() as db:
            since, self._asked_at = self._asked_at, _now()
            return db.execute("SELECT 1 FROM snoozes WHERE until > ? AND until <= ?", (since.timestamp(), self._asked_at.timestamp())).fetchone() is not None

    def over(self) -> frozenset[str]:
        """GitHub's ids of those whose time came, and that weren't forgotten yet."""
        with self._database.transaction() as db:
            return frozenset(id for (id,) in db.execute("SELECT id FROM snoozes WHERE until <= ?", (_now().timestamp(),)))

    def forget(self, ids: Set[str]) -> None:
        """Those of `over`, but for one that you snoozed again since."""
        with self._database.transaction() as db:
            db.executemany("DELETE FROM snoozes WHERE id = ? AND until <= ?", [(id, _now().timestamp()) for id in ids])


class Snoozes:
    """Kept in the database, by GitHub's id of each pull request."""

    def __init__(self, database: Database) -> None:
        self._rows = _Rows(database, _Kind.PULL, Snoozed.read)

    def unreadable(self) -> list[Unreadable]:
        return self._rows.read()[1]

    def snooze(self, item: TriagedPR, shown: Snoozed, until: datetime | None, open_ones: Collection[TriagedPR] | None) -> None:
        """`shown` is what you saw: what came since is new. `until` is when it ends at the latest, if at a time. Snoozes of
        others than the `open_ones` are forgotten, unless it isn't known which those are."""
        with self._rows.lock:
            if open_ones is not None:
                self._rows.forget_others({one.pr.id for one in open_ones})
            self._rows.add(item.pr.id, item.pr.repo, item.pr.number, shown, until)

    def wake(self, item: TriagedPR) -> None:
        with self._rows.lock:
            self._rows.change(item.pr.id, None)

    def apply(self, read: Callable[[], Snapshot]) -> Snapshot:
        """What `read` gives, with the snoozed ones moved to their view's Snoozed section. Forgets the snoozes that are
        over. It reads meanwhile, so that none is taken for over by what was there before you snoozed."""
        with self._rows.lock:
            snapshot, (snoozes, _) = read(), self._rows.read()
            kept: dict[str, datetime | None] = {}  # Until when.
            for item in snapshot.items:
                if snooze := snoozes.get(item.pr.id):
                    still = snooze.shown.still(item)
                    if still:
                        kept[item.pr.id] = snooze.until
                    if still != snooze.shown:
                        self._rows.change(item.pr.id, still)
        return replace(snapshot, items=tuple(
            replace(item, lane=Lane.SNOOZED if item.lane.view is View.MY_PRS else Lane.REVIEW_SNOOZED, wait=None, snoozed_until=kept[item.pr.id])
            if item.lane.needs_you and item.pr.id in kept else item
            for item in snapshot.items
        ))


class IssueSnoozes:
    """Kept in the database too, by GitHub's id of each issue."""

    def __init__(self, database: Database) -> None:
        self._rows = _Rows(database, _Kind.ISSUE, SnoozedIssue.read)
        self._changing: Counter[str] = Counter()  # What is being done to each, by id. Guarded by the rows' lock.

    def unreadable(self) -> list[Unreadable]:
        return self._rows.read()[1]

    def snooze(self, item: TriagedIssue, shown: SnoozedIssue, until: datetime | None, open_ones: Collection[TriagedIssue] | None) -> None:
        """As Snoozes.snooze."""
        with self._rows.lock:
            if open_ones is not None:
                self._rows.forget_others({one.issue.id for one in open_ones})
            self._rows.add(item.issue.id, item.issue.repo, item.issue.number, shown, until)

    def wake(self, item: TriagedIssue) -> None:
        with self._rows.lock:
            self._rows.change(item.issue.id, None)

    @contextmanager
    def keeping(self, issue_ids: Collection[str], read: Callable[[], Mapping[str, TriagedIssue]]) -> Iterator[None]:
        """Around what you do to issues, so that it doesn't bring snoozed ones back. `read` gives them by id as they are,
        before and after. A snooze that others ended before stays over, and nothing more is accepted when what you do
        fails."""
        snoozes = self._rows.read()[0]
        ids = [id for id in issue_ids if id in snoozes]
        if not ids:
            yield
            return
        before = read()
        with self._rows.lock:
            snoozes = self._rows.read()[0]
            for id in ids:
                if (snooze := snoozes.get(id)) and id in before:
                    self._rows.change(id, snooze.shown.still(before[id]))
            self._changing.update(ids)  # Until it is accepted, what you do must not look like something new.
        try:
            yield
            after = read()
            with self._rows.lock:
                snoozes = self._rows.read()[0]
                for id in ids:
                    if (snooze := snoozes.get(id)) and id in before and id in after:
                        self._rows.change(id, snooze.shown.accepting(before[id], after[id]))
        finally:
            with self._rows.lock:
                self._changing.subtract(ids)

    def apply(self, read: Callable[[], FetchedIssues]) -> FetchedIssues:
        """What `read` gives, with the snoozed ones moved to Snoozed. Forgets the snoozes that are over. It reads
        meanwhile, so that none is taken for over by what was there before you snoozed."""
        with self._rows.lock:
            fetched, (snoozes, _) = read(), self._rows.read()
            kept = set(snoozes)
            for item in fetched.issues:
                if not self._changing[item.issue.id] and (snooze := snoozes.get(item.issue.id)):
                    still = snooze.shown.still(item)
                    if not still:
                        kept.remove(item.issue.id)
                    if still != snooze.shown:
                        self._rows.change(item.issue.id, still)
        return replace(fetched, issues=tuple(in_page_order(
            replace(item, section=IssueSection.SNOOZED, snoozed_until=snoozes[item.issue.id].until) if item.section.needs_you and item.issue.id in kept else item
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
