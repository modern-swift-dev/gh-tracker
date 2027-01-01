from __future__ import annotations

import re
import unittest
from collections.abc import Sequence
from dataclasses import replace
from html import escape
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest import mock

from ghtracker.issues import IssueSection, Meanings, SubIssueGroup, TriagedIssue, group_sub_issues, parse_issue, triage_issues, within_period, without_headers
from ghtracker.model import LeftOn, MergeState, PullRequest, StackedOn, ThreadRef, parse_pull_request
from ghtracker.render import render_page
from ghtracker.render_issues import render_issues_page
from ghtracker.render_list import Controls
from ghtracker.stats import Goals, review_stats
from ghtracker.tips import Tip
from ghtracker.triage import (
    FollowWindow,
    Lane,
    Merge,
    MergeStatus,
    Role,
    Size,
    Stack,
    Tone,
    TriagedPR,
    UnseenCommits,
    Wait,
    group_stacks,
    in_repositories,
    is_gone_quiet,
    set_quiet_aside,
    without_authors,
    without_failing_checks,
    triage,
    triage_all,
    updated_within,
    View,
    within_window,
)

ME = "me"
# When the dates written in the tests are read, so that none of them gets too old to be shown.
TODAY = datetime(2026, 12, 31, 12, tzinfo=UTC)
NO_STATS = review_stats([], [], ME, frozenset(), Goals(per_workday=5, per_workweek=25), days=30, now=datetime.now(UTC))


def hold_today(test: unittest.TestCase) -> None:
    """Until the test ends, the app counts its windows of days back from TODAY. Its other clocks go on."""
    for module in ("server", "watch"):
        test.enterContext(mock.patch(f"ghtracker.{module}.within_window", lambda items, window, _: within_window(items, window, TODAY)))
    test.enterContext(mock.patch("ghtracker.server.set_quiet_aside", lambda items, _: set_quiet_aside(items, TODAY)))
    test.enterContext(mock.patch("ghtracker.server.updated_within", lambda pulls, window, _: updated_within(pulls, window, TODAY)))
    test.enterContext(mock.patch("ghtracker.watch.is_gone_quiet", lambda item, _: is_gone_quiet(item, TODAY)))
    for module in ("server", "issue_watch"):
        test.enterContext(mock.patch(f"ghtracker.{module}.within_period", lambda issues, window, _: within_period(issues, window, TODAY)))


def make_pr(**overrides: Any) -> PullRequest:
    """A mergeable, unreviewed pull request with no checks; override any GraphQL field."""
    node: dict[str, Any] = {
        "id": "PR_1",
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
        "isCrossRepository": False,
        "baseRefName": "main",
        "baseRef": None,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "BLOCKED",
        "reviewDecision": "REVIEW_REQUIRED",
        "mergeQueueEntry": None,
        "isMergeQueueEnabled": False,
        "autoMergeRequest": None,
        "repository": repository("acme/app"),
        "locked": False,
        "author": user(ME),
        "labels": {"nodes": []},
        "reviewRequests": {"nodes": []},
        "reviews": {"nodes": []},
        "latestOpinionatedReviews": {"nodes": []},
        "reviewThreads": {"nodes": []},
        "comments": {"nodes": []},
        "allCommits": {"totalCount": 3, "nodes": [commit(oid) for oid in ("c1", "c2", "c3")]},
        "commits": {"nodes": [{"commit": {"statusCheckRollup": None}}]},
        "timelineItems": {"nodes": []},
    }
    node.update(overrides)
    node["reviewThreads"].setdefault("totalCount", len(node["reviewThreads"]["nodes"]))
    node.setdefault("yourReviews", reviews_by(ME, node))
    return parse_pull_request(node)


def user(login: str, kind: str = "User") -> dict[str, Any]:
    return {"__typename": kind, "login": login}


def repository(name: str, default_branch: str = "main") -> dict[str, Any]:
    return {"nameWithOwner": name, "viewerPermission": "WRITE", "defaultBranchRef": {"name": default_branch}}


def commit(oid: str, author: str | None = ME, at: str = "2026-12-02T09:00:00Z", *, committer: str | None = None, committed_at: str | None = None) -> dict[str, Any]:
    """`author` is None when GitHub can't tie its email to an account. The author committed it too, unless said otherwise."""
    def account(login: str | None) -> dict[str, Any]:
        return {"user": {"login": login} if login else None}

    return {"commit": {"oid": oid, "authoredDate": at, "committedDate": committed_at or at, "author": account(author), "committer": account(committer or author)}}


def comment(login: str, at: str = "2026-12-02T12:00:00Z", kind: str = "User", body: str = "Looks off") -> dict[str, Any]:
    return {"author": user(login, kind), "bodyText": body, "createdAt": at, "url": f"https://example.com/{login}"}


def thread(*comments: dict[str, Any], resolved: bool = False, line: int | None = 12, starter: str = "alice") -> dict[str, Any]:
    """A review thread started by `starter`; `comments` are its last ones, replies to the starter's first comment."""
    return {
        "id": "PRRT_1",
        "isResolved": resolved,
        "viewerCanReply": True,
        "path": "Sources/App.swift",
        "line": line,
        "comments": {"nodes": [{"state": "SUBMITTED", "fullDatabaseId": str(101 + at), **c, "replyTo": {"fullDatabaseId": "100", "author": {"login": starter}}} for at, c in enumerate(comments)]},
    }


def review(login: str, state: str, on: str = "c3", at: str = "2026-12-02T11:00:00Z", kind: str = "User", *, summary: str = "", starts: int = 0, answers: int = 0) -> dict[str, Any]:
    """`starts` and `answers` are how many threads it starts, and answers in."""
    comments = [{"replyTo": {"id": "PRRC_1"}}] * answers + [{"replyTo": None}] * starts
    return {"author": user(login, kind), "state": state, "submittedAt": at, "url": "https://example.com/r", "commit": {"oid": on},
            "bodyText": summary, "comments": {"totalCount": len(comments), "nodes": comments}}


def reviews_by(login: str, node: dict[str, Any]) -> dict[str, Any]:
    """The yourReviews connection of a pull request, for that login."""
    return {"nodes": [one for one in node["reviews"]["nodes"] if one["author"] == user(login)]}


def requested(at: str, login: str | None = None, team: str | None = None) -> dict[str, Any]:
    """A review request event, to a user or a team (`org/slug`)."""
    reviewer = {"__typename": "User", "login": login} if login else {"__typename": "Team", "combinedSlug": team}
    return {"__typename": "ReviewRequestedEvent", "createdAt": at, "requestedReviewer": reviewer}


def ready_for_review(at: str) -> dict[str, Any]:
    return {"__typename": "ReadyForReviewEvent", "createdAt": at}


def asking(*requests: dict[str, Any]) -> dict[str, Any]:
    """The reviewRequests connection: pending requests, to users ({"login"}) or teams ({"slug"})."""
    return {"nodes": [{"requestedReviewer": ({"__typename": "User", **r} if "login" in r else {"__typename": "Team", **r})} for r in requests]}


def wait_of(pr: PullRequest, role: Role) -> Wait | None:
    return triage(pr, role, ME).wait


def rollup(state: str, *contexts: dict[str, Any]) -> dict[str, Any]:
    return {
        "nodes": [
            {
                "commit": {
                    "statusCheckRollup": {"state": state, "contexts": {"totalCount": len(contexts), "nodes": list(contexts)}},
                }
            }
        ]
    }


def check_run(name: str, conclusion: str | None, status: str = "COMPLETED") -> dict[str, Any]:
    """Another app's than GitHub Actions."""
    return {"__typename": "CheckRun", "databaseId": 1, "name": name, "status": status, "conclusion": conclusion, "detailsUrl": f"https://ci/{name}",
            "checkSuite": {"status": status, "workflowRun": None}}


