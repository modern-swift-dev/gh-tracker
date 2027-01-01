"""What you do on GitHub, whatever it is: when its answer is lost, and when it refuses. Over HTTP, on the server
review_case.py runs. Reviews, replies, comments and merges, which must not be done twice, have their own tests."""

from __future__ import annotations

import re
from collections.abc import Callable
from copy import deepcopy
from functools import partialmethod
from typing import Any
from unittest import mock

from ghtracker.github.writes import Writes

from .review_case import ME, user
from .test_drafts import DraftCase
from .test_merge import READY, MergeCase, based_on
from .test_triage import actions_check, asking, review, rollup

UNANSWERED = "GitHub didn’t answer. What you see now is what it has: try again if that isn’t what you asked for."
UNREAD = "GitHub didn’t answer, and the pull request couldn’t be read again. Look there before you try again."
REVIEW = "/review/acme/app/7"


class LostAnswerTests(DraftCase):
    def test_resolving_says_that_github_did_not_answer(self) -> None:
        self.github.discuss(7, 100, ME, "Why?")
        self.github.discuss(7, 100, "bob", "Because")
        self.refresh()
        self.assertIn("1 reply to you", self.get("/?view=reviews")[1])
        for write, on_the_list, part, body in (
            ("Resolve", [], "resolve", {"thread": "PRRT_100", "resolved": True}),  # A row without any says nothing of them.
            ("Unresolve", ["1"], "resolve", {"thread": "PRRT_100", "resolved": False}),
        ):
            with self.subTest(write):
                self.lose(write)
                self.assertEqual(self.post(f"{REVIEW}/{part}", body), (409, {"error": UNANSWERED}))
                self.assertEqual(re.findall(r"(\d+) repl(?:y|ies) to you", self.get("/?view=reviews")[1]), on_the_list)  # It was read again.
                self.github.lost_answer, self.github.refusal = None, "Resource not accessible"
                self.assertEqual(self.post(f"{REVIEW}/{part}", body), (409, {"error": "GitHub refused it: Resource not accessible"}))
                self.github.refusal = None

    def test_viewing_a_file_counts_when_github_has_it(self) -> None:
        for write, before, is_viewed in (("MarkViewed", "UNVIEWED", True), ("UnmarkViewed", "VIEWED", False)):
            with self.subTest(write):
                body = {"file": "app.py", "viewed": is_viewed}
                self.github.viewed_files = {"app.py": before}
                self.lose(write, arrives=False)
                self.assertEqual(self.post(f"{REVIEW}/viewed", body), (409, {"error": UNANSWERED}))
                self.github.viewed_files = {}  # It isn't there anymore.
                self.assertEqual(self.post(f"{REVIEW}/viewed", body), (409, {"error": UNANSWERED}))
                self.github.viewed_files = {"app.py": before}
                self.lose(write)
                self.assertEqual(self.post(f"{REVIEW}/viewed", body), (200, {}))

    def test_it_says_when_the_pull_request_could_not_be_read_again(self) -> None:
        self.github.discuss(7, 100, ME, "Why?")
        self.refresh()
        self.lose("Resolve", "MarkViewed")
        self.github.hidden, self.github.unreadable = "Something went wrong", "viewed.graphql"
        for part, body in (("resolve", {"thread": "PRRT_100", "resolved": True}), ("viewed", {"file": "app.py", "viewed": True})):
            self.assertEqual(self.post(f"{REVIEW}/{part}", body), (409, {"error": UNREAD}))
        self.github.lost_answer, self.github.refusal = None, "Resource not accessible"
        self.assertEqual(self.post(f"{REVIEW}/resolve", {"thread": "PRRT_100", "resolved": True}), (409, {"error": "GitHub refused it: Resource not accessible"}))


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
        return self.post("/ask-again", {"url": "https://github.com/acme/app/pull/1", "shown": '["alice"]'})

    def test_a_lost_answer_is_not_a_refusal_and_it_is_read_again(self) -> None:
        self.assertIn("Ask @alice to review again", self.get("/?view=mine")[1])
        self.lose("requested_reviewers")
        self.assertEqual(self.ask(), (409, {"error": UNANSWERED}))
        self.assertNotIn("Ask @alice to review again", self.get("/?view=mine")[1])

    def test_it_says_when_it_could_not_be_read_again(self) -> None:
        self.lose("requested_reviewers")
        self.github.on_write = lambda: setattr(self.github, "hidden", "Something went wrong")
        self.assertEqual(self.ask(), (409, {"error": UNREAD}))

    def test_a_refusal_gives_githubs_reason(self) -> None:
        self.github.refusal = "Reviews may only be requested from collaborators"
        self.assertEqual(self.ask(), (409, {"error": f"GitHub refused it: {self.github.refusal}"}))
        self.github.refusal = None
        self.assertEqual(self.ask(), (200, {}))
        self.assertEqual(self.github.sent, [{"path": "repos/acme/app/pulls/1/requested_reviewers", "reviewers": ["alice"]}])


    def test_only_those_the_page_named_are_asked(self) -> None:
        def requests(*logins: str) -> dict[str, Any]:
            return {"nodes": [review(login, "CHANGES_REQUESTED", on="c1") for login in logins]}

        self.assertEqual(self.press("ask-again", page=self.get("/?view=mine")[1])[0], 200)
        self.github.sent.clear()
        self.github.nodes[1] |= {"reviewRequests": asking(), "reviews": requests("alice", "bob")}
        self.refresh()
        page = self.get("/?view=mine")[1]
        self.assertIn("Ask @alice, @bob to review again", page)
        self.github.nodes[1] |= {"reviewRequests": asking({"login": "bob"}), "reviews": requests("alice", "bob", "carol")}  # Somebody asked bob since, and carol wants changes too.
        self.refresh()
        self.assertEqual(self.press("ask-again", page=page), (200, {}))
        self.assertEqual([sent["reviewers"] for sent in self.github.sent], [["alice"]])

        self.assertEqual(self.post("/ask-again", {"url": "https://github.com/acme/app/pull/1", "shown": '["mallory", "alice"]'})[0], 409)
        for wrong in (None, "alice", "{}", '"alice"', "[1]"):
            with self.subTest(wrong):
                self.assertEqual(self.post("/ask-again", {"url": "https://github.com/acme/app/pull/1", "shown": wrong}), (400, {"error": "Stale page: reload it and try again."}))
        self.assertEqual(len(self.github.sent), 1)


