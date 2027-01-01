from __future__ import annotations

import json
import unittest
from datetime import UTC, date, datetime, timedelta
from typing import Any

from ghtracker.triage import FollowWindow, View
from ghtracker.model import (
    Actor,
    ActorKind,
    PullRequestHistory,
    ReadyForReview,
    ReviewRequested,
    ReviewRequestRemoved,
    ReviewState,
    SubmittedReview,
    TimelineEvent,
    parse_history,
    parse_teams,
)
from ghtracker.render import render_page
from ghtracker.render_list import Controls
from ghtracker.stats import Goals, Outcome, ReviewStats, Turnaround, p95, review_goals, review_stats, weekly_share, working_time

ME = "me"
GOALS = Goals(per_workday=5, per_workweek=25)
# Wednesday, December 16th 2026, 15:00 UTC. Monday of that week is the 14th.
NOW = datetime(2026, 12, 16, 15, tzinfo=UTC)


def at(day: int, hour: int = 10, minute: int = 0) -> datetime:
    """A moment in December 2026, UTC."""
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC)


def person(login: str, kind: ActorKind = ActorKind.USER) -> Actor:
    return Actor(login=login, kind=kind)


def reviewed_by(login: str, when: datetime, state: ReviewState = ReviewState.COMMENTED) -> SubmittedReview:
    kind = ActorKind.BOT if login.endswith("[bot]") else ActorKind.USER
    return SubmittedReview(at=when, author=person(login, kind), state=state)


def asked(when: datetime, user: str | None = None, team: str | None = None) -> ReviewRequested:
    return ReviewRequested(at=when, user=user, team=team)


def withdrawn(when: datetime, user: str | None = None, team: str | None = None) -> ReviewRequestRemoved:
    return ReviewRequestRemoved(at=when, user=user, team=team)


def by_deleted_account(when: datetime, state: ReviewState = ReviewState.COMMENTED) -> SubmittedReview:
    return SubmittedReview(at=when, author=None, state=state)


def history(*events: TimelineEvent, url: str = "https://github.com/acme/app/pull/1", created: datetime = at(1), cut: bool = False,
            merged: datetime | None = None, author: Actor = Actor("bob", ActorKind.USER)) -> PullRequestHistory:
    return PullRequestHistory(url=url, created_at=created, merged_at=merged, author=author, events=events, events_cut=cut)


def stats(
    reviewed: list[PullRequestHistory] | None = None,
    authored: list[PullRequestHistory] | None = None,
    teams: frozenset[str] = frozenset(),
    days: int = 30,
    goals: Goals = GOALS,
) -> ReviewStats:
    return review_stats(reviewed or [], authored or [], ME, teams, goals, days=days, now=NOW, tz=UTC)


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


    def test_reviews_of_bots_pull_requests_do_not_count(self) -> None:
        bot = history(asked(at(10), user=ME), reviewed_by(ME, at(16), ReviewState.APPROVED), author=person("dependabot", ActorKind.BOT), merged=at(16, 11), cut=True)
        others = history(asked(at(16, 9), user=ME), reviewed_by(ME, at(16)), url="https://github.com/acme/app/pull/2")
        result = stats([bot, others])
        self.assertEqual((result.today, result.this_week, result.reviews, result.outcomes), (1, 1, 1, ((Outcome.COMMENTED, 1),)))
        self.assertEqual(result, stats([others]))


