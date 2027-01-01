"""What a fetch downloads besides the pull requests and the statistics, over HTTP, on the server review_case.py runs."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from unittest import mock

from ghtracker.followed import Followed
from ghtracker.github.command import FetchError, Gh
from ghtracker.github.store import Download, Fetched, Saved, Store

from .review_case import ReviewCase
from .test_server import fetched_at


class DownloadTests(ReviewCase):
    def setUp(self) -> None:
        super().setUp()
        self.answers: list[Fetched | FetchError] = [Fetched(b"[1]")]
        self.before: list[bytes | None] = []  # What it was given of the last time.
        self.may_answer = threading.Event()
        self.may_answer.set()
        self.numbers = Download("numbers", "the numbers", (), self.fetch_numbers, lambda fetched: json.loads(fetched.content))
        self.store = Store(self.github, self.database, self.config.cache_ttl_seconds, others=(self.numbers,))
        self.serve()

    def fetch_numbers(self, gh: Gh, followed: Followed, before: Saved | None, is_full: bool) -> Fetched:
        self.before.append(before.content if before else None)
        self.assertTrue(self.may_answer.wait(30))
        answer = self.answers.pop(0)
        if isinstance(answer, FetchError):
            raise answer
        return answer

    def numbers_saved(self) -> bytes | None:
        saved = self.store.saved(self.numbers)
        return saved.content if saved else None

    def banner(self) -> str:
        page = self.get("/?view=mine")[1]
        return page.split('<p class="error" role="alert">')[1].split("</p>")[0] if 'class="error"' in page else ""

    def test_the_page_does_not_wait_for_another_download(self) -> None:
        self.may_answer.clear()
        self.addCleanup(self.may_answer.set)
        status, page = self.get("/?view=mine")[:2]  # The very first fetch.
        self.assertEqual(status, 200)
        self.assertIn("data-refreshing", page)
        self.assertIsNone(self.store.saved(self.numbers))
        self.may_answer.set()
        self.store.refresh()
        self.assertEqual(self.numbers_saved(), b"[1]")

    def test_one_that_fails_is_named_and_leaves_the_others_alone(self) -> None:
        self.store.refresh()
        self.assertEqual(self.banner(), "")
        self.add_pull(7, self.origin.head, title="Meanwhile")
        self.github.listed["author:@me"] = [7]
        self.answers = [FetchError("no more numbers")]
        self.store.refresh()
        self.assertIn("Could not fetch the numbers: no more numbers.", self.banner())
        self.assertIn("Meanwhile", self.get("/?view=mine")[1])
        self.assertEqual(self.numbers_saved(), b"[1]")

    def test_it_gets_what_it_brought_the_last_time(self) -> None:
        self.answers = [Fetched(b"[1]"), Fetched(b"[1, 2]", "the third one is secret"), Fetched(b"not JSON")]
        self.store.refresh()
        self.store.refresh()
        self.assertIn("Could not fetch all the numbers: the third one is secret.", self.banner())
        self.store.refresh()
        self.assertEqual(self.before, [None, b"[1]", b"[1, 2]"])
        self.assertIn("Could not fetch the numbers: GitHub&#x27;s answer could not be read", self.banner())
        self.assertEqual(self.numbers_saved(), b"[1, 2]")

    def test_each_has_its_own_age(self) -> None:
        with fetched_at(1_000_000):
            self.store.refresh()
        self.answers = [FetchError("no more numbers")]
        self.store.refresh()
        self.assertLess((datetime.now(UTC) - self.store.snapshot().fetched_at).total_seconds(), 60)
        saved = self.store.saved(self.numbers)
        assert saved is not None
        self.assertEqual(saved.fetched_at, datetime.fromtimestamp(1_000_000, UTC))

    def test_one_with_a_query_is_fetched_again_once_it_changes(self) -> None:
        self.numbers = Download("numbers", "the numbers", ("search.graphql",), self.fetch_numbers, lambda fetched: json.loads(fetched.content))
        self.answers = [Fetched(b"[1]"), Fetched(b"[2]")]
        self.store = Store(self.github, self.database, 10**9, others=(self.numbers,))
        self.store.refresh()
        self.assertEqual(self.numbers_saved(), b"[1]")
        self.assertFalse(self.store.refresh_in_background_if_stale())
        with mock.patch.object(self.github, "digest", lambda *queries: "another"):
            self.assertIsNone(self.store.saved(self.numbers))
            self.store.refresh()
            self.assertEqual(self.before, [None, None])  # It may lack what the code now reads.
            self.assertEqual(self.numbers_saved(), b"[2]")
