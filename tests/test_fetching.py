"""What a fetch does to the list and to the statistics, over HTTP, on the server review_case.py runs."""

from __future__ import annotations

import re
import threading
import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest import mock

from ghtracker.config import ROOT

from .review_case import ME, user
from .test_drafts import DraftCase
from .test_merge import MergeCase
from .test_server import fetched_at
from .test_triage import actions_check, asking, review, rollup

REVIEW = "/review/acme/app/7"


class FetchCase(DraftCase, MergeCase):
    """#7, by bob, asks for your review."""

    def setUp(self) -> None:
        super().setUp()
        self.github.nodes[7] |= {"reviewRequests": asking({"login": ME}), "updatedAt": f"{datetime.now(UTC):%Y-%m-%dT%H:%M:%SZ}"}
        self.refresh()

    def lanes(self, number: int = 7) -> list[str]:
        """The sections of both views that show it."""
        found = []
        for page in (self.get("/?view=mine")[1], self.get("/?view=reviews")[1]):
            for section in page.split('<details class="lane"')[1:]:
                if f'data-review="/review/acme/app/{number}"' in section:
                    found.append(section.split('id="lane-')[1].split('"')[0])
        return found

    def row(self, number: int) -> str:
        """What the list says of it."""
        rows = [row for row in self.get("/?view=mine")[1].split("<li ") if f'data-review="/review/acme/app/{number}"' in row]
        self.assertEqual(len(rows), 1)
        return rows[0]

    def fetched_at(self) -> str:
        """The age of the data, as the list says it."""
        match = re.search(r'datetime="([^"]+)" data-generated', self.get("/?view=mine")[1])
        assert match is not None
        return match[1]

    def refused(self) -> str:
        """Fetches the list. Returns the banner."""
        self.store.refresh()
        page = self.get("/?view=mine")[1]
        return page.split('<p class="error" role="alert">')[1].split("</p>")[0]

    @contextmanager
    def running_fetch(self, skipping: int = 0) -> Iterator[None]:
        """What is done meanwhile happens after the fetch read the pull requests, and before it knows the answers. It skips
        that many of those reads first. The fetch has ended after that."""
        left = sum(1 for numbers in self.github.listed.values() if numbers) if skipping == 0 else 1
        query = (ROOT / "queries" / "pulls.graphql").read_text()
        run, lock, was_read, release = self.github.run, threading.Lock(), threading.Event(), threading.Event()

        def held_back(command: tuple[str, ...], stdin: bytes | None = None) -> bytes:
            nonlocal left, skipping
            answer = run(command, stdin)
            if f"query={query}" in command:
                with lock:
                    is_held = skipping == 0 and left > 0
                    skipping, left = max(skipping - 1, 0), left - is_held
                    if is_held and left == 0:
                        was_read.set()
                if is_held:
                    release.wait(30)
            return answer

        with mock.patch.object(self.github, "run", held_back):
            fetch = threading.Thread(target=self.store.refresh)
            fetch.start()
            try:
                self.assertTrue(was_read.wait(30))
                yield
            finally:
                release.set()
                fetch.join(30)