class WeeklyShareTests(unittest.TestCase):
    """The 4 full weeks before NOW's are from Monday, November 16th to Sunday, December 13th."""

    def share(self, opened: list[PullRequestHistory], reviews_per_pr: int = 2, now: datetime = NOW) -> int:
        return weekly_share(opened, ME, reviews_per_pr, now, UTC)

    def opened(self, count: int, *reviewers: str, repo: str = "acme/app", created: datetime = at(8), author: Actor = Actor("bob", ActorKind.USER)) -> list[PullRequestHistory]:
        events = [reviewed_by(login, created) for login in reviewers]
        return [history(*events, url=f"https://github.com/{repo}/pull/{n}", created=created, author=author) for n in range(count)]

    def test_splits_the_reviews_needed_between_the_people_who_review_there(self) -> None:
        # 10 a week, 2 reviews each, between me, alice, carol and dave: bob is the author, whatever he replies, and bots don't review.
        prs = self.opened(40, "Alice", "alice", "carol", "dave", "bob", "copilot[bot]")
        self.assertEqual(self.share(prs), 5)
        self.assertEqual(self.share(prs, reviews_per_pr=1), 2)  # 2.5, rounded to even.

    def test_you_review_a_pull_request_only_once(self) -> None:
        self.assertEqual(self.share(self.opened(40)), 10)  # Nobody else reviews: not 20.

    def test_answering_on_your_own_pull_requests_is_not_reviewing(self) -> None:
        authors = [person(f"author{n}") for n in range(6)]  # 60 pull requests in 4 weeks, which only you and alice review.
        prs = [pr for author in authors for pr in self.opened(10, "alice", author.login.upper(), author=author)]
        self.assertEqual(self.share(prs), 15)

    def test_holds_still_from_monday_to_sunday(self) -> None:
        before = datetime(2026, 11, 11, 10, tzinfo=UTC)  # The week before those 4.
        prs = [
            *self.opened(40, "alice"),
            *self.opened(1, "carol", "dave", created=before),  # They haven't reviewed since.
            history(reviewed_by("erin", at(8)), created=before, url="https://github.com/acme/app/pull/100"),  # She has.
        ]
        week = [self.share(prs, now=at(day)) for day in range(14, 21)]
        self.assertEqual(week, [7] * 7)  # 10 a week, 2 reviews each, between 3.
        this_week = history(reviewed_by("frank", at(14)), created=at(8), url="https://github.com/acme/app/pull/101")
        self.assertEqual(self.share([*prs, this_week], now=at(14, 23)), self.share([*prs, history(created=at(8))], now=at(14, 23)))
        self.assertLess(self.share([*prs, this_week], now=at(21)), 7)

    def test_each_repository_has_its_own_reviewers(self) -> None:
        self.assertEqual(self.share(self.opened(40, "alice", "carol", "dave") + self.opened(8, "alice", repo="acme/web")), 7)

    def test_your_own_pull_requests_only_tell_who_reviews(self) -> None:
        mine = self.opened(40, "alice", "carol", "dave", author=person(ME))
        self.assertEqual(self.share(mine), 0)
        self.assertEqual(self.share(mine + self.opened(40)), 5)

    def test_leaves_out_bots_pull_requests_and_other_weeks(self) -> None:
        self.assertEqual(self.share(self.opened(40, author=person("dependabot", ActorKind.BOT))), 0)
        self.assertEqual(self.share(self.opened(40, created=at(14, 0))), 0)  # This week.
        self.assertEqual(self.share(self.opened(40, created=at(13, 23))), 10)
        self.assertEqual(self.share(self.opened(40, created=datetime(2026, 11, 16, tzinfo=UTC))), 10)
        self.assertEqual(self.share(self.opened(40, created=datetime(2026, 11, 15, 23, tzinfo=UTC))), 0)

    def test_goals_follow_from_the_share_or_from_those_set(self) -> None:
        self.assertEqual(review_goals(None, None, share=12), Goals(per_workday=3, per_workweek=12, is_share=True))
        self.assertEqual(review_goals(None, None, share=4), Goals(per_workday=0, per_workweek=4, is_share=True))
        self.assertEqual(review_goals(None, 25, share=12), Goals(per_workday=5, per_workweek=25))
        self.assertEqual(review_goals(3, None, share=12), Goals(per_workday=3, per_workweek=15))
        self.assertEqual(review_goals(0, 8, share=12), Goals(per_workday=0, per_workweek=8))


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


    def test_a_withdrawn_request_is_not_waited_for(self) -> None:
        teams = frozenset({"acme/core"})
        for user, team in ((ME, None), (None, "acme/core")):
            with self.subTest(user=user, team=team):
                again = history(asked(at(1, 9), user, team), withdrawn(at(1, 10), user, team), asked(at(14, 9), user, team), reviewed_by(ME, at(14)))
                unasked = history(asked(at(1, 9), user, team), withdrawn(at(1, 10), user, team), reviewed_by(ME, at(14)))
                self.assertEqual(hours(stats([again, unasked], teams=teams).my_reviews), [1])
        both = history(asked(at(14, 9), user=ME), asked(at(14, 11), team="acme/core"), withdrawn(at(14, 12), user=ME), reviewed_by(ME, at(14, 14)))
        someone_else_s = history(asked(at(14, 9), user=ME), asked(at(14, 9), user="alice"), withdrawn(at(14, 10), user="alice"), reviewed_by(ME, at(14, 14)))
        self.assertEqual(hours(stats([both, someone_else_s], teams=teams).my_reviews), [3, 5])

    def test_my_prs_do_not_wait_for_withdrawn_requests(self) -> None:
        again = history(asked(at(14, 9), user="alice"), withdrawn(at(14, 10), user="alice"), asked(at(14, 12), user="alice"), reviewed_by("alice", at(14, 13)))
        other = history(asked(at(14, 9), user="alice"), asked(at(14, 11), team="acme/core"), withdrawn(at(14, 12), user="alice"), reviewed_by("bob", at(14, 13)))
        # Nobody is asked anymore: it waits since it was opened.
        unasked = history(asked(at(14, 11), user="alice"), withdrawn(at(14, 12), user="alice"), reviewed_by("bob", at(14, 13)), created=at(14, 9))
        self.assertEqual(hours(stats(authored=[again, other, unasked]).my_prs), [1, 2, 4])

    def test_a_deleted_account_is_somebody_else(self) -> None:
        mine = history(asked(at(14, 9), user="alice"), by_deleted_account(at(14, 10), ReviewState.APPROVED), reviewed_by("alice", at(14, 12)))
        result = stats(authored=[mine])
        self.assertEqual((hours(result.my_prs), result.received), ([1], 2))


