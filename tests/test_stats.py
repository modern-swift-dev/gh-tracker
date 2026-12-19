from __future__ import annotations

import json
import tempfile
import unittest
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from ghtracker.triage import FollowWindow, View
from ghtracker.model import (
    Actor,
    ActorKind,
    PullRequestHistory,
    ReadyForReview,
    ReviewRequested,
    ReviewState,
    SubmittedReview,
    TimelineEvent,
    load_history,
    load_teams,
)
from ghtracker.render import Controls, render_page
from ghtracker.stats import Goals, Outcome, ReviewStats, Turnaround, p95, review_stats, working_time

ME = "me"
GOALS = Goals(per_workday=5, per_workweek=25)
# Wednesday, December 16th 2026, 15:00 UTC. Monday of that week is the 14th.
NOW = datetime(2026, 12, 16, 15, tzinfo=UTC)


def at(day: int, hour: int = 10, minute: int = 0) -> datetime:
    """A moment in December 2026, UTC."""
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC)


def person(login: str, kind: ActorKind = ActorKind.USER) -> Actor:
    return Actor(login=login, kind=kind, avatar_url=None)


def reviewed_by(login: str, when: datetime, state: ReviewState = ReviewState.COMMENTED) -> SubmittedReview:
    kind = ActorKind.BOT if login.endswith("[bot]") else ActorKind.USER
    return SubmittedReview(at=when, author=person(login, kind), state=state)


def asked(when: datetime, user: str | None = None, team: str | None = None) -> ReviewRequested:
    return ReviewRequested(at=when, user=user, team=team)


def history(*events: TimelineEvent, url: str = "https://github.com/acme/app/pull/1", created: datetime = at(1), cut: bool = False) -> PullRequestHistory:
    return PullRequestHistory(url=url, created_at=created, author=person("bob"), events=events, events_cut=cut)


def stats(
    reviewed: list[PullRequestHistory] | None = None,
    authored: list[PullRequestHistory] | None = None,
    teams: frozenset[str] = frozenset(),
    days: int = 30,
) -> ReviewStats:
    return review_stats(reviewed or [], authored or [], ME, teams, GOALS, days=days, now=NOW, tz=UTC)


def hours(turnarounds: tuple[Turnaround, ...]) -> list[float]:
    return [t.working_time / timedelta(hours=1) for t in turnarounds]


class WorkingTimeTests(unittest.TestCase):
    def test_counts_only_nine_to_five_on_weekdays(self) -> None:
        self.assertEqual(working_time(at(14, 8), at(14, 18), UTC), timedelta(hours=8))
        self.assertEqual(working_time(at(14, 10), at(14, 11, 30), UTC), timedelta(hours=1, minutes=30))
        # Friday 16:00 to Monday 10:00: an hour on Friday, an hour on Monday.
        self.assertEqual(working_time(at(11, 16), at(14, 10), UTC), timedelta(hours=2))
        self.assertEqual(working_time(at(12, 9), at(13, 20), UTC), timedelta())  # A weekend.
        self.assertEqual(working_time(at(14, 18), at(15, 8), UTC), timedelta())  # A night.


class PercentileTests(unittest.TestCase):
    def test_nearest_rank(self) -> None:
        def sample(*durations: float) -> list[Turnaround]:
            return [Turnaround("u", NOW, NOW, timedelta(hours=h)) for h in durations]

        self.assertIsNone(p95([]))
        self.assertEqual(p95(sample(3, 1, 2)), timedelta(hours=3))  # Fewer than 20: the slowest.
        self.assertEqual(p95(sample(*range(1, 21))), timedelta(hours=19))


