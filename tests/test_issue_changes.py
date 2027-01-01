"""What a fetch reads of your issues once they are saved, over HTTP, on the server review_case.py runs: those that changed, or
all of them."""

from __future__ import annotations

import json
import re
import threading
import time
import unittest
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from unittest import mock

from ghtracker.github.command import FetchError

from .review_case import SAML
from .test_issues import IssueCase
from .test_server import wait_for
from .test_triage import blocked_by, linked, part_of, split_into

_MINUTE = 60
_DAY = 24 * 60 * _MINUTE


class ChangeCase(IssueCase):
    """The list is fetched again by itself once it is 15 minutes old. Only this case moves the computer's clock."""

    def setUp(self) -> None:
        super().setUp()
        self.clock = time.time()
        for module in ("store", "issues", "saved_issues"):
            clock = self.enterContext(mock.patch(f"ghtracker.github.{module}.time", wraps=time))
            clock.time.side_effect = lambda: self.clock
        self.config = replace(self.config, cache_ttl_seconds=15 * _MINUTE)
        self.start_over()

    def fetch_later(self, seconds: float = 20 * _MINUTE, refused: str = "") -> None:
        """As a page left open asks for it, that long after. Then `github` says what this one read, and the page what was
        `refused`."""
        self.forget_reads()
        self.clock += seconds
        self.assertTrue(json.loads(self.get("/status")[1])["refreshing"])
        wait_for("fetch")
        wait_for("saved-issues")
        if refused:
            self.assertIn(refused, self.banner())
        else:
            self.assertEqual(self.banner(), "")

    def press_refresh(self) -> None:
        self.forget_reads()
        self.assertEqual(self.post("/refresh", {}), (200, {}))

    def forget_reads(self) -> None:
        for reads in (self.github.issue_reads, self.github.change_reads, self.github.pull_reads, self.github.reads_by_id):
            reads.clear()

    def read_whole(self) -> list[str]:
        """The repositories the last fetch read every open issue of."""
        return sorted({repo for repo, _ in self.github.issue_reads})

    def sections(self) -> dict[str, list[str]]:
        """The issues of each, by name."""
        page = self.get("/?view=issues")[1]
        return {
            part.split("<h2>")[1].split("</h2>")[0]: sorted(re.findall(r'<li class="issue"[^>]*data-ref="([^"]+)"', part))
            for part in page.split('<details class="lane"')[1:]
        }

    def row(self, ref: str) -> str:
        (row,) = (row.split("</li>")[0] for row in self.get("/?view=issues")[1].split('<li class="issue"')[1:] if f'data-ref="{ref}"' in row)
        return row

    def progress(self) -> list[str]:
        """Of each group of sub-issues, what its header says."""
        return re.findall(r"\d+ of \d+ done", self.get("/?view=issues")[1])


class ChangedIssueTests(ChangeCase):
    def setUp(self) -> None:
        super().setUp()
        for number in range(1, 6):
            self.add_issue(number, "needs-info", updated=f"2026-12-02T1{number}:00:00Z")
        self.add_issue(6, "needs-info", repo="acme/lib")
        self.fetch_later()
        self.assertEqual(self.read_whole(), ["acme/app", "acme/lib"])

    def test_when_nothing_changed_none_is_read(self) -> None:
        self.fetch_later()
        self.assertEqual((self.github.issue_reads, self.github.change_reads, self.github.reads_by_id), ([], [], []))
        self.assertEqual(len(self.cached()), 6)

    def test_only_the_one_that_changed_is_read(self) -> None:
        self.github.change_issue("acme/app", 2, title="Renamed")
        self.fetch_later()
        self.assertEqual((self.github.issue_reads, self.github.change_reads, self.github.reads_by_id), ([], ["acme/app"], [2, 5]))  # #5 changed last before that.
        self.assertIn(">Renamed</a>", self.row("acme/app#2"))
        self.assertEqual(len(self.cached()), 6)

    def test_one_that_was_opened_closed_or_reopened_shows_as_it_is(self) -> None:
        self.github.open_issue("acme/app", "New", "")
        self.github.close_issue("acme/app", 3)
        self.fetch_later()
        self.assertEqual(self.sections(), {"To triage": ["acme/app#6"], "Waiting on others": ["acme/app#1", "acme/app#2", "acme/app#4", "acme/app#5", "acme/lib#6"]})
        self.github.reopen_issue("acme/app", 3)
        self.fetch_later()
        self.assertIn("acme/app#3", self.sections()["Waiting on others"])
        self.assertEqual(self.read_whole(), [])


