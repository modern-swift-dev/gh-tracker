from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta
from typing import Any

from ghtracker.model import MergeState, PullRequest, parse_pull_request
from ghtracker.render import Controls, render_page
from ghtracker.stats import Goals, review_stats
from ghtracker.triage import (
    FollowWindow,
    Lane,
    MergeStatus,
    Role,
    UnseenCommits,
    in_repositories,
    triage,
    triage_all,
    View,
    within_window,
)

ME = "me"
NO_STATS = review_stats([], [], ME, frozenset(), Goals(per_workday=5, per_workweek=25), days=30, now=datetime.now(UTC))


def make_pr(**overrides: Any) -> PullRequest:
    """A mergeable, unreviewed pull request with no checks; override any GraphQL field."""
    node: dict[str, Any] = {
        "number": 1,
        "title": "Add feature",
        "url": "https://github.com/acme/app/pull/1",
        "state": "OPEN",
        "isDraft": False,
        "createdAt": "2026-12-01T10:00:00Z",
        "updatedAt": "2026-12-02T10:00:00Z",
        "additions": 10,
        "deletions": 2,
        "headRefName": "feature",
        "headRefOid": "c3",
        "baseRefName": "main",
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "BLOCKED",
        "reviewDecision": "REVIEW_REQUIRED",
        "repository": {"nameWithOwner": "acme/app"},
        "author": user(ME),
        "labels": {"nodes": []},
        "reviewRequests": {"nodes": []},
        "latestReviews": {"nodes": []},
        "reviewThreads": {"nodes": []},
        "comments": {"nodes": []},
        "allCommits": {"totalCount": 3, "nodes": [{"commit": {"oid": oid}} for oid in ("c1", "c2", "c3")]},
        "commits": {"nodes": [{"commit": {"committedDate": "2026-12-02T09:00:00Z", "statusCheckRollup": None}}]},
    }
    node.update(overrides)
    node["reviewThreads"].setdefault("totalCount", len(node["reviewThreads"]["nodes"]))
    return parse_pull_request(node)


def user(login: str, kind: str = "User") -> dict[str, Any]:
    return {"__typename": kind, "login": login, "avatarUrl": None}


def comment(login: str, at: str = "2026-12-02T12:00:00Z", kind: str = "User", body: str = "Looks off") -> dict[str, Any]:
    return {"author": user(login, kind), "bodyText": body, "createdAt": at, "url": f"https://example.com/{login}"}


def thread(*comments: dict[str, Any], resolved: bool = False, line: int | None = 12, starter: str = "alice") -> dict[str, Any]:
    return {
        "isResolved": resolved,
        "isOutdated": False,
        "path": "Sources/App.swift",
        "line": line,
        "starter": {"nodes": [{"author": {"login": starter}}]},
        "comments": {"nodes": list(comments)},
    }


def review(login: str, state: str, on: str = "c3", at: str = "2026-12-02T11:00:00Z") -> dict[str, Any]:
    return {"author": {"login": login}, "state": state, "submittedAt": at, "url": "https://example.com/r", "commit": {"oid": on}}


def rollup(state: str, *contexts: dict[str, Any]) -> dict[str, Any]:
    return {
        "nodes": [
            {
                "commit": {
                    "committedDate": "2026-12-02T09:00:00Z",
                    "statusCheckRollup": {"state": state, "contexts": {"totalCount": len(contexts), "nodes": list(contexts)}},
                }
            }
        ]
    }


def check_run(name: str, conclusion: str | None, status: str = "COMPLETED") -> dict[str, Any]:
    return {"__typename": "CheckRun", "name": name, "status": status, "conclusion": conclusion, "detailsUrl": f"https://ci/{name}"}


def unseen_of(pr: PullRequest, role: Role) -> UnseenCommits:
    unseen = triage(pr, role, ME).unseen_commits
    assert unseen is not None
    return unseen


