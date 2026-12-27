"""Review statistics: goals of reviews per workday and workweek, and how long reviews take (P95, working hours)."""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, tzinfo
from enum import StrEnum

from .model import PullRequestHistory, ReadyForReview, ReviewRequested, ReviewRequestRemoved, ReviewState, SubmittedReview

# Working hours, in the local time zone. Only these count towards a review's waiting time.
WORKDAY_START = time(9)
WORKDAY_END = time(17)
WORKDAYS = range(5)  # Monday to Friday, as date.weekday() numbers them.

# The full weeks before this one whose pull requests the review goals are worked out from.
GOAL_WEEKS = 4


class Outcome(StrEnum):
    """What a day's review of a pull request concluded, in display order."""

    APPROVED = "approved"
    CHANGES_REQUESTED = "changes"
    COMMENTED = "commented"
    DISMISSED = "dismissed"

    @property
    def label(self) -> str:
        return _OUTCOME_LABELS[self]


_OUTCOME_LABELS: dict[Outcome, str] = {
    Outcome.APPROVED: "Approved",
    Outcome.CHANGES_REQUESTED: "Changes requested",
    Outcome.COMMENTED: "Comments only",
    Outcome.DISMISSED: "Dismissed",
}


@dataclass(frozen=True)
class Goals:
    """0 means no goal."""

    per_workday: int
    per_workweek: int
    is_share: bool = False  # Worked out from the pull requests others open, rather than set in config.env.


@dataclass(frozen=True)
class Turnaround:
    """Working time from when a review was asked for until it came."""

    url: str
    asked_at: datetime
    reviewed_at: datetime
    working_time: timedelta


@dataclass(frozen=True)
class ReviewStats:
    goals: Goals | None  # None when they aren't known.
    days: int  # The period the rest covers, ending today.
    today: int  # Pull requests you reviewed today.
    this_week: int  # Pull requests you reviewed each day this week, summed.
    per_day: tuple[tuple[date, int], ...]  # Each workday of the period (and any other day with reviews), oldest first.
    outcomes: tuple[tuple[Outcome, int], ...]  # Over the period, in Outcome order, zeros left out.
    my_prs: tuple[Turnaround, ...]  # Your pull requests' first review by someone else, over the period.
    my_reviews: tuple[Turnaround, ...]  # Your reviews of others' pull requests that were asked of you, over the period.
    received: int  # Reviews others gave your pull requests over the period, once per pull request, reviewer and day.
    approved_merges: tuple[str, ...]  # URLs of pull requests merged over the period after you approved them, by merge time.
    streak: int  # Workdays in a row, back from today, you met the daily goal. Today counts once met, and breaks nothing before.
    streak_capped: bool  # The streak reaches the start of the period: it may be longer.
    cut_short: int  # Pull requests with more review events than were read: the figures may miss some.

    @property
    def reviews(self) -> int:
        return sum(count for _, count in self.per_day)


def review_goals(daily: int | None, weekly: int | None, share: int | None) -> Goals | None:
    """The goals set in config.env, and for those that aren't (None), ones that match: a week is 5 workdays, and with no
    goal set at all, it's your weekly share. None when that isn't known. Under 5 a week there is no daily goal: one a day
    would overstate it."""
    workdays = len(WORKDAYS)
    is_share = daily is None and weekly is None
    if weekly is None:
        weekly = share if daily is None else daily * workdays
    if weekly is None:
        return None
    if daily is None:
        daily = math.ceil(weekly / workdays) if weekly >= workdays else 0
    return Goals(per_workday=daily, per_workweek=weekly, is_share=is_share)


def goal_weeks(now: datetime, tz: tzinfo | None = None) -> tuple[date, date]:
    """The Mondays that the last GOAL_WEEKS full weeks start on, and end before."""
    today = _day(now, tz)
    monday = today - timedelta(days=today.weekday())
    return monday - timedelta(weeks=GOAL_WEEKS), monday


def weekly_share(
    opened: Sequence[PullRequestHistory], viewer: str, reviews_per_pr: int, now: datetime, tz: tzinfo | None = None
) -> int:
    """Your fair share of a week's reviews: what the pull requests other people opened over the last GOAL_WEEKS full
    weeks need, split evenly between you and those who reviewed others' in each one's repository in those weeks, its
    author aside.

    `opened` is every pull request opened in the repositories you review since a week before those, yours included: they
    tell who reviews there. Bots' pull requests don't count."""
    start, end = goal_weeks(now, tz)
    reviewers: dict[str, set[str]] = {}
    for pr in opened:
        if not pr.is_by_bot:
            reviewers.setdefault(pr.repo, {viewer.lower()}).update(
                e.author.login.lower()
                for e in pr.events
                if isinstance(e, SubmittedReview) and e.author and not e.author.is_bot and start <= _day(e.at, tz) < end
                and not (pr.author and _is(e.author.login, pr.author.login))  # GitHub makes a review of an author's answer too.
            )
    share = 0.0
    for pr in opened:
        author = pr.author.login.lower() if pr.author else None
        if pr.is_by_bot or author == viewer.lower() or not start <= _day(pr.created_at, tz) < end:
            continue
        share += min(reviews_per_pr / len(reviewers[pr.repo] - {author}), 1)  # You review each one once.
    return round(share / GOAL_WEEKS)