class RelatedIssueTests(ChangeCase):
    """GitHub doesn't always say of an issue that it changed when what it says of a related one did."""

    def test_when_a_blocker_closes_what_it_blocked_is_not_blocked_anymore(self) -> None:
        self.add_issue(1, updated="2026-12-03T10:00:00Z")
        self.add_issue(2, "ready-for-agent", **blocked_by(linked(1)))
        self.add_issue(3, "ready-for-agent", repo="acme/lib", **blocked_by(linked(1)))
        self.add_issue(4, "ready-for-agent", repo="acme/lib")
        self.fetch_later()
        self.assertEqual(self.sections()["Blocked"], ["acme/app#2", "acme/lib#3"])
        self.github.close_issue("acme/app", 1)
        self.fetch_later()
        self.assertEqual(self.sections(), {"Ready for agents": ["acme/app#2", "acme/lib#3", "acme/lib#4"]})
        self.assertEqual((self.read_whole(), self.github.change_reads, sorted(self.github.reads_by_id)), ([], ["acme/app"], [1, 2, 3]))

    def test_one_with_more_blockers_than_are_read(self) -> None:
        self.add_issue(1, updated="2026-12-03T10:00:00Z")
        self.add_issue(2, "ready-for-agent", **blocked_by(*(linked(number, "CLOSED") for number in range(11, 16)), linked(1)))
        self.fetch_later()
        self.assertEqual(self.sections()["Blocked"], ["acme/app#2"])
        self.github.close_issue("acme/app", 1)
        self.fetch_later()
        self.assertEqual(self.sections(), {"Ready for agents": ["acme/app#2"]})

    def test_one_that_is_blocked_or_not_anymore_though_only_the_blocker_changed(self) -> None:
        self.add_issue(1, "needs-info", updated="2026-12-03T10:00:00Z")
        blocked = self.add_issue(2, "ready-for-agent", repo="acme/lib")
        self.fetch_later()
        self.assertEqual(self.sections()["Ready for agents"], ["acme/lib#2"])
        blocked |= blocked_by(linked(1))
        self.github.change_issue("acme/app", 1)
        self.fetch_later()
        self.assertEqual(self.sections()["Blocked"], ["acme/lib#2"])
        blocked |= blocked_by()
        self.github.change_issue("acme/app", 1)
        self.fetch_later()
        self.assertEqual(self.sections()["Ready for agents"], ["acme/lib#2"])

    def test_a_blocker_that_closed_here(self) -> None:
        """Its saved copy is gone by then."""
        self.add_issue(1, "needs-info")
        self.add_issue_page(1)
        self.add_issue(2, "ready-for-agent", repo="acme/lib", **blocked_by(linked(1)))
        self.fetch_later()
        self.assertEqual(self.post("/issue/acme/app/1/close", {"reason": "completed", "body": "", "was": [""], "title": ""})[0], 200)
        self.assertEqual(self.sections(), {"Blocked": ["acme/lib#2"]})
        self.fetch_later()
        self.assertEqual(self.sections(), {"Ready for agents": ["acme/lib#2"]})

    def test_when_a_sub_issue_closes_the_progress_of_its_parent_follows(self) -> None:
        self.add_issue(1, "needs-info", repo="acme/plans", **split_into(3))
        for number, repo in ((2, "acme/app"), (3, "acme/app"), (4, "acme/lib")):
            self.add_issue(number, "ready-for-agent", repo=repo, updated=f"2026-12-0{number}T10:00:00Z", **part_of(1, total=3, repo="acme/plans"))
        self.fetch_later()
        self.assertEqual(self.progress(), ["0 of 3 done"])
        self.github.close_issue("acme/app", 2)
        self.fetch_later()
        self.assertEqual(self.progress(), ["1 of 3 done"])
        self.github.close_issue("acme/app", 3)
        self.github.close_issue("acme/lib", 4)
        self.fetch_later()
        self.assertIn("All sub-issues closed", self.row("acme/plans#1"))
        self.assertEqual(self.read_whole(), [])

    def test_the_progress_shown_when_the_parent_itself_is_not(self) -> None:
        """It is closed, or not in a repository of yours."""
        for number in (2, 3):
            self.add_issue(number, "ready-for-agent", repo=f"acme/r{number}", **part_of(1, total=2, repo="other/plans"))
        self.fetch_later()
        self.github.close_issue("acme/r2", 2)
        self.fetch_later()
        self.assertEqual(self.progress(), ["1 of 2 done"])
        self.assertEqual(sorted(self.github.reads_by_id), [2, 3])

    def test_one_that_moves_to_another_parent(self) -> None:
        self.add_issue(1, "needs-info", **split_into(2))
        self.add_issue(2, "needs-info", **split_into(0))
        self.add_issue(3, "ready-for-agent", repo="acme/lib", **part_of(1, total=2))
        stays = self.add_issue(4, "ready-for-agent", repo="acme/web", **part_of(1, total=2))
        self.fetch_later()
        self.assertEqual(self.progress(), ["0 of 2 done"])
        self.github.issues["acme/app"][0] |= split_into(1)
        self.github.issues["acme/app"][1] |= split_into(1)
        stays |= part_of(1)
        self.github.change_issue("acme/lib", 3, **part_of(2))
        self.fetch_later()
        self.assertEqual(self.progress(), ["0 of 1 done", "0 of 1 done"])
        self.assertEqual(self.get("/?view=issues")[1].count('data-parent="acme/app#1"'), 1)

    def test_a_new_title_shows_where_others_name_it(self) -> None:
        self.add_issue(1, "needs-info", updated="2026-12-03T10:00:00Z", **split_into(1))
        self.add_issue(2, "ready-for-agent", repo="acme/lib", **part_of(1))
        self.add_issue(3, "ready-for-agent", repo="acme/lib", **blocked_by(linked(1)))
        self.fetch_later()
        for related in self.github.issues["acme/lib"]:
            related |= {"parent": related["parent"] and related["parent"] | {"title": "Better plan"}, "blockedBy": {"nodes": [blocker | {"title": "Better plan"} for blocker in related["blockedBy"]["nodes"]]}}
        self.github.change_issue("acme/app", 1, title="Better plan")
        self.fetch_later()
        self.assertEqual(self.get("/?view=issues")[1].count("Better plan"), 2)  # The title of a group, and what a badge says.

    def test_a_related_one_that_was_deleted_goes(self) -> None:
        self.add_issue(1, updated="2026-12-03T10:00:00Z")
        self.add_issue(2, "ready-for-agent", repo="acme/lib", **blocked_by(linked(1)))
        self.add_issue(3, "ready-for-agent", repo="acme/lib")
        self.fetch_later()
        self.github.close_issue("acme/app", 1)
        del self.github.issues["acme/lib"][0]
        self.fetch_later()
        self.assertEqual(self.sections(), {"Ready for agents": ["acme/lib#3"]})