def lane_of(pr: PullRequest, role: Role = Role.AUTHOR) -> Lane:
    return triage(pr, role, ME).lane


class AuthoredLaneTests(unittest.TestCase):
    def test_approved_and_clean_is_ready_to_merge(self) -> None:
        pr = make_pr(mergeStateStatus="CLEAN", reviewDecision="APPROVED")
        self.assertEqual(lane_of(pr), Lane.READY_TO_MERGE)

    def test_clean_without_reviews_or_requests_is_ready(self) -> None:
        self.assertEqual(lane_of(make_pr(mergeStateStatus="CLEAN", reviewDecision=None)), Lane.READY_TO_MERGE)

    def test_clean_but_reviewer_still_pending_is_waiting(self) -> None:
        pr = make_pr(
            mergeStateStatus="CLEAN",
            reviewDecision=None,
            reviewRequests={"nodes": [{"requestedReviewer": user("alice")}]},
        )
        self.assertEqual(lane_of(pr), Lane.WAITING)

    def test_blocked_on_review_is_waiting(self) -> None:
        self.assertEqual(lane_of(make_pr()), Lane.WAITING)

    def test_changes_requested(self) -> None:
        pr = make_pr(reviewDecision="CHANGES_REQUESTED", latestReviews={"nodes": [review("alice", "CHANGES_REQUESTED")]})
        result = triage(pr, Role.AUTHOR, ME)
        self.assertEqual(result.lane, Lane.CHANGES_REQUESTED)
        self.assertIs(result.merge_status, MergeStatus.BLOCKED)
        self.assertIn("Changes requested by @alice", result.merge_reasons)

    def test_changes_requested_then_re_requested_is_waiting(self) -> None:
        pr = make_pr(
            reviewDecision="CHANGES_REQUESTED",
            latestReviews={"nodes": [review("alice", "CHANGES_REQUESTED")]},
            reviewRequests={"nodes": [{"requestedReviewer": user("alice")}]},
        )
        result = triage(pr, Role.AUTHOR, ME)
        self.assertEqual(result.lane, Lane.WAITING)
        self.assertIs(result.merge_status, MergeStatus.BLOCKED)  # GitHub still blocks the merge.

    def test_conflicts_need_rebase(self) -> None:
        self.assertEqual(lane_of(make_pr(mergeable="CONFLICTING", mergeStateStatus="DIRTY")), Lane.NEEDS_REBASE)

    def test_behind_base_needs_rebase(self) -> None:
        self.assertEqual(lane_of(make_pr(mergeStateStatus="BEHIND")), Lane.NEEDS_REBASE)

    def test_failing_checks_are_listed_once_each(self) -> None:
        pr = make_pr(commits=rollup("FAILURE", check_run("test", "FAILURE"), check_run("test", "FAILURE"), check_run("lint", "SUCCESS")))
        result = triage(pr, Role.AUTHOR, ME)
        self.assertEqual(result.lane, Lane.CHECKS_FAILING)
        self.assertEqual([c.name for c in result.failed_checks], ["test"])
        self.assertIs(result.merge_status, MergeStatus.BLOCKED)

    def test_failing_status_context_counts(self) -> None:
        status = {"__typename": "StatusContext", "context": "ci/jenkins", "state": "ERROR", "targetUrl": None}
        self.assertEqual(lane_of(make_pr(commits=rollup("ERROR", status))), Lane.CHECKS_FAILING)

    def test_running_checks_are_waiting(self) -> None:
        self.assertEqual(lane_of(make_pr(commits=rollup("PENDING", check_run("test", None, "IN_PROGRESS")))), Lane.WAITING)

    def test_unresolved_thread_from_reviewer_awaits_reply(self) -> None:
        result = triage(make_pr(reviewThreads={"nodes": [thread(comment("alice", body="Rename this"))]}), Role.AUTHOR, ME)
        self.assertEqual(result.lane, Lane.AWAITING_REPLY)
        [pending] = result.pending_comments
        self.assertEqual((pending.author, pending.body, pending.location, pending.url),
                         ("alice", "Rename this", "Sources/App.swift:12", "https://example.com/alice"))

    def test_thread_where_i_replied_last_does_not_await_reply(self) -> None:
        threads = [thread(comment(ME)), thread(comment("alice"), resolved=True)]
        result = triage(make_pr(reviewThreads={"nodes": threads}), Role.AUTHOR, ME)
        self.assertEqual(result.lane, Lane.WAITING)
        self.assertEqual(result.pending_comments, ())

    def test_new_comment_after_last_commit_awaits_reply(self) -> None:
        result = triage(make_pr(comments={"nodes": [comment("alice")]}), Role.AUTHOR, ME)
        self.assertEqual(result.lane, Lane.AWAITING_REPLY)
        self.assertIsNone(result.pending_comments[0].location)

    def test_comment_older_than_last_commit_or_from_bot_is_ignored(self) -> None:
        old = comment("alice", at="2026-12-01T12:00:00Z")
        bot = comment("codecov", kind="Bot")
        self.assertEqual(lane_of(make_pr(comments={"nodes": [old]})), Lane.WAITING)
        self.assertEqual(lane_of(make_pr(comments={"nodes": [bot]})), Lane.WAITING)

    def test_draft_wins_over_everything(self) -> None:
        pr = make_pr(isDraft=True, mergeable="CONFLICTING", commits=rollup("FAILURE", check_run("test", "FAILURE")))
        self.assertEqual(lane_of(pr), Lane.DRAFT)


