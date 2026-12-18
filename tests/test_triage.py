from __future__ import annotations

import unittest
from datetime import UTC, datetime
from typing import Any

from ghtracker.model import MergeState, PullRequest, parse_pull_request
from ghtracker.render import Controls, render_page
from ghtracker.triage import Lane, MergeStatus, Role, triage, triage_all

ME = "me"


def make_pr(**overrides: Any) -> PullRequest:
    """A mergeable, unreviewed pull request with no checks; override any GraphQL field."""
    node: dict[str, Any] = {
        "number": 1,
        "title": "Add feature",
        "url": "https://github.com/acme/app/pull/1",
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
                    "statusCheckRollup": {"state": state, "contexts": {"nodes": list(contexts)}},
                }
            }
        ]
    }


def check_run(name: str, conclusion: str | None, status: str = "COMPLETED") -> dict[str, Any]:
    return {"__typename": "CheckRun", "name": name, "status": status, "conclusion": conclusion, "detailsUrl": f"https://ci/{name}"}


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
        unseen = triage(pr, Role.REVIEWER, ME).unseen_commits
        self.assertEqual((unseen.count, unseen.url), (2, f"{self.URL}/files/c1..c3"))

    def test_reviewer_who_never_reviewed_has_not_seen_any(self) -> None:
        unseen = triage(make_pr(), Role.REVIEWER, ME).unseen_commits
        self.assertEqual((unseen.count, unseen.url), (3, f"{self.URL}/commits"))

    def test_author_counts_commits_since_the_latest_review_by_someone_else(self) -> None:
        reviews = [
            review("alice", "COMMENTED", on="c1", at="2026-12-02T08:00:00Z"),
            review("bob", "APPROVED", on="c2", at="2026-12-02T10:00:00Z"),
            review(ME, "COMMENTED", on="c3", at="2026-12-02T11:00:00Z"),  # Your own doesn't count.
        ]
        unseen = triage(make_pr(latestReviews={"nodes": reviews}), Role.AUTHOR, ME).unseen_commits
        self.assertEqual((unseen.count, unseen.url), (1, f"{self.URL}/files/c2..c3"))

    def test_up_to_date_review_leaves_nothing_unseen(self) -> None:
        pr = make_pr(latestReviews={"nodes": [review("alice", "APPROVED", on="c3")]})
        self.assertEqual(triage(pr, Role.AUTHOR, ME).unseen_commits.count, 0)

    def test_force_push_makes_every_commit_unseen(self) -> None:
        pr = make_pr(latestReviews={"nodes": [review(ME, "APPROVED", on="gone")]})
        unseen = triage(pr, Role.REVIEWER, ME).unseen_commits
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
        self.assertEqual(result.lane, Lane.AWAITING_REPLY)
        self.assertEqual([c.body for c in result.pending_comments], ["What do you think, @Me?"])

    def test_a_longer_login_or_email_is_not_a_mention(self) -> None:
        for body in ("cc @me-too", "mail bob@me", "@meh"):
            pr = make_pr(author=user("bob"), comments={"nodes": [comment("bob", body=body)]})
            self.assertEqual(triage(pr, Role.PARTICIPANT, ME).lane, Lane.FOLLOWING, body)

    def test_reply_in_a_thread_you_started_awaits_reply(self) -> None:
        pr = make_pr(author=user("bob"), reviewThreads={"nodes": [thread(comment("bob"), starter=ME)]})
        self.assertEqual(triage(pr, Role.PARTICIPANT, ME).lane, Lane.AWAITING_REPLY)

    def test_author_and_reviewer_roles_win_over_participant(self) -> None:
        mine = make_pr(url="https://x/1")
        asked = make_pr(url="https://x/2", author=user("bob"))
        items = triage_all([(Role.AUTHOR, [mine]), (Role.REVIEWER, [asked]), (Role.PARTICIPANT, [mine, asked])], ME)
        self.assertEqual(sorted(i.role.value for i in items), ["author", "reviewer"])


class ReviewerLaneTests(unittest.TestCase):
    def test_review_requested_from_me(self) -> None:
        pr = make_pr(author=user("bob"), reviewRequests={"nodes": [{"requestedReviewer": user(ME)}]})
        result = triage(pr, Role.REVIEWER, ME)
        self.assertEqual(result.lane, Lane.REVIEW_REQUESTED)
        self.assertEqual(result.badges[0].label, "Review requested")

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


class RenderTests(unittest.TestCase):
    def test_escapes_untrusted_text(self) -> None:
        pr = make_pr(title="<script>alert(1)</script>")
        controls = Controls(token="t", actions=(), agents=("claude",), default_agent="claude", error="<b>boom</b>")
        page = render_page(triage_all([(Role.AUTHOR, [pr])], ME), ME, datetime.now(UTC), controls)
        self.assertNotIn("<script>alert", page)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)
        self.assertIn("&lt;b&gt;boom&lt;/b&gt;", page)

    def test_details_link_each_failing_check_and_comment(self) -> None:
        pr = make_pr(
            commits=rollup("FAILURE", check_run("build", "FAILURE"), check_run("lint", "TIMED_OUT")),
            reviewThreads={"nodes": [thread(comment("alice", body="<img src=x>"))]},
        )
        controls = Controls(token="t", actions=(), agents=("claude",), default_agent="claude", error=None)
        page = render_page(triage_all([(Role.AUTHOR, [pr])], ME), ME, datetime.now(UTC), controls)
        self.assertIn('href="https://ci/build"', page)
        self.assertIn('href="https://ci/lint"', page)
        self.assertIn('href="https://example.com/alice"', page)
        self.assertIn("&lt;img src=x&gt;", page)
        self.assertIn("2 failing checks", page)
        self.assertIn("1 unanswered comment<", page)
        self.assertIn('aria-controls="pr-acme-app-1-checks"', page)
        self.assertIn('id="pr-acme-app-1-checks" hidden', page)
        self.assertIn("3 unseen commits", page)


if __name__ == "__main__":
    unittest.main()