class PullRequestTests(ChangeCase):
    """GitHub often doesn't say of an issue that it changed when a pull request starts or stops saying that it closes it."""

    def setUp(self) -> None:
        super().setUp()
        self.issue = self.add_issue(1, "ready-for-agent", updated="2026-12-01T10:00:00Z")
        self.elsewhere = self.add_issue(2, "ready-for-agent", repo="acme/lib")
        self.add_issue(3, "ready-for-agent")
        self.fetch_later()

    def test_one_that_was_opened_to_close_issues(self) -> None:
        self.github.change_pull("acme/app", 7, self.issue, self.elsewhere)
        self.fetch_later()
        self.assertEqual(self.sections(), {"Ready for agents": ["acme/app#3"], "Waiting on others": ["acme/app#1", "acme/lib#2"]})
        self.assertIn(">#7 will close it</a>", self.row("acme/app#1"))
        self.assertIn(">acme/app#7 will close it</a>", self.row("acme/lib#2"))
        self.assertEqual((self.read_whole(), self.github.change_reads, self.github.pull_reads, self.github.reads_by_id), ([], [], ["acme/app"], [1, 2]))

    def test_an_open_one_that_was_edited_to_close_issues(self) -> None:
        self.github.change_pull("acme/app", 7)
        self.fetch_later()
        self.assertEqual(self.sections(), {"Ready for agents": ["acme/app#1", "acme/app#3", "acme/lib#2"]})
        self.github.change_pull("acme/app", 7, self.issue, self.elsewhere)
        self.fetch_later()
        self.assertEqual(self.sections()["Waiting on others"], ["acme/app#1", "acme/lib#2"])

    def test_one_that_was_closed_without_merging_or_does_not_close_them_anymore(self) -> None:
        for what in ("closed", "edited"):
            with self.subTest(what):
                self.github.change_pull("acme/app", 7, self.issue, self.elsewhere)
                self.fetch_later()
                self.assertEqual(self.sections()["Waiting on others"], ["acme/app#1", "acme/lib#2"])
                if what == "closed":
                    self.github.change_pull("acme/app", 7, self.issue, self.elsewhere, is_open=False)
                else:
                    self.github.change_pull("acme/app", 7)
                self.fetch_later()
                self.assertEqual(self.sections(), {"Ready for agents": ["acme/app#1", "acme/app#3", "acme/lib#2"]})

    def test_when_none_changed_only_the_list_of_repositories_is_read(self) -> None:
        self.github.change_pull("acme/app", 7, self.issue)
        self.fetch_later()
        self.fetch_later()
        self.assertEqual((self.github.pull_reads, self.github.reads_by_id), (["acme/app"], [1]))  # To make sure that nothing was missed.
        self.fetch_later()
        self.assertEqual((self.github.issue_reads, self.github.change_reads, self.github.pull_reads, self.github.reads_by_id), ([], [], [], []))

    def test_those_that_changed_long_before_are_not_looked_at(self) -> None:
        for number in range(100, 350):
            self.github.change_pull("acme/app", number, self.issue)
        self.github.change_pull("acme/app", 350)
        for at, pull in enumerate(reversed(self.github.pulls["acme/app"])):
            pull["updatedAt"] = f"2026-12-{1 + at // 24:02}T{at % 24:02}:00:00Z"
        self.press_refresh()
        self.fetch_later()
        self.github.change_pull("acme/app", 7, self.elsewhere)
        self.fetch_later()
        self.assertEqual((self.github.pull_reads, self.github.reads_by_id), (["acme/app"], [2]))

    def test_more_than_a_page_of_them(self) -> None:
        self.github.change_pull("acme/app", 7, self.issue)
        for number in range(100, 250):
            self.github.change_pull("acme/app", number)
        self.fetch_later()
        self.assertEqual(self.sections()["Waiting on others"], ["acme/app#1"])
        self.assertEqual(self.github.pull_reads, ["acme/app"] * 2)

    def test_one_that_closes_an_issue_that_is_not_on_the_page(self) -> None:
        self.github.close_issue("acme/app", 3)
        self.fetch_later()
        self.fetch_later()
        (_, closed, _), *_ = self.github.closed.values()
        self.github.change_pull("acme/app", 7, closed, self.add_involving_issue(4))
        self.fetch_later()
        self.assertEqual((self.github.pull_reads, self.github.reads_by_id), (["acme/app"], []))

    def test_one_that_is_opened_while_a_fetch_runs(self) -> None:
        self.github.change_issue("acme/app", 3, title="Renamed")

        def then() -> None:
            self.github.on_issues_read = lambda: None
            self.github.change_pull("acme/app", 7, self.issue)

        for is_full in (False, True):
            with self.subTest(is_full=is_full):
                self.github.change_pull("acme/app", 7)
                self.github.on_issues_read = then
                if is_full:
                    self.press_refresh()
                else:
                    self.fetch_later()
                self.fetch_later()
                self.assertEqual(self.sections()["Waiting on others"], ["acme/app#1"])

    def test_one_that_shows_late(self) -> None:
        """GitHub dates it before another that was read already."""
        self.github.change_pull("acme/app", 8)
        self.fetch_later()
        self.github.change_pull("acme/app", 7, self.issue)
        late, other = self.github.pulls["acme/app"]
        late["updatedAt"] = "2026-12-31T11:57:00Z"
        self.github.pulls["acme/app"] = [other, late]
        self.fetch_later()
        self.assertEqual(self.sections()["Waiting on others"], ["acme/app#1"])

    def test_a_refused_repository_is_asked_again_and_its_issues_are_still_read(self) -> None:
        self.github.refused_pulls["acme/app"] = SAML
        self.github.change_pull("acme/app", 7, self.issue, self.elsewhere)
        self.github.change_issue("acme/app", 3, title="Renamed")
        self.fetch_later(refused=f"Could not fetch all your issues: acme/app: gh: {SAML}")
        self.assertIn(">Renamed</a>", self.row("acme/app#3"))
        self.assertEqual(self.sections(), {"Ready for agents": ["acme/app#1", "acme/app#3", "acme/lib#2"]})
        self.fetch_later(refused="acme/app")
        self.fetch_later(refused="acme/app")
        self.assertEqual((self.read_whole(), self.github.change_reads, self.github.pull_reads), ([], [], ["acme/app"]))
        self.github.refused_pulls.clear()
        self.fetch_later()
        self.assertEqual(self.sections()["Waiting on others"], ["acme/app#1", "acme/lib#2"])

    def test_a_repository_refused_altogether_is_named_once(self) -> None:
        self.github.refused_repositories["acme/app"] = SAML
        self.github.change_pull("acme/app", 7, self.elsewhere)
        self.github.change_issue("acme/app", 3, title="Renamed")
        self.fetch_later(refused=f"Could not fetch all your issues: acme/app: gh: {SAML}")

    def test_an_issue_of_a_repository_that_a_full_read_was_not_told_of(self) -> None:
        self.github.unlisted_repositories = {"acme/lib"}
        self.github.change_pull("acme/app", 7, self.elsewhere)
        self.press_refresh()
        self.assertEqual(self.sections()["Waiting on others"], ["acme/lib#2"])

    def test_some_that_are_refused_are_asked_again(self) -> None:
        self.github.unread_pulls = {7}
        self.github.change_pull("acme/app", 7, self.issue)
        self.github.change_pull("acme/app", 8, self.elsewhere)
        self.fetch_later(refused=f"acme/app: {SAML}")
        self.assertEqual(self.sections()["Waiting on others"], ["acme/lib#2"])
        for number in range(100, 102):
            self.github.change_pull("acme/app", number)
        for at, pull in enumerate(self.github.pulls["acme/app"][:2]):
            pull["updatedAt"] = f"2026-12-31T{14 - at}:00:00Z"  # Long after those.
        self.fetch_later(refused=f"acme/app: {SAML}")
        self.github.unread_pulls.clear()
        self.fetch_later()
        self.assertEqual(self.sections()["Waiting on others"], ["acme/app#1", "acme/lib#2"])

    def test_when_an_issue_it_closes_is_refused_it_is_asked_again(self) -> None:
        self.github.change_pull("acme/app", 7, self.elsewhere)
        self.github.unread_issues = {2}
        for hour in range(13, 16):
            self.fetch_later(refused=f"acme/lib: {SAML}")
            self.github.change_pull("acme/app", 8)
            self.github.pulls["acme/app"][0]["updatedAt"] = f"2026-12-31T{hour}:00:00Z"
        self.assertEqual((self.github.change_reads, self.github.pull_reads), ([], ["acme/app"]))
        self.github.unread_issues.clear()
        self.fetch_later()
        self.assertEqual(self.sections()["Waiting on others"], ["acme/lib#2"])

    def test_one_in_a_repository_whose_full_read_was_refused(self) -> None:
        """Its issues are read whole by the next fetch, but not those elsewhere."""
        self.github.refused_repositories["acme/app"] = SAML
        self.press_refresh()
        self.github.change_pull("acme/app", 7, self.elsewhere)
        self.github.refused_repositories.clear()
        self.fetch_later()
        self.assertEqual(self.read_whole(), ["acme/app"])
        self.assertEqual(self.sections()["Waiting on others"], ["acme/lib#2"])
        self.fetch_later()
        self.assertEqual(self.read_whole(), [])

    def test_a_full_read_does_not_look_at_them(self) -> None:
        self.github.change_pull("acme/app", 7, self.issue)
        self.press_refresh()
        self.assertEqual(self.github.pull_reads, [])
        self.assertEqual(self.sections()["Waiting on others"], ["acme/app#1"])