class MergeStatusTests(unittest.TestCase):
    def test_approved_and_clean_is_mergeable(self) -> None:
        pr = make_pr(mergeStateStatus="CLEAN", reviewDecision="APPROVED")
        self.assertIs(triage(pr, Role.AUTHOR, ME).merge_status, MergeStatus.MERGEABLE)

    def test_missing_approval_or_running_checks_is_pending(self) -> None:
        result = triage(make_pr(commits=rollup("PENDING", check_run("test", None, "IN_PROGRESS"))), Role.AUTHOR, ME)
        self.assertIs(result.merge_status, MergeStatus.PENDING)
        self.assertEqual(result.merge_reasons, ("Awaiting approval", "Checks running"))

    def test_conflicts_block(self) -> None:
        result = triage(make_pr(mergeable="CONFLICTING", mergeStateStatus="DIRTY"), Role.AUTHOR, ME)
        self.assertIs(result.merge_status, MergeStatus.BLOCKED)
        self.assertEqual(result.merge_reasons, ("Merge conflicts",))

    def test_review_requested_from_me_is_pending(self) -> None:
        pr = make_pr(mergeStateStatus="CLEAN", reviewRequests={"nodes": [{"requestedReviewer": user(ME)}]})
        self.assertIs(triage(pr, Role.REVIEWER, ME).merge_status, MergeStatus.PENDING)


class UnseenCommitsTests(unittest.TestCase):
    URL = "https://github.com/acme/app/pull/1"

    def test_reviewer_counts_commits_since_their_last_review(self) -> None:
        pr = make_pr(latestReviews={"nodes": [review(ME, "COMMENTED", on="c1"), review("alice", "APPROVED", on="c3")]})
        unseen = unseen_of(pr, Role.REVIEWER)
        self.assertEqual((unseen.count, unseen.url), (2, f"{self.URL}/files/c1..c3"))

    def test_reviewer_who_never_reviewed_has_not_seen_any(self) -> None:
        unseen = unseen_of(make_pr(), Role.REVIEWER)
        self.assertEqual((unseen.count, unseen.url), (3, f"{self.URL}/commits"))

    def test_author_counts_commits_since_the_latest_review_by_someone_else(self) -> None:
        reviews = [
            review("alice", "COMMENTED", on="c1", at="2026-12-02T08:00:00Z"),
            review("bob", "APPROVED", on="c2", at="2026-12-02T10:00:00Z"),
            review(ME, "COMMENTED", on="c3", at="2026-12-02T11:00:00Z"),  # Your own doesn't count.
        ]
        unseen = unseen_of(make_pr(latestReviews={"nodes": reviews}), Role.AUTHOR)
        self.assertEqual((unseen.count, unseen.url), (1, f"{self.URL}/files/c2..c3"))

    def test_up_to_date_review_leaves_nothing_unseen(self) -> None:
        pr = make_pr(latestReviews={"nodes": [review("alice", "APPROVED", on="c3")]})
        self.assertEqual(unseen_of(pr, Role.AUTHOR).count, 0)

    def test_force_push_makes_every_commit_unseen(self) -> None:
        pr = make_pr(latestReviews={"nodes": [review(ME, "APPROVED", on="gone")]})
        unseen = unseen_of(pr, Role.REVIEWER)
        self.assertEqual((unseen.count, unseen.url), (3, f"{self.URL}/commits"))


