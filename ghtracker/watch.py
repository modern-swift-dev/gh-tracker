"""Notices the pull requests that newly need you after each fetch, for notifications."""

from __future__ import annotations

import threading
from collections import Counter
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from .github.store import Snapshot, Store
from .model import Mergeable, MergeState, Review, ReviewDecision, ReviewRequested, ReviewState
from .render import review_path
from .snooze import Snoozes
from .triage import FollowWindow, Lane, Role, TriagedPR, View, within_window


_OUTCOMES = (Lane.CHECKS_FAILING, Lane.READY_TO_MERGE)  # Of a push or a re-run: news even about one that already needed you.


@dataclass(frozen=True)
class Notification:
    title: str
    body: str
    path: str  # The page it opens, on this server.


@dataclass(frozen=True)
class _Known:
    """What a pull request asked of you."""

    lane: Lane
    needs_you: bool
    said: frozenset[str]  # What names each comment, review and review request on it, whether it asks something of you or not.


@dataclass(frozen=True)
class _News:
    item: TriagedPR
    reason: str


class Watch:
    """Compares what each pull request asks of you with the last time. Pull requests are first seen in silence when their
    search had no answer before: at the first fetch after a start, say."""

    def __init__(self, store: Store, snoozes: Snoozes, notify: Callable[[Notification], None]) -> None:
        self._store = store
        self._snoozes = snoozes
        self._notify = notify
        self._lock = threading.Lock()  # Guards the fields below.
        self._known: dict[str, _Known] = {}  # By URL.
        self._searched: frozenset[Role] = frozenset()  # The searches that answered.
        self._undecided: set[str] = set()  # First seen in silence, before GitHub said whether they can be merged.
        self._acting: Counter[str] = Counter()  # Those you are acting on now.
        self._began: dict[str, Lane] = {}  # The section each was in when you began.
        self._unsettled: set[str] = set()  # Those you acted on, before GitHub said whether they can be merged.
        self._outdated: set[str] = set()  # Those you acted on since the running fetch started: it may have read them before.

    def fetched(self) -> None:
        """Notifies about what a fetch that just ended brought, in one notification at most."""
        if not self._store.has_cache():
            return
        with self._lock:
            news = self._news(self._store.snapshot())
        if news:
            self._notify(_notification(news))

    @contextmanager
    def acting_on(self, urls: Collection[str]) -> Iterator[None]:
        """What you do to those pull requests meanwhile isn't news to you, but what comes of it later is."""
        with self._lock:
            self._began |= {item.pr.url: item.lane for item, _ in self._shown(self._store.snapshot()) if item.pr.url in urls and not self._acting[item.pr.url]}
            self._acting.update(urls)
        try:
            yield
        finally:
            with self._lock:
                self._acting.subtract(urls)
                if self._store.is_refreshing:
                    self._outdated.update(urls)
                self._settle(urls)

    def _settle(self, urls: Collection[str]) -> None:
        snapshot = self._store.snapshot()
        for item, is_shown in self._shown(snapshot):
            if (url := item.pr.url) not in urls or url not in self._known:
                continue
            if _is_undecided(item, self._known[url]):
                self._unsettled.add(url)
            elif self._began.get(url) is item.lane is not self._known[url].lane:
                pass  # It had changed before: that is news, which the running fetch is about to tell.
            else:
                # What others said meanwhile is still news.
                self._known[url] = replace(_known(item, is_shown), said=self._known[url].said)
                self._unsettled.discard(url)

    def _shown(self, snapshot: Snapshot) -> list[tuple[TriagedPR, bool]]:
        """Every pull request, and whether the page shows it with its default period and no filter."""
        items = self._snoozes.apply(snapshot.items)
        shown = {item.pr.url for item in within_window(items, FollowWindow.default(), datetime.now(UTC))}
        return [(item, item.pr.url in shown) for item in items]

    def _news(self, snapshot: Snapshot) -> list[_News]:
        news: list[_News] = []
        # One that is gone was closed or left you alone, unless its download failed.
        known = dict(self._known) if self._store.last_error else {}
        for item, is_shown in self._shown(snapshot):
            url = item.pr.url
            before, now = self._known.get(url), _known(item, is_shown)
            is_silent = before is None and (item.role not in self._searched or url in self._undecided)
            if before and (self._acting[url] or url in self._outdated):
                known[url] = before
            elif _is_undecided(item, before):
                if before:
                    known[url] = before
                elif is_silent:
                    self._undecided.add(url)
                else:
                    known[url] = _Known(Lane.WAITING, False, now.said)
            else:
                known[url] = now
                self._undecided.discard(url)
                if not is_silent and now.needs_you:
                    if before is None or not before.needs_you:
                        news.append(_News(item, item.lane.title))
                    elif new := [said for name, said in _events(item, snapshot).items() if name not in before.said]:
                        news.append(_News(item, new[-1]))
                    elif item.lane in _OUTCOMES and item.lane is not before.lane and url not in self._unsettled:
                        news.append(_News(item, item.lane.title))
                self._unsettled.discard(url)
        self._known = known
        self._searched |= snapshot.searched
        listed = {item.pr.url for item in snapshot.items}
        self._undecided &= listed
        self._unsettled &= listed
        self._outdated.clear()
        return news


