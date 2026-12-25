"""Merging your pull requests, over HTTP, on the server review_case.py runs."""

from __future__ import annotations

import json
import re
import subprocess
from datetime import UTC, datetime
from html import unescape
from typing import Any

from ghtracker.runs import record_run

from .review_case import ME, ReviewCase, user
from .test_triage import actions_check, asking, review, rollup

READY: dict[str, Any] = {"mergeStateStatus": "CLEAN", "reviewDecision": "APPROVED"}
MERGE = "/review/acme/app/1/merge"


def based_on(number: int, branch: str) -> dict[str, Any]:
    """On the branch of that pull request."""
    parent = {"number": number, "title": f"Mine {number}", "url": f"https://github.com/acme/app/pull/{number}", "repository": {"nameWithOwner": "acme/app"}}
    return {"baseRefName": branch, "baseRef": {"associatedPullRequests": {"nodes": [parent]}}}


def has_button(html: str) -> bool:
    return re.search(r'<button [^>]*class="[^"]*merge-button', html) is not None


class MergeCase(ReviewCase):
    def setUp(self) -> None:
        super().setUp()
        self.heads: dict[int, str] = {}

    def mine(self, number: int = 1, **node: Any) -> None:
        """One of yours, ready to be merged unless `node` says otherwise."""
        self.heads[number] = self.origin.open_pull(number, self.origin.commit_aside({f"{number}.txt": f"{number}\n"}))
        node = {"author": user(ME), "title": f"Mine {number}", "headRefName": f"topic-{number}"} | READY | node
        self.add_pull(number, self.heads[number], "author:@me", **node)

    def buttons(self, number: int = 1) -> list[bool]:
        """Whether the list, its review page and what that page reads again have the button."""
        address = f"/review/acme/app/{number}"
        rows = [row for row in self.get("/")[1].split("<li ") if f'data-review="{address}"' in row]
        return [has_button(page) for page in (*rows, self.get(address)[1], json.loads(self.get(f"{address}/details")[1])["header"])]

    def form(self, number: int = 1, head: str | None = None) -> str:
        status, answer = self.asked(number, head)
        self.assertEqual(status, 200, answer)
        return unescape(str(answer["form"]))

    def asked(self, number: int = 1, head: str | None = None) -> tuple[int, dict[str, Any]]:
        status, body = self.get(f"/review/acme/app/{number}/merge?head={head or self.heads[number]}")
        return status, json.loads(body)

    def merge(self, number: int = 1, method: str = "SQUASH", delete_branch: bool = True, head: str | None = None) -> tuple[int, dict[str, Any]]:
        return self.post(f"/review/acme/app/{number}/merge", {"head": head or self.heads[number], "method": method, "deleteBranch": delete_branch})

    def running(self, number: int) -> None:
        """An agent, on that pull request."""
        script = self.build / "runs" / f"fix-{number}.command"
        script.parent.mkdir(exist_ok=True)
        script.write_text("#!/bin/zsh\nread\n")
        script.chmod(0o755)
        record_run(script, f"https://github.com/acme/app/pull/{number}", "Fix it", "claude", datetime.now(UTC), self.tmp)
        process = subprocess.Popen([str(script)], stdin=subprocess.PIPE)
        self.addCleanup(process.communicate, b"\n")

    def on_the_list(self, number: int = 1) -> bool:
        return f'data-review="/review/acme/app/{number}"' in self.get("/")[1]