class ReviewerCommentsTests(unittest.TestCase):
    def test_only_replies_in_threads_you_started_count(self) -> None:
        threads = [
            thread(comment("bob", body="Done"), starter=ME),  # Your thread, author replied: count it.
            thread(comment("alice"), starter="alice"),  # Someone else's thread: not yours to answer.
        ]
        pr = make_pr(author=user("bob"), reviewThreads={"nodes": threads}, comments={"nodes": [comment("bob")]})
        result = triage(pr, Role.REVIEWER, ME)
        self.assertEqual([c.body for c in result.pending_comments], ["Done"])


class ParticipantTests(unittest.TestCase):
    def test_nothing_new_is_following(self) -> None:
        pr = make_pr(author=user("bob"), comments={"nodes": [comment("bob", body="Thanks @alice")]})
        result = triage(pr, Role.PARTICIPANT, ME)
        self.assertEqual(result.lane, Lane.FOLLOWING)
        self.assertFalse(result.lane.needs_you)

    def test_latest_comment_mentioning_you_awaits_reply(self) -> None:
        pr = make_pr(author=user("bob"), comments={"nodes": [comment("bob", body="What do you think, @Me?")]})
        result = triage(pr, Role.PARTICIPANT, ME)
        self.assertEqual(result.lane, Lane.REPLIES)
        self.assertEqual([c.body for c in result.pending_comments], ["What do you think, @Me?"])

    def test_a_longer_login_or_email_is_not_a_mention(self) -> None:
        for body in ("cc @me-too", "mail bob@me", "@meh"):
            pr = make_pr(author=user("bob"), comments={"nodes": [comment("bob", body=body)]})
            self.assertEqual(triage(pr, Role.PARTICIPANT, ME).lane, Lane.FOLLOWING, body)

    def test_reply_in_a_thread_you_started_awaits_reply(self) -> None:
        pr = make_pr(author=user("bob"), reviewThreads={"nodes": [thread(comment("bob"), starter=ME)]})
        self.assertEqual(triage(pr, Role.PARTICIPANT, ME).lane, Lane.REPLIES)

    def test_unseen_commits_hidden_until_you_review(self) -> None:
        others = make_pr(author=user("bob"), latestReviews={"nodes": [review("alice", "APPROVED", on="c1")]})
        self.assertIsNone(triage(others, Role.PARTICIPANT, ME).unseen_commits)
        reviewed = make_pr(author=user("bob"), latestReviews={"nodes": [review(ME, "COMMENTED", on="c1")]})
        self.assertEqual(unseen_of(reviewed, Role.PARTICIPANT).count, 2)

    def test_window_drops_only_stale_participant_prs(self) -> None:
        now = datetime(2026, 12, 20, tzinfo=UTC)
        old = (now - timedelta(days=10)).isoformat()
        stale_follow = triage(make_pr(url="https://x/1", updatedAt=old), Role.PARTICIPANT, ME)
        stale_mine = triage(make_pr(url="https://x/2", updatedAt=old), Role.AUTHOR, ME)
        kept = within_window([stale_follow, stale_mine], FollowWindow.WEEK, now)
        self.assertEqual([i.pr.url for i in kept], ["https://x/2"])
        self.assertEqual(len(within_window([stale_follow], FollowWindow.TWO_WEEKS, now)), 1)

    def test_author_and_reviewer_roles_win_over_participant(self) -> None:
        mine = make_pr(url="https://x/1")
        asked = make_pr(url="https://x/2", author=user("bob"))
        items = triage_all([(Role.AUTHOR, [mine]), (Role.REVIEWER, [asked]), (Role.PARTICIPANT, [mine, asked])], ME)
        self.assertEqual(sorted(i.role.value for i in items), ["author", "reviewer"])