class CountTests(ChangeCase):
    def setUp(self) -> None:
        super().setUp()
        for number in (1, 2, 3):
            self.add_issue(number, "needs-info", updated=f"2026-12-0{number}T10:00:00Z")
            self.add_issue(number, "needs-info", repo="acme/lib")
        self.fetch_later()

    def test_a_repository_whose_count_is_not_what_is_saved_is_read_whole_and_only_that_one(self) -> None:
        del self.github.issues["acme/app"][1]  # Deleted: nothing says so, but the count.
        self.fetch_later()
        self.assertEqual(self.read_whole(), ["acme/app"])
        self.assertEqual(self.sections(), {"Waiting on others": ["acme/app#1", "acme/app#3", "acme/lib#1", "acme/lib#2", "acme/lib#3"]})
        self.fetch_later()
        self.assertEqual(self.read_whole(), [])

    def test_what_a_deleted_one_blocked(self) -> None:
        self.add_issue(4, "ready-for-agent", repo="acme/web", **blocked_by(linked(2)))
        self.fetch_later()
        del self.github.issues["acme/app"][1]
        self.github.issues["acme/web"][0] |= blocked_by()
        self.fetch_later()
        self.assertEqual(self.sections()["Ready for agents"], ["acme/web#4"])

    def test_one_that_was_transferred(self) -> None:
        """To a repository that isn't yours."""
        moved = self.github.issues["acme/app"].pop(1)
        moved |= {"repository": {"nameWithOwner": "other/tool"}, "url": "https://github.com/other/tool/issues/2"}
        self.github.involving.append(moved)
        self.fetch_later()
        self.assertNotIn(("other/tool", 2), self.cached())

    def test_what_is_opened_and_closed_while_a_fetch_runs(self) -> None:
        """The count is from before."""
        self.github.change_issue("acme/app", 1)

        def meanwhile() -> None:
            self.github.on_list_read = lambda: None
            self.github.open_issue("acme/app", "New", "")
            self.github.close_issue("acme/app", 2)
            self.github.close_issue("acme/app", 3)

        self.github.on_list_read = meanwhile
        self.fetch_later()
        self.assertEqual(self.read_whole(), [])
        self.fetch_later()
        self.assertEqual(self.read_whole(), [])
        self.assertEqual(self.cached()[:2], [("acme/app", 1), ("acme/app", 4)])

    def test_the_last_one_that_closes(self) -> None:
        self.add_issue(4, "ready-for-agent", repo="acme/web", **blocked_by(linked(5, repo="acme/api")))
        self.add_issue(5, "needs-info", repo="acme/api")
        self.fetch_later()
        self.assertEqual(self.sections()["Blocked"], ["acme/web#4"])
        self.github.close_issue("acme/api", 5)
        self.fetch_later()
        self.assertEqual(self.sections()["Ready for agents"], ["acme/web#4"])
        self.assertEqual(self.read_whole(), [])

    def test_the_last_one_that_is_deleted(self) -> None:
        self.github.issues["acme/app"].clear()
        self.fetch_later()
        self.assertEqual(self.sections(), {"Waiting on others": ["acme/lib#1", "acme/lib#2", "acme/lib#3"]})


