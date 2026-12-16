from __future__ import annotations

import unittest
from datetime import UTC, datetime
from typing import Any

from ghtracker.model import MergeState, PullRequest, parse_pull_request
from ghtracker.render import Controls, render_page
from ghtracker.triage import Lane, Role, Tone, triage, triage_all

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
        "commits": {"nodes": [{"commit": {"committedDate": "2026-12-02T09:00:00Z", "statusCheckRollup": None}}]},
    }
    node.update(overrides)
    return parse_pull_request(node)


def user(login: str, kind: str = "User") -> dict[str, Any]:
    return {"__typename": kind, "login": login, "avatarUrl": None}


def comment(login: str, at: str = "2026-12-02T12:00:00Z", kind: str = "User") -> dict[str, Any]:
    return {"author": user(login, kind), "createdAt": at, "url": f"https://example.com/{login}"}


def review(login: str, state: str) -> dict[str, Any]:
    return {"author": {"login": login}, "state": state, "submittedAt": "2026-12-02T11:00:00Z", "url": "https://example.com/r"}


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
        self.assertIn("Changes requested by @alice", [b.label for b in result.badges])

    def test_changes_requested_then_re_requested_is_waiting(self) -> None:
        pr = make_pr(
            reviewDecision="CHANGES_REQUESTED",
            latestReviews={"nodes": [review("alice", "CHANGES_REQUESTED")]},
            reviewRequests={"nodes": [{"requestedReviewer": user("alice")}]},
        )
        self.assertEqual(lane_of(pr), Lane.WAITING)

    def test_conflicts_need_rebase(self) -> None:
        self.assertEqual(lane_of(make_pr(mergeable="CONFLICTING", mergeStateStatus="DIRTY")), Lane.NEEDS_REBASE)

    def test_behind_base_needs_rebase(self) -> None:
        self.assertEqual(lane_of(make_pr(mergeStateStatus="BEHIND")), Lane.NEEDS_REBASE)

    def test_failing_checks_are_listed_once_each(self) -> None:
        pr = make_pr(commits=rollup("FAILURE", check_run("test", "FAILURE"), check_run("test", "FAILURE"), check_run("lint", "SUCCESS")))
        result = triage(pr, Role.AUTHOR, ME)
        self.assertEqual(result.lane, Lane.CHECKS_FAILING)
        self.assertEqual([b.label for b in result.badges if b.tone is Tone.DANGER], ["✕ test"])

    def test_failing_status_context_counts(self) -> None:
        status = {"__typename": "StatusContext", "context": "ci/jenkins", "state": "ERROR", "targetUrl": None}
        self.assertEqual(lane_of(make_pr(commits=rollup("ERROR", status))), Lane.CHECKS_FAILING)

    def test_running_checks_are_waiting(self) -> None:
        self.assertEqual(lane_of(make_pr(commits=rollup("PENDING", check_run("test", None, "IN_PROGRESS")))), Lane.WAITING)

    def test_unresolved_thread_from_reviewer_awaits_reply(self) -> None:
        thread = {"isResolved": False, "isOutdated": False, "comments": {"nodes": [comment("alice")]}}
        self.assertEqual(lane_of(make_pr(reviewThreads={"nodes": [thread]})), Lane.AWAITING_REPLY)

    def test_thread_where_i_replied_last_does_not_await_reply(self) -> None:
        thread = {"isResolved": False, "isOutdated": False, "comments": {"nodes": [comment(ME)]}}
        self.assertEqual(lane_of(make_pr(reviewThreads={"nodes": [thread]})), Lane.WAITING)

    def test_new_comment_after_last_commit_awaits_reply(self) -> None:
        self.assertEqual(lane_of(make_pr(comments={"nodes": [comment("alice")]})), Lane.AWAITING_REPLY)

    def test_comment_older_than_last_commit_or_from_bot_is_ignored(self) -> None:
        old = comment("alice", at="2026-12-01T12:00:00Z")
        bot = comment("codecov", kind="Bot")
        self.assertEqual(lane_of(make_pr(comments={"nodes": [old]})), Lane.WAITING)
        self.assertEqual(lane_of(make_pr(comments={"nodes": [bot]})), Lane.WAITING)

    def test_draft_wins_over_everything(self) -> None:
        pr = make_pr(isDraft=True, mergeable="CONFLICTING", commits=rollup("FAILURE", check_run("test", "FAILURE")))
        self.assertEqual(lane_of(pr), Lane.DRAFT)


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
        items = triage_all([waiting, ready], [ready], ME)
        self.assertEqual([i.lane for i in items], [Lane.READY_TO_MERGE, Lane.WAITING])


class RenderTests(unittest.TestCase):
    def test_escapes_untrusted_text(self) -> None:
        pr = make_pr(title="<script>alert(1)</script>")
        controls = Controls(token="t", actions=(), agents=("claude",), default_agent="claude", error="<b>boom</b>")
        page = render_page(triage_all([pr], [], ME), ME, datetime.now(UTC), controls)
        self.assertNotIn("<script>alert", page)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)
        self.assertIn("&lt;b&gt;boom&lt;/b&gt;", page)


if __name__ == "__main__":
    unittest.main()