class MyReviewsTests(unittest.TestCase):
    FAILING = rollup("FAILURE", check_run("test", "FAILURE"))

    def test_failing_checks_go_to_a_quiet_section_whatever_else_is_new(self) -> None:
        asked = make_pr(author=user("bob"), commits=self.FAILING)
        replied = make_pr(author=user("bob"), commits=self.FAILING, reviewThreads={"nodes": [thread(comment("bob"), starter=ME)]})
        for pr, role in ((asked, Role.REVIEWER), (replied, Role.PARTICIPANT)):
            lane = triage(pr, role, ME).lane
            self.assertEqual(lane, Lane.REVIEW_CHECKS_FAILING)
            self.assertFalse(lane.needs_you)

    def test_reviewed_earlier_with_commits_since_is_new_commits(self) -> None:
        pr = make_pr(author=user("bob"), latestReviews={"nodes": [review(ME, "COMMENTED", on="c1")]})
        self.assertEqual(triage(pr, Role.PARTICIPANT, ME).lane, Lane.NEW_COMMITS)

    def test_replies_win_over_new_commits(self) -> None:
        pr = make_pr(
            author=user("bob"),
            latestReviews={"nodes": [review(ME, "COMMENTED", on="c1")]},
            reviewThreads={"nodes": [thread(comment("bob"), starter=ME)]},
        )
        self.assertEqual(triage(pr, Role.PARTICIPANT, ME).lane, Lane.REPLIES)

    def test_each_view_has_its_own_lanes(self) -> None:
        mine = {lane for lane in Lane if lane.view is View.MY_PRS}
        self.assertIn(Lane.CHECKS_FAILING, mine)
        self.assertNotIn(Lane.REVIEW_REQUESTED, mine)
        self.assertEqual(
            {lane for lane in Lane if lane.view is View.MY_REVIEWS},
            {Lane.REVIEW_REQUESTED, Lane.REPLIES, Lane.NEW_COMMITS, Lane.FOLLOWING, Lane.REVIEW_CHECKS_FAILING},
        )


class RepositoryFilterTests(unittest.TestCase):
    def test_keeps_picked_repositories_or_everything(self) -> None:
        items = triage_all([(Role.AUTHOR, [make_pr(url="https://x/1"), make_pr(url="https://x/2", repository={"nameWithOwner": "acme/web"})])], ME)
        self.assertEqual(len(in_repositories(items, frozenset())), 2)
        self.assertEqual([i.pr.repo for i in in_repositories(items, frozenset({"acme/web"}))], ["acme/web"])
        self.assertEqual(in_repositories(items, frozenset({"acme/gone"})), [])


class ReviewerLaneTests(unittest.TestCase):
    def test_review_requested_from_me(self) -> None:
        pr = make_pr(author=user("bob"), reviewRequests={"nodes": [{"requestedReviewer": user(ME)}]})
        result = triage(pr, Role.REVIEWER, ME)
        self.assertEqual(result.lane, Lane.REVIEW_REQUESTED)
        self.assertEqual(result.badges, ())  # The section title says it already.

    def test_re_review_and_team_requests(self) -> None:
        again = make_pr(
            reviewRequests={"nodes": [{"requestedReviewer": user(ME)}]},
            latestReviews={"nodes": [review(ME, "COMMENTED")]},
        )
        team = make_pr(reviewRequests={"nodes": [{"requestedReviewer": {"__typename": "Team", "slug": "ios"}}]})
        self.assertEqual(triage(again, Role.REVIEWER, ME).badges[0].label, "Re-review requested")
        self.assertEqual(triage(team, Role.REVIEWER, ME).badges[0].label, "Via team @ios")