class FullReadTests(ChangeCase):
    """It finds what GitHub doesn't say anything about, such as a label that was renamed."""

    def setUp(self) -> None:
        super().setUp()
        self.renamed = self.add_issue(1, "needs-info")
        self.add_issue(2, "needs-info", repo="acme/lib")
        self.fetch_later()

    def rename_label(self) -> None:
        self.renamed["labels"] = {"nodes": [{"name": "ready-for-agent", "color": "0e8a16"}]}

    @contextmanager
    def running_fetch(self) -> Iterator[None]:
        """What is done meanwhile happens once an ordinary one has read the list of repositories. It ends after that."""
        reading, may_go_on = threading.Event(), threading.Event()

        def hold() -> None:
            self.github.on_list_read = lambda: None
            reading.set()
            may_go_on.wait(30)

        self.github.on_list_read = hold
        self.clock += 20 * _MINUTE
        self.get("/status")
        self.assertTrue(reading.wait(30))
        try:
            yield
        finally:
            may_go_on.set()
            wait_for("fetch")

    def test_it_happens_once_a_day(self) -> None:
        self.rename_label()
        for _ in range(23):
            self.fetch_later(60 * _MINUTE)
            self.assertEqual(self.read_whole(), [])
        self.fetch_later(61 * _MINUTE)
        self.assertEqual(self.read_whole(), ["acme/app", "acme/lib"])
        self.assertEqual(self.sections(), {"Ready for agents": ["acme/app#1"], "Waiting on others": ["acme/lib#2"]})
        self.fetch_later()
        self.assertEqual(self.read_whole(), [])

    def test_it_happens_once_a_day_after_a_restart_too(self) -> None:
        self.start_with(self.database.path)
        self.fetch_later()
        self.assertEqual(self.read_whole(), [])
        self.start_with(self.database.path)
        self.fetch_later(_DAY)
        self.assertEqual(self.read_whole(), ["acme/app", "acme/lib"])

    def test_a_repository_read_whole_for_its_count_does_not_put_it_off(self) -> None:
        self.github.issues["acme/app"].clear()
        self.fetch_later(_DAY / 2)
        self.add_issue(3, "needs-info", updated="2026-12-03T10:00:00Z")
        self.fetch_later(_DAY / 2 + _MINUTE)
        self.assertEqual(self.read_whole(), ["acme/app", "acme/lib"])

    def test_refresh_asks_for_one(self) -> None:
        self.rename_label()
        self.press_refresh()
        self.assertEqual(self.read_whole(), ["acme/app", "acme/lib"])
        self.assertEqual(self.sections()["Ready for agents"], ["acme/app#1"])

    def test_after_refresh_the_next_one_is_a_day_later(self) -> None:
        self.clock += _DAY / 2
        self.press_refresh()
        self.fetch_later(_DAY - _MINUTE)
        self.assertEqual(self.read_whole(), [])
        self.fetch_later()
        self.assertEqual(self.read_whole(), ["acme/app", "acme/lib"])

    def test_refresh_during_an_ordinary_fetch_reads_everything_after_it(self) -> None:
        answers: list[int] = []
        asked, refresh = threading.Barrier(3), self.store.refresh
        pressed = [threading.Thread(target=lambda: answers.append(self.post("/refresh", {})[0])) for _ in range(2)]
        with self.running_fetch(), mock.patch.object(self.store, "refresh", lambda: asked.wait(30) + 1 and refresh()):
            self.rename_label()
            self.forget_reads()
            for thread in pressed:
                thread.start()
            asked.wait(30)
        for thread in pressed:
            thread.join(30)
        self.assertEqual(answers, [200, 200])
        self.assertEqual(len(self.github.issue_reads), 2)  # Each repository once, for both.
        self.assertEqual(self.sections()["Ready for agents"], ["acme/app#1"])