class GoalTests(unittest.TestCase):
    def test_each_pull_request_counts_once_per_day(self) -> None:
        a = history(
            reviewed_by(ME, at(14)),  # Monday.
            reviewed_by(ME, at(16, 9)),  # Today, twice: one review.
            reviewed_by(ME, at(16, 11), ReviewState.APPROVED),
            reviewed_by("alice", at(16, 12)),  # Not yours.
        )
        b = history(reviewed_by(ME, at(16, 13)), url="https://github.com/acme/app/pull/2")
        c = history(reviewed_by(ME, at(11)), url="https://github.com/acme/app/pull/3")  # Last week's Friday.
        result = stats([a, b, c])
        self.assertEqual(result.today, 2)
        self.assertEqual(result.this_week, 3)
        self.assertEqual(result.reviews, 4)

    def test_days_are_the_period_s_workdays_and_any_day_with_reviews(self) -> None:
        saturday = history(reviewed_by(ME, at(12)))
        result = stats([saturday], days=7)  # Thursday 10th to Wednesday 16th.
        self.assertEqual(
            result.per_day,
            ((date(2026, 12, 10), 0), (date(2026, 12, 11), 0), (date(2026, 12, 12), 1), (date(2026, 12, 14), 0), (date(2026, 12, 15), 0), (date(2026, 12, 16), 0)),
        )
        self.assertEqual(stats([history(reviewed_by(ME, at(1)))], days=7).reviews, 0)  # Before the period.

    def test_outcome_of_a_day_is_its_verdict_over_its_comments(self) -> None:
        approved_then_replied = history(reviewed_by(ME, at(15, 10), ReviewState.APPROVED), reviewed_by(ME, at(15, 11)))
        commented = history(reviewed_by(ME, at(15)), url="https://github.com/acme/app/pull/2")
        changes = history(reviewed_by(ME, at(14), ReviewState.CHANGES_REQUESTED), url="https://github.com/acme/app/pull/3")
        result = stats([approved_then_replied, commented, changes])
        self.assertEqual(result.outcomes, ((Outcome.APPROVED, 1), (Outcome.CHANGES_REQUESTED, 1), (Outcome.COMMENTED, 1)))


class TurnaroundTests(unittest.TestCase):
    def test_my_reviews_run_from_the_first_request_since_my_last_review(self) -> None:
        pr = history(
            asked(at(14, 9), user=ME),
            asked(at(14, 10), team="acme/core"),  # Already waiting: the clock started at 9.
            reviewed_by(ME, at(14, 11)),  # 2h.
            reviewed_by(ME, at(14, 12)),  # Nobody asked again: not counted.
            asked(at(14, 16), team="acme/core"),
            reviewed_by(ME, at(15, 10)),  # 1h on Monday, 1h on Tuesday.
            asked(at(15, 11), team="acme/other"),  # Not your team.
            reviewed_by(ME, at(15, 12)),
        )
        self.assertEqual(hours(stats([pr], teams=frozenset({"acme/core"})).my_reviews), [2, 2])

    def test_my_prs_wait_until_the_first_review_by_a_person_other_than_me(self) -> None:
        requested = history(
            asked(at(14, 10), user="alice"),
            reviewed_by("copilot[bot]", at(14, 10, 5)),
            reviewed_by(ME, at(14, 11)),  # Replying to the bot.
            reviewed_by("alice", at(14, 13)),
            reviewed_by("bob", at(14, 15)),
        )
        ready = history(ReadyForReview(at(15, 9)), reviewed_by("alice", at(15, 9, 30)), created=at(14, 9))
        opened = history(reviewed_by("alice", at(15, 12)), created=at(15, 9))
        waiting = history(asked(at(15, 9), user="alice"))
        old = history(asked(at(1, 9), user="alice"), reviewed_by("alice", at(1, 10)))
        result = stats(authored=[requested, ready, opened, waiting, old], days=7)
        self.assertEqual(hours(result.my_prs), [3, 0.5, 3])