def actions_check(name: str, run: int, conclusion: str | None = "FAILURE", *, workflow: str = "CI", job: int = 70, attempt: int = 1, running: bool = False) -> dict[str, Any]:
    """A job of GitHub Actions. `running` is about the rest of its workflow."""
    return {"__typename": "CheckRun", "databaseId": job, "name": name, "status": "COMPLETED", "conclusion": conclusion,
            "detailsUrl": f"https://github.com/acme/app/actions/runs/{run}/job/{job}",
            "checkSuite": {"status": "IN_PROGRESS" if running else "COMPLETED", "workflowRun": {"databaseId": run, "runAttempt": attempt, "workflow": {"name": workflow}}}}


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
        pr = make_pr(reviewDecision="CHANGES_REQUESTED", reviews={"nodes": [review("alice", "CHANGES_REQUESTED")]})
        result = triage(pr, Role.AUTHOR, ME)
        self.assertEqual(result.lane, Lane.CHANGES_REQUESTED)
        self.assertIs(result.merge_status, MergeStatus.BLOCKED)
        self.assertIn("Changes requested by @alice", result.merge_reasons)

    def test_changes_requested_then_re_requested_is_waiting(self) -> None:
        pr = make_pr(
            reviewDecision="CHANGES_REQUESTED",
            reviews={"nodes": [review("alice", "CHANGES_REQUESTED")]},
            reviewRequests={"nodes": [{"requestedReviewer": user("alice")}]},
        )
        result = triage(pr, Role.AUTHOR, ME)
        self.assertEqual(result.lane, Lane.WAITING)
        self.assertIs(result.merge_status, MergeStatus.BLOCKED)  # GitHub still blocks the merge.

    def test_not_ready_while_who_requested_changes_was_asked_again(self) -> None:
        reviews = {"nodes": [review("alice", "CHANGES_REQUESTED", on="c1"), review("bob", "APPROVED")]}
        clean: dict[str, Any] = {"mergeStateStatus": "CLEAN", "reviewDecision": None, "reviews": reviews}  # No review is required there.
        result = triage(make_pr(reviewRequests=asking({"login": "alice"}), **clean), Role.AUTHOR, ME)
        self.assertEqual((result.lane, result.merge_reasons), (Lane.WAITING, ("Changes requested by @alice",)))
        self.assertEqual(lane_of(make_pr(**clean)), Lane.CHANGES_REQUESTED)

    def test_changes_requested_before_the_reviews_that_are_read(self) -> None:
        newer = {"nodes": [review("bob", "COMMENTED", answers=1)]}
        verdicts = {"nodes": [review("alice", "CHANGES_REQUESTED", on="c1")]}
        old: dict[str, Any] = {"reviewDecision": "CHANGES_REQUESTED", "reviews": newer, "latestOpinionatedReviews": verdicts}
        result = triage(make_pr(**old), Role.AUTHOR, ME)
        self.assertEqual((result.lane, result.merge_reasons, result.ask_again), (Lane.CHANGES_REQUESTED, ("Changes requested by @alice",), ("alice",)))
        self.assertEqual(lane_of(make_pr(reviewRequests=asking({"login": "alice"}), **old)), Lane.WAITING)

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

    def test_failing_checks_of_two_workflows_can_have_the_same_name(self) -> None:
        both = (actions_check("build", 7, workflow="CI", job=70), actions_check("build", 8, workflow="Style", job=80), actions_check("build", 9, workflow="CI", job=90))
        result = triage(make_pr(commits=rollup("FAILURE", *both)), Role.AUTHOR, ME)
        self.assertEqual([check.job.id for check in result.failed_checks if check.job], [70, 80])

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

    def test_a_comment_says_where_its_answer_goes(self) -> None:
        reply, conversation = thread(comment("alice", body="Rename this")), {"nodes": [comment("alice", body="Ready?")]}
        found = triage(make_pr(reviewThreads={"nodes": [reply]}, comments=conversation), Role.AUTHOR, ME).pending_comments
        self.assertEqual([(each.thread, each.can_answer) for each in found], [(ThreadRef("PRRT_1", 100), True), (None, True)])
        alone = thread(comment("alice"))
        alone["comments"]["nodes"][0]["replyTo"] = None  # It started the thread.
        [pending] = triage(make_pr(reviewThreads={"nodes": [alone]}), Role.AUTHOR, ME).pending_comments
        self.assertEqual(pending.thread, ThreadRef("PRRT_1", 101))

    def test_what_takes_no_answer_from_you_is_known(self) -> None:
        conversation = {"nodes": [comment("alice")]}
        threads = {"nodes": [thread(comment("alice")) | {"viewerCanReply": False}]}
        for permission, can_comment in (("READ", False), ("TRIAGE", True), ("WRITE", True)):
            with self.subTest(permission):
                locked = make_pr(reviewThreads=threads, comments=conversation, locked=True, repository=repository("acme/app") | {"viewerPermission": permission})
                found = triage(locked, Role.AUTHOR, ME).pending_comments
                self.assertEqual([each.can_answer for each in found], [False, can_comment])
                issue = issue_node(1, locked=True, author=user(ME), **comments(("alice", "Why?")))
                issue["repository"]["viewerPermission"] = permission
                [item] = triage_issues([parse_issue(issue)], ME, meanings=lambda repo: Meanings())
                self.assertEqual([each.can_answer for each in item.pending_comments], [can_comment])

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

    def test_only_your_own_commit_answers_a_comment(self) -> None:
        def lane(*since: dict[str, Any]) -> Lane:
            asked = {"nodes": [comment("alice", at="2026-12-02T12:00:00Z")]}
            return lane_of(make_pr(comments=asked, allCommits={"totalCount": 1 + len(since), "nodes": [commit("c1"), *since]}))

        mine, later = commit("c2", at="2026-12-02T13:00:00Z"), "2026-12-02T14:00:00Z"
        self.assertEqual(lane(mine), Lane.WAITING)
        self.assertEqual(lane(mine, commit("c3", "bob", later)), Lane.WAITING)  # Yours is still there, under theirs.
        for who, other in {"a colleague": "bob", "a bot": "autofix[bot]", "nobody GitHub knows": None}.items():
            with self.subTest(who):
                self.assertEqual(lane(commit("c2", other, later)), Lane.AWAITING_REPLY)

    def test_your_review_of_your_own_pull_request_answers_a_comment(self) -> None:
        reviewed = review(ME, "COMMENTED", at="2026-12-02T13:00:00Z", summary="Because of the cache")
        self.assertEqual(lane_of(make_pr(comments={"nodes": [comment("alice")]}, reviews={"nodes": [reviewed]})), Lane.WAITING)

    def test_a_rebase_by_somebody_else_answers_nothing(self) -> None:
        def lane(committer: str) -> Lane:
            rebased = commit("c1", ME, "2026-12-01T09:00:00Z", committer=committer, committed_at="2026-12-02T14:00:00Z")
            return lane_of(make_pr(comments={"nodes": [comment("alice", at="2026-12-02T12:00:00Z")]}, allCommits={"totalCount": 1, "nodes": [rebased]}))

        self.assertEqual(lane("bob"), Lane.AWAITING_REPLY)
        self.assertEqual(lane(ME), Lane.WAITING)  # You amended it since, say.

    def test_an_answer_you_have_not_sent_leaves_the_thread_waiting(self) -> None:
        unsent = comment(ME) | {"state": "PENDING"}
        result = triage(make_pr(reviewThreads={"nodes": [thread(comment("alice", body="Why?"), unsent, unsent)]}), Role.AUTHOR, ME)
        self.assertEqual((result.lane, [c.body for c in result.pending_comments]), (Lane.AWAITING_REPLY, ["Why?"]))
        started = make_pr(reviewThreads={"nodes": [thread(unsent, starter=ME)]})  # Only you see this one.
        self.assertEqual(lane_of(started), Lane.WAITING)

    def test_a_bot_s_comment_does_not_hide_a_person_s_before_it(self) -> None:
        result = triage(make_pr(comments={"nodes": [comment("alice"), comment("codecov", kind="Bot")]}), Role.AUTHOR, ME)
        self.assertEqual([c.author for c in result.pending_comments], ["alice"])

    def test_a_requested_change_outlasts_comments_but_not_an_approval(self) -> None:
        asked, commented = review("alice", "CHANGES_REQUESTED"), review("alice", "COMMENTED")
        self.assertEqual(lane_of(make_pr(reviews={"nodes": [asked, commented]})), Lane.CHANGES_REQUESTED)
        self.assertEqual(lane_of(make_pr(reviews={"nodes": [asked, review("alice", "APPROVED"), commented]})), Lane.WAITING)

    def test_optional_checks_only_count_where_approvals_are_required(self) -> None:
        red = {"mergeStateStatus": "UNSTABLE", "commits": rollup("FAILURE", check_run("lint", "FAILURE"))}
        self.assertEqual(lane_of(make_pr(reviewDecision="APPROVED", **red)), Lane.READY_TO_MERGE)
        self.assertEqual(lane_of(make_pr(reviewDecision=None, **red)), Lane.CHECKS_FAILING)  # No rules: every check is optional.

    def test_a_bot_asked_to_review_does_not_hold_up_the_merge(self) -> None:
        bot = {"nodes": [{"requestedReviewer": user("copilot", "Bot")}]}
        self.assertEqual(lane_of(make_pr(mergeStateStatus="CLEAN", reviewDecision=None, reviewRequests=bot)), Lane.READY_TO_MERGE)

    def test_merge_queue_and_auto_merge(self) -> None:
        def queued(state: str) -> TriagedPR:
            pr = make_pr(mergeQueueEntry={"position": 2, "state": state}, reviewDecision="APPROVED", mergeStateStatus="UNKNOWN", mergeable="CONFLICTING")
            return triage(pr, Role.AUTHOR, ME)

        self.assertEqual(queued("QUEUED").lane, Lane.WAITING)
        self.assertEqual(queued("QUEUED").merge_reasons, ("In the merge queue, position 2: it merges on its own",))
        self.assertEqual(queued("UNMERGEABLE").lane, Lane.NEEDS_REBASE)  # The queue won't merge it: back to you.
        self.assertIn("Stuck in merge queue", [b.label for b in queued("UNMERGEABLE").badges])
        auto = {"autoMergeRequest": {"enabledAt": "2026-12-02T10:00:00Z"}}
        self.assertEqual(lane_of(make_pr(mergeStateStatus="CLEAN", reviewDecision="APPROVED", **auto)), Lane.WAITING)
        self.assertEqual(lane_of(make_pr(mergeable="CONFLICTING", **auto)), Lane.NEEDS_REBASE)  # It still needs you.

    def test_offers_to_ask_again_whoever_requested_changes_before_the_last_push(self) -> None:
        pr = make_pr(reviews={"nodes": [
            review("alice", "CHANGES_REQUESTED", on="c1"),
            review("bob", "CHANGES_REQUESTED", on="c3"),  # On the last commit: nothing pushed since.
            review("rabbit", "CHANGES_REQUESTED", on="c1", kind="Bot"),
            review("carol", "APPROVED", on="c1"),
        ]})
        self.assertEqual(triage(pr, Role.AUTHOR, ME).ask_again, ("alice",))
        self.assertEqual(triage(pr, Role.PARTICIPANT, ME).ask_again, ())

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
    def test_reviewer_counts_commits_since_their_last_review(self) -> None:
        pr = make_pr(reviews={"nodes": [review(ME, "COMMENTED", on="c1"), review("alice", "APPROVED", on="c3")]})
        unseen = unseen_of(pr, Role.REVIEWER)
        self.assertEqual(unseen.count, 2)
        assert unseen.last_review is not None
        self.assertEqual(unseen.last_review.commit_oid, "c1")

    def test_reviewer_who_never_reviewed_has_not_seen_any(self) -> None:
        unseen = unseen_of(make_pr(), Role.REVIEWER)
        self.assertEqual((unseen.count, unseen.last_review), (3, None))

    def test_not_counted_on_your_own(self) -> None:
        pr = make_pr(reviews={"nodes": [review("bob", "APPROVED", on="c2")]})
        self.assertIsNone(triage(pr, Role.AUTHOR, ME).unseen_commits)

    def test_up_to_date_review_leaves_nothing_unseen(self) -> None:
        pr = make_pr(author=user("bob"), reviews={"nodes": [review(ME, "APPROVED", on="c1"), review(ME, "COMMENTED", on="c3")]})
        self.assertEqual(unseen_of(pr, Role.REVIEWER).count, 0)

    def test_force_push_makes_every_commit_unseen(self) -> None:
        pr = make_pr(reviews={"nodes": [review(ME, "APPROVED", on="gone")]})
        unseen = unseen_of(pr, Role.REVIEWER)
        self.assertEqual(unseen.count, 3)

    def test_answers_in_threads_are_no_review(self) -> None:
        def unseen(*last: dict[str, Any]) -> UnseenCommits | None:
            return triage(make_pr(author=user("bob"), reviews={"nodes": list(last)}), Role.PARTICIPANT, ME).unseen_commits

        first, answer = review(ME, "COMMENTED", on="c1", starts=1), review(ME, "COMMENTED", answers=2)
        self.assertEqual(getattr(unseen(first, answer), "count"), 2)
        self.assertIsNone(unseen(answer))  # As if you hadn't reviewed it.
        for real in (review(ME, "COMMENTED", starts=1, answers=1), review(ME, "COMMENTED", answers=1, summary="All good"), review(ME, "APPROVED", answers=1)):
            self.assertEqual(getattr(unseen(first, real), "count"), 0)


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

    def test_your_review_answers_a_mention_before_it(self) -> None:
        def lane(*reviews: dict[str, Any]) -> Lane:
            asked = {"nodes": [comment("bob", at="2026-12-02T12:00:00Z", body="@me PTAL")]}
            return lane_of(make_pr(author=user("bob"), comments=asked, reviews={"nodes": list(reviews)}), Role.PARTICIPANT)

        for verdict in ("APPROVED", "CHANGES_REQUESTED", "COMMENTED"):
            with self.subTest(verdict):
                self.assertEqual(lane(review(ME, verdict, at="2026-12-02T13:00:00Z")), Lane.FOLLOWING)
        self.assertEqual(lane(review(ME, "APPROVED", at="2026-12-02T11:00:00Z")), Lane.REPLIES)  # The mention came after it.
        self.assertEqual(lane(review("alice", "APPROVED", at="2026-12-02T13:00:00Z")), Lane.REPLIES)
        self.assertEqual(lane(review(ME, "COMMENTED", at="2026-12-02T13:00:00Z", answers=1)), Lane.REPLIES)  # In a thread, to something else.

    def test_a_longer_login_or_email_is_not_a_mention(self) -> None:
        for body in ("cc @me-too", "mail bob@me", "@meh"):
            pr = make_pr(author=user("bob"), comments={"nodes": [comment("bob", body=body)]})
            self.assertEqual(triage(pr, Role.PARTICIPANT, ME).lane, Lane.FOLLOWING, body)

    def test_reply_in_a_thread_you_started_awaits_reply(self) -> None:
        pr = make_pr(author=user("bob"), reviewThreads={"nodes": [thread(comment("bob"), starter=ME)]})
        self.assertEqual(triage(pr, Role.PARTICIPANT, ME).lane, Lane.REPLIES)

    def test_unseen_commits_hidden_until_you_review(self) -> None:
        others = make_pr(author=user("bob"), reviews={"nodes": [review("alice", "APPROVED", on="c1")]})
        self.assertIsNone(triage(others, Role.PARTICIPANT, ME).unseen_commits)
        reviewed = make_pr(author=user("bob"), reviews={"nodes": [review(ME, "COMMENTED", on="c1")]})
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
        asked = make_pr(url="https://x/2", author=user("bob"), reviewRequests=asking({"login": ME}))
        items = triage_all([(Role.AUTHOR, [mine]), (Role.REVIEWER, [asked]), (Role.PARTICIPANT, [mine, asked])], ME)
        self.assertEqual(sorted(i.role.value for i in items), ["author", "reviewer"])


