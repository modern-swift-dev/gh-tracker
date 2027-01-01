"""Triage of pull requests as GitHub really answered about them (see record.py): handwritten test data can only
show how we think it answers."""

from __future__ import annotations

import json
import unittest
from typing import Any

from ghtracker.model import MergeQueueState, MergeState, ReviewState, parse_pull_request
from ghtracker.triage import Lane, MergeStatus, Role, TriagedPR, triage

from .record import RECORDED


def recorded(name: str) -> dict[str, Any]:
    node: dict[str, Any] = json.loads((RECORDED / f"{name}.json").read_text())
    return node


def triaged(node: dict[str, Any], role: Role, viewer: str) -> TriagedPR:
    return triage(parse_pull_request(node), role, viewer)


class RecordedTests(unittest.TestCase):
    def test_every_recording_is_read(self) -> None:
        for path in RECORDED.glob("*.json"):
            with self.subTest(path.stem):
                parse_pull_request(recorded(path.stem))

    def test_a_reviewer_asked_again_keeps_their_earlier_review(self) -> None:
        node = recorded("re-requested")
        theirs = triaged(node, Role.REVIEWER, "person3")
        self.assertIn("Re-review requested", [b.label for b in theirs.badges])
        assert theirs.unseen_commits is not None
        self.assertIn("since your last review", theirs.unseen_commits.hint)
        mine = triaged(node, Role.AUTHOR, node["author"]["login"])
        self.assertIn("Changes requested by @person3", mine.merge_reasons)  # GitHub still blocks on it...
        self.assertNotEqual(mine.lane, Lane.CHANGES_REQUESTED)  # ...but it's their turn.
        self.assertEqual(mine.ask_again, ())

    def test_a_comment_does_not_hide_the_changes_its_author_requested(self) -> None:
        node = recorded("changes-requested-then-comment")
        self.assertIn(("person4", ReviewState.COMMENTED), [(r.author, r.state) for r in parse_pull_request(node).latest_reviews])
        item = triaged(node, Role.AUTHOR, node["author"]["login"])
        self.assertEqual(item.lane, Lane.CHANGES_REQUESTED)
        self.assertIn("Changes requested by @person4", item.merge_reasons)

    def test_a_thread_says_what_answers_go_to(self) -> None:
        for thread in parse_pull_request(recorded("auto-merge")).review_threads:
            assert thread.ref is not None
            self.assertRegex(thread.ref.id, "^PRRT_")
            self.assertGreater(thread.ref.first_comment, 0)
            self.assertTrue(thread.can_reply)
        locked = parse_pull_request(recorded("re-requested"))
        self.assertEqual((locked.can_comment, {thread.can_reply for thread in locked.review_threads}), (False, {False}))

    def test_answers_in_threads_are_no_review(self) -> None:
        pr = parse_pull_request(recorded("auto-merge"))
        self.assertIn("person1", [review.author for review in pr.latest_reviews])  # Three answers.
        self.assertIsNone(pr.your_last_review)

    def test_commits_can_be_by_somebody_else_than_the_author(self) -> None:
        pr = parse_pull_request(recorded("re-requested"))
        self.assertEqual((pr.author_login, {commit.author for commit in pr.commits}), ("person1", {"person5"}))

    def test_a_person_s_comment_is_found_before_a_bot_s(self) -> None:
        node = recorded("bot-comments-last")
        last = parse_pull_request(node).last_comment
        assert last is not None and last.author is not None
        self.assertEqual(node["comments"]["nodes"][-1]["author"]["__typename"], "Bot")
        self.assertFalse(last.author.is_bot)

    def test_a_bot_asked_to_review_is_not_waited_for(self) -> None:
        node = recorded("bot-requested")
        self.assertEqual(len(node["reviewRequests"]["nodes"]), 2)  # A bot, and a team hidden from whoever recorded it.
        self.assertEqual([(r.user, r.team) for r in parse_pull_request(node).review_requests], [(None, None)])

    def test_a_pull_request_onto_a_release_branch_is_not_stacked_on_the_release(self) -> None:
        node = recorded("onto-a-release-branch")
        self.assertIsNone(parse_pull_request(node).stacked_on)  # develop is the repository's default branch.
        node["repository"]["defaultBranchRef"]["name"] = "main"
        self.assertIsNone(parse_pull_request(node, frozenset({"develop"})).stacked_on)
        release = parse_pull_request(node).stacked_on
        self.assertEqual(release and release.number, 1102)

    def test_optional_checks_failing_do_not_block(self) -> None:
        node = recorded("optional-checks-failing")
        item = triaged(node, Role.AUTHOR, node["author"]["login"])
        self.assertIs(item.pr.merge_state, MergeState.UNSTABLE)
        self.assertTrue(item.checks_failing)
        self.assertEqual((item.lane, item.merge_status), (Lane.READY_TO_MERGE, MergeStatus.MERGEABLE))
        self.assertIn("Optional checks failing", [b.label for b in item.badges])

    def test_a_queued_pull_request_needs_nothing_from_you(self) -> None:
        node = recorded("in-merge-queue")
        item = triaged(node, Role.AUTHOR, node["author"]["login"])
        assert item.pr.merge_queue is not None
        self.assertIs(item.pr.merge_queue.state, MergeQueueState.AWAITING_CHECKS)
        self.assertEqual((item.lane, item.merge_status, item.wait), (Lane.WAITING, MergeStatus.PENDING, None))
        self.assertIn("In merge queue · 1", [b.label for b in item.badges])

    def test_auto_merge_is_shown(self) -> None:
        node = recorded("auto-merge")
        self.assertIn("Auto-merge on", [b.label for b in triaged(node, Role.AUTHOR, node["author"]["login"]).badges])


if __name__ == "__main__":
    unittest.main()