class ButtonTests(MergeCase):
    def test_it_is_on_your_pull_requests_that_are_ready(self) -> None:
        self.mine()
        self.refresh()
        self.assertEqual(self.buttons(), [True, True, True])

    def test_it_is_on_no_other(self) -> None:
        self.mine(1, mergeStateStatus="BLOCKED", reviewDecision="REVIEW_REQUIRED")
        self.mine(2, isDraft=True)
        self.add_pull(3, self.heads[2], "review-requested:@me", **READY, reviewRequests=asking({"login": ME}))
        self.mine(4, reviewDecision=None, mergeStateStatus="UNSTABLE", commits=rollup("FAILURE", actions_check("test", 7)))
        self.refresh()
        self.assertEqual([self.buttons(number)[-2:] for number in (1, 2, 3, 4)], [[False, False]] * 4)
        self.assertFalse(has_button(self.get("/")[1]))

    def test_it_is_not_on_those_of_a_stack(self) -> None:
        self.mine(1)
        self.mine(2, **based_on(1, "topic-1"))
        self.refresh()
        self.assertEqual([self.buttons(number) for number in (1, 2)], [[False] * 3] * 2)

    def test_one_somebody_elses_is_stacked_on_is_not_merged(self) -> None:
        self.mine()
        self.add_pull(2, self.heads[1], None, **based_on(1, "topic-1"))
        self.refresh()
        status, answer = self.asked()
        self.assertEqual(status, 409)
        self.assertIn("#2 is stacked on it", answer["error"])
        self.assertEqual(self.merge()[0], 409)
        self.assertEqual(self.github.sent, [])

    def test_a_merge_queue_has_a_link_to_github_instead(self) -> None:
        self.mine(isMergeQueueEnabled=True)
        self.refresh()
        self.assertEqual(self.buttons(), [False] * 3)
        for page in (self.get("/")[1], self.get("/review/acme/app/1/details")[1]):
            self.assertIn("Merge on GitHub", page)
        self.assertIn("merge queue", self.merge()[1]["error"])
        self.assertEqual(self.github.sent, [])


class FormTests(MergeCase):
    def test_the_methods_allowed_with_the_one_you_last_used(self) -> None:
        self.mine()
        self.refresh()
        form = self.form()
        self.assertEqual(re.findall(r'name="method" value="(\w+)"( checked)?', form), [("MERGE", ""), ("SQUASH", " checked"), ("REBASE", "")])
        self.assertIn("Mine 1", form)
        self.github.settings |= {"squashMergeAllowed": False, "mergeCommitAllowed": False}
        self.assertEqual(re.findall(r'name="method" value="(\w+)"( checked)?', self.form()), [("REBASE", " checked")])

    def test_deleting_the_branch_is_ticked(self) -> None:
        self.mine()
        self.refresh()
        self.assertRegex(self.form(), r'name="deleteBranch" checked> Delete the branch <code>topic-1</code>')

    def test_deleting_the_branch_is_only_offered_when_it_makes_sense(self) -> None:
        self.mine()
        self.refresh()
        github = self.github
        refusals: list[tuple[str, dict[str, Any], dict[str, Any]]] = [
            ("GitHub does it", github.settings, {"deleteBranchOnMerge": True}),
            ("you can't", github.head_repository, {"viewerPermission": "READ"}),
            ("a branch protection says no", github.head_branch, {"refUpdateRule": {"allowsDeletions": False}}),
            ("a ruleset says no", github.head_branch, {"rules": {"nodes": [{"type": "DELETION"}]}}),
            ("it's the default branch", github.head_repository, {"defaultBranchRef": {"name": "topic-1"}}),
        ]
        for about, said, change in refusals:
            with self.subTest(about):
                before = dict(said)
                said |= change
                self.assertNotIn("deleteBranch", self.form())
                said |= before
        self.assertIn("deleteBranch", self.form())

    def test_a_long_lived_branch_is_never_deleted(self) -> None:
        self.mine(headRefName="develop")
        self.add_pull(2, self.heads[1], None, baseRefName="develop")
        self.refresh()
        self.assertNotIn("deleteBranch", self.form())
        self.assertEqual(self.merge()[0], 200)
        self.assertEqual([sent["operation"] for sent in self.github.sent], ["Merge"])

    def test_the_branch_of_a_fork_that_others_are_based_on_is_not_deleted(self) -> None:
        self.mine()
        self.github.head_repository["id"] = "R_2"
        self.add_pull(2, self.heads[1], None, baseRefName="topic-1")
        self.refresh()
        self.assertNotIn("deleteBranch", self.form())

    def test_it_warns_without_stopping_you(self) -> None:
        self.mine(mergeStateStatus="UNSTABLE", commits=rollup("FAILURE", actions_check("lint", 7)))
        self.refresh()
        self.assertIn("An optional check fails: lint", self.form())
        self.post("/review/acme/app/1/text", {"about": "comment", "body": "Not sent", "was": [""]})
        self.running(1)
        form = self.form()
        self.assertIn("Fix it, by claude, is still running on it", form)
        self.assertIn("You have unsent comments on it. They are kept", form)
        self.assertEqual(self.merge()[0], 200)

    def test_nothing_to_warn_about(self) -> None:
        self.mine()
        self.refresh()
        self.assertNotIn("warnings", self.form())