class RunningFetchTests(FetchCase):
    def approve(self) -> None:
        self.assertEqual(self.send("APPROVE")[0], 200)
        self.github.listed["review-requested:@me"].remove(7)
        self.github.listed["involves:@me"].append(7)

    def test_a_review_sent_meanwhile_stays(self) -> None:
        self.assertEqual(self.lanes(), ["review"])
        with self.running_fetch():
            self.approve()
            self.assertEqual(self.lanes(), ["following"])
        self.assertEqual(self.lanes(), ["following"])
        self.refresh()
        self.assertEqual(self.lanes(), ["following"])

    def test_whatever_else_you_do_meanwhile_stays(self) -> None:
        self.left()  # Yours, #2, on the branch of #1, which was merged.
        self.github.discuss(2, 100, "alice", "Why?")
        self.mine(3, commits=rollup("FAILURE", actions_check("test", 7)))
        self.mine(4, reviewDecision="CHANGES_REQUESTED", mergeStateStatus="BLOCKED", reviews={"nodes": [review("alice", "CHANGES_REQUESTED", on="c1")]}, reviewRequests=asking())
        self.github.discuss(4, 200, "alice", "Why?")
        self.mine(5)
        self.github.converse(5, "alice", "Why?")
        self.refresh()
        for number, path, body in (
            (2, "/review/acme/app/2/resolve", {"thread": "PRRT_100", "resolved": True}),
            (2, "/review/acme/app/2/base", {"from": "topic-1", "to": "main"}),
            (3, "/review/acme/app/3/rerun", {}),
            (4, "/review/acme/app/4/reply", {"thread": "PRRT_200", "comment": 200, "body": "Because", "was": [""]}),
            (4, "/ask-again", {"url": "https://github.com/acme/app/pull/4", "shown": '["alice"]'}),
            (5, "/review/acme/app/5/comment", {"body": "Because", "was": [""]}),
        ):
            with self.subTest(path):
                before = self.row(number)
                with self.running_fetch():
                    self.assertEqual(self.post(path, body)[0], 200)
                    after = self.row(number)
                    self.assertNotEqual(after, before)
                self.assertEqual(self.row(number), after)

    def test_the_rest_of_the_fetch_is_saved(self) -> None:
        self.add_pull(8, self.head, search=None, title="New", reviewRequests=asking({"login": ME}))
        with fetched_at(1_000_000):
            self.store.refresh()
        self.github.listed["review-requested:@me"].append(8)
        with self.running_fetch():
            self.approve()
            self.assertEqual(self.lanes(8), [])
            self.assertEqual(self.fetched_at(), "1970-01-12T13:46:40+00:00")
        self.assertEqual(self.lanes(8), ["review"])
        age = datetime.now(UTC) - datetime.fromisoformat(self.fetched_at())
        self.assertLess(age.total_seconds(), 60)

    def test_the_next_fetch_has_the_last_word(self) -> None:
        for problem in (None, OSError("disk full")):
            with self.subTest(problem):
                self.github.listed |= {"review-requested:@me": [7], "involves:@me": []}
                with mock.patch.object(self.store, "on_fetched", side_effect=problem), mock.patch("traceback.print_exc"), self.running_fetch():
                    self.approve()
                self.assertEqual(self.lanes(), ["following"])
                self.github.nodes[7]["reviewRequests"] = asking({"login": ME})  # Bob asks again.
                self.github.listed |= {"review-requested:@me": [7], "involves:@me": []}
                self.refresh()
                self.assertEqual(self.lanes(), ["review"])

    def test_what_you_do_while_it_reads_mergeability_again_stays(self) -> None:
        self.mine(1, mergeable="UNKNOWN", mergeStateStatus="UNKNOWN")
        self.github.discuss(1, 100, "alice", "Why?")
        with self.running_fetch(skipping=2):  # Those of the two searches that find something.
            self.assertEqual(self.lanes(1), ["reply"])
            self.assertEqual(self.post("/review/acme/app/1/resolve", {"thread": "PRRT_100", "resolved": True})[0], 200)
            self.assertEqual(self.lanes(1), ["waiting"])
        self.assertEqual(self.lanes(1), ["waiting"])


def reviewed(number: int, day: datetime, author: str = "bob", by: str = ME, repo: str = "acme/app") -> dict[str, Any]:
    """In the statistics: opened that day, and reviewed right away."""
    at = f"{day:%Y-%m-%dT%H:%M:%SZ}"
    event = {"__typename": "PullRequestReview", "submittedAt": at, "state": "COMMENTED", "author": user(by)}
    return {"url": f"https://github.com/{repo}/pull/{number}", "createdAt": at, "mergedAt": None, "author": user(author), "timelineItems": {"pageInfo": {"hasNextPage": False}, "nodes": [event]}}