class MyReviewsTests(unittest.TestCase):
    FAILING = rollup("FAILURE", check_run("test", "FAILURE"))

    def test_failing_checks_go_to_a_quiet_section_unless_you_are_asked_or_answered(self) -> None:
        pushed = make_pr(author=user("bob"), commits=self.FAILING, reviews={"nodes": [review(ME, "COMMENTED", on="c1")]})
        self.assertEqual(triage(pushed, Role.PARTICIPANT, ME).lane, Lane.REVIEW_CHECKS_FAILING)
        self.assertFalse(Lane.REVIEW_CHECKS_FAILING.needs_you)
        replied = make_pr(author=user("bob"), commits=self.FAILING, reviewThreads={"nodes": [thread(comment("bob"), starter=ME)]})
        self.assertEqual(triage(replied, Role.PARTICIPANT, ME).lane, Lane.REPLIES)
        self.assertEqual(triage(replied, Role.REVIEWER, ME).lane, Lane.REVIEW_REQUESTED)

    def test_review_requests_with_failing_checks_come_last_with_a_badge(self) -> None:
        def asked(number: int, **overrides: Any) -> PullRequest:
            return make_pr(number=number, url=f"https://x/{number}", author=user("bob"), reviewRequests=asking({"login": ME}), **overrides)

        items = triage_all([(Role.REVIEWER, [
            asked(1, commits=self.FAILING, createdAt="2026-11-01T10:00:00Z"),  # The longest wait.
            asked(2, commits=self.FAILING, mergeStateStatus="UNSTABLE", reviewDecision="APPROVED"),
            asked(3, isDraft=True),
            asked(4),
        ])], ME)
        self.assertEqual([item.pr.number for item in items], [4, 3, 1, 2])
        self.assertEqual({item.lane for item in items}, {Lane.REVIEW_REQUESTED})
        badges = {item.pr.number: [b.label for b in item.badges] for item in items}
        self.assertEqual((badges[1], badges[2], badges[4]), (["Checks failing"], ["Optional checks failing"], []))

    def test_hiding_failing_checks_leaves_your_own(self) -> None:
        red, green = make_pr(url="https://x/1", author=user("bob"), commits=self.FAILING), make_pr(url="https://x/2", author=user("bob"))
        mine = make_pr(url="https://x/3", commits=self.FAILING)
        items = triage_all([(Role.AUTHOR, [mine]), (Role.REVIEWER, [red, green])], ME)
        self.assertEqual([i.pr.url for i in without_failing_checks(items)], ["https://x/3", "https://x/2"])

    def test_reviewed_earlier_with_commits_since_is_new_commits(self) -> None:
        pr = make_pr(author=user("bob"), reviews={"nodes": [review(ME, "COMMENTED", on="c1")]})
        self.assertEqual(triage(pr, Role.PARTICIPANT, ME).lane, Lane.NEW_COMMITS)

    def test_replies_win_over_new_commits(self) -> None:
        pr = make_pr(
            author=user("bob"),
            reviews={"nodes": [review(ME, "COMMENTED", on="c1")]},
            reviewThreads={"nodes": [thread(comment("bob"), starter=ME)]},
        )
        self.assertEqual(triage(pr, Role.PARTICIPANT, ME).lane, Lane.REPLIES)

    def test_each_view_has_its_own_lanes(self) -> None:
        mine = {lane for lane in Lane if lane.view is View.MY_PRS}
        self.assertIn(Lane.CHECKS_FAILING, mine)
        self.assertNotIn(Lane.REVIEW_REQUESTED, mine)
        self.assertEqual(
            {lane for lane in Lane if lane.view is View.MY_REVIEWS},
            {Lane.REVIEW_REQUESTED, Lane.REPLIES, Lane.NEW_COMMITS, Lane.FOLLOWING, Lane.REVIEW_QUIET, Lane.REVIEW_CHECKS_FAILING, Lane.NOBODY_REVIEWING, Lane.REVIEW_SNOOZED},
        )


class RepositoryFilterTests(unittest.TestCase):
    def test_keeps_picked_repositories_or_everything(self) -> None:
        items = triage_all([(Role.AUTHOR, [make_pr(url="https://x/1"), make_pr(url="https://x/2", repository=repository("acme/web"))])], ME)
        self.assertEqual(len(in_repositories(items, frozenset())), 2)
        self.assertEqual([i.pr.repo for i in in_repositories(items, frozenset({"acme/web"}))], ["acme/web"])
        self.assertEqual(in_repositories(items, frozenset({"acme/gone"})), [])


class AuthorFilterTests(unittest.TestCase):
    def test_drops_hidden_authors_from_my_reviews_and_none_of_my_prs(self) -> None:
        bob = make_pr(url="https://x/1", author=user("bob"))
        carol = make_pr(url="https://x/2", author=user("carol"))
        ghost = make_pr(url="https://x/3", author=None)
        mine = make_pr(url="https://x/4")
        items = triage_all([(Role.REVIEWER, [bob, carol, ghost]), (Role.AUTHOR, [mine])], ME)
        self.assertEqual(len(without_authors(items, frozenset())), 4)
        self.assertEqual(sorted(i.pr.url for i in without_authors(items, frozenset({"bob", "ghost", ME}))), ["https://x/2", "https://x/4"])


class ReviewerLaneTests(unittest.TestCase):
    def test_review_requested_from_me(self) -> None:
        pr = make_pr(author=user("bob"), reviewRequests={"nodes": [{"requestedReviewer": user(ME)}]})
        result = triage(pr, Role.REVIEWER, ME)
        self.assertEqual(result.lane, Lane.REVIEW_REQUESTED)
        self.assertEqual(result.badges, ())  # The section title says it already.

    def test_re_review_and_team_requests(self) -> None:
        again = make_pr(
            reviewRequests={"nodes": [{"requestedReviewer": user(ME)}]},
            reviews={"nodes": [review(ME, "COMMENTED")]},
        )
        team = make_pr(reviewRequests={"nodes": [{"requestedReviewer": {"__typename": "Team", "slug": "ios"}}]})
        self.assertEqual(triage(again, Role.REVIEWER, ME).badges[0].label, "Re-review requested")
        self.assertEqual(triage(team, Role.REVIEWER, ME).badges[0].label, "Via team @ios")

    def test_the_team_named_is_yours(self) -> None:
        pr = make_pr(author=user("bob"), reviewRequests=asking({"slug": "web"}, {"slug": "ios"}))
        for teams, named in ((frozenset({"acme/ios"}), "ios"), (frozenset({"other/ios"}), "web"), (frozenset[str](), "web")):  # The last: not fetched yet.
            with self.subTest(teams):
                self.assertEqual([b.label for b in triage(pr, Role.REVIEWER, ME, teams).badges], [f"Via team @{named}"])


class ParsingTests(unittest.TestCase):
    def test_unknown_enum_values_do_not_crash(self) -> None:
        self.assertIs(make_pr(mergeStateStatus="SOMETHING_NEW").merge_state, MergeState.UNRECOGNIZED)

    def test_a_thread_is_started_by_whom_its_last_comment_replies_to(self) -> None:
        replied = make_pr(reviewThreads={"nodes": [thread(comment("bob"), starter="alice")]})
        self.assertEqual(replied.review_threads[0].started_by, "alice")
        unanswered = make_pr(reviewThreads={"nodes": [thread(comment("bob")) | {"comments": {"nodes": [comment("bob") | {"fullDatabaseId": "100", "state": "SUBMITTED", "replyTo": None}]}}]})
        self.assertEqual(unanswered.review_threads[0].started_by, "bob")  # Not a reply: its first comment.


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
        many = {"totalCount": 250, "nodes": [commit(f"c{n}") for n in range(150, 251)]}
        unseen = unseen_of(make_pr(allCommits=many, headRefOid="c250", reviews={"nodes": [review(ME, "COMMENTED", on="c3")]}, author=user("bob")), Role.REVIEWER)
        self.assertEqual((unseen.count, unseen.at_least), (101, True))
        rewritten = unseen_of(make_pr(reviews={"nodes": [review(ME, "COMMENTED", on="gone")]}, author=user("bob")), Role.REVIEWER)
        self.assertEqual((rewritten.count, rewritten.at_least), (3, False))

    def test_checks_not_read_are_flagged(self) -> None:
        commits = rollup("FAILURE", check_run("build", "FAILURE"), check_run("lint", "FAILURE"))
        commits["nodes"][0]["commit"]["statusCheckRollup"]["contexts"]["totalCount"] = 140
        item = triage(make_pr(commits=commits), Role.AUTHOR, ME)
        self.assertEqual(item.unlisted_checks, 138)
        self.assertIn("2 failing checks in the first 2 of 140", item.merge_reasons)
        controls = Controls(token="t", stamp="", actions=(), agents=(), default_agent="claude", error=None, refreshing=False, cache_ttl_seconds=900,
                            follow_window=FollowWindow.MONTH, repositories=(), selected_repos=frozenset(), authors=(), hidden_authors=frozenset(), view=View.MY_PRS, review_target=timedelta(hours=8), now=datetime.now(UTC), needs_you={})
        page = render_page([item], ME, datetime.now(UTC), controls, NO_STATS)
        self.assertIn("2+ failing checks", page)
        self.assertIn("Only the first 2 of 140 checks were read", page)


class SizeTests(unittest.TestCase):
    def test_size_is_the_lines_changed(self) -> None:
        def size(additions: int, deletions: int) -> Size:
            return triage(make_pr(additions=additions, deletions=deletions), Role.AUTHOR, ME).size

        self.assertEqual([size(40, 10), size(40, 11), size(200, 50), size(200, 51), size(900, 100), size(900, 101)],
                         [Size.SMALL, Size.MEDIUM, Size.MEDIUM, Size.LARGE, Size.LARGE, Size.HUGE])

    def test_each_row_shows_its_size_and_its_lines_on_hover(self) -> None:
        controls = Controls(token="t", stamp="", actions=(), agents=(), default_agent="claude", error=None, refreshing=False, cache_ttl_seconds=900,
                            follow_window=FollowWindow.MONTH, repositories=(), selected_repos=frozenset(), authors=(), hidden_authors=frozenset(), view=View.MY_PRS, review_target=timedelta(hours=8), now=datetime.now(UTC), needs_you={})
        page = render_page(triage_all([(Role.AUTHOR, [make_pr(additions=1200, deletions=34)])], ME), ME, datetime.now(UTC), controls, NO_STATS)
        self.assertIn('<span class="size size-H" title="Huge: +1200 −34 lines">H</span>', page)


def at(text: str) -> datetime:
    return datetime.fromisoformat(text)