class MergeTests(MergeCase):
    def test_it_merges_the_commit_you_saw_and_deletes_its_branch(self) -> None:
        self.mine()
        self.mine(2)
        self.refresh()
        self.post("/review/acme/app/1/text", {"about": "comment", "body": "Not sent", "was": [""]})
        self.assertEqual(self.merge(), (200, {"problem": None}))
        self.assertEqual(self.github.sent, [
            {"operation": "Merge", "pull": "PR_1", "head": self.heads[1], "method": "SQUASH"},
            {"operation": "DeleteBranch", "repository": "R_1", "branch": "refs/heads/topic-1", "head": self.heads[1]},
        ])
        self.assertEqual((self.on_the_list(1), self.on_the_list(2)), (False, True))
        self.assertIn("Not sent", str(self.app.drafts.of("acme/app", 1)))
        self.assertIn("Merged", self.get("/review/acme/app/1/details")[1])
        self.github.nodes[1]["state"] = "OPEN"  # As a fetch that started before says.
        self.github.refresh()
        self.assertEqual((self.on_the_list(1), self.on_the_list(2)), (False, True))

    def test_the_branch_is_kept_when_asked(self) -> None:
        self.mine()
        self.refresh()
        self.assertEqual(self.merge(method="REBASE", delete_branch=False)[0], 200)
        self.assertEqual(self.github.sent, [{"operation": "Merge", "pull": "PR_1", "head": self.heads[1], "method": "REBASE"}])

    def test_new_commits_stop_it(self) -> None:
        self.mine()
        self.refresh()
        self.github.nodes[1]["headRefOid"] = "c9"
        for status, answer in (self.asked(), self.merge()):
            self.assertEqual(status, 409)
            self.assertIn("has new commits", answer["error"])
        self.assertEqual(self.github.sent, [])

    def test_one_that_is_not_ready_anymore_is_not_merged(self) -> None:
        self.mine()
        self.refresh()
        self.github.nodes[1] |= {"mergeStateStatus": "BLOCKED", "reviewDecision": "CHANGES_REQUESTED", "reviews": {"nodes": [review("alice", "CHANGES_REQUESTED")]}}
        for status, answer in (self.asked(), self.merge()):
            self.assertEqual((status, answer["error"]), (409, "It isn’t ready to be merged anymore: Changes requested by @alice. Nothing was merged."))
        self.github.nodes[1]["state"] = "CLOSED"
        self.assertIn("merged or closed", self.merge()[1]["error"])
        self.assertEqual(self.github.sent, [])

    def test_only_the_commit_you_saw_can_be_merged(self) -> None:
        self.mine()
        self.refresh()
        self.github.pushed_last = "c9"
        status, answer = self.merge()
        self.assertEqual((status, answer["error"]), (409, "GitHub refused to merge it: Head branch was modified. Review and try the merge again."))
        self.assertEqual(self.github.sent, [])
        self.assertTrue(self.on_the_list())

    def test_when_only_deleting_the_branch_fails(self) -> None:
        self.mine()
        self.refresh()
        self.github.refusal, self.github.refused = "Cannot delete this branch", "DeleteBranch"
        status, answer = self.merge()
        self.assertEqual((status, answer["problem"]), (200, "It was merged, but its branch topic-1 couldn’t be deleted: Cannot delete this branch."))
        self.assertFalse(self.on_the_list())

    def test_a_method_that_is_not_allowed(self) -> None:
        self.mine()
        self.refresh()
        self.github.settings["squashMergeAllowed"] = False
        self.assertEqual(self.merge()[0], 409)
        self.assertEqual(self.merge(method="FORCE")[0], 400)
        self.assertEqual(self.github.sent, [])

    def test_when_github_cannot_be_reached(self) -> None:
        self.mine()
        self.refresh()
        self.github.down = "gh: could not connect"
        for status, answer in (self.asked(), self.merge()):
            self.assertEqual((status, answer["error"]), (409, "GitHub can’t be reached: gh: could not connect"))

    def test_it_waits_for_github_to_say_whether_it_can_be_merged(self) -> None:
        self.mine()
        self.refresh()
        self.github.nodes[1] |= {"mergeable": "UNKNOWN", "mergeStateStatus": "UNKNOWN"}
        self.assertIn("GitHub hasn't computed", self.asked()[1]["error"])
        self.github.settles[1] = READY | {"mergeable": "MERGEABLE"}
        self.assertEqual(self.asked()[0], 200)