class MeanwhileTests(ChangeCase):
    """What happens while a fetch runs, and what GitHub is late to say."""

    def setUp(self) -> None:
        super().setUp()
        self.add_issue(1, "needs-info", updated="2026-12-02T10:00:00Z")
        self.add_issue(2, "needs-info", updated="2026-12-02T11:00:00Z")
        self.fetch_later()

    def once_read(self, act: Callable[[], None]) -> None:
        """Does it once the next page of issues was read, before the fetch goes on."""

        def then() -> None:
            self.github.on_issues_read = lambda: None
            act()

        self.github.on_issues_read = then

    def label(self, number: int, name: str = "ready-for-agent") -> None:
        self.github.change_issue("acme/app", number, labels={"nodes": [{"name": name, "color": "0e8a16"}]})

    def test_what_changes_then_is_found_by_the_next_one(self) -> None:
        for is_full in (False, True):
            with self.subTest(is_full=is_full):
                self.label(1, "needs-info")
                self.label(2, "needs-info")
                self.once_read(lambda: self.label(1))
                if is_full:
                    self.press_refresh()
                else:
                    self.fetch_later()
                self.fetch_later()
                self.assertEqual(self.sections(), {"Ready for agents": ["acme/app#1"], "Waiting on others": ["acme/app#2"]})
                self.assertEqual(self.read_whole(), [])

    def test_the_clock_of_this_computer_does_not_matter(self) -> None:
        for minutes in (-10, 10):
            with self.subTest(minutes=minutes):
                self.clock = time.time() + minutes * _MINUTE
                self.press_refresh()
                self.github.change_issue("acme/app", 1, title=f"Renamed {minutes}")
                self.fetch_later()
                self.assertIn(f"Renamed {minutes}</a>", self.row("acme/app#1"))

    def test_what_changes_in_the_same_second_as_what_was_read(self) -> None:
        """GitHub's dates have no less."""
        self.label(2)
        date = self.github.issues["acme/app"][1]["updatedAt"]
        self.fetch_later()
        self.label(1)
        self.github.issues["acme/app"][0]["updatedAt"] = date
        self.fetch_later()
        self.assertEqual(self.sections(), {"Ready for agents": ["acme/app#1", "acme/app#2"]})
        self.fetch_later()
        self.assertEqual(self.github.change_reads, [])

    def test_what_shows_late(self) -> None:
        """GitHub dates it before something that was read already."""
        self.label(2)
        self.fetch_later()
        self.label(1)
        self.github.issues["acme/app"][0]["updatedAt"] = "2026-12-31T11:57:00Z"
        self.fetch_later()
        self.assertEqual(self.sections(), {"Ready for agents": ["acme/app#1", "acme/app#2"]})

    def test_a_copy_older_than_what_github_says_changed_is_read_again(self) -> None:
        old = deepcopy(self.github.issues["acme/app"])
        self.label(1)
        new = self.github.issues["acme/app"]
        self.once_read(lambda: self.github.issues.update({"acme/app": old}))
        self.fetch_later()
        self.assertEqual(self.sections(), {"Waiting on others": ["acme/app#1", "acme/app#2"]})
        self.github.issues["acme/app"] = new
        self.fetch_later()
        self.assertEqual(self.sections()["Ready for agents"], ["acme/app#1"])

    def test_more_than_a_page_of_changes(self) -> None:
        for number in range(1, 103):
            if number > 2:
                self.add_issue(number, updated="2026-12-02T10:00:00Z")
            self.github.change_issue("acme/app", number, title=f"Renamed {number}")
        self.fetch_later()
        self.assertEqual((self.read_whole(), self.github.change_reads), ([], ["acme/app"] * 2))
        self.assertEqual(self.get("/?view=issues")[1].count(">Renamed "), 102)

    def test_what_you_do_here_meanwhile_stays(self) -> None:
        self.add_issue_page(1)
        self.label(1)
        closed: list[int] = []
        self.once_read(lambda: closed.append(self.post("/issue/acme/app/1/close", {"reason": "completed", "body": "", "was": [""], "title": ""})[0]))
        self.fetch_later()
        self.assertEqual(closed, [200])
        self.assertEqual(self.sections(), {"Waiting on others": ["acme/app#2"]})