class ReviewRequestWaitTests(unittest.TestCase):
    def test_wait_starts_at_the_first_request_since_your_last_review(self) -> None:
        pr = make_pr(
            author=user("bob"),
            reviewRequests=asking({"login": ME}),
            reviews={"nodes": [review(ME, "COMMENTED", at="2026-12-03T10:00:00Z")]},
            timelineItems={"nodes": [
                requested("2026-12-02T10:00:00Z", login=ME),  # Answered by your review.
                requested("2026-12-04T10:00:00Z", login="alice"),  # Not you.
                requested("2026-12-05T10:00:00Z", login=ME),  # Asked again: the wait starts here...
                requested("2026-12-06T10:00:00Z", login=ME),  # ...not at a reminder.
            ]},
        )
        self.assertEqual(wait_of(pr, Role.REVIEWER), Wait(since=at("2026-12-05T10:00:00Z"), on=()))

    def test_a_request_to_your_team_counts_and_marking_ready_restarts_the_wait(self) -> None:
        def pr(*events: dict[str, Any]) -> PullRequest:
            return make_pr(author=user("bob"), reviewRequests=asking({"slug": "ios"}), timelineItems={"nodes": list(events)})

        team = requested("2026-12-02T10:00:00Z", team="acme/ios")
        other_team = requested("2026-12-01T10:00:00Z", team="acme/web")
        self.assertEqual(wait_of(pr(other_team, team), Role.REVIEWER), Wait(at("2026-12-02T10:00:00Z"), ()))
        self.assertEqual(wait_of(pr(team, ready_for_review("2026-12-03T10:00:00Z")), Role.REVIEWER), Wait(at("2026-12-03T10:00:00Z"), ()))
        # No request among the events read: since it was opened.
        self.assertEqual(wait_of(pr(), Role.REVIEWER), Wait(at("2026-12-01T10:00:00Z"), ()))

    def test_no_wait_where_nobody_waits_on_a_review(self) -> None:
        asked = {"author": user("bob"), "reviewRequests": asking({"login": ME})}
        self.assertIsNone(wait_of(make_pr(isDraft=True, **asked), Role.REVIEWER))
        self.assertIsNone(wait_of(make_pr(**asked), Role.PARTICIPANT))
        self.assertIsNone(wait_of(make_pr(reviews={"nodes": [review("alice", "COMMENTED")]}), Role.AUTHOR))  # Reviewed, nobody asked again.

    def test_longest_wait_first_and_requests_to_you_before_your_team_s(self) -> None:
        def asked(number: int, since: str, **reviewer: str) -> PullRequest:
            event = requested(since, login=reviewer.get("login"), team=f"acme/{reviewer['slug']}" if "slug" in reviewer else None)
            return make_pr(number=number, url=f"https://github.com/acme/app/pull/{number}", author=user("bob"),
                           updatedAt="2026-12-09T10:00:00Z", reviewRequests=asking(reviewer), timelineItems={"nodes": [event]})

        items = triage_all([(Role.REVIEWER, [
            asked(1, "2026-12-03T10:00:00Z", login=ME),
            asked(2, "2026-12-01T10:00:00Z", slug="ios"),
            asked(3, "2026-12-02T10:00:00Z", login=ME),
        ])], ME)
        self.assertEqual([item.pr.number for item in items], [3, 1, 2])

    def test_drafts_come_after_the_requests_that_wait(self) -> None:
        def asked(number: int, **overrides: Any) -> PullRequest:
            return make_pr(number=number, url=f"https://github.com/acme/app/pull/{number}", author=user("bob"), reviewRequests=asking({"login": ME}), **overrides)

        draft = asked(1, isDraft=True, updatedAt="2026-10-01T10:00:00Z")
        waiting = asked(2, timelineItems={"nodes": [requested("2026-11-01T10:00:00Z", login=ME)]})
        self.assertEqual([item.pr.number for item in triage_all([(Role.REVIEWER, [draft, waiting])], ME)], [2, 1])

    def test_only_your_teams_count_and_your_review_answers_a_team_request(self) -> None:
        pr = make_pr(
            author=user("bob"),
            reviewRequests=asking({"slug": "web"}, {"slug": "ios"}),
            reviews={"nodes": [review(ME, "COMMENTED", at="2026-12-03T10:00:00Z")]},
            timelineItems={"nodes": [
                requested("2026-12-01T10:00:00Z", team="acme/web"),  # Not your team.
                requested("2026-12-02T10:00:00Z", team="acme/ios"),  # Answered by your review.
                requested("2026-12-05T10:00:00Z", team="acme/ios"),
            ]},
        )
        self.assertEqual(triage(pr, Role.REVIEWER, ME, frozenset({"acme/ios"})).wait, Wait(at("2026-12-05T10:00:00Z"), ()))
        # Your teams not fetched yet: any team asked may be yours, and web's request was answered by your review too.
        self.assertEqual(triage(pr, Role.REVIEWER, ME).wait, Wait(at("2026-12-03T10:00:00Z"), ()))

    def test_your_pull_request_waits_on_each_reviewer_asked_since_the_longest_standing_request(self) -> None:
        pr = make_pr(
            reviewRequests=asking({"login": "alice"}, {"slug": "ios"}),
            reviews={"nodes": [review("alice", "CHANGES_REQUESTED", at="2026-12-03T10:00:00Z"), review("bob", "APPROVED", at="2026-12-04T10:00:00Z")]},
            timelineItems={"nodes": [
                requested("2026-12-02T10:00:00Z", login="alice"),  # Answered by her review.
                requested("2026-12-02T11:00:00Z", login="bob"),  # Not asked anymore.
                requested("2026-12-04T10:00:00Z", login="alice"),  # Re-review asked.
                requested("2026-12-05T10:00:00Z", team="acme/ios"),
            ]},
        )
        item = triage(pr, Role.AUTHOR, ME)
        self.assertEqual(item.lane, Lane.WAITING)
        self.assertEqual(item.wait, Wait(since=at("2026-12-04T10:00:00Z"), on=("alice", "ios")))

    def test_your_pull_request_with_nobody_asked_waits_for_a_first_review(self) -> None:
        self.assertEqual(wait_of(make_pr(), Role.AUTHOR), Wait(since=at("2026-12-01T10:00:00Z"), on=()))  # Since it was opened...
        ready = make_pr(timelineItems={"nodes": [ready_for_review("2026-12-03T10:00:00Z")]})
        self.assertEqual(wait_of(ready, Role.AUTHOR), Wait(since=at("2026-12-03T10:00:00Z"), on=()))  # ...or marked ready.
        self.assertEqual(wait_of(make_pr(reviews={"nodes": [review(ME, "COMMENTED")]}), Role.AUTHOR),  # Your replies aren't reviews.
                         Wait(since=at("2026-12-01T10:00:00Z"), on=()))
        self.assertEqual(wait_of(make_pr(reviews={"nodes": [review("copilot", "COMMENTED", kind="Bot")]}), Role.AUTHOR),  # Nor are bots'.
                         Wait(since=at("2026-12-01T10:00:00Z"), on=()))

    def test_rows_show_the_wait_coloured_against_the_review_target(self) -> None:
        now = datetime.now(UTC)
        week_ago = (now - timedelta(days=7)).isoformat()  # Five working days in any time zone, give or take a daylight saving hour.

        def page(view: View, role: Role, pr: PullRequest) -> str:
            controls = Controls(token="t", stamp="", actions=(), agents=(), default_agent="claude", error=None, refreshing=False, cache_ttl_seconds=900, follow_window=FollowWindow.MONTH,
                                repositories=(), selected_repos=frozenset(), authors=(), hidden_authors=frozenset(), view=view, review_target=timedelta(hours=8), now=now, needs_you={})
            return render_page(triage_all([(role, [pr])], ME), ME, now, controls, NO_STATS)

        theirs = make_pr(author=user("bob"), reviewRequests=asking({"login": ME}), timelineItems={"nodes": [requested(week_ago, login=ME)]})
        self.assertRegex(page(View.MY_REVIEWS, Role.REVIEWER, theirs),
                         r'<span class="badge wait tone-danger" title="Waiting for your review for (\d+d(?: \d+h)?), counting working hours only. Target: 1d">Waiting \1</span>')
        mine = make_pr(reviewRequests=asking({"login": "alice"}, {"slug": "ios"}), timelineItems={"nodes": [requested(now.isoformat(), login="alice"), requested(now.isoformat(), team="acme/ios")]})
        self.assertIn('<span class="badge wait tone-neutral" title="Waiting for a review for 0m, counting working hours only. Target: 1d">Waiting on @alice, @ios · 0m</span>',
                      page(View.MY_PRS, Role.AUTHOR, mine))
        nobody = make_pr(createdAt=now.isoformat())
        self.assertIn('<span class="badge wait tone-neutral" title="Nobody reviewed it or was asked to, for 0m, counting working hours only. Target: 1d">No reviewer asked · 0m</span>',
                      page(View.MY_PRS, Role.AUTHOR, nobody))


class ReviewRequestOrderTests(unittest.TestCase):
    def test_those_to_review_again_come_first_longest_wait_first(self) -> None:
        def asked(number: int, since: str, again: bool = False, reviewer: dict[str, str] | None = None, **overrides: Any) -> PullRequest:
            reviewer = reviewer or {"login": ME}
            event = requested(since, login=reviewer.get("login"), team=f"acme/{reviewer['slug']}" if "slug" in reviewer else None)
            reviews = {"nodes": [review(ME, "COMMENTED", at="2026-11-01T10:00:00Z")] if again else []}
            return make_pr(number=number, url=f"https://github.com/acme/app/pull/{number}", author=user("bob"), reviewRequests=asking(reviewer),
                           timelineItems={"nodes": [event]}, reviews=reviews, createdAt="2026-10-01T10:00:00Z", **overrides)

        items = triage_all([(Role.REVIEWER, [
            asked(1, "2026-11-02T10:00:00Z"),
            asked(2, "2026-11-03T10:00:00Z", again=True, isDraft=True),
            asked(3, "2026-11-02T10:00:00Z", reviewer={"slug": "ios"}),
            asked(4, "2026-12-05T10:00:00Z", again=True),
            asked(5, "2026-11-02T10:00:00Z", again=True, commits=MyReviewsTests.FAILING),
            asked(6, "2026-12-04T10:00:00Z", again=True),
            # Your review answers a team's request: asked again, it doesn't get the badge, and stays with the teams'.
            asked(7, "2026-11-04T10:00:00Z", again=True, reviewer={"slug": "ios"}),
        ])], ME)
        self.assertEqual([item.pr.number for item in items], [6, 4, 1, 3, 7, 2, 5])
        again = [item.pr.number for item in items if "Re-review requested" in (badge.label for badge in item.badges)]
        self.assertEqual(again, [6, 4, 2, 5])


class QuietRequestTests(unittest.TestCase):
    OLD = "2026-11-30T10:00:00Z"  # More than 30 days before TODAY.

    def asked(self, number: int = 1, updated: str = OLD, **overrides: Any) -> PullRequest:
        return make_pr(number=number, url=f"https://github.com/acme/app/pull/{number}", author=user("bob"), updatedAt=updated,
                       reviewRequests=asking({"login": ME}), **overrides)

    def lanes(self, *searches: tuple[Role, Sequence[PullRequest]]) -> list[tuple[int, Lane]]:
        return [(item.pr.number, item.lane) for item in set_quiet_aside(triage_all(searches, ME), TODAY)]

    def test_a_request_goes_quiet_after_30_days_without_an_update(self) -> None:
        on_time = self.asked(1, updated="2026-12-01T12:00:00Z")  # 30 days to the second.
        past = self.asked(2, updated="2026-12-01T11:59:59Z")
        self.assertEqual(self.lanes((Role.REVIEWER, [on_time, past])), [(1, Lane.REVIEW_REQUESTED), (2, Lane.REVIEW_QUIET)])
        quiet = set_quiet_aside(triage_all([(Role.REVIEWER, [past])], ME), TODAY)[0]
        self.assertEqual((quiet.lane.needs_you, quiet.lane.is_snoozed, quiet.lane.view, quiet.wait), (False, False, View.MY_REVIEWS, None))

    def test_only_review_requests_go_quiet_whatever_else_they_have(self) -> None:
        mine = make_pr(number=1, url="https://x/1", updatedAt=self.OLD, mergeStateStatus="CLEAN", reviewDecision="APPROVED")
        followed = make_pr(number=2, url="https://x/2", author=user("bob"), updatedAt=self.OLD)
        answered = self.asked(3, reviewThreads={"nodes": [thread(comment("bob"), starter=ME)]}, commits=MyReviewsTests.FAILING)
        self.assertEqual(self.lanes((Role.AUTHOR, [mine]), (Role.REVIEWER, [answered]), (Role.PARTICIPANT, [followed])),
                         [(1, Lane.READY_TO_MERGE), (2, Lane.FOLLOWING), (3, Lane.REVIEW_QUIET)])

    def test_a_stack_is_shown_in_the_first_section_of_its_pull_requests(self) -> None:
        def part(number: int, on: int | None, updated: str, since: str) -> PullRequest:
            return stacked(number, on=on, author=user("bob"), createdAt="2026-10-01T10:00:00Z", updatedAt=updated, reviewRequests=asking({"login": ME}),
                           timelineItems={"nodes": [requested(since, login=ME)]})

        recent = "2026-12-20T10:00:00Z"
        bottom = part(1, None, self.OLD, "2026-11-01T10:00:00Z")  # Quiet, and the longest wait.
        other = self.asked(3, updated=recent, createdAt="2026-10-01T10:00:00Z", timelineItems={"nodes": [requested("2026-11-02T10:00:00Z", login=ME)]})
        groups = group_stacks(set_quiet_aside(triage_all([(Role.REVIEWER, [bottom, part(2, 1, recent, "2026-11-03T10:00:00Z"), other])], ME), TODAY))
        self.assertEqual([group.lane for group in groups], [Lane.REVIEW_REQUESTED, Lane.REVIEW_REQUESTED])
        self.assertEqual(numbers(groups[1]), [1, 2])  # After #3: where #2 waits, not where #1 did.

        followed = stacked(2, on=1, author=user("bob"), updatedAt=self.OLD)
        groups = group_stacks(set_quiet_aside(triage_all([(Role.REVIEWER, [bottom]), (Role.PARTICIPANT, [followed])], ME), TODAY))
        self.assertEqual(([group.lane for group in groups], numbers(groups[0])), ([Lane.FOLLOWING], [1, 2]))

    def test_the_section_comes_after_following_folded_and_offers_no_snooze(self) -> None:
        followed = make_pr(number=2, url="https://x/2", author=user("bob"))
        items = set_quiet_aside(triage_all([(Role.REVIEWER, [self.asked()]), (Role.PARTICIPANT, [followed])], ME), TODAY)
        controls = Controls(token="t", stamp="", actions=(), agents=(), default_agent="claude", error=None, refreshing=False, cache_ttl_seconds=900, follow_window=FollowWindow.MONTH,
                            repositories=(), selected_repos=frozenset(), authors=(), hidden_authors=frozenset(), view=View.MY_REVIEWS, review_target=timedelta(hours=8), now=TODAY, needs_you={})
        page = render_page(items, ME, TODAY, controls, NO_STATS)
        self.assertIn('<details class="lane" data-lane="review-quiet" id="lane-review-quiet">', page)
        self.assertLess(page.index('id="lane-following"'), page.index('id="lane-review-quiet"'))
        self.assertIn("Review requested, gone quiet", page)
        self.assertNotIn('id="lane-review"', page)
        self.assertIn("<strong>You're all caught up.</strong>", page)
        for button in ('class="action snooze"', 'class="action wake"'):
            self.assertNotIn(button, page)