def review_stats(
    reviewed: Sequence[PullRequestHistory],
    authored: Sequence[PullRequestHistory],
    viewer: str,
    teams: frozenset[str],
    goals: Goals | None,
    days: int,
    now: datetime,
    tz: tzinfo | None = None,
) -> ReviewStats:
    """Statistics over the `days` ending at `now`. `tz` is the time zone of days and working hours; None means local.

    A review counts once per pull request and day: several submissions (or replies to threads,
    which GitHub records as reviews) on the same pull request that day are one review.
    Reviews of bots' pull requests don't count, as those don't count towards the goals either.
    """
    reviewed = [pr for pr in reviewed if not pr.is_by_bot]
    today = _day(now, tz)
    first_day = today - timedelta(days=days - 1)
    since = _at(first_day, time(0), tz)

    # Per pull request and day, the most telling outcome of your reviews that day.
    outcomes: dict[tuple[str, date], Outcome] = {}
    for pr in reviewed:
        for event in pr.events:
            if isinstance(event, SubmittedReview) and _by_viewer(event, viewer):
                key = (pr.url, _day(event.at, tz))
                outcomes[key] = _stronger(outcomes.get(key), _outcome(event.state))

    per_date = Counter(day for _, day in outcomes)
    monday = today - timedelta(days=today.weekday())
    days_shown = [day for day in _dates(first_day, today) if day.weekday() in WORKDAYS or per_date[day]]
    in_period = Counter(outcome for (_, day), outcome in outcomes.items() if first_day <= day <= today)
    daily_goal = goals.per_workday if goals else 0
    workdays = [day for day in reversed(_dates(first_day, today)) if day.weekday() in WORKDAYS and daily_goal > 0]
    if workdays and workdays[0] == today and per_date[today] < daily_goal:
        workdays = workdays[1:]  # Today isn't over.
    streak = next((n for n, day in enumerate(workdays) if per_date[day] < daily_goal), len(workdays))

    return ReviewStats(
        goals=goals,
        days=days,
        today=per_date[today],
        this_week=sum(count for day, count in per_date.items() if monday <= day <= today),
        per_day=tuple((day, per_date[day]) for day in days_shown),
        outcomes=tuple((o, in_period[o]) for o in Outcome if in_period[o]),
        my_prs=tuple(t for pr in authored if (t := _first_review(pr, viewer, tz)) and t.reviewed_at >= since),
        my_reviews=tuple(t for pr in reviewed for t in _my_reviews(pr, viewer, teams, tz) if t.reviewed_at >= since),
        received=len(
            {
                (pr.url, event.author.login.lower() if event.author else None, day)
                for pr in authored
                for event in pr.events
                if isinstance(event, SubmittedReview) and _by_someone_else(event, viewer)
                and first_day <= (day := _day(event.at, tz)) <= today
            }
        ),
        approved_merges=tuple(
            pr.url
            for pr in sorted(reviewed, key=lambda pr: pr.merged_at or since)
            if pr.merged_at is not None and pr.merged_at >= since and _approved_before(pr, pr.merged_at, viewer)
        ),
        streak=streak,
        streak_capped=bool(workdays) and streak == len(workdays),
        cut_short=sum(pr.events_cut for pr in (*reviewed, *authored)),
    )


def p95(turnarounds: Sequence[Turnaround]) -> timedelta | None:
    """The 95th percentile of the working times (nearest rank): with fewer than 20, the slowest one."""
    if not turnarounds:
        return None
    times = sorted(t.working_time for t in turnarounds)
    return times[math.ceil(0.95 * len(times)) - 1]


def working_time(start: datetime, end: datetime, tz: tzinfo | None = None) -> timedelta:
    """Time between start and end that falls within working hours, Monday to Friday."""
    total = timedelta()
    for day in _dates(_day(start, tz), _day(end, tz)):
        if day.weekday() not in WORKDAYS:
            continue
        overlap = min(end, _at(day, WORKDAY_END, tz)) - max(start, _at(day, WORKDAY_START, tz))
        total += max(overlap, timedelta())
    return total