class RefusedTests(FetchCase):
    """What GitHub refuses, as when an organization requires single sign-on."""

    def test_one_that_the_search_cannot_name_stays_until_a_whole_search_does_not_find_it(self) -> None:
        self.github.unfound, self.github.unread = {7}, {7: ()}
        self.add_pull(8, self.head)
        self.assertIn("Could not fetch all your review requests", self.refused())
        self.assertEqual((self.lanes(7), self.lanes(8)), (["review"], ["review"]))
        self.github.unfound, self.github.unread = set(), {}
        self.github.listed["review-requested:@me"].remove(7)
        self.refresh()
        self.assertEqual((self.lanes(7), self.lanes(8)), ([], ["review"]))

    def test_one_that_was_closed_is_not_brought_back(self) -> None:
        self.add_pull(8, self.head)
        self.refresh()
        self.github.unfound = {7}
        self.github.listed["review-requested:@me"].remove(8)
        self.github.nodes[8]["state"] = "MERGED"
        self.refused()
        self.assertEqual((self.lanes(7), self.lanes(8)), (["review"], []))

    def test_one_refused_in_part_stays_as_last_fetched(self) -> None:
        self.mine(1, commits=rollup("FAILURE", actions_check("test", 7)), mergeStateStatus="UNSTABLE", reviewDecision=None)
        self.mine(2)
        self.refresh()
        self.assertEqual((self.lanes(1), self.lanes(2)), (["checks"], ["ready"]))
        self.github.unread = {1: ("commits", "nodes", 0, "commit", "statusCheckRollup")}
        self.github.nodes[2]["title"] = "Renamed"
        self.assertIn("Could not fetch all your pull requests", self.refused())
        self.assertEqual(self.lanes(1), ["checks"])
        self.assertIn("Renamed", self.row(2))

    def test_one_refused_in_part_after_it_moved_to_another_search_stays_too(self) -> None:
        self.github.listed |= {"review-requested:@me": [], "involves:@me": [7]}
        self.github.unread = {7: ("reviews",)}
        self.refused()
        self.assertEqual(len(self.lanes(7)), 1)

    def test_one_refused_at_first_does_not_stop_the_rest(self) -> None:
        for part in ((), ("reviews",)):
            with self.subTest(part):
                self.add_pull(8, self.head)
                self.add_pull(9, self.head)
                self.github.unread = {8: part}
                self.refused()
                self.assertEqual((self.lanes(8), self.lanes(9)), ([], ["review"]))


