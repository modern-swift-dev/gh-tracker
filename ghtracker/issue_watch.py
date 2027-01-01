"""Notices the issues that newly need you after each fetch. Watch sends what is found here, and holds its lock
meanwhile."""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial

from .github.issues import ISSUES_ELSEWHERE, YOUR_ISSUES, Coverage, coverage, fetched_issues
from .github.store import Store
from .issues import IssueSection, TriagedIssue, within_period, without_headers
from .news import News, Seen
from .snooze import IssueSnoozes, comment_events
from .triage import Event, FollowWindow, View, issue_path

_UNBLOCKED = "No longer blocked"


@dataclass(frozen=True)
class _Known:
    """What an issue asked of you."""

    section: IssueSection  # The one it would be in, if it weren't snoozed.
    without_comments: IssueSection  # And if nothing waited.
    needs_you: bool  # Not when it is snoozed, too old for the page, or only a header.
    blocked: bool
    seen: Seen  # All the comments there ever were.
    waited: frozenset[str]  # The names of those that ever waited for you.
    download: str  # The name of the one that brings it.

    @classmethod
    def of(cls, item: TriagedIssue, is_shown: bool) -> _Known:
        events = comment_events(item)
        return cls(
            section=IssueSection.AWAITING_REPLY if item.pending_comments else item.section_without_comments,
            without_comments=item.section_without_comments,
            needs_you=is_shown and item.section.needs_you,
            blocked=item.is_blocked,
            seen=Seen.of(events),
            waited=frozenset(event.name for event in events if event.is_for_you),
            download=(YOUR_ISSUES if item.is_followed else ISSUES_ELSEWHERE).name,
        )

    def after(self, before: _Known) -> _Known:
        """The same, knowing what was there `before`."""
        return replace(self, seen=before.seen | self.seen, waited=before.waited | self.waited)

    def unseen(self) -> _Known:
        """What to compare one with that wasn't there."""
        return replace(self, needs_you=False, seen=Seen.of(()), waited=frozenset())

    def acted_on(self, began: _Known, now: _Known) -> _Known:
        """The same, knowing what you did: what differs `now` from when you `began`. What had changed before is still to be
        told."""
        return replace(
            self,
            section=now.section if now.section is not began.section else self.section,
            without_comments=now.without_comments if now.without_comments is not began.without_comments else self.without_comments,
            needs_you=now.needs_you if now.needs_you != began.needs_you else self.needs_you,
            blocked=now.blocked if now.blocked != began.blocked else self.blocked,
        )

    def has_waited(self, event: Event) -> bool:
        """Also one that only comes into view: it was there under a later one."""
        return event.name in self.waited or (event.name not in self.seen.names and self.seen.has(event))


@dataclass(frozen=True)
class IssueMemory:
    """What IssueWatch knows that a restart would forget."""

    known: Mapping[str, _Known] = field(default_factory=dict)  # By GitHub's id.
    covered: Mapping[str, Coverage] = field(default_factory=dict)  # The downloads that answered, by name, with what they were refused then.
    opened: frozenset[str] = frozenset()  # The ids of the issues you created: that they are there is never news.