class UnblockTests(unittest.TestCase):
    def labels(self, pr: PullRequest) -> list[str]:
        return [b.label for b in triage(pr, Role.REVIEWER, ME).badges]

    def test_flags_when_your_approval_is_the_one_missing(self) -> None:
        asked = {"author": user("bob"), "reviewRequests": asking({"login": ME})}
        approved = {"reviews": {"nodes": [review("alice", "APPROVED")]}}
        self.assertIn("Your approval unblocks it", self.labels(make_pr(**asked, **approved)))
        self.assertIn("Your approval unblocks it", self.labels(make_pr(commits=rollup("SUCCESS", check_run("build", "SUCCESS")), **asked, **approved)))
        self.assertNotIn("Your approval unblocks it", self.labels(make_pr(**asked)))  # Nobody approved yet.
        self.assertNotIn("Your approval unblocks it", self.labels(make_pr(commits=rollup("PENDING", check_run("build", None, "IN_PROGRESS")), **asked, **approved)))
        self.assertNotIn("Your approval unblocks it", self.labels(make_pr(mergeable="CONFLICTING", **asked, **approved)))
        self.assertNotIn("Your approval unblocks it", self.labels(make_pr(reviewDecision="APPROVED", **asked, **approved)))  # Already enough.
        both = {"reviews": {"nodes": [review("alice", "APPROVED"), review("carol", "CHANGES_REQUESTED")]}}
        self.assertNotIn("Your approval unblocks it", self.labels(make_pr(**asked, **both)))

    def test_counts_the_pull_requests_stacked_on_a_review_request(self) -> None:
        base = stacked(1, on=None, author=user("bob"), reviewRequests=asking({"login": ME}))
        items = triage_all([(Role.AUTHOR, [stacked(3, on=2)]), (Role.REVIEWER, [base, stacked(2, on=1, author=user("bob"), reviewRequests=asking({"login": ME}))]),
                            (Role.PARTICIPANT, [stacked(4, on=1, author=user("bob"))])], ME)
        badges = {item.pr.number: [b.label for b in item.badges] for item in items}
        self.assertIn("Unblocks 3 stacked", badges[1])
        self.assertIn("Unblocks 1 stacked", badges[2])
        self.assertNotIn("Unblocks", " ".join(badges[3] + badges[4]))  # Not review requests.


READY = {"mergeStateStatus": "CLEAN", "reviewDecision": "APPROVED"}
CHANGES = {"reviewDecision": "CHANGES_REQUESTED", "reviews": {"nodes": [review("alice", "CHANGES_REQUESTED")]}}


def stacked(number: int, on: int | None, **overrides: Any) -> PullRequest:
    """#number on branch `b<number>`, stacked on #on when given."""
    parent = {"number": on, "title": f"Part {on}", "url": f"https://github.com/acme/app/pull/{on}", "repository": {"nameWithOwner": "acme/app"}}
    return make_pr(
        number=number,
        url=f"https://github.com/acme/app/pull/{number}",
        headRefName=f"b{number}",
        baseRefName=f"b{on}" if on else "main",
        baseRef={"associatedPullRequests": {"nodes": [parent] if on else []}},
        **overrides,
    )


def groups_of(*prs: PullRequest) -> list[TriagedPR | Stack]:
    return group_stacks(triage_all([(Role.AUTHOR, prs)], ME))


def numbers(stack: TriagedPR | Stack) -> list[int]:
    assert isinstance(stack, Stack)
    return [entry.item.pr.number for entry in stack.entries]


class StackTests(unittest.TestCase):
    def test_parses_the_open_pull_request_it_is_stacked_on(self) -> None:
        self.assertEqual(stacked(2, on=1).stacked_on, StackedOn(1, "Part 1", "https://github.com/acme/app/pull/1"))
        self.assertIsNone(stacked(1, on=None).stacked_on)
        self.assertIsNone(make_pr(baseRef=None).stacked_on)  # Its base branch was deleted.

    def test_a_pull_request_in_a_fork_from_the_base_branch_is_not_what_it_is_stacked_on(self) -> None:
        fork = {"number": 1, "title": "Sync", "url": "https://github.com/someone/app/pull/1", "repository": {"nameWithOwner": "someone/app"}}
        own = {"number": 7, "title": "Part 7", "url": "https://github.com/acme/app/pull/7", "repository": {"nameWithOwner": "acme/app"}}
        self.assertIsNone(make_pr(baseRefName="b7", baseRef={"associatedPullRequests": {"nodes": [fork]}}).stacked_on)
        parent = make_pr(baseRefName="b7", baseRef={"associatedPullRequests": {"nodes": [fork, own]}}).stacked_on
        self.assertEqual(parent and parent.number, 7)

    def test_nothing_is_stacked_on_a_pull_request_from_a_long_lived_branch(self) -> None:
        release = {"associatedPullRequests": {"nodes": [{"number": 9, "title": "Release", "url": "https://github.com/acme/app/pull/9", "repository": {"nameWithOwner": "acme/app"}}]}}
        self.assertIsNone(make_pr(baseRefName="develop", baseRef=release, repository=repository("acme/app", "develop")).stacked_on)
        self.assertIsNotNone(make_pr(baseRefName="develop", baseRef=release).stacked_on)  # Unless GHT_LONG_LIVED_BRANCHES says so.

    def test_a_stacked_pull_request_is_not_ready_to_merge_before_the_one_under_it(self) -> None:
        item = triage(stacked(2, on=1, **READY), Role.AUTHOR, ME)
        self.assertEqual(item.lane, Lane.WAITING)
        self.assertEqual(item.merge_status, MergeStatus.MERGEABLE)  # GitHub's own status, into the branch under it.
        self.assertIn("Stacked on #1: merge it first", item.merge_reasons)

    def test_stack_is_grouped_bottom_first_in_the_first_lane_of_its_pull_requests(self) -> None:
        groups = groups_of(stacked(3, on=2), make_pr(number=9, url="https://github.com/acme/app/pull/9"), stacked(2, on=1), stacked(1, on=None, **CHANGES))
        self.assertEqual(len(groups), 2)
        stack, alone = groups
        assert isinstance(stack, Stack) and isinstance(alone, TriagedPR)
        self.assertEqual(numbers(stack), [1, 2, 3])
        self.assertEqual([e.level for e in stack.entries], [1, 2, 3])
        self.assertEqual(stack.lane, Lane.CHANGES_REQUESTED)
        self.assertEqual(alone.pr.number, 9)

    def test_merge_status_counts_what_can_be_merged_bottom_first(self) -> None:
        def stack_of(*prs: PullRequest) -> Stack:
            (stack,) = groups_of(*prs)
            assert isinstance(stack, Stack)
            return stack

        partly = stack_of(stacked(1, on=None, **READY), stacked(2, on=1, **READY), stacked(3, on=2))
        assert partly.next_up is not None
        self.assertEqual((partly.ready_count, partly.next_up.item.pr.number, partly.merge_status), (2, 3, MergeStatus.PENDING))
        # Ready itself, but the one under it isn't: nothing above a stuck pull request counts as ready.
        stuck = stack_of(stacked(1, on=None, mergeable="CONFLICTING"), stacked(2, on=1, **READY))
        self.assertEqual((stuck.ready_count, stuck.merge_status), (0, MergeStatus.BLOCKED))
        whole = stack_of(stacked(1, on=None, **READY), stacked(2, on=1, **READY))
        self.assertEqual((whole.ready_count, whole.next_up, whole.merge_status), (2, None, MergeStatus.MERGEABLE))

    def test_a_stack_on_a_pull_request_not_in_the_list_waits_for_it(self) -> None:
        stack, alone = groups_of(stacked(2, on=1, **READY), stacked(3, on=2, **READY), stacked(5, on=4))
        assert isinstance(stack, Stack) and isinstance(alone, TriagedPR)
        self.assertEqual(numbers(stack), [2, 3])
        self.assertEqual((stack.stacked_on and stack.stacked_on.number, stack.ready_count), (1, 0))
        self.assertEqual(stack.merge_status, MergeStatus.PENDING)
        self.assertEqual(alone.pr.number, 5)  # Alone in the list: no stack, but its row says what it's on.

    def test_branches_are_listed_one_after_the_other(self) -> None:
        (stack,) = groups_of(stacked(3, on=1), stacked(4, on=2), stacked(2, on=1), stacked(1, on=None))
        assert isinstance(stack, Stack)
        self.assertEqual(numbers(stack), [1, 2, 4, 3])
        self.assertEqual([e.level for e in stack.entries], [1, 2, 3, 2])

    def test_branches_in_a_loop_are_grouped_once(self) -> None:
        (stack,) = groups_of(stacked(1, on=2), stacked(2, on=1))
        self.assertEqual(sorted(numbers(stack)), [1, 2])
        assert isinstance(stack, Stack)
        self.assertIsNone(stack.stacked_on)  # Not on one that isn't in the list.

    def test_stack_is_shown_once_with_its_merge_order(self) -> None:
        controls = Controls(token="t", stamp="", actions=(), agents=(), default_agent="claude", error=None, refreshing=False, cache_ttl_seconds=900,
                            follow_window=FollowWindow.MONTH, repositories=(), selected_repos=frozenset(), authors=(), hidden_authors=frozenset(), view=View.MY_PRS, review_target=timedelta(hours=8), now=datetime.now(UTC), needs_you={})
        items = triage_all([(Role.AUTHOR, [stacked(1, on=None, **CHANGES), stacked(2, on=1, **READY), stacked(5, on=4)])], ME)
        page = render_page(items, ME, datetime.now(UTC), controls, NO_STATS)
        self.assertEqual(page.count('<li class="stack">'), 1)
        self.assertEqual(page.count('<li class="pr"'), 3)
        self.assertIn("Stack of 2", page)
        self.assertIn('aria-label="Merge order, bottom first"', page)
        self.assertIn("Next up, #1: Changes requested by @alice", page)
        self.assertIn('<span class="lane-tag" data-lane="waiting">Waiting on others</span>', page)  # #2, shown under Changes requested.
        self.assertIn('data-lane="changes" aria-pressed="false"><span class="count">2</span>', page)  # Sections count the rows they show...
        self.assertIn("<strong>1</strong> pull request needs you", page)  # ...the headline, the pull requests in a section that needs you.
        self.assertIn('href="/review/acme/app/4" title="Stacked on #4 Part 4: merge it first">Stacked on #4</a>', page)