class LoadTests(unittest.TestCase):
    def test_reads_timeline_events_and_teams(self) -> None:
        node: dict[str, Any] = {
            "url": "https://github.com/acme/app/pull/1",
            "createdAt": "2026-12-01T10:00:00Z",
            "author": {"__typename": "User", "login": "bob", "avatarUrl": None},
            "timelineItems": {
                "pageInfo": {"hasNextPage": True},
                "nodes": [
                    {"__typename": "ReviewRequestedEvent", "createdAt": "2026-12-01T10:01:00Z", "requestedReviewer": {"__typename": "User", "login": ME}},
                    {"__typename": "ReviewRequestedEvent", "createdAt": "2026-12-01T10:02:00Z", "requestedReviewer": {"__typename": "Team", "combinedSlug": "acme/core"}},
                    {"__typename": "ReviewRequestedEvent", "createdAt": "2026-12-01T10:03:00Z", "requestedReviewer": {"__typename": "Bot"}},
                    {"__typename": "ReadyForReviewEvent", "createdAt": "2026-12-01T10:04:00Z"},
                    {"__typename": "PullRequestReview", "submittedAt": None, "state": "PENDING", "author": {"__typename": "User", "login": ME}},
                    {"__typename": "PullRequestReview", "submittedAt": "2026-12-01T11:00:00Z", "state": "APPROVED", "author": {"__typename": "User", "login": ME}},
                ]
            },
        }
        teams = [[{"slug": "core", "organization": {"login": "acme"}}], [{"slug": "web", "organization": {"login": "acme"}}]]
        with tempfile.TemporaryDirectory() as tmp:
            pulls, teams_file = Path(tmp) / "pulls.json", Path(tmp) / "teams.json"
            pulls.write_text(json.dumps([{"data": {"viewer": {"login": ME}, "search": {"nodes": [node, {}]}}}]))
            teams_file.write_text(json.dumps(teams))
            (pr,) = load_history(pulls)
            self.assertEqual(load_teams(teams_file), frozenset({"acme/core", "acme/web"}))
        self.assertEqual(
            pr.events,
            (
                ReviewRequested(at=datetime(2026, 12, 1, 10, 1, tzinfo=UTC), user=ME, team=None),
                ReviewRequested(at=datetime(2026, 12, 1, 10, 2, tzinfo=UTC), user=None, team="acme/core"),
                ReviewRequested(at=datetime(2026, 12, 1, 10, 3, tzinfo=UTC), user=None, team=None),
                ReadyForReview(at=datetime(2026, 12, 1, 10, 4, tzinfo=UTC)),
                SubmittedReview(at=datetime(2026, 12, 1, 11, tzinfo=UTC), author=person(ME), state=ReviewState.APPROVED),
            ),
        )


class RenderTests(unittest.TestCase):
    def page(self, result: ReviewStats) -> str:
        controls = Controls(token="t", actions=(), agents=(), default_agent="claude", error=None, refreshing=False, cache_ttl_seconds=900, follow_window=FollowWindow.WEEK,
                            repositories=(), selected_repos=frozenset(), authors=(), selected_authors=frozenset(), view=View.MY_PRS, review_target=timedelta(hours=8), now=NOW, needs_you={})
        return render_page([], ME, NOW, controls, result)

    def test_shows_goals_times_and_charts(self) -> None:
        reviewed = history(asked(at(16, 9), user=ME), reviewed_by(ME, at(16, 10, 30), ReviewState.APPROVED))
        mine = history(asked(at(14, 9), user="alice"), reviewed_by("alice", at(15, 11)))
        page = self.page(stats([reviewed], [mine], days=7))
        self.assertIn("<strong>1</strong><span>/ 5</span>", page)
        self.assertIn("<strong>1</strong><span>/ 25</span>", page)
        self.assertIn("4 more to reach the goal", page)
        self.assertIn("<strong>1d 2h</strong>", page)  # Your PR: 8h on Monday, 2h on Tuesday; a day is 8h.
        self.assertIn("<strong>1h 30m</strong>", page)  # Your review.
        self.assertIn("P95 of 1 pull request (the slowest)", page)
        self.assertIn('data-tip="Wed Dec 16: 1 review"', page)
        self.assertIn("Goal 5", page)
        self.assertIn('aria-label="Approved: 1"', page)

    def test_flags_histories_cut_short(self) -> None:
        self.assertNotIn('class="stats-note"', self.page(stats(days=7)))  # The stylesheet names it too.
        result = stats([history(cut=True)], [history(cut=True), history()], days=7)
        self.assertEqual(result.cut_short, 2)
        self.assertIn("2 pull requests had more than 100 review requests and reviews", self.page(result))

    def test_empty_period(self) -> None:
        page = self.page(stats(days=7))
        self.assertIn("No pull requests in this period", page)
        self.assertIn("No reviews in the last 7 days.", page)


if __name__ == "__main__":
    unittest.main()
