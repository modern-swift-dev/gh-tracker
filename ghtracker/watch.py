"""Notices the pull requests that newly need you after each fetch, or once the time you snoozed them until comes, and with
issue_watch.py the issues, for one notification."""

from __future__ import annotations

import json
import threading
from collections import Counter
from collections.abc import Callable, Collection, Iterator, Mapping, Set
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta

from .database import Database
from .github.store import Snapshot, Store
from .issue_watch import IssueMemory, IssueWatch
from .model import Job, ReviewDecision, ReviewRequest, ReviewState, RollupState, StackedOn, failed_jobs
from .news import News, Seen
from .snooze import IssueSnoozes, Snoozes, SnoozeTimes
from .triage import Event, EventKind, FollowWindow, Lane, Reasons, Role, TriagedPR, View, is_gone_quiet, review_path, within_window
from .typed_json import from_json, to_json

_OUTCOMES = (Lane.CHECKS_FAILING, Lane.READY_TO_MERGE)  # Of a push or a re-run: news even about one that already needed you.
_TOLD_FOR = timedelta(days=1)  # How long after the last fetch the first one after a start still tells what came since.


@dataclass(frozen=True)
class Notification:
    title: str
    body: str
    path: str  # The page it opens, on this server.


@dataclass(frozen=True)
class _Branches:
    """While they are the same, a conflict may have been there before."""

    head_oid: str
    base_ref: str


@dataclass(frozen=True)
class _Readiness:
    """What it takes besides, to be ready to merge. While it is the same, it may have been ready before."""

    is_draft: bool
    auto_merge: bool
    stacked_on: StackedOn | None
    review_decision: ReviewDecision | None
    review_requests: tuple[ReviewRequest, ...]
    verdicts: tuple[tuple[str | None, ReviewState], ...]
    rollup: RollupState | None


@dataclass(frozen=True)
class _Known:
    """What a pull request asked of you."""

    reasons: Reasons
    needs_you: bool  # Not when it is snoozed, or too old for the page.
    branches: _Branches
    readiness: _Readiness
    events: tuple[Event, ...]  # The last ones.
    seen: Seen  # All those there ever were.
    failed: frozenset[Job]  # The same.

    @classmethod
    def of(cls, item: TriagedPR, is_shown: bool) -> _Known:
        pr = item.pr
        return cls(
            reasons=item.reasons,
            needs_you=is_shown and item.lane.needs_you,
            branches=_Branches(pr.head_oid, pr.base_ref),
            readiness=_Readiness(pr.is_draft, pr.auto_merge, pr.stacked_on, pr.review_decision, pr.review_requests, tuple((review.author, review.state) for review in pr.verdicts), pr.rollup),
            events=item.events,
            seen=Seen.of(item.events),
            failed=frozenset(failed_jobs(pr.checks)),
        )

    @property
    def lane(self) -> Lane:
        """The section it would be in, if it weren't snoozed."""
        return self.reasons.first or Lane.WAITING

    @property
    def is_set_aside(self) -> bool:
        """Snoozed, or too old for the page."""
        return self.lane.needs_you and not self.needs_you

    def after(self, before: _Known) -> _Known:
        """The same, knowing what was there `before`. What GitHub works out now is as it was, until it says."""
        known = replace(self, reasons=self.reasons.completed(before.reasons), seen=before.seen | self.seen, failed=before.failed | self.failed)
        return replace(known, needs_you=known.lane.needs_you and (self.needs_you or bool(self.reasons.unsure) and before.needs_you))

    def explaining(self, now: _Known) -> _Known:
        """The same, with the reasons that are there `now` and were already, as far as can be told: what GitHub has worked
        out since, and comments that only show again."""
        unsure: frozenset[Lane] = frozenset()
        if self.branches == now.branches:
            unsure = self.reasons.unsure if self.readiness == now.readiness else self.reasons.unsure & {Lane.NEEDS_REBASE}
        last = {event.name for event in self.events}
        waiting = [event for event in now.events if event.kind is EventKind.COMMENT and event.is_for_you]
        if waiting and all(self.seen.has(event) and event.name not in last for event in waiting):
            unsure |= {Lane.AWAITING_REPLY, Lane.REPLIES}
        known = replace(self, reasons=replace(self.reasons, unsure=unsure).completed(now.reasons))
        return replace(known, needs_you=self.needs_you or now.lane.needs_you and known.lane is now.lane and not self.is_set_aside)

    def acted_on(self, began: _Known, now: _Known, unsure: frozenset[Lane]) -> _Known:
        """The same, knowing what you did too: what differs `now` from when you `began`, except in the sections that are
        `unsure` to have changed since. What had changed before is still to be told. When nothing else is left, it still
        counts as one that needed you: what came is told for what it is."""
        yours = (began.reasons.sections ^ now.reasons.sections) - unsure
        news = (self.reasons.sections ^ began.reasons.sections) - yours
        came_back = self.is_set_aside and began.needs_you
        return replace(
            self, reasons=replace(self.reasons, sections=(self.reasons.sections - yours) | (now.reasons.sections & yours)),
            needs_you=now.needs_you and (self.needs_you or not news and not came_back), events=now.events,
        )

    def times_failed(self) -> Counter[int]:
        """How many attempts of each workflow run had a failure, by the run's id."""
        attempts: dict[tuple[int, int], int] = {}
        for job in self.failed:  # One that failed before can show with the number of the re-run: its first one counts.
            key = job.run.id, job.id
            attempts[key] = min(job.run.attempt, attempts.get(key, job.run.attempt))
        return Counter(run for run, _ in {(run, attempt) for (run, _), attempt in attempts.items()})

    def was_rerun(self, now: _Known) -> bool:
        """Whether a workflow run that had failed did again, `now`."""
        before = self.times_failed()
        return any(times > before.get(run, times) for run, times in now.times_failed().items())