class RenderTests(unittest.TestCase):
    def test_escapes_untrusted_text(self) -> None:
        pr = make_pr(title="<script>alert(1)</script>")
        controls = Controls(token="t", stamp="", actions=(), agents=("claude",), default_agent="claude", error="<b>boom</b>", refreshing=False, cache_ttl_seconds=900, follow_window=FollowWindow.MONTH, repositories=(), selected_repos=frozenset(), authors=(), hidden_authors=frozenset(), view=View.MY_PRS, review_target=timedelta(hours=8), now=datetime.now(UTC), needs_you={})
        page = render_page(triage_all([(Role.AUTHOR, [pr])], ME), ME, datetime.now(UTC), controls, NO_STATS)
        self.assertNotIn("<script>alert", page)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)
        self.assertIn("&lt;b&gt;boom&lt;/b&gt;", page)

    def test_title_comes_first_and_the_repository_only_when_more_than_one_is_shown(self) -> None:
        items = triage_all([(Role.AUTHOR, [make_pr()])], ME)

        def page_for(selected_repos: frozenset[str]) -> str:
            controls = Controls(token="t", stamp="", actions=(), agents=(), default_agent="claude", error=None, refreshing=False, cache_ttl_seconds=900, follow_window=FollowWindow.MONTH,
                                repositories=(("acme/app", 1),), selected_repos=selected_repos, authors=(), hidden_authors=frozenset(), view=View.MY_PRS, review_target=timedelta(hours=8), now=datetime.now(UTC), needs_you={})
            return render_page(items, ME, datetime.now(UTC), controls, NO_STATS)

        everything = page_for(frozenset())
        self.assertIn('<div class="line1"><a class="title"', everything)
        self.assertIn('<a class="title" href="/review/acme/app/1"', everything)
        self.assertIn('<a class="ref" href="/review/acme/app/1" title="Review it here">acme/app#1</a><a class="out" href="https://github.com/acme/app/pull/1" target="_blank" rel="noopener" title="Open acme/app#1 on GitHub"', everything)
        self.assertIn('title="Review it here">#1</a>', page_for(frozenset({"acme/app"})))

    def test_rows_show_what_matters_in_each_view(self) -> None:
        failing = rollup("FAILURE", check_run("build", "FAILURE"))
        mine = render_page(
            triage_all([(Role.AUTHOR, [make_pr(commits=failing)])], ME), ME, datetime.now(UTC),
            Controls(token="t", stamp="", actions=(), agents=("claude",), default_agent="claude", error=None, refreshing=False, cache_ttl_seconds=900, follow_window=FollowWindow.MONTH,
                     repositories=(), selected_repos=frozenset(), authors=(), hidden_authors=frozenset(), view=View.MY_PRS, review_target=timedelta(hours=8), now=datetime.now(UTC), needs_you={}),
            NO_STATS,
        )
        self.assertIn("1 failing check", mine)
        self.assertNotRegex(mine, r"\d unanswered comment")  # Nothing is said of none.
        self.assertNotIn("unseen commit", mine)
        self.assertIn('id="days"', mine)  # The period also applies to the statistics, in both views.

        reviewed = make_pr(author=user("bob"), commits=failing, reviews={"nodes": [review(ME, "COMMENTED", on="c1")]})
        theirs = render_page(
            triage_all([(Role.REVIEWER, [reviewed])], ME), ME, datetime.now(UTC),
            Controls(token="t", stamp="", actions=(), agents=("claude",), default_agent="claude", error=None, refreshing=False, cache_ttl_seconds=900, follow_window=FollowWindow.MONTH,
                     repositories=(), selected_repos=frozenset(), authors=(), hidden_authors=frozenset(), view=View.MY_REVIEWS, review_target=timedelta(hours=8), now=datetime.now(UTC), needs_you={View.MY_PRS: 3}),
            NO_STATS,
        )
        self.assertIn("2 unseen commits", theirs)
        self.assertNotRegex(theirs, r"\d repl(y|ies) to you")
        self.assertNotIn('class="toggle checks-toggle"', theirs)  # Only the merge status tooltip mentions them.
        self.assertIn('id="days"', theirs)
        self.assertIn('<a class="view" href="?view=mine">My PRs<span class="count" title="3 need you">3</span></a>', theirs)

    def test_details_link_each_failing_check_and_comment(self) -> None:
        pr = make_pr(
            commits=rollup("FAILURE", check_run("build", "FAILURE"), check_run("lint", "TIMED_OUT")),
            reviewThreads={"nodes": [thread(comment("alice", body="<img src=x>"))]},
        )
        controls = Controls(token="t", stamp="", actions=(), agents=("claude",), default_agent="claude", error=None, refreshing=False, cache_ttl_seconds=900, follow_window=FollowWindow.MONTH, repositories=(), selected_repos=frozenset(), authors=(), hidden_authors=frozenset(), view=View.MY_PRS, review_target=timedelta(hours=8), now=datetime.now(UTC), needs_you={})
        page = render_page(triage_all([(Role.AUTHOR, [pr])], ME), ME, datetime.now(UTC), controls, NO_STATS)
        self.assertIn('href="https://ci/build"', page)
        self.assertIn('href="https://ci/lint"', page)
        self.assertIn('href="/review/acme/app/1#', page)  # Its thread.
        self.assertIn("&lt;img src=x&gt;", page)
        self.assertIn("2 failing checks", page)
        self.assertIn("1 unanswered comment<", page)
        self.assertIn('aria-controls="pr-acme/app-1-checks"', page)
        self.assertIn('id="pr-acme/app-1-checks" hidden', page)
        self.assertNotIn("unseen commit", page)  # Not shown on your own pull requests.
        self.assertIn('id="repo-all" checked', page)


def issue_node(number: int = 1, *labels: str, repo: str = "acme/app", updated: str = "2026-12-02T10:00:00Z", **more: Any) -> dict[str, Any]:
    """An open issue, by bob, as queries/issues.graphql reads it."""
    return {
        "id": f"I_{repo}_{number}", "number": number, "title": f"Issue {number}", "url": f"https://github.com/{repo}/issues/{number}",
        "repository": {"id": f"R_{repo}", "nameWithOwner": repo, "viewerPermission": "ADMIN"}, "locked": False,
        "createdAt": "2026-12-01T10:00:00Z", "updatedAt": updated, "author": user("bob"), "labels": {"nodes": [{"name": name, "color": "0e8a16"} for name in labels]},
        "assignees": {"nodes": []}, "parent": None, "subIssuesSummary": {"total": 0, "completed": 0}, "blockedBy": {"nodes": []},
        "issueDependenciesSummary": {"blockedBy": 0}, "closedByPullRequestsReferences": {"nodes": []}, "comments": {"nodes": []}, "bodyText": "",
    } | more


def issue_page_node(number: int = 1, repo: str = "acme/app", **more: Any) -> dict[str, Any]:
    """An open issue, by bob, without anything else, as queries/issue.graphql reads it."""
    return {
        "__typename": "Issue", "number": number, "title": f"Issue {number}", "url": f"https://github.com/{repo}/issues/{number}", "repository": {"nameWithOwner": repo, "viewerPermission": "ADMIN", "isArchived": False},
        "state": "OPEN", "createdAt": "2026-12-01T10:00:00Z", "updatedAt": "2026-12-02T10:00:00Z", "author": user("bob"), "labels": {"nodes": []}, "assignees": {"nodes": []},
        "body": "What is wrong", "bodyHTML": "<p>What is wrong</p>", "viewerCanUpdate": False, "comments": {"totalCount": 0, "nodes": []}, "parent": None, "subIssues": connection(), "blockedBy": connection(),
        "closedByPullRequestsReferences": connection(), "locked": False, "viewerCanClose": True, "viewerCanReopen": True, "viewerCanLabel": True, "viewerCanAssign": True,
        "status": None, "stateReason": None, "viewerCanSetStatus": False, "duplicateOf": None, "issueDependenciesSummary": {"blockedBy": 0},
    } | more


def planning_status(name: str, key: str, state: str = "OPEN") -> dict[str, Any]:
    """A status as GitHub gives it. Its id is made of its name."""
    return {"id": f"IS_{name.replace(' ', '_')}", "name": name, "category": {"key": key, "state": state}}


# Those a repository has, in GitHub's order.
STATUSES = (
    planning_status("Draft", "backlog"), planning_status("Backlog", "backlog"), planning_status("Todo", "planned"),
    planning_status("In progress", "started"), planning_status("In review", "started"), planning_status("Done", "completed", "CLOSED"),
    planning_status("Not planned", "not_planned", "CLOSED"), planning_status("Duplicate", "duplicate", "CLOSED"),
)


def connection(*nodes: dict[str, Any], total: int | None = None) -> dict[str, Any]:
    """A list GitHub reads the start of; `total` is how many it has."""
    return {"totalCount": len(nodes) if total is None else total, "nodes": list(nodes)}


def linked(number: int, state: str = "OPEN", repo: str = "acme/app", kind: str = "issues") -> dict[str, Any]:
    """An issue or pull request that another one names."""
    return {"number": number, "title": f"Work {number}", "url": f"https://github.com/{repo}/{kind}/{number}", "state": state, "repository": {"nameWithOwner": repo}}


def blocked_by(*blockers: dict[str, Any]) -> dict[str, Any]:
    """What GitHub says of an issue that these block: it counts the open ones."""
    return {"blockedBy": {"nodes": list(blockers)}, "issueDependenciesSummary": {"blockedBy": sum(blocker["state"] == "OPEN" for blocker in blockers)}}


def assigned(*logins: str) -> dict[str, Any]:
    return {"assignees": {"nodes": [{"login": login} for login in logins]}}


def comments(*said: tuple[str, str]) -> dict[str, Any]:
    """Each by a login, `name[bot]` for a bot, oldest first."""
    return {"comments": {"nodes": [
        {"author": user(login.removesuffix("[bot]"), "Bot" if login.endswith("[bot]") else "User"), "bodyText": body,
         "createdAt": f"2026-12-03T10:{at:02}:00Z", "url": f"https://github.com/acme/app/issues/1#issuecomment-{at}"}
        for at, (login, body) in enumerate(said)
    ]}}


def closed_by(*pulls: dict[str, Any]) -> dict[str, Any]:
    return {"closedByPullRequestsReferences": {"nodes": list(pulls)}}


def split_into(total: int, done: int = 0) -> dict[str, Any]:
    """What GitHub says of an issue with sub-issues: `done` counts the closed ones, whatever closed them."""
    return {"subIssuesSummary": {"total": total, "completed": done}}


def part_of(number: int, total: int = 1, done: int = 0, repo: str = "acme/app", title: str = "") -> dict[str, Any]:
    """What GitHub says of a sub-issue of `repo`#`number`, which has `done` of its `total` closed."""
    parent = {"id": f"I_{repo}_{number}", "number": number, "title": title or f"Work {number}", "url": f"https://github.com/{repo}/issues/{number}", "repository": {"nameWithOwner": repo}}
    return {"parent": parent | split_into(total, done)}


def controls_for(view: View = View.MY_PRS, **more: Any) -> Controls:
    controls = Controls(token="t", stamp="", actions=(), agents=("claude",), default_agent="claude", error=None, refreshing=False, cache_ttl_seconds=900, follow_window=FollowWindow.MONTH,
                        repositories=(), selected_repos=frozenset(), authors=(), hidden_authors=frozenset(), view=view, review_target=timedelta(hours=8), now=datetime.now(UTC), needs_you={})
    return replace(controls, **more)


def row_of(page: str) -> str:
    """The only row of a page, without its panels."""
    return page.split('<li class="pr"')[1].split('<div class="actions">')[0]