class ParsingTests(unittest.TestCase):
    def test_unknown_enum_values_do_not_crash(self) -> None:
        self.assertIs(make_pr(mergeStateStatus="SOMETHING_NEW").merge_state, MergeState.UNRECOGNIZED)


class TriageAllTests(unittest.TestCase):
    def test_orders_by_lane_and_drops_duplicates(self) -> None:
        waiting = make_pr(url="https://x/1")
        ready = make_pr(url="https://x/2", mergeStateStatus="CLEAN", reviewDecision="APPROVED")
        items = triage_all([(Role.AUTHOR, [waiting, ready]), (Role.REVIEWER, [ready])], ME)
        self.assertEqual([i.lane for i in items], [Lane.READY_TO_MERGE, Lane.WAITING])


class CompletenessTests(unittest.TestCase):
    """What the page shows when GitHub's search lags or a list was cut short."""

    def test_closed_or_merged_pull_requests_are_left_out(self) -> None:
        prs = [make_pr(), make_pr(url="https://github.com/acme/app/pull/2", state="MERGED"), make_pr(url="https://github.com/acme/app/pull/3", state="CLOSED")]
        self.assertEqual([i.pr.url for i in triage_all([(Role.AUTHOR, prs)], ME)], ["https://github.com/acme/app/pull/1"])

    def test_threads_not_read_are_flagged(self) -> None:
        pr = make_pr(reviewThreads={"totalCount": 73, "nodes": [thread(comment("alice"))]})
        self.assertIn("Only 1 of 73 threads checked", [b.label for b in triage(pr, Role.AUTHOR, ME).badges])
        self.assertEqual(triage(make_pr(), Role.AUTHOR, ME).badges, ())

    def test_a_review_older_than_the_commits_read_shows_at_least(self) -> None:
        many = {"totalCount": 250, "nodes": [{"commit": {"oid": f"c{n}"}} for n in range(150, 251)]}
        unseen = unseen_of(make_pr(allCommits=many, headRefOid="c250", latestReviews={"nodes": [review(ME, "COMMENTED", on="c3")]}, author=user("bob")), Role.REVIEWER)
        self.assertEqual((unseen.count, unseen.at_least), (101, True))
        rewritten = unseen_of(make_pr(latestReviews={"nodes": [review(ME, "COMMENTED", on="gone")]}, author=user("bob")), Role.REVIEWER)
        self.assertEqual((rewritten.count, rewritten.at_least), (3, False))

    def test_checks_not_read_are_flagged(self) -> None:
        commits = rollup("FAILURE", check_run("build", "FAILURE"), check_run("lint", "FAILURE"))
        commits["nodes"][0]["commit"]["statusCheckRollup"]["contexts"]["totalCount"] = 140
        item = triage(make_pr(commits=commits), Role.AUTHOR, ME)
        self.assertEqual(item.unlisted_checks, 138)
        self.assertIn("2 failing checks in the first 2 of 140", item.merge_reasons)
        controls = Controls(token="t", actions=(), agents=(), default_agent="claude", error=None, refreshing=False, cache_ttl_seconds=900,
                            follow_window=FollowWindow.MONTH, repositories=(), selected_repos=frozenset(), view=View.MY_PRS, needs_you={})
        page = render_page([item], ME, datetime.now(UTC), controls, NO_STATS)
        self.assertIn("2+ failing checks", page)
        self.assertIn("Only the first 2 of 140 checks were read", page)