@dataclass(frozen=True)
class _Memory:
    """What is saved of what Watch and IssueWatch know."""

    read_at: float = 0.0  # When GitHub was last read for it, in seconds since 1970.
    known: Mapping[str, _Known] = field(default_factory=dict)
    searched: frozenset[Role] = frozenset()
    issues: IssueMemory = field(default_factory=IssueMemory)


class Watch:
    """Compares what each pull request asks of you with the last time, also the last one before a restart, when that was
    less than a day ago. Pull requests are first seen in silence when their search had no answer before: at the first
    fetch ever, say. IssueWatch does the same for issues."""

    def __init__(self, store: Store, database: Database, snoozes: Snoozes, issue_snoozes: IssueSnoozes, snooze_times: SnoozeTimes, notify: Callable[[Notification], None]) -> None:
        self._store = store
        self._database = database
        self._snoozes = snoozes
        self._snooze_times = snooze_times
        self._notify = notify
        self._read_at_start: float | None = store.read_at()  # Until GitHub is read again, there is nothing new to tell. None then.
        memory = self._load()
        self._lock = threading.Lock()  # Guards the fields below.
        self._issues = IssueWatch(store, issue_snoozes, memory.issues)
        self._read_at = memory.read_at
        self._known = dict(memory.known)  # By GitHub's id, as every pull request here: it stays when the repository is renamed.
        self._searched = memory.searched  # The searches that answered.
        self._acting: Counter[str] = Counter()  # Those you are acting on now.
        self._began: dict[str, _Known] = {}  # What each asked of you when you began.
        self._outdated: set[str] = set()  # Those you acted on since the running fetch started: it may have read them before.

    def fetched(self) -> None:
        """Notifies about what a fetch that just ended brought, in one notification at most."""
        # One that read nothing since the start only has what can be from days ago: not to be taken for where things stand.
        if not self._store.has_cache() or (read_at := self._store.read_at()) == self._read_at_start:
            return
        with self._lock:
            if self._read_at_start is not None and read_at - self._read_at >= _TOLD_FOR.total_seconds():
                self._known, self._searched = {}, frozenset()
                self._issues.forget()
            self._read_at_start = None
            news, over = self._back()
            news += self._news()
            self._read_at = read_at
            self._save()  # Before it is told, which is then never done twice.
            self._snooze_times.forget(over)
        if news:
            self._notify(_notification(news))

    def without_fetch(self) -> None:
        """Notifies about the snoozed ones whose time came since the last fetch. A fetch that runs does it once it ends, with
        what it reads, and so does the first one after a start."""
        if self._store.is_refreshing or not self._store.has_cache():
            return
        with self._lock:
            if self._read_at_start is not None:
                return
            news, over = self._back()
            if over:
                self._save()
                self._snooze_times.forget(over)
        if news:
            self._notify(_notification(news))

    @contextmanager
    def acting_on(self, ids: Collection[str], decides_merging: bool = False) -> Iterator[None]:
        """What you do to those pull requests or issues meanwhile isn't news to you, but what comes of it later is, and so
        is what they were already when you began. `decides_merging` when it changes whether pull requests can be merged:
        what GitHub works out then comes of it too."""
        with self._lock:
            if self._store.has_cache():  # An issue's page works without.
                snapshot, new = self._read(), [id for id in ids if not self._acting[id]]
                self._began |= {item.pr.id: _Known.of(item, is_shown) for item, is_shown in self._shown(snapshot) if item.pr.id in new}
                self._issues.begin(snapshot.viewer, new)
            self._acting.update(ids)
        try:
            yield
        finally:
            with self._lock:
                self._acting.subtract(ids)
                if self._store.is_refreshing:
                    self._outdated.update(ids)
                if self._store.has_cache():
                    snapshot = self._read()
                    self._settle(snapshot, ids, decides_merging)
                    self._issues.settle(snapshot.viewer, ids)
                    self._save()

    @contextmanager
    def opening(self, repo: str) -> Iterator[Callable[[str], None]]:
        """Around creating an issue there, which has no id until GitHub answers: a fetch that brings it before that holds
        back what you opened there, until the next one. Call what it yields with the id: that it is there is never news."""

        def opened(id: str) -> None:
            with self._lock:
                self._issues.opened(id)
                self._save()

        with self.acting_on([]):  # What is posted meanwhile is yours.
            with self._lock:
                self._issues.begin_opening(repo)
            try:
                yield opened
            finally:
                with self._lock:
                    self._issues.end_opening(repo)

    def _settle(self, snapshot: Snapshot, ids: Collection[str], decides_merging: bool) -> None:
        """Knows of what changed since you began, but of nothing that had changed before."""
        for item, is_shown in self._shown(snapshot):
            if (id := item.pr.id) not in ids or id not in self._known:
                continue
            known, now = self._known[id], _Known.of(item, is_shown)
            began = self._began.get(id, known)
            if item.lane.is_snoozed:  # Nothing there is new to you.
                self._known[id] = replace(now.after(known), needs_you=False)
                continue
            after = known.acted_on(began.after(known), now.after(known), frozenset() if decides_merging else began.reasons.unsure)
            if decides_merging:
                after = replace(after, reasons=replace(after.reasons, unsure=now.reasons.unsure), branches=now.branches, readiness=now.readiness)
            self._known[id] = after

    def _load(self) -> _Memory:
        """What was saved last. Nothing is known without that, or when it can't be used, as after an update that changed it."""
        with self._database.transaction() as db:
            row = db.execute("SELECT content FROM notifications").fetchone()
        try:
            return from_json(_Memory, json.loads(row[0])) if row else _Memory()
        except (ValueError, RecursionError):
            return _Memory()

    def _save(self) -> None:
        """Requires _lock."""
        content = json.dumps(to_json(_Memory(self._read_at, self._known, self._searched, self._issues.memory())))
        with self._database.transaction() as db:
            db.execute("REPLACE INTO notifications (only, content) VALUES (1, ?)", (content,))

    def _read(self) -> Snapshot:
        return self._snoozes.apply(self._store.snapshot)

    def _shown(self, snapshot: Snapshot) -> list[tuple[TriagedPR, bool]]:
        """Every pull request, and whether the page shows it with its default period and no filter."""
        shown = {item.pr.id for item in within_window(snapshot.items, FollowWindow.default(), datetime.now(UTC))}
        return [(item, item.pr.id in shown) for item in snapshot.items]

    def _back(self) -> tuple[list[News], Set[str]]:
        """What to tell of the snoozed ones whose time came, and the ids of those this settles: what comes later of them is
        news as of any other. Those you are acting on wait for the next time."""
        over = self._snooze_times.over() - (+self._acting).keys() - self._outdated
        if not over:
            return [], over
        if self._snooze_times.came():  # They are forgotten after this, so a page left open would no longer learn it.
            self._store.mark_changed()
        news: list[News] = []
        snapshot = self._read()
        found: set[str] = set()
        for item, is_shown in self._shown(snapshot):
            if (id := item.pr.id) not in over:
                continue
            found.add(id)
            now = _Known.of(item, is_shown)
            before = self._known.get(id) or replace(now, reasons=Reasons(frozenset(), frozenset()), needs_you=False)
            self._known[id] = now = now.after(before)
            if now.needs_you and not before.needs_you and not is_gone_quiet(item, datetime.now(UTC)):
                news.append(_told(item, now.lane.title))
        issues, found_issues = self._issues.back(snapshot.viewer, over)
        # One that isn't there was closed or left you alone, unless its download failed.
        return news + issues, over if self._store.brought_everything else found | found_issues

    def _news(self) -> list[News]:
        news: list[News] = []
        snapshot = self._read()
        # One that is gone was closed or left you alone, unless its download failed.
        known = {} if self._store.brought_everything else dict(self._known)
        for item, is_shown in self._shown(snapshot):
            id = item.pr.id
            before, now = self._known.get(id), _Known.of(item, is_shown)
            if before is None:
                if item.role not in self._searched:
                    known[id] = now
                    continue
                before = replace(now, reasons=Reasons(frozenset(), frozenset()), needs_you=False)
            elif self._acting[id] or id in self._outdated:
                known[id] = before
                continue
            before = before.explaining(now)
            known[id] = now = now.after(before)
            # One gone quiet is silent, but is still known to need you: that it comes back is then no news.
            if not now.needs_you or is_gone_quiet(item, datetime.now(UTC)):
                continue
            if not before.needs_you:
                news.append(_told(item, now.lane.title))
            elif new := [event.text for event in item.events if event.is_for_you and not before.seen.has(event)]:
                news.append(_told(item, new[-1]))
            elif now.lane is not before.lane and (now.lane in _OUTCOMES or not before.lane.needs_you) or now.lane is Lane.CHECKS_FAILING and before.was_rerun(now):
                news.append(_told(item, now.lane.title))
        self._known = known
        self._searched |= snapshot.searched
        news += self._issues.news(snapshot.viewer, (+self._acting).keys() | self._outdated)
        self._outdated.clear()
        return news


def _told(item: TriagedPR, reason: str) -> News:
    pr = item.pr
    return News(pr.title, reason, pr.repo, pr.number, review_path(pr.repo, pr.number), item.lane.view)


def _notification(news: list[News]) -> Notification:
    if len(news) == 1:
        one = news[0]
        return Notification(one.title, f"{one.reason}\n{one.repo}#{one.number}", one.path)
    views = {one.view for one in news}
    what = "pull requests" if View.ISSUES not in views else "issues" if views == {View.ISSUES} else "pull requests and issues"
    lines = (f"{one.title}: {one.reason[0].lower()}{one.reason[1:]}" for one in news)
    path = "/" if len(views) > 1 else f"/?view={views.pop().value}"  # The list that has them all.
    return Notification(f"{len(news)} {what} need you", "\n".join(lines), path)