class IssueWatch:
    """Compares what each issue asks of you with the last time. A download's issues are first seen in silence, and so are
    those of a repository that you just started or stopped following. Not thread-safe."""

    def __init__(self, store: Store, snoozes: IssueSnoozes, memory: IssueMemory) -> None:
        self._store = store
        self._snoozes = snoozes
        self._known = dict(memory.known)  # By GitHub's id.
        self._covered = dict(memory.covered)  # The downloads that answered, by name, with what they were refused then.
        self._began: dict[str, _Known] = {}  # What each asked of you when you began, if it was on the list.
        self._opening: Counter[str] = Counter()  # The repositories you are creating an issue in now, in lowercase.
        self._opened = set(memory.opened)  # The ids of those you created: that they are there is never news.

    def memory(self) -> IssueMemory:
        return IssueMemory(self._known, self._covered, frozenset(self._opened))

    def forget(self) -> None:
        """What is there the next time is seen in silence."""
        self._known = {}
        self._covered = {}

    def begin(self, viewer: str, ids: Collection[str]) -> None:
        """Call it before you do something to those issues."""
        for id in ids:
            self._began.pop(id, None)
        self._began |= {item.issue.id: _Known.of(item, is_shown) for item, is_shown in self._read(viewer) if item.issue.id in ids}

    def settle(self, viewer: str, ids: Collection[str]) -> None:
        """Knows of what changed since you began. One that wasn't known is from then on."""
        for item, is_shown in self._read(viewer):
            if (id := item.issue.id) not in ids:
                continue
            known, began, now = self._known.get(id), self._began.get(id), _Known.of(item, is_shown)
            if known is None:  # What others said meanwhile is still to be told.
                self._known[id] = replace(now, seen=began.seen, waited=began.waited) if began else now
            elif began is None:  # It was closed, say: how it is now is your doing.
                self._known[id] = replace(now, seen=known.seen, waited=known.waited)
            else:
                self._known[id] = known.acted_on(began, now)

    def begin_opening(self, repo: str) -> None:
        """Call it before you create an issue there."""
        self._opening[repo.lower()] += 1

    def end_opening(self, repo: str) -> None:
        self._opening[repo.lower()] -= 1

    def opened(self, id: str) -> None:
        """You created that one."""
        self._opened.add(id)

    def news(self, viewer: str, left_out: Collection[str]) -> list[News]:
        """What newly needs you since the last time. Those `left_out` aren't compared: they may have been read before what
        you did to them."""
        answered = {download.name: coverage(saved) for download in (YOUR_ISSUES, ISSUES_ELSEWHERE) if (saved := self._store.saved(download))}
        # One that is gone was closed or left you alone, unless its download has no data.
        known = {id: one for id, one in self._known.items() if id in left_out or one.download not in answered}
        # What you say of following a repository shows at once, but only a fetch brings what comes of it. Until the last
        # two of them and what you say now agree, what shows up or changes there may have been so all along.
        last_fetch, this_fetch = self._covered.get(YOUR_ISSUES.name), answered.get(YOUR_ISSUES.name)
        said_before, said_now = last_fetch.said if last_fetch else {}, this_fetch.said if this_fetch else {}
        chosen = self._store.followed.choices().said()
        news: list[News] = []
        for item, is_shown in self._read(viewer):
            id, before = item.issue.id, self._known.get(item.issue.id)
            if id in left_out:
                if before:
                    known[id] = before
                continue
            # It may be the one you are creating, whose id isn't known yet: it is compared the next time.
            if before is None and self._opening[item.issue.repo.lower()] and item.issue.author_login == viewer:
                continue
            now = _Known.of(item, is_shown)
            if before is None and id in self._opened:  # It couldn't be read again: as if it had been, without a comment.
                before = replace(now, seen=Seen.of(()), waited=frozenset())
            known[id] = now.after(before) if before else now
            last = self._covered.get(now.download)
            if last is None or before is None and last.hid(item.issue.repo, answered[now.download]):
                continue
            if not said_before.get(item.issue.repo_id) == said_now.get(item.issue.repo_id) == chosen.get(item.issue.repo_id):
                continue
            if reason := _reason(item, before or now.unseen(), now):
                news.append(_told(item, reason))
        self._known = known
        self._covered |= answered
        return news

    def back(self, viewer: str, over: Collection[str]) -> tuple[list[News], set[str]]:
        """What to tell of the snoozed ones whose time came, and the ids of those that are there: `news` then tells nothing
        of that."""
        news: list[News] = []
        found: set[str] = set()
        for item, is_shown in self._read(viewer):
            if (id := item.issue.id) not in over:
                continue
            found.add(id)
            before, now = self._known.get(id), _Known.of(item, is_shown)
            self._known[id] = now.after(before) if before else now
            if now.needs_you and not (before and before.needs_you):
                news.append(_told(item, now.section.title))
        return news, found

    def _read(self, viewer: str) -> list[tuple[TriagedIssue, bool]]:
        """Every issue, with snoozes that are over ended, and whether the page shows it with its default period and no
        filter."""
        issues = self._snoozes.apply(partial(fetched_issues, self._store, viewer)).issues
        shown = {item.issue.id for item in without_headers(within_period(issues, FollowWindow.default(), datetime.now(UTC)))}
        return [(item, item.issue.id in shown) for item in issues]


def _told(item: TriagedIssue, reason: str) -> News:
    issue = item.issue
    return News(issue.title, reason, issue.repo, issue.number, issue_path(issue.repo, issue.number), View.ISSUES)


def _reason(item: TriagedIssue, before: _Known, now: _Known) -> str | None:
    """Why it newly needs you, if it does."""
    if not now.needs_you:
        return None
    waiting = [event for event in comment_events(item) if event.is_for_you]
    if new := [event.text for event in waiting if event.place == "conversation" and not before.seen.has(event)]:
        return new[-1]
    section = now.section
    # A comment that only waits again, or shows again, doesn't count.
    if section is IssueSection.AWAITING_REPLY and before.section is not section and all(before.has_waited(event) for event in waiting):
        section = now.without_comments
    if not section.needs_you:
        return None
    # Nor does being back where it was, but for the comments.
    was_there = section is before.section or (before.section is IssueSection.AWAITING_REPLY and section is before.without_comments)
    if not before.needs_you or not was_there:
        return section.title
    if section is IssueSection.READY_FOR_YOU and before.blocked and not now.blocked:
        return _UNBLOCKED
    return None