class RowTests(unittest.TestCase):
    def page(self, role: Role, pr: PullRequest, view: View = View.MY_PRS) -> str:
        return render_page(triage_all([(role, [pr])], ME), ME, datetime.now(UTC), controls_for(view), NO_STATS)

    def test_yours_say_who_you_are_only_to_the_filter(self) -> None:
        row = row_of(self.page(Role.AUTHOR, make_pr()))
        self.assertIn('data-search="add feature acme/app#1 @me feature"', row)
        self.assertNotIn('class="author"', row)
        theirs = row_of(self.page(Role.REVIEWER, make_pr(author=user("bob")), View.MY_REVIEWS))
        self.assertIn('<span class="author">@bob</span>', theirs)

    def test_unseen_commits_are_only_said_when_there_are_some_since_a_review_of_yours(self) -> None:
        def row(*reviews: dict[str, Any]) -> str:
            return row_of(self.page(Role.REVIEWER, make_pr(author=user("bob"), reviews={"nodes": list(reviews)}), View.MY_REVIEWS))

        self.assertNotIn("unseen commit", row())  # You never reviewed it.
        self.assertNotIn("unseen commit", row(review(ME, "COMMENTED", on="c3")))  # None since.
        self.assertIn('href="/review/acme/app/1?since=review"', row(review(ME, "COMMENTED", on="c2")))
        self.assertIn("1 unseen commit<", row(review(ME, "COMMENTED", on="c2")))

    def actions(self, item: TriagedPR, merge: Merge | None = None) -> list[str]:
        """The classes of a row's buttons, in order."""
        page = render_page([item], ME, datetime.now(UTC), controls_for(merges={} if merge is None else {item.pr.url: merge}), NO_STATS)
        buttons = page.split('<div class="actions">')[1].split("</div>")[0]
        return re.findall(r'<(?:button|a)\b[^>]*?class="([^"]*)"', buttons)

    def test_the_next_step_comes_first_and_only_it_stands_out(self) -> None:
        failing = rollup("FAILURE", actions_check("build", 7))
        changes = {"reviewDecision": "CHANGES_REQUESTED", "reviews": {"nodes": [review("alice", "CHANGES_REQUESTED", on="c1")]}}
        (item,) = triage_all([(Role.AUTHOR, [make_pr(commits=failing, **changes)])], ME)
        self.assertEqual(item.ask_again, ("alice",))
        moved = replace(item, pr=replace(item.pr, left_on=LeftOn(2, "https://github.com/acme/app/pull/2", "main", False)))
        ready = replace(moved, merge_status=MergeStatus.MERGEABLE)
        rest = ["action snooze", "action run"]
        self.assertEqual(self.actions(ready, Merge((ready,), ())), ["action next merge-button", "action move-button", "action ask-again", "action rerun", *rest])
        queued = replace(ready, pr=replace(ready.pr, has_merge_queue=True))
        self.assertEqual(self.actions(queued, Merge((queued,), ()))[:2], ["action next", "action move-button"])  # The link to GitHub.
        self.assertEqual(self.actions(moved), ["action next move-button", "action ask-again", "action rerun", *rest])
        self.assertEqual(self.actions(item), ["action next ask-again", "action rerun", *rest])
        self.assertEqual(self.actions(replace(item, ask_again=())), ["action next rerun", *rest])
        (green,) = triage_all([(Role.AUTHOR, [make_pr(**changes)])], ME)
        self.assertEqual(self.actions(replace(green, ask_again=())), rest)

    def test_a_re_run_that_is_off_stays_on_line_3_and_says_why(self) -> None:
        page = self.page(Role.AUTHOR, make_pr(commits=rollup("FAILURE", actions_check("build", 7, running=True))))
        line3 = row_of(page).split('<div class="line3">')[1]
        self.assertIn('<button type="button" class="toggle rerun" disabled', line3)
        self.assertIn('<span class="rerun-off">', line3)
        self.assertNotIn("rerun", page.split('<div class="actions">')[1].split("</div>")[0])

    def test_the_tab_says_how_many_need_you_when_any_does(self) -> None:
        self.assertIn("<title>(1) My PRs · gh-tracker</title>", self.page(Role.AUTHOR, make_pr(mergeStateStatus="CLEAN", reviewDecision="APPROVED")))
        self.assertIn("<title>My PRs · gh-tracker</title>", self.page(Role.AUTHOR, make_pr(isDraft=True)))
        unknown = render_issues_page(None, ME, None, controls_for(View.ISSUES), has_new_issue=False)
        self.assertIn("<title>Issues · gh-tracker</title>", unknown)
        self.assertNotIn('class="headline"', unknown)  # What narrows the list stays.
        self.assertIn('<input id="q"', unknown)
        self.assertIn('<a class="button" href="/new-issue">New issue</a>', unknown.split('<header class="top">')[1].split("</header>")[0])


