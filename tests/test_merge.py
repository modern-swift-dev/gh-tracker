"""Merging your pull requests, over HTTP, on the server review_case.py runs."""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Sequence
from datetime import UTC, datetime
from functools import partial
from html import unescape
from typing import Any
from unittest import mock

from ghtracker.github.command import FetchError
from ghtracker.runs import record_run

from .review_case import ME, ReviewCase, user
from .test_triage import actions_check, asking, repository, review, rollup

READY: dict[str, Any] = {"mergeStateStatus": "CLEAN", "reviewDecision": "APPROVED"}
MERGE = "/review/acme/app/1/merge"
STACK_CHANGED = "Its stack changed since this page was made. Nothing was merged: reload the page."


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

    def left(self, **node: Any) -> None:
        """#2, on #1, which somebody merged on GitHub."""
        self.mine(1)
        self.mine(2, **based_on(1, "topic-1"), **node)
        self.refresh()
        self.notified.clear()
        self.github.nodes[1]["state"] = "MERGED"
        self.github.nodes[2]["baseRef"] = {"associatedPullRequests": {"nodes": []}}
        self.refresh()

    def buttons(self, number: int = 1) -> list[bool]:
        """Whether the list, its review page and what that page reads again have the button."""
        address = f"/review/acme/app/{number}"
        rows = [row for row in self.get("/?view=mine")[1].split("<li ") if f'data-review="{address}"' in row]
        return [has_button(page) for page in (*rows, self.get(address)[1], json.loads(self.get(f"{address}/details")[1])["header"])]

    def form(self, number: int = 1, *under: int) -> str:
        status, answer = self.asked(number, *under)
        self.assertEqual(status, 200, answer)
        return unescape(str(answer["form"]))

    def asked(self, number: int = 1, *under: int) -> tuple[int, dict[str, Any]]:
        """`under` are those it merges with, bottom first."""
        status, body = self.get(f"/review/acme/app/{number}/merge?heads={self.commits(*under, number)}")
        return status, json.loads(body)

    def merge(self, number: int = 1, *under: int, method: str = "SQUASH", delete_branches: bool = True, base: str = "main", above: Sequence[int] = ()) -> tuple[int, dict[str, Any]]:
        """`above` are those that what to confirm lists as left above, bottom first."""
        return self.post(f"/review/acme/app/{number}/merge", {"heads": self.commits(*under, number), "above": ",".join(map(str, above)), "base": base, "method": method, "deleteBranches": delete_branches})

    def commits(self, *numbers: int) -> str:
        return ",".join(self.heads[number] for number in numbers)

    def merged(self) -> list[int]:
        return [number for number, node in self.github.nodes.items() if node["state"] == "MERGED"]

    def deleted(self) -> list[str]:
        return [sent["branch"].removeprefix("refs/heads/") for sent in self.github.sent if sent["operation"] == "DeleteBranch"]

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
        return f'data-review="/review/acme/app/{number}"' in self.get("/?view=mine")[1]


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
        self.assertFalse(has_button(self.get("/?view=mine")[1]))

    def test_a_merge_queue_has_a_link_to_github_instead(self) -> None:
        self.mine(isMergeQueueEnabled=True)
        self.refresh()
        self.assertEqual(self.buttons(), [False] * 3)
        for page in (self.get("/?view=mine")[1], self.get("/review/acme/app/1/details")[1]):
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
        self.assertRegex(self.form(), r'name="deleteBranches" checked> Delete the branch <code>topic-1</code>')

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
                self.assertNotIn("deleteBranches", self.form())
                said |= before
        self.assertIn("deleteBranches", self.form())

    def test_a_long_lived_branch_is_never_deleted(self) -> None:
        self.mine(headRefName="develop")
        self.add_pull(2, self.heads[1], None, baseRefName="develop")
        self.refresh()
        self.assertNotIn("deleteBranches", self.form())
        self.assertEqual(self.merge()[0], 200)
        self.assertEqual((self.merged(), self.deleted()), ([1], []))

    def test_the_branch_of_a_fork_that_others_are_based_on_is_not_deleted(self) -> None:
        self.mine(isCrossRepository=True)
        self.github.head_repository["id"] = "R_2"
        self.add_pull(2, self.heads[1], None, baseRefName="topic-1")
        self.refresh()
        self.assertNotIn("deleteBranches", self.form())

    def test_a_branch_that_another_one_comes_from_is_not_deleted(self) -> None:
        self.mine()
        self.mine(2, headRefName="topic-1", baseRefName="release/1.0")
        self.refresh()
        form = self.form()
        self.assertNotIn("deleteBranches", form)
        self.assertIn("#2 comes from topic-1 too, which is kept", form)
        self.assertEqual(self.merge(), (200, {"problem": "It was merged, but the branch topic-1 was kept: #2 comes from it too."}))
        self.assertEqual((self.merged(), self.deleted()), ([1], []))

    def test_a_branch_that_github_deletes_though_another_one_comes_from_it(self) -> None:
        self.mine()
        self.mine(2, headRefName="topic-1", baseRefName="release/1.0")
        self.refresh()
        self.github.settings["deleteBranchOnMerge"] = True
        self.assertIn("#2 comes from topic-1 too, which GitHub can delete by itself after the merge. That would close #2.", self.form())
        self.assertEqual(self.merge(), (200, {"problem": None}))

    def test_a_branch_that_github_keeps_though_it_deletes_others_needs_no_warning(self) -> None:
        self.github.settings["deleteBranchOnMerge"] = True
        self.mine(headRefName="main", baseRefName="release/2.0")
        self.mine(2, headRefName="main", baseRefName="release/1.0")
        self.refresh()
        self.assertNotIn("warnings", self.form())
        for number in (1, 2):
            self.github.nodes[number] |= {"headRefName": "topic-1", "isCrossRepository": True}
        self.github.head_repository["viewerPermission"] = "READ"
        self.refresh()
        self.assertNotIn("warnings", self.form())

    def test_one_from_the_same_branch_that_is_closed_does_not_count(self) -> None:
        self.mine()
        self.mine(2, headRefName="topic-1", baseRefName="release/1.0", state="CLOSED")
        self.refresh()
        self.assertIn("Delete the branch <code>topic-1</code>", self.form())
        self.assertNotIn("warnings", self.form())
        self.assertEqual(self.merge(), (200, {"problem": None}))
        self.assertEqual(self.deleted(), ["topic-1"])

    def test_one_from_the_same_branch_in_another_repository_counts_too(self) -> None:
        self.mine()
        self.add_pull(2, self.heads[1], None, headRefName="topic-1", repository=repository("upstream/app"))
        self.refresh()
        self.assertNotIn("deleteBranches", self.form())
        self.assertIn("upstream/app#2 comes from topic-1 too, which is kept", self.form())

    def test_a_branch_that_would_be_kept_anyway_needs_no_warning(self) -> None:
        self.mine(headRefName="develop")
        self.mine(2, headRefName="develop", baseRefName="release/1.0")
        self.refresh()
        self.assertNotIn("warnings", self.form())
        self.assertEqual(self.merge(), (200, {"problem": None}))
        self.assertEqual(self.deleted(), [])

    def test_it_warns_without_stopping_you(self) -> None:
        self.mine(mergeStateStatus="UNSTABLE", commits=rollup("FAILURE", actions_check("lint", 7)))
        self.refresh()
        self.assertIn("Optional checks fail on it: lint", self.form())
        self.post("/review/acme/app/1/text", {"about": "comment", "body": "Not sent", "was": [""]})
        self.running(1)
        form = self.form()
        self.assertIn("Fix it, by claude, is still running on it", form)
        self.assertIn("You have unsent comments on it. They are kept", form)
        self.damage("drafts")
        self.assertIn(f"What you wrote on it is kept. Your draft on acme/app#1, in {self.database.path}, can’t be read", self.form())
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
            {"operation": "merge", "number": 1, "sha": self.heads[1], "merge_method": "squash", "merge_action": "direct_merge"},
            {"operation": "DeleteBranch", "repository": "R_1", "branch": "refs/heads/topic-1", "head": self.heads[1]},
        ])
        self.assertEqual((self.on_the_list(1), self.on_the_list(2)), (False, True))
        self.assertIn("Not sent", str(self.app.drafts.of("acme/app", 1)))
        self.assertIn("Merged", self.get("/review/acme/app/1/details")[1])
        self.github.nodes[1]["state"] = "OPEN"  # As a fetch that started before says.
        self.store.refresh()
        self.assertEqual((self.on_the_list(1), self.on_the_list(2)), (False, True))

    def test_a_branch_that_another_one_comes_from_since_is_kept(self) -> None:
        for number, is_opened_during_the_merge in ((1, False), (3, True)):
            with self.subTest(is_opened_during_the_merge=is_opened_during_the_merge):
                self.mine(number)
                self.refresh()
                self.assertIn("deleteBranches", self.form(number))
                opened = partial(self.add_pull, number + 1, self.heads[number], None, headRefName=f"topic-{number}", baseRefName="release/1.0")
                if is_opened_during_the_merge:
                    self.github.on_write = opened
                else:
                    opened()
                self.assertEqual(self.merge(number), (200, {"problem": f"It was merged, but the branch topic-{number} was kept: #{number + 1} comes from it too."}))
        self.assertEqual((self.merged(), self.deleted()), ([1, 3], []))

    def test_the_branch_is_kept_when_asked(self) -> None:
        self.mine()
        self.refresh()
        self.assertEqual(self.merge(method="REBASE", delete_branches=False)[0], 200)
        self.assertEqual((self.merged(), self.deleted(), self.github.sent[0]["merge_method"]), ([1], [], "rebase"))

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
        self.assertEqual((status, answer["error"]), (409, "GitHub refused to merge it: Pull request head branch was modified."))
        self.assertEqual(self.github.sent, [])
        self.assertTrue(self.on_the_list())

    def test_when_only_deleting_the_branch_fails(self) -> None:
        self.mine()
        self.refresh()
        self.github.refusal, self.github.refused = "Cannot delete this branch", "DeleteBranch"
        status, answer = self.merge()
        self.assertEqual((status, answer["problem"]), (200, "It was merged, but the branch topic-1 couldn’t be deleted: Cannot delete this branch."))
        self.assertFalse(self.on_the_list())

    def test_a_branch_is_looked_for_when_the_answer_to_deleting_it_is_lost(self) -> None:
        self.mine(1)
        self.mine(2)
        self.refresh()
        self.github.lost, self.github.lost_answer = {"DeleteBranch"}, "Could not run gh: timed out after 120 seconds"
        self.assertEqual(self.merge(), (200, {"problem": None}))
        self.github.arrives = False
        self.assertEqual(self.merge(2), (200, {"problem": "It was merged, but the branch topic-2 may still be there: GitHub didn’t answer when it was to be deleted."}))
        self.assertEqual(self.deleted(), ["topic-1"])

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

    def test_it_waits_for_the_result_and_never_says_it_is_done_before(self) -> None:
        self.mine()
        self.refresh()
        self.github.reads_before_merged = 3
        self.assertEqual(self.merge()[0], 200)
        self.assertEqual(self.merged(), [1])
        self.mine(2)
        self.refresh()
        self.github.reads_before_merged = 10**9
        status, answer = self.merge(2)
        self.assertEqual(status, 409)
        self.assertEqual(answer["error"], "GitHub didn’t say whether it merged it, and may still be merging. Look there before you try again.")
        self.assertTrue(self.on_the_list(2))
        self.assertEqual(self.deleted(), ["topic-1"])
        self.github.reads_before_merged = 3
        self.assertEqual(self.merge(2), (200, {"problem": None}))  # It waits for the same merge.
        self.assertEqual([sent["number"] for sent in self.github.sent if sent["operation"] == "merge"], [1, 2])

    def test_an_answer_that_is_lost_is_no_refusal(self) -> None:
        for number, lost in enumerate(("Could not run gh: timed out after 120 seconds", "gh: Bad Gateway (HTTP 502)"), 1):
            self.mine(number)
            self.refresh()
            self.github.lost_answer = lost
            status, answer = self.merge(number)
            self.assertEqual((status, answer["error"]), (409, "GitHub didn’t say whether it merged it, and may still be merging. Look there before you try again."))
            self.assertEqual(self.deleted(), [])

    def test_it_is_only_merged_into_the_branch_you_saw(self) -> None:
        self.mine()
        self.refresh()
        self.assertIn('data-base="main"', self.form())
        self.github.nodes[1]["baseRefName"] = "release"
        status, answer = self.merge()
        self.assertEqual((status, answer["error"]), (409, "It would now be merged into release, not main. Nothing was merged: reload the page."))
        self.assertEqual(self.github.sent, [])

    def test_one_that_cannot_be_read_again_is_not_merged(self) -> None:
        self.mine()
        self.refresh()
        self.github.hidden = "Resource protected by organization SAML enforcement"
        for status, answer in (self.asked(), self.merge()):
            self.assertEqual((status, answer["error"]), (409, "GitHub can’t be reached: Resource protected by organization SAML enforcement"))
        self.assertEqual(self.github.sent, [])

    def test_a_request_without_commits_is_malformed(self) -> None:
        self.mine()
        self.refresh()
        self.assertEqual(self.post(MERGE, {"heads": "c9", "above": "", "base": "main", "method": "SQUASH", "deleteBranches": True})[0], 400)