class GivenAndReceivedTests(unittest.TestCase):
    def test_received_counts_each_reviewer_once_per_pull_request_and_day(self) -> None:
        mine = history(
            reviewed_by("alice", at(14, 10)),
            reviewed_by("alice", at(14, 11), ReviewState.APPROVED),  # Same reviewer, same day: one review.
            reviewed_by("bob", at(14, 12)),
            reviewed_by("alice", at(15, 10)),
            reviewed_by("copilot[bot]", at(15, 11)),  # Bots don't count...
            reviewed_by(ME, at(15, 12)),  # ...nor your replies.
            reviewed_by("alice", at(1, 10)),  # Before the period.
        )
        other = history(reviewed_by("alice", at(14, 10)), url="https://github.com/acme/app/pull/2")
        given = history(reviewed_by(ME, at(14)), url="https://github.com/acme/app/pull/3")
        result = stats([given], [mine, other], days=7)
        self.assertEqual((result.reviews, result.received), (1, 4))


class MergedAfterApprovalTests(unittest.TestCase):
    def test_counts_merges_whose_last_verdict_from_you_before_them_approved(self) -> None:
        def pr(number: int, *events: TimelineEvent, merged: datetime | None = at(15)) -> PullRequestHistory:
            return history(*events, url=f"https://github.com/acme/app/pull/{number}", merged=merged)

        approved = ReviewState.APPROVED
        result = stats([
            pr(1, reviewed_by(ME, at(14), approved), merged=at(16)),
            pr(2, reviewed_by(ME, at(14), approved), reviewed_by(ME, at(14, 11))),  # A comment after approving.
            pr(3, reviewed_by(ME, at(14), approved), reviewed_by(ME, at(14, 11), ReviewState.CHANGES_REQUESTED)),
            pr(4, reviewed_by(ME, at(14), approved), reviewed_by(ME, at(14, 11), ReviewState.DISMISSED)),
            pr(5, reviewed_by("alice", at(14), approved)),  # Not yours.
            pr(6, reviewed_by(ME, at(14), approved), merged=None),  # Not merged.
            pr(7, reviewed_by(ME, at(1), approved), merged=at(2)),  # Before the period.
            pr(8, reviewed_by(ME, at(16), approved)),  # Approved after the merge.
        ], days=7)
        self.assertEqual(result.approved_merges, ("https://github.com/acme/app/pull/2", "https://github.com/acme/app/pull/1"))