class RenderTests(unittest.TestCase):
    def test_escapes_untrusted_text(self) -> None:
        pr = make_pr(title="<script>alert(1)</script>")
        controls = Controls(token="t", actions=(), agents=("claude",), default_agent="claude", error="<b>boom</b>", refreshing=False, cache_ttl_seconds=900, follow_window=FollowWindow.MONTH, repositories=(), selected_repos=frozenset(), view=View.MY_PRS, needs_you={})
        page = render_page(triage_all([(Role.AUTHOR, [pr])], ME), ME, datetime.now(UTC), controls, NO_STATS)
        self.assertNotIn("<script>alert", page)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)
        self.assertIn("&lt;b&gt;boom&lt;/b&gt;", page)

    def test_rows_show_what_matters_in_each_view(self) -> None:
        failing = rollup("FAILURE", check_run("build", "FAILURE"))
        mine = render_page(
            triage_all([(Role.AUTHOR, [make_pr(commits=failing)])], ME), ME, datetime.now(UTC),
            Controls(token="t", actions=(), agents=("claude",), default_agent="claude", error=None, refreshing=False, cache_ttl_seconds=900, follow_window=FollowWindow.MONTH,
                     repositories=(), selected_repos=frozenset(), view=View.MY_PRS, needs_you={}),
            NO_STATS,
        )
        self.assertIn("1 failing check", mine)
        self.assertIn("0 unanswered comments", mine)
        self.assertNotIn("unseen commit", mine)
        self.assertIn('id="days"', mine)  # The period also applies to the statistics, in both views.

        reviewed = make_pr(author=user("bob"), commits=failing, latestReviews={"nodes": [review(ME, "COMMENTED", on="c1")]})
        theirs = render_page(
            triage_all([(Role.REVIEWER, [reviewed])], ME), ME, datetime.now(UTC),
            Controls(token="t", actions=(), agents=("claude",), default_agent="claude", error=None, refreshing=False, cache_ttl_seconds=900, follow_window=FollowWindow.MONTH,
                     repositories=(), selected_repos=frozenset(), view=View.MY_REVIEWS, needs_you={View.MY_PRS: 3}),
            NO_STATS,
        )
        self.assertIn("2 unseen commits", theirs)
        self.assertIn("0 replies to you", theirs)
        self.assertNotIn('class="toggle checks-toggle"', theirs)  # Only the merge status tooltip mentions them.
        self.assertIn('id="days"', theirs)
        self.assertIn('<a class="view" href="/">My PRs<span class="count" title="3 need you">3</span></a>', theirs)

    def test_details_link_each_failing_check_and_comment(self) -> None:
        pr = make_pr(
            commits=rollup("FAILURE", check_run("build", "FAILURE"), check_run("lint", "TIMED_OUT")),
            reviewThreads={"nodes": [thread(comment("alice", body="<img src=x>"))]},
        )
        controls = Controls(token="t", actions=(), agents=("claude",), default_agent="claude", error=None, refreshing=False, cache_ttl_seconds=900, follow_window=FollowWindow.MONTH, repositories=(), selected_repos=frozenset(), view=View.MY_PRS, needs_you={})
        page = render_page(triage_all([(Role.AUTHOR, [pr])], ME), ME, datetime.now(UTC), controls, NO_STATS)
        self.assertIn('href="https://ci/build"', page)
        self.assertIn('href="https://ci/lint"', page)
        self.assertIn('href="https://example.com/alice"', page)
        self.assertIn("&lt;img src=x&gt;", page)
        self.assertIn("2 failing checks", page)
        self.assertIn("1 unanswered comment<", page)
        self.assertIn('aria-controls="pr-acme-app-1-checks"', page)
        self.assertIn('id="pr-acme-app-1-checks" hidden', page)
        self.assertNotIn("unseen commit", page)  # Not shown on your own pull requests.
        self.assertIn('id="repo-all" checked', page)


if __name__ == "__main__":
    unittest.main()