class StackTests(MergeCase):
    def stack(self, count: int = 3, **node: Any) -> None:
        """Yours, each based on the previous one, all ready."""
        self.mine(1, **node)
        for number in range(2, count + 1):
            self.mine(number, **based_on(number - 1, f"topic-{number - 1}"))
        self.refresh()

    def operations(self) -> list[str]:
        return [sent["operation"] for sent in self.github.sent]

    def button(self, number: int) -> str:
        """Its text on the list; empty when there is none."""
        row = next(row for row in self.get("/?view=mine")[1].split("<li ") if f'data-review="/review/acme/app/{number}"' in row)
        found = re.search(r'<button [^>]*merge-button[^>]*>([^<]*)<', row)
        return found[1] if found else ""

    def test_each_has_a_button_that_merges_everything_under_it(self) -> None:
        self.stack()
        self.assertEqual([self.button(number) for number in (1, 2, 3)], ["Merge…", "Merge 2 PRs…", "Merge 3 PRs…"])
        self.assertIn("Merge 3 PRs…", self.get("/review/acme/app/3")[1])

    def test_there_is_no_button_over_one_that_is_not_ready(self) -> None:
        self.stack()
        self.github.nodes[2] |= {"mergeStateStatus": "BLOCKED", "reviewDecision": "REVIEW_REQUIRED"}
        self.refresh()
        self.assertEqual([self.button(number) for number in (1, 2, 3)], ["Merge…", "", ""])

    def test_there_is_no_button_over_one_that_is_missing_or_not_yours(self) -> None:
        self.mine(2, **based_on(1, "topic-1"))
        self.refresh()
        self.assertEqual(self.button(2), "")
        self.add_pull(1, self.heads[2], "review-requested:@me", headRefName="topic-1", **READY)
        self.refresh()
        self.assertEqual(self.button(2), "")

    def test_github_does_not_stack_those_of_forks(self) -> None:
        self.stack(2)
        self.github.nodes[2]["isCrossRepository"] = True
        self.refresh()
        self.assertEqual([self.button(number) for number in (1, 2)], ["Merge…", ""])
        self.assertIn("#2 is not merged, and will still be based on topic-1, which is kept", self.form(1))
        self.assertEqual(self.merge(1), (200, {"problem": None}))
        self.assertEqual((self.operations(), self.merged()), (["merge"], [1]))

    def test_a_merge_queue_has_a_link_to_github_for_the_whole_stack(self) -> None:
        self.stack(2, isMergeQueueEnabled=True)
        self.assertEqual(self.get("/?view=mine")[1].count("Merge on GitHub ↗"), 2)
        self.assertEqual([self.button(number) for number in (1, 2)], ["", ""])

    def test_a_whole_stack_is_merged_in_one_operation(self) -> None:
        self.stack()
        form = self.form(3, 1, 2)
        self.assertEqual(re.findall(r"<li><span>#(\d)</span> ([^<]*)</li>", form), [("1", "Mine 1"), ("2", "Mine 2"), ("3", "Mine 3")])
        self.assertIn("Merge 3 pull requests into <code>main</code>", form)
        self.assertIn("Delete the branches <code>topic-1</code>, <code>topic-2</code>, <code>topic-3</code>", form)
        self.assertNotIn("Left above", form)
        self.assertEqual(self.merge(3, 1, 2), (200, {"problem": None}))
        self.assertEqual(self.github.sent[:2], [
            {"operation": "stacks", "pull_requests": [1, 2, 3]},
            {"operation": "merge", "number": 3, "sha": self.heads[3], "merge_method": "squash", "merge_action": "direct_merge"},
        ])
        self.assertEqual((self.merged(), self.deleted()), ([1, 2, 3], ["topic-1", "topic-2", "topic-3"]))
        self.assertFalse(any(self.on_the_list(number) for number in (1, 2, 3)))

    def test_what_is_left_above_is_rebased(self) -> None:
        self.stack(4)
        self.assertIn("Left above: #3 Mine 3, #4 Mine 4. GitHub rebases them, which rewrites their branches there: your local copies will be out of date", self.form(2, 1))
        self.github.reads_before_rebased = 2
        self.assertEqual(self.merge(2, 1, above=(3, 4)), (200, {"problem": None}))
        self.assertEqual(self.github.sent[0], {"operation": "stacks", "pull_requests": [1, 2, 3, 4]})
        self.assertEqual((self.merged(), self.deleted()), ([1, 2], ["topic-1", "topic-2"]))
        self.assertEqual(self.button(3), "Merge…")

    def test_the_bottom_one_alone(self) -> None:
        self.stack(2)
        self.assertIn("Left above: #2 Mine 2. GitHub rebases it, which rewrites its branch there: your local copy will be out of date", self.form(1))
        self.assertEqual(self.merge(1, above=(2,)), (200, {"problem": None}))
        self.assertEqual((self.operations(), self.merged()), (["stacks", "merge", "DeleteBranch"], [1]))
        # GitHub still knows the other one as a stack.
        self.heads[2] = str(self.github.nodes[2]["headRefOid"])
        self.assertEqual(self.merge(2), (200, {"problem": None}))
        self.assertEqual(self.operations()[3:], ["merge", "DeleteBranch"])

    def test_a_branch_that_is_still_needed_is_kept(self) -> None:
        self.stack(2)
        self.github.reads_before_rebased = 10**9
        status, answer = self.merge(1, above=(2,))
        self.assertEqual((status, answer["problem"]), (200, "It was merged, but the branch topic-1 was kept: #2 is based on it."))
        self.assertEqual(self.deleted(), [])

    def test_only_the_branch_of_the_stack_you_picked_is_merged(self) -> None:
        self.mine(1)
        self.mine(2, **based_on(1, "topic-1"))
        self.mine(3, **based_on(1, "topic-1"))
        self.refresh()
        form = self.form(3, 1)
        self.assertIn("#2 is not merged, and will still be based on topic-1, which is kept", form)
        self.assertIn("Delete the branch <code>topic-3</code>", form)
        self.assertEqual(self.merge(3, 1), (200, {"problem": None}))
        self.assertEqual(self.github.sent[0], {"operation": "stacks", "pull_requests": [1, 3]})
        self.assertEqual((self.merged(), self.deleted()), ([1, 3], ["topic-3"]))
        self.assertTrue(self.on_the_list(2))

    def test_the_branches_of_a_stack_that_others_come_from_are_kept(self) -> None:
        self.stack(2)
        self.add_pull(3, self.heads[1], None, headRefName="topic-1", baseRefName="release/1.0")
        form = self.form(2, 1)
        self.assertIn("Delete the branch <code>topic-2</code>", form)
        self.assertIn("#3 comes from topic-1 too, which is kept", form)
        self.assertEqual(self.merge(2, 1), (200, {"problem": "They were merged, but the branch topic-1 was kept: #3 comes from it too."}))
        self.assertEqual((self.merged(), self.deleted()), ([1, 2], ["topic-2"]))

    def test_one_that_stays_based_on_a_merged_branch_is_not_news(self) -> None:
        self.mine(1)
        self.mine(2, **based_on(1, "topic-1"))
        self.mine(3, **based_on(1, "topic-1"))
        self.refresh()
        self.notified.clear()
        self.merge(3, 1)
        self.store.refresh()
        self.assertEqual(self.notified, [])

    def test_a_branch_that_github_deletes_is_not_said_to_be_kept(self) -> None:
        self.mine()
        self.add_pull(2, self.heads[1], None, **based_on(1, "topic-1"))
        self.refresh()
        self.github.settings["deleteBranchOnMerge"] = True
        self.assertIn("#2 is not merged, and is based on topic-1, which GitHub deletes by itself after the merge. GitHub then moves it to the branch merged into.", self.form())

    def test_somebody_elses_on_top_is_left_alone(self) -> None:
        self.mine()
        self.add_pull(2, self.heads[1], None, **based_on(1, "topic-1"))
        self.refresh()
        self.assertIn("#2 is not merged, and will still be based on topic-1, which is kept", self.form())
        self.assertEqual(self.merge(), (200, {"problem": None}))
        self.assertEqual((self.operations(), self.merged()), (["merge"], [1]))

    def test_a_stack_that_is_already_registered_is_used_as_it_is(self) -> None:
        self.stack()
        self.github.stacks[7] = [1, 2, 3]
        self.assertIn("Left above: #3", self.form(2, 1))
        self.assertEqual(self.merge(2, 1, above=(3,))[0], 200)
        self.assertEqual((self.operations()[0], self.merged()), ("merge", [1, 2]))

    def test_one_that_is_not_in_the_registered_stack_yet_is_added(self) -> None:
        self.stack()
        self.github.stacks[7] = [1, 2]
        self.assertEqual(self.merge(3, 1, 2)[0], 200)
        self.assertEqual(self.github.sent[0], {"operation": "stacks/7/add", "pull_requests": [3]})
        self.assertEqual(self.merged(), [1, 2, 3])

    def test_those_above_the_registered_stack_are_added_too(self) -> None:
        self.stack()
        self.github.stacks[7] = [1, 2]
        self.assertIn("Left above: #2 Mine 2, #3 Mine 3. GitHub rebases them", self.form(1))
        self.assertEqual(self.merge(1, above=(2, 3))[0], 200)
        self.assertEqual(self.github.sent[0], {"operation": "stacks/7/add", "pull_requests": [3]})

    def test_one_put_on_top_since_you_were_asked_stops_it(self) -> None:
        self.mine(1)
        self.refresh()
        self.assertIn('data-above=""', self.form(1))
        self.mine(2, **based_on(1, "topic-1"))
        self.refresh()
        self.assertEqual(self.merge(1), (409, {"error": STACK_CHANGED}))
        self.assertEqual((self.github.sent, self.github.stacks), ([], {}))
        self.assertIn('data-above="2"', self.form(1))
        self.assertEqual(self.merge(1, above=(2,))[0], 200)

    def test_one_on_top_that_left_since_you_were_asked_stops_it(self) -> None:
        self.stack()
        self.assertIn('data-above="2,3"', self.form(1))
        self.github.nodes[3]["state"] = "CLOSED"
        self.assertEqual(self.merge(1, above=(2, 3)), (409, {"error": STACK_CHANGED}))
        self.assertEqual((self.github.sent, self.github.stacks), ([], {}))

    def test_one_on_top_that_was_closed_or_moved_since_the_last_fetch_does_not_count(self) -> None:
        for number, change in ((1, {"state": "CLOSED"}), (4, {"baseRefName": "main", "baseRef": None})):
            with self.subTest(change):
                self.github.sent.clear()
                self.mine(number)
                self.mine(number + 1, **based_on(number, f"topic-{number}"))
                self.mine(number + 2, **based_on(number + 1, f"topic-{number + 1}"))
                self.refresh()
                self.github.nodes[number + 1] |= change
                self.assertNotIn("Left above", self.form(number))
                self.assertEqual(self.merge(number), (200, {"problem": None}))
                self.assertEqual(self.operations(), ["merge", "DeleteBranch"])

    def test_the_next_one_on_top_is_read_again_too(self) -> None:
        self.mine(1)
        for number in (2, 3, 4):
            self.mine(number, **based_on(1, "topic-1"))
        self.refresh()
        self.github.nodes[2]["state"] = self.github.nodes[3]["state"] = "CLOSED"
        self.assertIn("Left above: #4 Mine 4", self.form(1))
        self.assertEqual(self.merge(1, above=(4,)), (200, {"problem": None}))
        self.assertEqual(self.github.sent[0], {"operation": "stacks", "pull_requests": [1, 4]})

    def test_a_registered_stack_with_others_is_not_merged(self) -> None:
        self.mine(1)
        self.mine(2, **based_on(1, "topic-1"))
        self.mine(3, **based_on(1, "topic-1"))
        self.refresh()
        self.github.stacks[7] = [1, 2]
        self.assertEqual(self.merge(3, 1)[1]["error"], "GitHub has another stack with them: #1 and #2. Merge it there.")
        self.assertEqual(self.github.sent, [])

    def test_new_commits_or_one_not_ready_anymore_stop_it_all(self) -> None:
        self.stack()
        self.github.nodes[1]["headRefOid"] = "c9"
        for status, answer in (self.asked(3, 1, 2), self.merge(3, 1, 2)):
            self.assertEqual((status, answer["error"]), (409, "#1 has new commits since this page was made. Nothing was merged: reload the page to see them."))
        self.github.nodes[1]["headRefOid"] = self.heads[1]
        self.refresh()
        self.github.nodes[2] |= {"isDraft": True, "mergeStateStatus": "DRAFT"}
        self.assertIn("#2 isn’t ready to be merged anymore: ", self.merge(3, 1, 2)[1]["error"])
        self.assertEqual(self.github.sent, [])

    def test_a_refusal_removes_the_stack_it_registered(self) -> None:
        self.stack()
        self.github.reads_before_merged, self.github.failed_merge = 1, "Pull request cannot be merged because it has a merge conflict."
        status, answer = self.merge(3, 1, 2)
        self.assertEqual((status, answer["error"]), (409, "GitHub refused to merge them: Pull request cannot be merged because it has a merge conflict."))
        self.assertEqual((self.operations(), self.github.stacks, self.merged()), (["stacks", "merge", "stacks/900/unstack"], {}, []))
        self.assertTrue(self.on_the_list(3))

    def test_a_lost_answer_keeps_the_stack(self) -> None:
        self.stack()
        self.github.lost_answer = "Could not run gh: timed out after 120 seconds"
        self.assertEqual(self.merge(3, 1, 2)[0], 409)
        self.assertEqual(self.operations(), ["stacks", "merge"])

    def test_a_stack_is_looked_for_when_the_answer_to_registering_it_is_lost(self) -> None:
        self.stack()
        self.github.lost, self.github.lost_answer, self.github.arrives = {"stacks"}, "Could not run gh: timed out after 120 seconds", False
        self.assertEqual(self.merge(3, 1, 2), (409, {"error": "GitHub didn’t say whether it stacked them. Nothing was merged: try again."}))
        self.assertEqual(self.merged(), [])
        self.github.arrives = True
        self.github.failed_merge = "It has a merge conflict."
        self.assertEqual(self.merge(3, 1, 2)[1]["error"], "GitHub refused to merge them: It has a merge conflict.")
        self.assertEqual(self.github.stacks, {})
        self.github.failed_merge = None
        self.assertEqual(self.merge(3, 1, 2), (200, {"problem": None}))

    def test_a_registered_stack_is_looked_at_when_the_answer_to_adding_to_it_is_lost(self) -> None:
        self.stack()
        self.github.stacks[7] = [1, 2]
        self.github.lost, self.github.lost_answer = {"add"}, "gh: Bad Gateway (HTTP 502)"
        self.assertEqual(self.merge(3, 1, 2), (200, {"problem": None}))
        self.assertEqual(self.merged(), [1, 2, 3])

    def test_a_stack_is_looked_for_when_the_answer_to_removing_it_is_lost(self) -> None:
        self.stack()
        self.github.lost, self.github.lost_answer = {"unstack"}, "gh: Bad Gateway (HTTP 502)"
        self.github.failed_merge = "It has a merge conflict."
        self.assertEqual(self.merge(3, 1, 2)[1]["error"], "GitHub refused to merge them: It has a merge conflict.")
        self.github.arrives = False
        self.assertEqual(self.merge(3, 1, 2)[1]["error"], "GitHub refused to merge them: It has a merge conflict. GitHub didn’t say whether it removed the stack made for it.")

    def test_a_refusal_keeps_a_stack_that_was_there(self) -> None:
        self.stack()
        self.github.stacks[7] = [1, 2, 3]
        self.github.failed_merge = "Changes must be made through the merge queue"
        self.assertEqual(self.merge(3, 1, 2)[0], 409)
        self.assertEqual(self.github.stacks, {7: [1, 2, 3]})

    def test_a_stack_that_github_refuses(self) -> None:
        self.stack()
        self.github.refused_stack = "Pull requests must form a stack"
        self.assertEqual(self.merge(3, 1, 2)[1]["error"], "GitHub refused to stack them: Pull requests must form a stack. Nothing was merged.")
        self.assertEqual(self.merged(), [])

    def test_warnings_say_which_one_they_are_about(self) -> None:
        self.stack(2)
        self.post("/review/acme/app/1/text", {"about": "comment", "body": "Not sent", "was": [""]})
        self.running(2)
        form = self.form(2, 1)
        self.assertIn("You have unsent comments on #1. They are kept", form)
        self.assertIn("Fix it, by claude, is still running on #2", form)

    def test_what_it_changes_is_not_news(self) -> None:
        self.stack(2)
        self.notified.clear()
        self.assertEqual(self.merge(1, above=(2,))[0], 200)
        self.store.refresh()
        self.assertEqual(self.notified, [])
        self.assertIn('id="lane-ready"', self.get("/?view=mine")[1])

    def assert_not_news(self, says_at_once: bool) -> None:
        """GitHub was still working out whether #2 can be merged, as after merging another one."""
        self.stack(2)
        self.github.nodes[2] |= {"mergeable": "UNKNOWN", "mergeStateStatus": "UNKNOWN"}
        self.store.refresh()
        self.notified.clear()
        known = READY | {"mergeable": "MERGEABLE"}
        self.github.on_write = lambda: self.github.nodes[2].update(known if says_at_once and 1 in self.merged() else {})
        self.assertEqual(self.merge(1, above=(2,))[0], 200)
        self.github.nodes[2] |= known
        self.store.refresh()
        self.assertEqual(self.notified, [])
        self.assertIn('id="lane-ready"', self.get("/?view=mine")[1])

    def test_what_github_was_still_working_out_and_says_at_once_is_not_news(self) -> None:
        self.assert_not_news(says_at_once=True)

    def test_what_github_was_still_working_out_and_says_later_is_not_news(self) -> None:
        self.assert_not_news(says_at_once=False)