def reviewed_on(*days: tuple[int, int]) -> list[PullRequestHistory]:
    """For each (day, count), that many pull requests you reviewed that day."""
    return [history(reviewed_by(ME, at(day)), url=f"https://github.com/acme/app/pull/{day * 100 + n}") for day, count in days for n in range(count)]


class StreakTests(unittest.TestCase):
    def test_counts_workdays_meeting_the_goal_back_from_today(self) -> None:
        # Thursday 10th short of the goal; Friday, Monday and Tuesday met it; the weekend doesn't matter.
        result = stats(reviewed_on((10, 4), (11, 5), (14, 5), (15, 6), (16, 2)))
        self.assertEqual((result.streak, result.streak_capped), (3, False))  # Today isn't over: it doesn't break it...
        self.assertEqual(stats(reviewed_on((10, 4), (11, 5), (14, 5), (15, 6), (16, 5))).streak, 4)  # ...and counts once met.
        self.assertEqual(stats(reviewed_on((15, 4), (16, 5))).streak, 1)

    def test_stops_at_the_start_of_the_period(self) -> None:
        result = stats(reviewed_on((11, 5), (14, 5), (15, 5), (16, 5)), days=3)
        self.assertEqual((result.streak, result.streak_capped), (3, True))
        self.assertIn("3+ workdays meeting the goal", RenderTests().page(result))


    def test_no_daily_goal_means_no_streak(self) -> None:
        result = stats(reviewed_on((15, 1), (16, 1)), goals=Goals(per_workday=0, per_workweek=4, is_share=True))
        self.assertEqual((result.streak, result.streak_capped), (0, False))
        page = RenderTests().page(result)
        self.assertIn("No daily goal", page)
        self.assertIn("<strong>2</strong><span>/ 4</span>", page)
        self.assertNotIn("Goal met", page)
        self.assertNotIn('class="goal-line"', page)


class LoadTests(unittest.TestCase):
    def test_reads_timeline_events_and_teams(self) -> None:
        node: dict[str, Any] = {
            "url": "https://github.com/acme/app/pull/1",
            "createdAt": "2026-12-01T10:00:00Z",
            "mergedAt": "2026-12-02T10:00:00Z",
            "author": {"__typename": "User", "login": "bob"},
            "timelineItems": {
                "pageInfo": {"hasNextPage": True},
                "nodes": [
                    {"__typename": "ReviewRequestedEvent", "createdAt": "2026-12-01T10:01:00Z", "requestedReviewer": {"__typename": "User", "login": ME}},
                    {"__typename": "ReviewRequestedEvent", "createdAt": "2026-12-01T10:02:00Z", "requestedReviewer": {"__typename": "Team", "combinedSlug": "acme/core"}},
                    {"__typename": "ReviewRequestedEvent", "createdAt": "2026-12-01T10:03:00Z", "requestedReviewer": {"__typename": "Bot"}},
                    {"__typename": "ReviewRequestRemovedEvent", "createdAt": "2026-12-01T10:03:30Z", "requestedReviewer": {"__typename": "Team", "combinedSlug": "acme/core"}},
                    {"__typename": "ReadyForReviewEvent", "createdAt": "2026-12-01T10:04:00Z"},
                    {"__typename": "PullRequestReview", "submittedAt": None, "state": "PENDING", "author": {"__typename": "User", "login": ME}},
                    {"__typename": "PullRequestReview", "submittedAt": "2026-12-01T11:00:00Z", "state": "APPROVED", "author": {"__typename": "User", "login": ME}},
                ]
            },
        }
        teams = [[{"slug": "core", "organization": {"login": "acme"}}], [{"slug": "web", "organization": {"login": "acme"}}]]
        (pr,) = parse_history(json.dumps([{"viewer": {"login": ME}, "search": {"nodes": [node, {}]}}]).encode())
        self.assertEqual(parse_teams(json.dumps(teams).encode()), frozenset({"acme/core", "acme/web"}))
        self.assertEqual(pr.merged_at, datetime(2026, 12, 2, 10, tzinfo=UTC))
        self.assertEqual(
            pr.events,
            (
                ReviewRequested(at=datetime(2026, 12, 1, 10, 1, tzinfo=UTC), user=ME, team=None),
                ReviewRequested(at=datetime(2026, 12, 1, 10, 2, tzinfo=UTC), user=None, team="acme/core"),
                ReviewRequested(at=datetime(2026, 12, 1, 10, 3, tzinfo=UTC), user=None, team=None),
                ReviewRequestRemoved(at=datetime(2026, 12, 1, 10, 3, 30, tzinfo=UTC), user=None, team="acme/core"),
                ReadyForReview(at=datetime(2026, 12, 1, 10, 4, tzinfo=UTC)),
                SubmittedReview(at=datetime(2026, 12, 1, 11, tzinfo=UTC), author=person(ME), state=ReviewState.APPROVED),
            ),
        )