def _known(item: TriagedPR, is_shown: bool) -> _Known:
    pr = item.pr
    comments = [thread.last_comment for thread in pr.review_threads] + [pr.last_comment]
    requests = [event for event in pr.review_timeline if isinstance(event, ReviewRequested)]
    said = [*(comment.url for comment in comments if comment), *map(_review_name, pr.latest_reviews), *map(_request_name, requests)]
    return _Known(item.lane, is_shown and item.lane.needs_you, frozenset(said))


def _review_name(review: Review) -> str:
    return f"{review.url} {review.submitted_at}"


def _request_name(request: ReviewRequested) -> str:
    return f"requested {request.user or request.team} {request.at}"


def _is_undecided(item: TriagedPR, before: _Known | None) -> bool:
    """Whether its section may only be one it goes through while GitHub works out if it can be merged."""
    pr = item.pr
    if pr.merge_queue is not None or (pr.mergeable is not Mergeable.UNKNOWN and pr.merge_state is not MergeState.UNKNOWN):
        return False
    if item.lane is Lane.WAITING:  # Is it ready, or does it conflict? One that failed or had a comment has really changed.
        return before is None or before.lane in (Lane.READY_TO_MERGE, Lane.NEEDS_REBASE)
    # They may be optional, or it may still conflict, which comes first and may be what you snoozed.
    return item.lane is Lane.CHECKS_FAILING and (pr.review_decision is ReviewDecision.APPROVED or (before is not None and before.lane in (Lane.NEEDS_REBASE, Lane.SNOOZED)))


_VERDICTS = {ReviewState.APPROVED: ": approved", ReviewState.CHANGES_REQUESTED: ": changes requested"}


def _events(item: TriagedPR, snapshot: Snapshot) -> dict[str, str]:
    """The comments waiting for you, the reviews and the requests for yours: what names each one, and what to say of it."""
    pr, viewer = item.pr, snapshot.viewer
    events = {comment.url: f"Comment by @{comment.author}" for comment in item.pending_comments}
    for review in pr.latest_reviews:
        # GitHub makes a review of an answer in a thread too: the author's are none.
        if not review.by_bot and review.author not in (viewer, pr.author_login):
            events[_review_name(review)] = f"Review by @{review.author or 'ghost'}{_VERDICTS.get(review.state, '')}"
    for event in pr.review_timeline:
        if isinstance(event, ReviewRequested) and item.role is not Role.AUTHOR and (event.user == viewer or event.team in snapshot.teams):
            events[_request_name(event)] = "Review requested"
    return events


def _notification(news: list[_News]) -> Notification:
    if len(news) == 1:
        pr = news[0].item.pr
        return Notification(pr.title, f"{news[0].reason}\n{pr.repo}#{pr.number}", review_path(pr.repo, pr.number))
    are_reviews = all(one.item.lane.view is View.MY_REVIEWS for one in news)
    lines = (f"{one.item.pr.title}: {one.reason[0].lower()}{one.reason[1:]}" for one in news)
    return Notification(f"{len(news)} pull requests need you", "\n".join(lines), f"/?view={View.MY_REVIEWS.value}" if are_reviews else "/")