FAILING: dict[str, Any] = {"commits": rollup("FAILURE", actions_check("test", 9, job=90)), "mergeStateStatus": "BLOCKED"}


class SilentTests(MergeCase):
    """Nothing you do notifies you, whatever comes of it at once, and even when a fetch ends meanwhile. No other test can
    post anything that isn't silent either: review_case.py sees to it."""

    def setUp(self) -> None:
        super().setUp()
        self.mine(1, mergeStateStatus="BLOCKED", reviewDecision="REVIEW_REQUIRED")
        self.github.discuss(1, 100, "alice", "Why?", isResolved=True)
        self.nodes = deepcopy(self.github.nodes)
        self.tested: set[str] = set()  # The methods of Writes that were called.
        for name, method in vars(Writes).items():
            if not name.startswith("_"):
                recording = mock.patch.object(Writes, name, partialmethod(self.record, name, method))
                recording.start()
                self.addCleanup(recording.stop)

    def record(self, writes: Writes, name: str, method: Callable[..., Any], *arguments: Any) -> Any:
        self.tested.add(name)
        return method(writes, *arguments)

    def write(self, part: str, body: dict[str, Any], news: str = "Checks failing", on: int = 1, status: int = 200, comes: dict[str, Any] = FAILING, **before: Any) -> None:
        """Posts that about #1. A pull request becomes `comes` at once, and a fetch finds that before gh-tracker is done.
        `before` is how #1 was, and `news` what is notified when the same comes later."""
        self.github.nodes[1] = deepcopy(self.nodes[1]) | before
        self.refresh()
        self.notified.clear()

        def change() -> None:
            if on == 1 or self.github.nodes[1]["state"] == "MERGED":
                self.github.nodes[on] |= deepcopy(comes)
                self.store.refresh()

        with self.subTest(part):
            self.github.on_write = change
            answer = self.post(part if part.startswith("/") else f"/review/acme/app/1/{part}", body)
            self.github.on_write = lambda: None
            self.assertEqual((answer[0], self.notified), (status, []), answer)
            self.store.refresh()
            self.assertEqual(self.notified, [])
            self.github.nodes[on] = deepcopy(self.nodes[on]) | (before if on == 1 else {})
            self.store.refresh()
            self.notified.clear()
            change()
            self.assertEqual([notification.body for notification in self.notified], [f"{news}\nacme/app#{on}"])

    def test_every_write(self) -> None:
        shown = {"base": self.origin.head, "commit": self.heads[1]}
        review_of_mine = shown | {"verdict": "COMMENT", "summary": "Hm", "comments": {}, "was": [""]}
        self.write("send", review_of_mine)
        self.assertEqual(self.post("/review/acme/app/1/draft", shown | {"id": "1" * 32, "file": "1.txt", "lines": None, "body": "Why?", "was": [""]})[0], 200)
        with mock.patch.multiple(self.github, refusal="No", refused="Submit"):
            self.write("send", review_of_mine | {"comments": {"1" * 32: "Why?"}}, status=409)
        self.write("send", review_of_mine | {"comments": {"1" * 32: "Why?"}})
        self.write("comment", {"body": "Hello", "was": [""]})
        self.write("reply", {"thread": "PRRT_100", "comment": 100, "body": "Because", "was": [""]})
        self.write("resolve", {"thread": "PRRT_100", "resolved": False})
        self.write("resolve", {"thread": "PRRT_100", "resolved": True})
        self.write("assignees", {"add": ["alice"], "remove": []})
        self.write("reviewers", {"add": ["alice"], "remove": []})
        self.notified.clear()
        for is_viewed in (True, False):  # It changes nothing on the list: checks that fail meanwhile are news.
            self.assertEqual(self.post("/review/acme/app/1/viewed", {"file": "1.txt", "viewed": is_viewed})[0], 200)
            self.store.refresh()
            self.assertEqual(self.notified, [])
        passing = {"commits": rollup("SUCCESS", actions_check("test", 7, "SUCCESS"))} | READY
        self.write("rerun", {}, "Ready to merge", comes=passing, commits=rollup("FAILURE", actions_check("test", 7)))
        self.write("/ask-again", {"url": "https://github.com/acme/app/pull/1", "shown": '["alice"]'}, comes=FAILING | {"reviews": {"nodes": []}}, reviews={"nodes": [review("alice", "CHANGES_REQUESTED", on="c1")]})

        self.mine(5)
        self.github.nodes[5]["state"] = "MERGED"
        self.write("base", {"from": "topic-5", "to": "main"}, comes=FAILING | {"baseRefName": "main", "baseRef": None}, baseRefName="topic-5", baseRef={"associatedPullRequests": {"nodes": []}})

        self.mine(2, **based_on(1, "topic-1") | {"mergeStateStatus": "BLOCKED", "reviewDecision": "REVIEW_REQUIRED"})
        self.nodes[2] = deepcopy(self.github.nodes[2])
        merge = {"heads": self.heads[1], "above": "2", "base": "main", "method": "SQUASH", "deleteBranches": True}
        with mock.patch.object(self.github, "failed_merge", "It has a merge conflict."):
            self.write("merge", merge, status=409, **READY)
        self.github.stacks[7] = [1]
        self.write("merge", merge, on=2, **READY)
        self.assertEqual(self.tested, {name for name in vars(Writes) if not name.startswith("_")})