class RenderTests(unittest.TestCase):
    def page(self, result: ReviewStats) -> str:
        controls = Controls(token="t", stamp="", actions=(), agents=(), default_agent="claude", error=None, refreshing=False, cache_ttl_seconds=900, follow_window=FollowWindow.WEEK,
                            repositories=(), selected_repos=frozenset(), authors=(), hidden_authors=frozenset(), view=View.MY_PRS, review_target=timedelta(hours=8), now=NOW, needs_you={})
        return render_page([], ME, NOW, controls, result)

    def test_shows_goals_times_and_charts(self) -> None:
        reviewed = history(asked(at(16, 9), user=ME), reviewed_by(ME, at(16, 10, 30), ReviewState.APPROVED), merged=at(16, 11))
        mine = history(asked(at(14, 9), user="alice"), reviewed_by("alice", at(15, 11)))
        page = self.page(stats([reviewed], [mine], days=7))
        self.assertIn("<strong>1</strong><span>/ 5</span>", page)
        self.assertIn("<strong>1</strong><span>/ 25</span>", page)
        self.assertIn("4 more to reach the goal", page)
        self.assertNotIn("meeting the goal", page)  # No streak.
        self.assertIn("<strong>1d 2h</strong>", page)  # Your PR: 8h on Monday, 2h on Tuesday; a day is 8h.
        self.assertIn("<strong>1h 30m</strong>", page)  # Your review.
        self.assertIn("P95 of 1 pull request (the slowest)", page)
        self.assertIn('data-tip="Wed Dec 16: 1 review"', page)
        self.assertIn("Goal 5", page)
        self.assertIn('aria-label="Approved: 1"', page)
        self.assertIn('<strong>1</strong><span>given</span></span><span class="kpi-pair"><strong>1</strong><span>received</span>', page)
        self.assertIn('<p class="kpi-note" title="acme/app#1">Pull requests merged after you approved them</p>', page)

    def test_folds_into_one_line_with_today_and_this_week(self) -> None:
        reviewed = history(asked(at(16, 9), user=ME), reviewed_by(ME, at(16, 10, 30), ReviewState.APPROVED))
        page = self.page(stats([reviewed], days=7))
        self.assertIn('<details class="stats" id="stats">', page)  # Closed until app.js opens it.
        summary = page.split('id="stats">')[1].split("</summary>")[0]
        self.assertIn('<span class="glance">Today <strong>1/5</strong><span class="meter" aria-hidden="true"><span style="width:20.0%">', summary)
        self.assertIn('<span class="glance">This week <strong>1/25</strong>', summary)
        self.assertNotIn("working hours", summary)  # That is inside.
        self.assertIn('<p class="stats-hint">last 7 days · times count working hours only', page)
        without = self.page(stats([reviewed], days=7, goals=Goals(per_workday=0, per_workweek=0))).split('id="stats">')[1].split("</summary>")[0]
        self.assertIn('<span class="glance">Today <strong>1</strong></span>', without)
        self.assertNotIn("meter", without)
        self.assertNotIn("goals", without)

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
