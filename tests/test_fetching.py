"""What a fetch does to the list and to the statistics, over HTTP, on the server review_case.py runs."""

from __future__ import annotations

import json
import os
import threading
import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from unittest import mock

from .review_case import ME
from .test_drafts import DraftCase
from .test_merge import MergeCase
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
        for page in (self.get("/")[1], self.get("/?view=reviews")[1]):
            for section in page.split('<details class="lane"')[1:]:
                if f'data-review="/review/acme/app/{number}"' in section:
                    found.append(section.split('id="lane-')[1].split('"')[0])
        return found

    def row(self, number: int) -> str:
        """What the list says of it."""
        rows = [row for row in self.get("/")[1].split("<li ") if f'data-review="/review/acme/app/{number}"' in row]
        self.assertEqual(len(rows), 1)
        return rows[0]

    @contextmanager
    def running_fetch(self, skipping: int = 0) -> Iterator[None]:
        """What is done meanwhile happens after the fetch read the pull requests, and before it knows the answers. It skips
        that many of those reads first. The fetch has ended after that."""
        left = sum(1 for numbers in self.github.listed.values() if numbers) if skipping == 0 else 1
        run, lock, was_read, release = self.github.run, threading.Lock(), threading.Event(), threading.Event()

        def held_back(command: tuple[str, ...], stdin: bytes | None = None) -> bytes:
            nonlocal left, skipping
            answer = run(command, stdin)
            if any(part.startswith("query=") and part.endswith("/pulls.graphql") for part in command):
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
            (4, "/review/acme/app/4/reply", {"thread": "PRRT_200", "comment": 200, "body": "Because"}),
            (4, "/ask-again", {"url": "https://github.com/acme/app/pull/4"}),
            (5, "/review/acme/app/5/comment", {"body": "Because"}),
        ):
            with self.subTest(path):
                before = self.row(number)
                with self.running_fetch():
                    self.assertEqual(self.post(path, body)[0], 200)
                    after = self.row(number)
                    self.assertNotEqual(after, before)
                self.assertEqual(self.row(number), after)

    def test_the_rest_of_the_fetch_is_saved(self) -> None:
        self.add_pull(8, self.head, title="New")
        for path in self.build.glob("*.json"):
            os.utime(path, (1_000_000, 1_000_000))
        with self.running_fetch():
            self.approve()
            self.assertEqual(self.lanes(8), [])
            self.assertEqual(json.loads(self.get("/status")[1])["fetched_at"], "1970-01-12T13:46:40+00:00")
        self.assertEqual(self.lanes(8), ["review"])
        age = datetime.now(UTC) - datetime.fromisoformat(json.loads(self.get("/status")[1])["fetched_at"])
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


if __name__ == "__main__":
    unittest.main()