class RefusedTests(ChangeCase):
    def setUp(self) -> None:
        super().setUp()
        for repo in ("acme/app", "acme/lib"):
            for number in (1, 2):
                self.add_issue(number, "needs-info", repo=repo, updated=f"2026-12-02T1{number}:00:00Z")
        self.fetch_later()

    def rename(self, repo: str, number: int) -> None:
        self.github.change_issue(repo, number, title=f"Renamed {number}")

    def titles(self) -> list[str]:
        return sorted(re.findall(r">(Renamed \d+)</a>", self.get("/?view=issues")[1]))

    def test_a_refused_repository_stays_and_is_asked_again_for_all_that_changed_since(self) -> None:
        self.github.refused_repositories["acme/lib"] = SAML
        self.rename("acme/lib", 1)
        self.fetch_later(refused=f"Could not fetch all your issues: acme/lib: gh: {SAML}")
        self.github.close_issue("acme/lib", 2)
        self.rename("acme/app", 2)
        self.fetch_later(refused="acme/lib")
        self.assertEqual(self.titles(), ["Renamed 2"])
        self.assertEqual(len(self.cached()), 4)
        self.github.refused_repositories.clear()
        self.fetch_later()
        self.assertEqual(self.titles(), ["Renamed 1", "Renamed 2"])
        self.assertEqual(self.cached(), [("acme/app", 1), ("acme/app", 2), ("acme/lib", 1)])
        self.assertEqual(self.read_whole(), [])

    def test_some_issues_that_are_refused(self) -> None:
        self.rename("acme/app", 1)
        self.rename("acme/app", 2)
        self.github.unread_issues = {1}
        self.fetch_later(refused=f"Could not fetch all your issues: acme/app: {SAML}")
        self.assertEqual(self.titles(), ["Renamed 2"])
        self.assertEqual(len(self.cached()), 4)
        self.github.unread_issues.clear()
        self.fetch_later()
        self.assertEqual(self.titles(), ["Renamed 1", "Renamed 2"])
        self.assertEqual(self.read_whole(), [])

    def test_issues_that_cannot_be_read_by_id(self) -> None:
        self.rename("acme/app", 1)
        run = self.github.run

        def refusing(command: tuple[str, ...], stdin: bytes | None = None, timeout: float = 120) -> bytes:
            if "operationName=ById" in command:
                raise FetchError("gh: Bad Gateway (HTTP 502)")
            return run(command, stdin, timeout)

        with mock.patch.object(self.github, "run", refusing):
            self.fetch_later(refused="acme/app: gh: Bad Gateway (HTTP 502)")
        self.assertEqual(len(self.cached()), 4)
        self.fetch_later()
        self.assertEqual(self.titles(), ["Renamed 1"])

    def test_a_related_issue_that_is_refused_is_asked_again(self) -> None:
        self.add_issue(3, "ready-for-agent", repo="acme/web", **blocked_by(linked(1)))
        self.fetch_later()
        self.github.close_issue("acme/app", 1)
        self.github.unread_issues = {3}
        for minute in range(3):
            self.fetch_later(refused=f"acme/web: {SAML}")
            self.assertEqual(self.sections()["Blocked"], ["acme/web#3"])
            self.github.change_issue("acme/app", 2, title="Another")
            self.github.issues["acme/app"][0]["updatedAt"] = f"2026-12-31T{13 + minute}:00:00Z"
        self.github.unread_issues.clear()
        self.fetch_later()
        self.assertEqual(self.sections()["Ready for agents"], ["acme/web#3"])

    def test_what_a_full_read_was_refused_is_read_whole_by_the_next_one(self) -> None:
        self.github.refused_repositories["acme/lib"] = SAML
        self.press_refresh()
        self.github.refused_repositories.clear()
        self.fetch_later()
        self.assertEqual(self.read_whole(), ["acme/lib"])
        self.fetch_later()
        self.assertEqual(self.read_whole(), [])

    def test_a_full_read_that_was_refused_altogether_is_done_by_the_next_one(self) -> None:
        for query in ("repositories.graphql", "issues.graphql"):
            with self.subTest(query):
                self.github.unreadable = query
                self.press_refresh()
                self.assertIn("Could not fetch your issues", self.banner())
                self.github.unreadable = None
                self.fetch_later()
                self.assertEqual(self.read_whole(), ["acme/app", "acme/lib"])

    def test_what_closed_in_a_repository_that_a_full_read_was_refused_blocks_nothing_elsewhere(self) -> None:
        """The full read of it that comes next only has the open ones."""
        self.add_issue(3, "ready-for-agent", repo="acme/web", **blocked_by(*(linked(number, "CLOSED", repo="acme/old") for number in range(11, 16)), linked(1, repo="acme/lib")))
        self.github.refused_repositories["acme/lib"] = SAML
        self.press_refresh()
        self.assertEqual(self.sections()["Blocked"], ["acme/web#3"])
        self.github.refused_repositories.clear()
        self.github.close_issue("acme/lib", 1)
        self.fetch_later()
        self.assertEqual(self.sections()["Ready for agents"], ["acme/web#3"])

    def test_the_list_is_not_behind_when_nothing_it_shows_changed(self) -> None:
        self.github.failing_issue_search = "gh: Bad Gateway (HTTP 502)"
        self.fetch_later(refused="issues elsewhere")
        self.fetch_later(refused="issues elsewhere")
        before = self.app.store.stamp
        self.github.change_issue("acme/app", 1, title="Renamed")
        self.fetch_later(refused="issues elsewhere")
        self.assertNotEqual(self.app.store.stamp, before)
        self.github.close_issue("acme/app", 1)
        self.fetch_later(refused="issues elsewhere")
        before = self.app.store.stamp
        self.github.change_issue("acme/app", 1, title="Closed anyway")
        self.fetch_later(refused="issues elsewhere")
        self.assertEqual(self.github.change_reads, ["acme/app"])
        self.assertEqual(self.app.store.stamp, before)