class LeftBehindTests(MergeCase):
    """One that is still based on the branch of a merged one."""

    MOVE = "/review/acme/app/2/base"

    def move(self, old: str = "topic-1", new: str = "main") -> tuple[int, dict[str, Any]]:
        return self.post(self.MOVE, {"from": old, "to": new})

    def has_move_button(self) -> list[bool]:
        """On the list, on its review page, and in what that page reads again."""
        pages = (self.get("/?view=mine")[1], self.get("/review/acme/app/2")[1], json.loads(self.get("/review/acme/app/2/details")[1])["header"])
        return ['data-from="topic-1" data-to="main"' in page for page in pages]

    def test_it_needs_you_and_cannot_be_merged(self) -> None:
        self.left()
        page = self.get("/?view=mine")[1]
        self.assertIn('id="lane-rebase"', page)
        self.assertIn("Based on the branch of #1, which was merged", page)
        self.assertFalse(has_button(page))
        self.assertEqual(self.buttons(2), [False] * 3)
        self.assertIn("Based on the branch of #1, which was merged", self.merge(2, base="topic-1")[1]["error"])
        self.assertEqual([notification.body for notification in self.notified], ["Needs rebase\nacme/app#2"])

    def test_it_is_moved_to_the_branch_the_other_went_into(self) -> None:
        self.left()
        self.assertEqual(self.has_move_button(), [True] * 3)
        self.assertEqual(self.move(), (200, {}))
        self.assertEqual(self.github.sent, [{"operation": "move", "number": 2, "base": "main"}])
        self.assertEqual((self.has_move_button(), self.buttons(2)), ([False] * 3, [True] * 3))
        self.notified.clear()
        self.store.refresh()
        self.assertEqual(self.notified, [])  # You did it.

    def test_it_is_not_moved_when_it_changed_since(self) -> None:
        self.left()
        self.assertEqual(self.move(new="release")[0], 409)
        self.github.nodes[2] |= {"baseRefName": "main", "baseRef": None}
        status, answer = self.move()
        self.assertEqual((status, answer["error"]), (409, "Its base branch changed since this page was made. Nothing was done: reload the page."))
        self.assertEqual(self.github.sent, [])

    def test_a_refusal_gives_githubs_reason(self) -> None:
        self.left()
        self.github.refusal = "There are no new commits between base branch 'main' and head branch 'topic-2'"
        status, answer = self.move()
        self.assertEqual((status, answer["error"]), (409, f"GitHub refused to change its base branch: {self.github.refusal}."))

    def test_it_can_be_moved_again_when_that_branch_was_merged_too(self) -> None:
        self.mine(3, headRefName="topic-0")
        self.mine(1, **based_on(3, "topic-0"))
        self.mine(2, **based_on(1, "topic-1"))
        for number in (1, 3):
            self.github.nodes[number]["state"] = "MERGED"
        self.github.nodes[2]["baseRef"] = {"associatedPullRequests": {"nodes": []}}
        self.refresh()
        self.assertEqual(self.move(new="topic-0")[0], 200)
        self.assertIn('data-from="topic-0" data-to="main"', self.get("/?view=mine")[1])
        self.assertEqual(self.move("topic-0")[0], 200)
        self.assertEqual(self.buttons(2), [True] * 3)

    def test_a_branch_still_in_use_is_not_left_behind(self) -> None:
        """A feature branch can be merged once, and go on."""
        self.github.pushed_since = "f" * 40
        self.left()
        self.assertEqual((self.has_move_button(), self.buttons(2)), ([False] * 3, [True] * 3))

    def test_a_long_lived_branch_is_not_left_behind(self) -> None:
        self.mine(1, headRefName="develop")
        self.mine(2, baseRefName="develop", baseRef={"associatedPullRequests": {"nodes": []}})
        self.github.nodes[1]["state"] = "MERGED"
        self.refresh()
        self.assertEqual(self.buttons(2), [True] * 3)

    def test_somebody_elses_has_no_button(self) -> None:
        self.mine(1)
        self.github.nodes[1]["state"] = "MERGED"
        self.add_pull(2, self.heads[1], "review-requested:@me", baseRefName="topic-1", baseRef={"associatedPullRequests": {"nodes": []}}, reviewRequests=asking({"login": ME}))
        self.refresh()
        self.assertEqual(self.has_move_button(), [False] * 3)
        self.assertEqual(self.move()[0], 409)

    def test_one_you_left_behind_by_merging_is_silent(self) -> None:
        self.mine(1)
        self.mine(2, **based_on(1, "topic-1"))
        self.mine(3, **based_on(1, "topic-1"))
        self.refresh()
        self.notified.clear()
        self.assertEqual(self.merge(3, 1)[0], 200)
        self.store.refresh()
        self.assertEqual((self.has_move_button()[0], self.notified), (True, []))

    def test_one_that_github_does_not_say_enough_about_stays_as_it_was(self) -> None:
        """It would be offered to be merged otherwise, into the merged branch."""
        self.left()
        self.mine(5)
        for says_others in (True, False):
            with self.subTest(says_others=says_others):
                self.notified.clear()
                self.github.unsaid_bases, self.github.says_other_bases = "Something went wrong", says_others
                self.store.refresh()
                self.assertIn("Something went wrong", self.store.last_error or "")
                self.assertEqual((self.has_move_button(), self.buttons(2)), ([True] * 3, [False] * 3))
                self.assertTrue(self.on_the_list(5))
                self.assertNotIn("acme/app#2", "".join(notification.body for notification in self.notified))
                self.assertEqual(self.merge(2, base="topic-1")[0], 409)
        self.assertEqual(self.github.sent, [])

    def test_one_whose_other_branch_was_deleted_has_no_button(self) -> None:
        self.mine(1, headRefName="topic-1", baseRefName="topic-0")
        self.mine(2, **based_on(1, "topic-1"))
        self.github.nodes[1]["state"] = "MERGED"
        self.github.nodes[2]["baseRef"] = {"associatedPullRequests": {"nodes": []}}
        self.github.deleted_branches.add("topic-0")
        self.refresh()
        page = self.get("/?view=mine")[1]
        self.assertNotIn('data-from="topic-1"', page)
        self.assertIn("Based on the branch of #1, which was merged into topic-0, deleted since: choose another base branch on GitHub", page)
        self.assertEqual(self.buttons(2), [False] * 3)
        self.assertEqual(self.move(new="topic-0")[0], 409)
        self.assertEqual(self.github.sent, [])

    def test_a_lost_answer_is_not_a_refusal(self) -> None:
        self.left()
        self.github.lost_answer = "Could not run gh: timed out"
        self.assertEqual(self.move(), (200, {}))  # It was moved all the same.
        self.assertEqual(self.buttons(2), [True] * 3)

    def test_a_question_that_never_arrived_is_not_a_refusal(self) -> None:
        self.left()
        with mock.patch.object(self.github, "_moved", side_effect=FetchError("gh: Bad Gateway (HTTP 502)")):
            status, answer = self.move()
        self.assertEqual((status, answer["error"]), (409, "GitHub didn’t say whether it changed its base branch. Look there before you try again."))

    def test_one_merged_or_closed_since_is_said_so(self) -> None:
        self.left()
        self.github.nodes[2]["state"] = "CLOSED"
        self.assertEqual(self.move()[1]["error"], "It was merged or closed since this page was made. Nothing was done: reload the page.")

    def test_moving_it_is_silent_when_github_takes_long_to_say_if_it_can_be_merged(self) -> None:
        self.left()
        self.notified.clear()
        self.github.nodes[2] |= {"mergeable": "UNKNOWN", "mergeStateStatus": "UNKNOWN"}
        self.assertEqual(self.move(), (200, {}))
        self.github.nodes[2] |= READY | {"mergeable": "MERGEABLE"}
        self.store.refresh()
        self.assertEqual((self.buttons(2), self.notified), ([True] * 3, []))

    def test_moving_it_is_silent_when_github_was_still_working_out_if_it_can_be_merged(self) -> None:
        self.left()
        self.github.nodes[2] |= {"mergeable": "UNKNOWN", "mergeStateStatus": "UNKNOWN"}
        self.store.refresh()
        self.notified.clear()
        self.github.on_write = lambda: self.github.nodes[2].update(READY | {"mergeable": "MERGEABLE"})
        self.assertEqual(self.move(), (200, {}))
        self.store.refresh()
        self.assertEqual((self.buttons(2), self.notified), ([True] * 3, []))