class IssueTests(unittest.TestCase):
    def sorted_issues(self, *nodes: dict[str, Any], elsewhere: Sequence[dict[str, Any]] = ()) -> list[TriagedIssue]:
        return triage_issues([parse_issue(node) for node in nodes], ME, [parse_issue(node) for node in elsewhere], meanings=lambda repo_id: Meanings())

    def section_of(self, *labels: str, **more: Any) -> IssueSection:
        (found,) = self.sorted_issues(issue_node(1, *labels, **more))
        return found.section

    def badges_of(self, *labels: str, **more: Any) -> list[tuple[str, str | None, str | None]]:
        (found,) = self.sorted_issues(issue_node(1, *labels, **more))
        return [(badge.label, badge.url, badge.tip) for badge in found.badges]

    def test_the_sections(self) -> None:
        self.assertEqual(
            [(section.title, section.needs_you, section.is_open) for section in IssueSection],
            [
                ("Awaiting your reply", True, True), ("Assigned to you", True, True), ("To triage", True, True), ("Ready for you", True, True),
                ("Ready for agents", False, True), ("Blocked", False, False), ("Waiting on others", False, False), ("Snoozed", False, False),
            ],
        )
        self.assertFalse({section.value for section in IssueSection} & {lane.value for lane in Lane})

    def test_the_triage_label_decides(self) -> None:
        for labels, section in (
            ((), IssueSection.TO_TRIAGE),
            (("bug",), IssueSection.TO_TRIAGE),
            (("needs-triage",), IssueSection.TO_TRIAGE),
            (("ready-for-human",), IssueSection.READY_FOR_YOU),
            (("ready-for-agent",), IssueSection.READY_FOR_AGENTS),
            (("delayed",), IssueSection.BLOCKED),
            (("needs-info",), IssueSection.WAITING),
            (("wontfix",), IssueSection.WAITING),
            (("Ready-For-Agent",), IssueSection.READY_FOR_AGENTS),
            (("ready-for-agents",), IssueSection.TO_TRIAGE),
        ):
            with self.subTest(labels=labels):
                self.assertIs(self.section_of(*labels), section)

    def test_with_several_triage_labels_the_first_of_these_counts(self) -> None:
        order = ["needs-triage", "delayed", "needs-info", "wontfix", "ready-for-human", "ready-for-agent"]
        sections = [IssueSection.TO_TRIAGE, IssueSection.BLOCKED, IssueSection.WAITING, IssueSection.WAITING, IssueSection.READY_FOR_YOU, IssueSection.READY_FOR_AGENTS]
        for at, section in enumerate(sections):
            with self.subTest(order[at]):
                self.assertIs(self.section_of(*reversed(order[at:])), section)

    def test_a_blocked_issue_says_what_blocks_it(self) -> None:
        one = blocked_by(linked(12))
        self.assertEqual(self.badges_of("ready-for-agent", **one), [("Blocked by #12", "/issue/acme/app/12", "#12 Work 12")])
        self.assertIs(self.section_of("ready-for-agent", **one), IssueSection.BLOCKED)
        self.assertIs(self.section_of("ready-for-human", **one), IssueSection.READY_FOR_YOU)
        self.assertIs(self.section_of("needs-triage", **one), IssueSection.TO_TRIAGE)
        self.assertIs(self.section_of(**one), IssueSection.TO_TRIAGE)

    def test_one_blocked_by_several_says_how_many_more(self) -> None:
        several = blocked_by(linked(9, "CLOSED"), linked(12), linked(3, repo="acme/lib"), linked(14))
        self.assertEqual(self.badges_of(**several), [("Blocked by #12 and 2 more", "/issue/acme/app/12", "#12 Work 12, acme/lib#3 Work 3, #14 Work 14")])
        self.assertEqual(self.badges_of(**blocked_by(linked(12, repo="acme/lib")))[0][0], "Blocked by acme/lib#12")

    def test_closed_blockers_block_nothing(self) -> None:
        closed = blocked_by(linked(12, "CLOSED"))
        self.assertEqual(self.badges_of("ready-for-agent", **closed), [])
        self.assertIs(self.section_of("ready-for-agent", **closed), IssueSection.READY_FOR_AGENTS)

    def test_one_blocked_by_issues_that_were_not_read_still_says_so(self) -> None:
        unread = blocked_by(linked(12, "CLOSED")) | {"issueDependenciesSummary": {"blockedBy": 2}}
        self.assertEqual(self.badges_of(**unread), [("Blocked by 2 issues", "https://github.com/acme/app/issues/1", None)])

    def test_an_issue_that_an_open_pull_request_will_close_waits_on_others(self) -> None:
        closing = closed_by(linked(34, kind="pull"))
        for labels in ((), ("needs-triage",), ("ready-for-human",), ("ready-for-agent",), ("delayed",)):
            with self.subTest(labels=labels):
                self.assertIs(self.section_of(*labels, **closing), IssueSection.WAITING)
        self.assertEqual(self.badges_of(**closing), [("#34 will close it", "/review/acme/app/34", "Work 34")])
        self.assertEqual(self.badges_of(**closed_by(linked(34, repo="acme/lib", kind="pull")))[0][:2], ("acme/lib#34 will close it", "/review/acme/lib/34"))

    def test_a_pull_request_that_was_closed_or_merged_closes_nothing(self) -> None:
        over = closed_by(linked(34, "CLOSED", kind="pull"), linked(35, "MERGED", kind="pull"))
        self.assertIs(self.section_of("ready-for-human", **over), IssueSection.READY_FOR_YOU)
        self.assertEqual(self.badges_of(**over), [])

    def test_sections_come_in_order_and_their_issues_by_last_update(self) -> None:
        def day(number: int) -> str:
            return f"2026-12-{number:02}T10:00:00Z"

        found = self.sorted_issues(
            issue_node(1, "needs-info", updated=day(20)),
            issue_node(2, "ready-for-human", updated=day(9), **blocked_by(linked(99))),
            issue_node(3, "ready-for-human", updated=day(2)),
            issue_node(4, "needs-triage", updated=day(3)),
            issue_node(5, "ready-for-human", updated=day(5)),
            issue_node(6, updated=day(8)),
            issue_node(7, "ready-for-human", updated=day(4), **blocked_by(linked(99))),
            issue_node(8, "ready-for-agent", updated=day(1)),
            issue_node(9, "delayed", updated=day(30)),
        )
        self.assertEqual([item.issue.number for item in found], [6, 4, 5, 3, 2, 7, 8, 9, 1])

    def test_what_later_views_need_is_read(self) -> None:
        issue = parse_issue(issue_node(
            5, author={"__typename": "Bot", "login": "robot"}, assignees={"nodes": [{"login": "alice"}]}, subIssuesSummary={"total": 3, "completed": 1},
            **part_of(2, total=4, done=1, repo="acme/lib"),
            comments={"nodes": [{"author": user("alice"), "bodyText": "Why?", "createdAt": "2026-12-03T10:00:00Z", "url": "https://github.com/acme/app/issues/5#issuecomment-1"}]},
        ))
        assert issue.author is not None and issue.parent is not None
        self.assertEqual((issue.author.login, issue.author.is_bot, issue.assignees), ("robot", True, ("alice",)))
        self.assertEqual((issue.parent.number, issue.parent.repo, issue.sub_issues.total, issue.sub_issues.completed), (2, "acme/lib", 3, 1))
        self.assertEqual((issue.parent.sub_issues.total, issue.parent.sub_issues.completed), (4, 1))
        self.assertEqual([(comment.body, comment.created_at) for comment in issue.comments], [("Why?", datetime(2026, 12, 3, 10, tzinfo=UTC))])
        self.assertIsNone(parse_issue(issue_node(6, author=None)).author)

    def elsewhere(self, *labels: str, **more: Any) -> IssueSection:
        (found,) = self.sorted_issues(elsewhere=[issue_node(1, *labels, **more)])
        return found.section

    def waiting(self, is_yours: bool = True, **more: Any) -> list[str]:
        """What the comments that wait for you say, on an issue bob opened in a repository you follow and administer, or not."""
        node = issue_node(1, "needs-info", **more)
        (found,) = self.sorted_issues(node) if is_yours else self.sorted_issues(elsewhere=[node])
        self.assertIs(found.section, IssueSection.AWAITING_REPLY if found.pending_comments else IssueSection.WAITING)
        return [comment.body for comment in found.pending_comments]

    def test_one_assigned_to_you_without_a_triage_label_is_assigned_to_you(self) -> None:
        for labels, section in (((), IssueSection.ASSIGNED_TO_YOU), (("bug",), IssueSection.ASSIGNED_TO_YOU), (("ready-for-agent",), IssueSection.READY_FOR_AGENTS)):
            with self.subTest(labels=labels):
                self.assertIs(self.section_of(*labels, **assigned(ME, "alice")), section)
                self.assertIs(self.elsewhere(*labels, **assigned(ME)), section)

    def test_one_that_needs_triage_is_to_triage_only_where_you_can(self) -> None:
        self.assertIs(self.section_of("needs-triage", **assigned(ME, "alice")), IssueSection.TO_TRIAGE)
        self.assertIs(self.elsewhere("needs-triage", **assigned(ME)), IssueSection.ASSIGNED_TO_YOU)

    def test_one_assigned_to_others_waits_on_them(self) -> None:
        for labels in ((), ("needs-triage",), ("ready-for-human",), ("ready-for-agent",), ("delayed",)):
            with self.subTest(labels=labels):
                self.assertIs(self.section_of(*labels, **assigned("alice")), IssueSection.WAITING)

    def test_elsewhere_triage_labels_count_and_none_waits_on_others(self) -> None:
        for labels, section in (((), IssueSection.WAITING), (("bug",), IssueSection.WAITING), (("needs-triage",), IssueSection.WAITING), (("ready-for-human",), IssueSection.READY_FOR_YOU)):
            with self.subTest(labels=labels):
                self.assertIs(self.elsewhere(*labels), section)

    def test_comments_wait_in_your_repositories_and_on_what_you_opened_or_are_assigned(self) -> None:
        said = comments(("alice", "Why?"))
        self.assertEqual(self.waiting(**said), ["Why?"])
        self.assertEqual(self.waiting(is_yours=False, author=user(ME), **said), ["Why?"])
        self.assertEqual(self.waiting(is_yours=False, **said, **assigned(ME)), ["Why?"])
        self.assertEqual(self.waiting(is_yours=False, **said), [])

    def test_only_comments_by_people_since_your_last_one_wait(self) -> None:
        said = comments(("alice", "One"), (ME, "Mine"), ("alice", "Two"), ("bob", "Three"), ("robot[bot]", "Built"))
        self.assertEqual(self.waiting(**said), ["Two", "Three"])
        self.assertEqual(self.waiting(**comments(("alice", "Why?"), (ME, "Because"), ("robot[bot]", "Built"))), [])
        self.assertEqual(self.waiting(**comments(("robot[bot]", "Built"))), [])

    def test_elsewhere_a_comment_waits_only_when_the_last_one_mentions_you(self) -> None:
        self.assertEqual(self.waiting(is_yours=False, **comments(("alice", f"@{ME} look"), ("bob", "Me too"))), [])
        said = comments(("alice", "Hm"), ("alice", f"@{ME} why?"), ("bob", f"Yes, @{ME}"), ("robot[bot]", "Built"))
        self.assertEqual(self.waiting(is_yours=False, **said), [f"@{ME} why?", f"Yes, @{ME}"])
        since = comments((ME, "Mine"), ("alice", "Hm"), ("bob", f"@{ME} why?"))
        self.assertEqual(self.waiting(is_yours=False, **since), ["Hm", f"@{ME} why?"])
        # Your comment was before those read: GitHub's search says you wrote one.
        self.assertEqual(self.waiting(is_yours=False, youCommented=True, **comments(("alice", "Hm"), ("bob", f"@{ME} why?"))), ["Hm", f"@{ME} why?"])

    def test_elsewhere_a_description_that_mentions_you_waits_until_you_comment(self) -> None:
        asked: dict[str, Any] = {"bodyText": f"Could @{ME} say?"}
        self.assertEqual(self.waiting(is_yours=False, **asked), [f"Could @{ME} say?"])
        self.assertEqual(self.waiting(is_yours=False, **asked, **comments(("alice", "Me too"))), [f"Could @{ME} say?"])
        self.assertEqual(self.waiting(is_yours=False, youCommented=True, **asked), [])
        self.assertEqual(self.waiting(is_yours=False, **asked, **comments((ME, "Yes"))), [])

    def test_a_description_that_mentions_you_does_not_wait_where_labels_and_assignees_say_what_to_do(self) -> None:
        asked: dict[str, Any] = {"bodyText": f"Could @{ME} say?"}
        self.assertEqual(self.waiting(**asked), [])
        self.assertEqual(self.waiting(is_yours=False, author=user(ME), **asked), [])
        self.assertEqual(self.waiting(is_yours=False, **asked, **assigned(ME)), [])

    def test_a_comment_that_waits_comes_before_everything_else(self) -> None:
        said = comments(("alice", "Why?"))
        for more in (closed_by(linked(34, kind="pull")), assigned("alice"), assigned(ME), blocked_by(linked(12))):
            with self.subTest(more=more):
                self.assertIs(self.section_of("ready-for-agent", **said, **more), IssueSection.AWAITING_REPLY)

    def test_an_issue_that_both_bring_is_one_of_your_repositories(self) -> None:
        found = self.sorted_issues(issue_node(1), elsewhere=[issue_node(1), issue_node(2, repo="acme/lib")])
        self.assertEqual([(item.issue.number, item.section, item.is_followed) for item in found], [(1, IssueSection.TO_TRIAGE, True), (2, IssueSection.WAITING, False)])

    def numbers(self, *nodes: dict[str, Any]) -> list[tuple[int, IssueSection]]:
        """The rows of the page that shows those, all of your repositories."""
        return [(item.issue.number, item.section) for item in without_headers(self.sorted_issues(*nodes))]

    def test_a_parent_with_a_sub_issue_on_the_page_has_no_row(self) -> None:
        for labels in ((), ("needs-triage",), ("ready-for-human",), ("ready-for-agent",)):
            with self.subTest(labels=labels):
                found = self.numbers(issue_node(1, *labels, **split_into(2)), issue_node(2, "ready-for-agent", **part_of(1, total=2)))
                self.assertEqual(found, [(2, IssueSection.READY_FOR_AGENTS)])

    def test_a_parent_whose_open_sub_issues_are_elsewhere_waits_on_others(self) -> None:
        for labels in ((), ("needs-triage",), ("ready-for-human",), ("ready-for-agent",), ("delayed",)):
            with self.subTest(labels=labels):
                self.assertIs(self.section_of(*labels, **split_into(2, done=1)), IssueSection.WAITING)

    def test_a_parent_whose_sub_issues_are_all_closed_is_yours_to_check(self) -> None:
        over = split_into(3, done=3)
        for labels in ((), ("needs-triage",), ("delayed",), ("needs-info",), ("wontfix",), ("ready-for-agent",)):
            with self.subTest(labels=labels):
                self.assertIs(self.section_of(*labels, **over), IssueSection.READY_FOR_YOU)
        self.assertEqual(self.badges_of(**over), [("All sub-issues closed", None, "All 3 are closed: check it, then close it.")])
        self.assertIs(self.section_of(**over, **closed_by(linked(34, kind="pull"))), IssueSection.WAITING)

    def test_a_parent_keeps_its_row_when_a_comment_waits_there(self) -> None:
        said = comments(("alice", "Why?"))
        found = self.numbers(issue_node(1, "ready-for-agent", **split_into(2), **said), issue_node(2, "ready-for-agent", **part_of(1, total=2)))
        self.assertEqual(found, [(1, IssueSection.AWAITING_REPLY), (2, IssueSection.READY_FOR_AGENTS)])

    def test_what_comes_first_for_a_parent(self) -> None:
        over, ongoing = split_into(2, done=2), split_into(2, done=1)
        said, closing = comments(("alice", "Why?")), closed_by(linked(34, kind="pull"))
        for more, section in (
            (over | said | closing, IssueSection.AWAITING_REPLY),
            (over | said | assigned("alice"), IssueSection.AWAITING_REPLY),
            (over | closing, IssueSection.WAITING),
            (over | assigned("alice"), IssueSection.WAITING),
            (over | assigned(ME), IssueSection.READY_FOR_YOU),
            (over | assigned(ME, "alice"), IssueSection.READY_FOR_YOU),
            (ongoing | assigned(ME), IssueSection.WAITING),
            (ongoing | said, IssueSection.AWAITING_REPLY),
        ):
            for labels in ((), ("ready-for-agent",)):
                with self.subTest(more=more, labels=labels):
                    self.assertIs(self.section_of(*labels, **more), section)
        self.assertIs(self.elsewhere(**over), IssueSection.READY_FOR_YOU)

    def test_a_parent_with_open_sub_issues_says_how_many_are_done(self) -> None:
        self.assertEqual(self.badges_of(**split_into(11, done=4)), [("4 of 11 sub-issues done", None, None)])
        self.assertEqual(self.badges_of(**split_into(1))[0][0], "0 of 1 sub-issue done")
        (found,) = self.sorted_issues(issue_node(1, **split_into(11, done=4)))
        self.assertEqual([badge.tone for badge in found.badges], [Tone.NEUTRAL])

    def test_a_sub_issue_with_sub_issues_of_its_own_is_only_their_header(self) -> None:
        found = self.numbers(
            issue_node(1, **split_into(1)),
            issue_node(2, **split_into(1), **part_of(1)),
            issue_node(3, **part_of(2)),
        )
        self.assertEqual(found, [(3, IssueSection.TO_TRIAGE)])

    def placed(self, *nodes: dict[str, Any]) -> list[int | tuple[str, list[int]]]:
        """The one section of those issues: a loose issue's number, or a group's parent and the numbers under it."""
        found = self.sorted_issues(*nodes)
        self.assertEqual(len({item.section for item in found}), 1)
        return [(entry.parent.title, [item.issue.number for item in entry.issues]) if isinstance(entry, SubIssueGroup) else entry.issue.number for entry in group_sub_issues(found)]

    def test_sub_issues_are_under_their_parent_and_a_group_is_placed_by_its_newest(self) -> None:
        def on(day: int) -> str:
            return f"2026-12-{day:02}T10:00:00Z"

        found = self.placed(
            issue_node(1, updated=on(9)),
            issue_node(2, updated=on(1), **part_of(100, title="Old but newest")),
            issue_node(3, updated=on(8), **part_of(100, title="Old but newest")),
            issue_node(4, updated=on(5)),
            issue_node(5, updated=on(7), **part_of(100, repo="acme/lib", title="Elsewhere")),
            issue_node(6, updated=on(20), **part_of(100, title="Old but newest")),
        )
        self.assertEqual(found, [("Old but newest", [6, 3, 2]), 1, ("Elsewhere", [5]), 4])

    def test_in_ready_for_you_what_you_can_start_comes_first(self) -> None:
        def ready(number: int, day: int, blocked: bool = False, parent: int = 0) -> dict[str, Any]:
            more = (blocked_by(linked(99)) if blocked else {}) | (part_of(parent, total=9) if parent else {})
            return issue_node(number, "ready-for-human", updated=f"2026-12-{day:02}T10:00:00Z", **more)

        found = self.placed(
            ready(1, 30, blocked=True, parent=100),
            ready(2, 29, blocked=True),
            ready(3, 10),
            ready(4, 2, parent=200),
            ready(5, 20, blocked=True, parent=200),
            ready(6, 5),
            ready(7, 25, blocked=True, parent=100),
        )
        self.assertEqual(found, [("Work 200", [4, 5]), 3, 6, ("Work 100", [1, 7]), 2])


class TipTests(unittest.TestCase):
    def test_every_tip_is_on_the_page_in_order(self) -> None:
        controls = Controls(token="t", stamp="", actions=(), agents=(), default_agent="claude", error=None, refreshing=False, cache_ttl_seconds=900,
                            follow_window=FollowWindow.MONTH, repositories=(), selected_repos=frozenset(), authors=(), hidden_authors=frozenset(), view=View.MY_PRS, review_target=timedelta(hours=8), now=datetime.now(UTC), needs_you={})
        page = render_page([], ME, datetime.now(UTC), controls, NO_STATS)
        places = [page.index(f'data-id="{tip.value}" data-anchor="{escape(tip.anchor)}"') for tip in Tip]
        self.assertEqual(places, sorted(places))
        self.assertIn('id="tips-replay"', page)  # Tip.MORE points at it.


if __name__ == "__main__":
    unittest.main()