class RepositoryTests(ChangeCase):
    def setUp(self) -> None:
        super().setUp()
        self.add_issue(1, "needs-info")
        self.add_issue(2, "needs-info", repo="acme/lib")
        self.fetch_later()

    def test_one_that_is_new_or_that_is_not_yours_anymore(self) -> None:
        self.add_issue(3, "needs-info", repo="acme/new")
        self.github.repositories["acme/lib"] = "WRITE"
        self.fetch_later()
        self.assertEqual(self.sections(), {"Waiting on others": ["acme/app#1", "acme/new#3"]})
        self.assertEqual(self.read_whole(), ["acme/new"])

    def test_one_that_was_renamed(self) -> None:
        for name in ("issues", "repositories"):
            known = getattr(self.github, name)
            known["acme/better"] = known.pop("acme/lib")
        self.github.issues["acme/better"][0] |= {"repository": {"nameWithOwner": "acme/better"}, "url": "https://github.com/acme/better/issues/2"}
        self.github.repositories["acme/hidden"] = "ADMIN"
        self.github.unlisted_repositories = {"acme/hidden"}  # So those that aren't listed are kept.
        self.fetch_later(refused=SAML)
        self.assertEqual(self.sections(), {"Waiting on others": ["acme/app#1", "acme/better#2"]})

    def test_one_that_is_left_out_of_the_list_goes_on_from_where_it_was(self) -> None:
        self.github.unlisted_repositories = {"acme/lib"}
        self.github.change_issue("acme/lib", 2, title="Renamed")
        self.fetch_later(refused=SAML)
        self.assertEqual(len(self.cached()), 2)
        self.github.unlisted_repositories.clear()
        self.fetch_later()
        self.assertIn(">Renamed</a>", self.row("acme/lib#2"))
        self.assertEqual(self.read_whole(), [])

    def test_the_first_issue_of_one_that_had_none(self) -> None:
        self.github.repositories["acme/empty"] = "ADMIN"
        self.fetch_later()
        self.github.open_issue("acme/empty", "New", "")
        self.fetch_later()
        self.assertEqual(self.sections()["To triage"], ["acme/empty#1"])


class ChangeNotificationTests(ChangeCase):
    def told(self, refused: str = "") -> list[str]:
        self.notified.clear()
        self.fetch_later(refused=refused)
        return [notification.body for notification in self.notified]

    def test_what_changed_is_told_once(self) -> None:
        self.add_issue(1, "ready-for-human", updated="2026-12-03T10:00:00Z", repo="acme/lib")
        self.add_issue(2, "ready-for-human", **blocked_by(linked(1, repo="acme/lib")))
        self.assertEqual(self.told(), [])
        self.github.close_issue("acme/lib", 1)
        self.assertEqual(self.told(), ["No longer blocked\nacme/app#2"])
        self.assertEqual(self.told(), [])
        self.add_issue(3, "ready-for-human", updated="2026-12-31T13:00:00Z")
        self.assertEqual(self.told(), ["Ready for you\nacme/app#3"])

    def test_what_was_refused_before_is_not_told_once_it_is_read(self) -> None:
        self.add_issue(1, "needs-info")
        self.told()
        self.add_issue(2, "ready-for-human", repo="acme/lib")
        self.add_issue(3, "ready-for-human", repo="acme/web")
        self.github.refused_repositories["acme/lib"] = SAML
        self.github.unlisted_repositories = {"acme/web"}
        self.assertEqual(self.told(refused=SAML), [])
        self.assertEqual(self.told(refused=SAML), [])
        self.github.refused_repositories.clear()
        self.github.unlisted_repositories.clear()
        self.assertEqual(self.told(), [])
        self.assertEqual(len(self.cached()), 3)
        self.add_issue(4, "ready-for-human", repo="acme/lib", updated="2026-12-31T13:00:00Z")
        self.assertEqual(self.told(), ["Ready for you\nacme/lib#4"])


if __name__ == "__main__":
    unittest.main()