class RefusedStatisticsTests(FetchCase):
    def setUp(self) -> None:
        super().setUp()
        self.config = replace(self.config, daily_review_goal=None, weekly_review_goal=None)
        self.serve()

    def figures(self) -> tuple[int, int, int]:
        """The reviews you gave and received, and the weekly goal."""
        page = self.get("/?view=mine")[1]
        counts = re.search(r'<strong>(\d+)</strong><span>given</span></span><span class="kpi-pair"><strong>(\d+)</strong><span>received</span>', page)
        goal = re.search(r"<h3>Reviewed this week</h3>.*?<span>/ (\d+)</span>", page, re.DOTALL)
        assert counts
        return int(counts[1]), int(counts[2]), int(goal[1]) if goal else 0

    def test_the_figures_and_the_goals_do_not_drop(self) -> None:
        day = datetime.now(UTC) - timedelta(days=7)
        self.github.history = {
            "reviewed-by:@me": [reviewed(1, day), reviewed(2, day, repo="acme/web")],
            "author:@me": [reviewed(3, day, ME, "alice"), reviewed(4, day, ME, "alice")],
            "repo:acme/app": [reviewed(number, day) for number in range(10, 30)],  # 5 a week, for you alone.
            "repo:acme/web": [reviewed(number, day, repo="acme/web") for number in range(30, 50)],
        }
        self.refresh()
        self.assertEqual(self.figures(), (2, 2, 10))
        for part in ((), ("timelineItems",)):
            with self.subTest(part):
                self.github.unread = {number: part for number in (1, 3, *range(10, 30))}
                self.github.history["reviewed-by:@me"].append(reviewed(100 + len(part), day))
                before = self.figures()
                refused = self.refused()
                for name in ("your reviews (for the statistics)", "your pull requests&#x27; reviews (for the statistics)", "the pull requests opened in the repositories you review (for the goals)"):
                    self.assertIn(f"Could not fetch all {name}", refused)
                self.assertEqual(self.figures(), (before[0] + 1, 2, 10))
        self.github.unread = {}
        self.github.history["reviewed-by:@me"] = self.github.history["reviewed-by:@me"][:1]
        self.github.history["repo:acme/app"] = []
        self.refresh()
        self.assertEqual(self.figures(), (1, 2, 0))

    def test_the_goals_only_need_pull_requests_opened_before_this_week(self) -> None:
        """Whatever the day, so that they hold still."""
        self.github.history = {"reviewed-by:@me": [reviewed(1, datetime.now(UTC))]}
        with mock.patch.object(self.github, "run", wraps=self.github.run) as run:
            for day in range(14, 21):
                with mock.patch("ghtracker.github.store.datetime", wraps=datetime) as clock:
                    clock.now.side_effect = lambda tz, day=day: datetime(2026, 12, day, 12, tzinfo=UTC).astimezone(tz)
                    self.store.refresh()
        searched = [part for call in run.call_args_list for part in call.args[0] if "repo:" in part]
        self.assertEqual(searched, ["q=is:pr repo:acme/app created:2026-11-08..2026-12-14"] * 7)

    def test_goals_that_are_not_known_yet_are_not_missing(self) -> None:
        day = datetime.now(UTC) - timedelta(days=7)
        self.github.history = {"reviewed-by:@me": [reviewed(1, day)], "repo:acme/app": [reviewed(number, day) for number in range(10, 30)]}
        self.start_over()
        self.github.failing_repository = "acme/app"
        self.refused()
        page = self.get("/?view=mine")[1]
        self.assertEqual(page.count("Your goals could not be fetched"), 3)  # Also in the folded line.
        self.assertNotRegex(page, "No (daily|weekly) goal")
        with self.searching_repositories():
            page = self.get("/?view=mine")[1]
            self.assertEqual(page.count("Fetching your goals…"), 3)
            self.assertNotRegex(page, "No (daily|weekly) goal")
        self.assertEqual(self.figures()[2], 5)

    def test_goals_you_set_are_always_known(self) -> None:
        self.config = replace(self.config, weekly_review_goal=10)
        self.start_over()
        self.github.failing_repository = "acme/app"
        self.refused()
        self.assertEqual(self.figures()[2], 10)

    @contextmanager
    def searching_repositories(self) -> Iterator[None]:
        """While a fetch, which ends after that, searches for what is opened in them."""
        self.github.failing_repository = None
        run, is_searching, release = self.github.run, threading.Event(), threading.Event()

        def held_back(command: tuple[str, ...], stdin: bytes | None = None) -> bytes:
            if any(part.startswith("q=") and " repo:" in part for part in command):
                is_searching.set()
                release.wait(30)
            return run(command, stdin)

        with mock.patch.object(self.github, "run", held_back):
            fetch = threading.Thread(target=self.store.refresh)
            fetch.start()
            try:
                self.assertTrue(is_searching.wait(30))
                yield
            finally:
                release.set()
                fetch.join(30)

    def test_a_repository_that_cannot_be_searched_keeps_its_part_of_the_goal(self) -> None:
        day = datetime.now(UTC) - timedelta(days=7)
        self.github.history = {
            "reviewed-by:@me": [reviewed(1, day), reviewed(2, day, repo="acme/web")],
            "repo:acme/app": [reviewed(number, day) for number in range(10, 30)],
            "repo:acme/web": [reviewed(number, day, repo="acme/web") for number in range(30, 50)],
        }
        self.refresh()
        self.assertEqual(self.figures()[2], 10)
        self.github.failing_repository = "acme/app"
        self.refused()
        self.assertEqual(self.figures()[2], 10)

    def test_a_repository_that_cannot_be_searched_at_first_does_not_stop_the_others(self) -> None:
        day = datetime.now(UTC) - timedelta(days=7)
        self.github.history = {
            "reviewed-by:@me": [reviewed(1, day), reviewed(2, day, repo="acme/web")],
            "repo:acme/web": [reviewed(number, day, repo="acme/web") for number in range(30, 50)],
        }
        self.github.failing_repository = "acme/app"
        self.assertIn("Bad Gateway", self.refused())
        self.assertEqual(self.figures()[2], 5)


if __name__ == "__main__":
    unittest.main()
