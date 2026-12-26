"""What you do on GitHub, whatever it is: when its answer is lost, and when it refuses. Over HTTP, on the server
review_case.py runs. Reviews, replies, comments and merges, which must not be done twice, have their own tests."""

from __future__ import annotations

from typing import Any

from .review_case import ME, user
from .test_drafts import DraftCase
from .test_triage import actions_check, asking, review, rollup

UNANSWERED = "GitHub didn’t answer. What you see now is what it has: try again if that isn’t what you asked for."
REVIEW = "/review/acme/app/7"


class LostAnswerTests(DraftCase):
    def test_resolving_and_viewing_say_that_github_did_not_answer(self) -> None:
        self.github.discuss(7, 100, ME, "Why?")
        self.github.discuss(7, 100, "bob", "Because")
        self.refresh()
        self.assertIn("1 reply to you", self.get("/?view=reviews")[1])
        for write, on_the_list, part, body in (
            ("Resolve", "0 replies to you", "resolve", {"thread": "PRRT_100", "resolved": True}),
            ("Unresolve", "1 reply to you", "resolve", {"thread": "PRRT_100", "resolved": False}),
            ("MarkViewed", "1 reply to you", "viewed", {"file": "app.py", "viewed": True}),
            ("UnmarkViewed", "1 reply to you", "viewed", {"file": "app.py", "viewed": False}),
        ):
            with self.subTest(write):
                self.lose(write)
                self.assertEqual(self.post(f"{REVIEW}/{part}", body), (409, {"error": UNANSWERED}))
                self.assertIn(on_the_list, self.get("/?view=reviews")[1])  # It was read again.
                self.github.lost_answer, self.github.refusal = None, "Resource not accessible"
                self.assertEqual(self.post(f"{REVIEW}/{part}", body), (409, {"error": "GitHub refused it: Resource not accessible"}))
                self.github.refusal = None


class RerunTests(DraftCase):
    def failing(self, *checks: dict[str, Any]) -> None:
        self.github.nodes[7]["commits"] = rollup("FAILURE", *checks)
        self.refresh()

    def rerun(self) -> tuple[int, dict[str, Any]]:
        return self.post(f"{REVIEW}/rerun", {})

    def test_a_lost_answer_is_not_a_refusal_and_the_checks_are_read_again(self) -> None:
        self.failing(actions_check("test", 7))
        self.lose("rerun-failed-jobs")
        self.github.reads_before_rerun_shows = 2
        self.assertEqual(self.rerun(), (409, {"error": "GitHub didn’t say whether it re-ran CI: its checks show it."}))
        self.assertNotIn("Re-run failed checks", self.get(f"{REVIEW}/details")[1])

    def test_it_can_be_tried_again(self) -> None:
        self.failing(actions_check("test", 7))
        self.lose("rerun-failed-jobs", arrives=False)
        self.assertEqual(self.rerun()[0], 409)
        self.github.lost_answer = None
        self.assertEqual(self.rerun(), (200, {"problem": None}))

    def test_refused_and_unanswered_workflows_are_told_apart(self) -> None:
        self.failing(actions_check("test", 7), actions_check("lint", 8, workflow="Style"), actions_check("docs", 9, workflow="Docs"), actions_check("slow", 10, workflow="Slow"))
        self.github.refused_runs = {8: "This workflow run cannot be retried"}
        self.lose("repos/acme/app/actions/runs/9/rerun-failed-jobs", "repos/acme/app/actions/runs/10/rerun-failed-jobs")
        self.assertEqual(self.rerun(), (200, {"problem": "GitHub refused to re-run Style: This workflow run cannot be retried. GitHub didn’t say whether it re-ran Docs, Slow: their checks show it."}))


class AskAgainTests(DraftCase):
    def setUp(self) -> None:
        super().setUp()
        self.add_pull(1, self.head, "author:@me", author=user(ME), reviews={"nodes": [review("alice", "CHANGES_REQUESTED", on="c1")]}, reviewRequests=asking())
        self.refresh()

    def ask(self) -> tuple[int, dict[str, Any]]:
        return self.post("/ask-again", {"url": "https://github.com/acme/app/pull/1"})

    def test_a_lost_answer_is_not_a_refusal_and_it_is_read_again(self) -> None:
        self.assertIn("Ask @alice to review again", self.get("/")[1])
        self.lose("requested_reviewers")
        self.assertEqual(self.ask(), (409, {"error": UNANSWERED}))
        self.assertNotIn("Ask @alice to review again", self.get("/")[1])

    def test_a_refusal_gives_githubs_reason(self) -> None:
        self.github.refusal = "Reviews may only be requested from collaborators"
        self.assertEqual(self.ask(), (409, {"error": f"GitHub refused it: {self.github.refusal}"}))
        self.github.refusal = None
        self.assertEqual(self.ask(), (200, {}))
        self.assertEqual(self.github.sent, [{"path": "repos/acme/app/pulls/1/requested_reviewers", "reviewers": ["alice"]}])