def _first_review(pr: PullRequestHistory, viewer: str, tz: tzinfo | None) -> Turnaround | None:
    """Your pull request's wait, from when you asked for a review (else when it was opened or marked ready),
    until its first review by a person other than you. A request that was withdrawn by then doesn't count."""
    review = next((e for e in pr.events if isinstance(e, SubmittedReview) and _by_someone_else(e, viewer)), None)
    if review is None:
        return None
    before = [e for e in pr.events if e.at <= review.at]
    waiting: dict[str, datetime] = {}
    for event in before:
        if isinstance(event, ReviewRequested | ReviewRequestRemoved):
            _follow(waiting, event)
    asked = min(waiting.values(), default=None)
    ready = next((e.at for e in reversed(before) if isinstance(e, ReadyForReview)), pr.created_at)
    start = asked or ready
    return Turnaround(pr.url, start, review.at, working_time(start, review.at, tz))


def _my_reviews(pr: PullRequestHistory, viewer: str, teams: frozenset[str], tz: tzinfo | None) -> list[Turnaround]:
    """Each of your reviews that answered a request: from the first request (to you or one of your teams) that wasn't
    withdrawn since your previous review, until this one. Reviews nobody asked of you are left out."""
    turnarounds = []
    waiting: dict[str, datetime] = {}
    for event in pr.events:
        if isinstance(event, ReviewRequested | ReviewRequestRemoved):
            if _is(event.user, viewer) or event.team in teams:
                _follow(waiting, event)
        elif isinstance(event, SubmittedReview) and _by_viewer(event, viewer):
            if waiting:
                asked = min(waiting.values())
                turnarounds.append(Turnaround(pr.url, asked, event.at, working_time(asked, event.at, tz)))
            waiting.clear()
    return turnarounds


def _follow(waiting: dict[str, datetime], event: ReviewRequested | ReviewRequestRemoved) -> None:
    """Keeps `waiting`, when each user or team that is still asked was, up to date. Ignores bots and those you can't see."""
    if reviewer := event.user or event.team:
        if isinstance(event, ReviewRequested):
            waiting.setdefault(reviewer.lower(), event.at)
        else:
            waiting.pop(reviewer.lower(), None)


def _approved_before(pr: PullRequestHistory, moment: datetime, viewer: str) -> bool:
    """Whether your last verdict before that moment approved it. Comment-only reviews (and replies) are no verdict."""
    verdicts = [
        e.state
        for e in pr.events
        if isinstance(e, SubmittedReview) and _by_viewer(e, viewer) and e.at <= moment and e.state is not ReviewState.COMMENTED
    ]
    return bool(verdicts) and verdicts[-1] is ReviewState.APPROVED


def _by_viewer(review: SubmittedReview, viewer: str) -> bool:
    return review.author is not None and _is(review.author.login, viewer)


def _by_someone_else(review: SubmittedReview, viewer: str) -> bool:
    return review.author is None or (not review.author.is_bot and not _is(review.author.login, viewer))  # None once its account is deleted.


def _is(login: str | None, viewer: str) -> bool:
    return login is not None and login.lower() == viewer.lower()


_OUTCOMES: dict[ReviewState, Outcome] = {
    ReviewState.APPROVED: Outcome.APPROVED,
    ReviewState.CHANGES_REQUESTED: Outcome.CHANGES_REQUESTED,
    ReviewState.DISMISSED: Outcome.DISMISSED,
}


def _outcome(state: ReviewState) -> Outcome:
    return _OUTCOMES.get(state, Outcome.COMMENTED)


# A verdict outweighs comments, whatever their order in the day.
_STRENGTH = {Outcome.COMMENTED: 0, Outcome.DISMISSED: 1, Outcome.APPROVED: 2, Outcome.CHANGES_REQUESTED: 2}


def _stronger(previous: Outcome | None, latest: Outcome) -> Outcome:
    """The day's outcome: the latest verdict, unless the latest review only commented."""
    if previous is None or _STRENGTH[latest] >= _STRENGTH[previous]:
        return latest
    return previous


def _dates(first: date, last: date) -> list[date]:
    return [first + timedelta(days=n) for n in range((last - first).days + 1)]


def _day(moment: datetime, tz: tzinfo | None) -> date:
    return moment.astimezone(tz).date()


def _at(day: date, clock: time, tz: tzinfo | None) -> datetime:
    """That wall-clock time on that day, aware. With tz None, the local time zone, daylight saving time included."""
    naive = datetime.combine(day, clock)
    return naive.replace(tzinfo=tz) if tz is not None else naive.astimezone()
