"""The saved copies of issues' pages, over HTTP, on the server review_case.py runs: read after a fetch, shown when GitHub
can't be asked, and deleted in time."""

from __future__ import annotations

import json
import json
import re
import threading
from typing import Any
from unittest import mock

from ghtracker.github.command import FetchError

from .review_case import ME, SAML, not_answered
from .test_issue_changes import ChangeCase
from .test_issues import IssueCase
from .test_server import wait_for
from .test_triage import blocked_by, linked

OFFLINE = "error connecting to api.github.com"
_DAY = 24 * 60 * 60
_TIMED_OUT = "Something went wrong while executing your query. This may be the result of a timeout."


class SavedIssueCase(IssueCase):
    def add(self, number: int, **page: Any) -> None:
        """An open issue of one of your repositories, on the list and with a page."""
        self.add_issue(number, title=f"Issue {number}")
        self.add_issue_page(number, **page)

    def page(self, number: int = 1, repo: str = "acme/app") -> str:
        status, body = self.get(f"/issue/{repo}/{number}")
        self.assertEqual(status, 200, body)
        return body

    def offline_page(self, number: int = 1, repo: str = "acme/app") -> str:
        """The issue's page while GitHub can't be reached."""
        self.github.down = OFFLINE
        try:
            return self.page(number, repo)
        finally:
            self.github.down = None

    def copy_note(self, page: str) -> str:
        """What the page says when it shows a saved copy; empty when it doesn't."""
        found = re.search(r'<div id="saved-copy">(.*?)</div>', page, re.DOTALL)
        assert found is not None
        return found[1]


_BAD_GATEWAY = FetchError("gh: Bad Gateway (HTTP 502)")


def _graphql_error(reason: str) -> FetchError:
    """How gh says that GitHub's GraphQL API answered with an error alone: without a status."""
    return FetchError(f"gh: {reason}", json.dumps({"data": None, "errors": [{"message": reason}]}).encode())


def _raise(error: Exception) -> None:
    raise error


def _fail(numbers: list[int]) -> None:
    raise _BAD_GATEWAY


class FetchedTests(SavedIssueCase):
    def test_an_issue_on_the_list_opens_without_a_connection(self) -> None:
        self.add(1, bodyHTML="<p>It breaks</p>")
        self.refresh()
        page = self.offline_page()
        self.assertIn("<p>It breaks</p>", page)
        self.assertRegex(self.copy_note(page), rf'Saved copy.*<time class="rel" datetime="[^"]+">.*{OFFLINE}')
        self.assertEqual(self.copy_note(self.page()), "")

    def test_every_one_is_read_50_at_a_time_also_those_elsewhere(self) -> None:
        for number in range(1, 111):
            self.add(number)
        self.add_involving_issue(1)
        self.add_issue_page(1, "other/tool", bodyHTML="<p>Elsewhere</p>")
        self.refresh()
        self.assertEqual([len(numbers) for numbers in self.github.page_reads], [50, 50, 11])
        self.assertIn("<p>Elsewhere</p>", self.offline_page(1, "other/tool"))
        self.offline_page(110)

    def test_the_list_does_not_wait_for_them(self) -> None:
        self.add(1)
        may_answer = threading.Event()
        self.addCleanup(may_answer.set)
        self.github.on_pages_read = lambda numbers: may_answer.wait(30)
        self.store.refresh()
        status, page = self.get("/?view=issues")
        self.assertEqual(status, 200)
        self.assertIn('data-ref="acme/app#1"', page)
        self.assertFalse(may_answer.is_set())

    def test_a_failure_there_hides_nothing_else(self) -> None:
        for number in range(1, 61):
            self.add(number)
        self.github.on_pages_read = lambda numbers: _fail(numbers) if 1 in numbers else None
        self.refresh()
        self.assertEqual(self.banner(), "")
        self.assertEqual(len(self.cached()), 60)
        self.offline_page(60)  # Read after the batch that failed.
        self.github.down = OFFLINE
        self.assertEqual(self.get("/issue/acme/app/1")[0], 502)

    def test_a_batch_that_github_gives_up_on_is_read_in_smaller_ones(self) -> None:
        """As it does of one with too many long issues."""
        for number in range(1, 61):
            self.add(number)
        for error in (_BAD_GATEWAY, _graphql_error(_TIMED_OUT)):
            with self.subTest(str(error)):
                self.start_over()
                self.github.page_reads.clear()
                self.github.on_pages_read = mock.Mock(side_effect=lambda numbers, error=error: _raise(error) if len(numbers) > 10 else None)
                self.refresh()
                self.assertEqual([len(numbers) for numbers in self.github.page_reads], [50, 10, 10, 10, 10, 10, 10])
                for number in (1, 50, 60):
                    self.offline_page(number)

    def test_after_another_failure_nothing_more_is_asked_until_the_next_fetch(self) -> None:
        for number in range(1, 111):
            self.add(number)
        for error in (FetchError(OFFLINE), not_answered(401, "Bad credentials"), not_answered(403, SAML), _graphql_error("API rate limit exceeded")):
            with self.subTest(str(error)):
                self.start_over()
                self.github.page_reads.clear()
                self.github.on_pages_read = mock.Mock(side_effect=error)
                self.refresh()
                self.assertEqual([len(numbers) for numbers in self.github.page_reads], [50])
                self.github.page_reads.clear()
                self.github.on_pages_read = lambda numbers: None
                self.refresh()
                self.assertEqual([len(numbers) for numbers in self.github.page_reads], [50, 50, 10])
                for number in (1, 60, 110):
                    self.offline_page(number)

    def test_also_in_the_middle_of_the_smaller_ones(self) -> None:
        for number in range(1, 111):
            self.add(number)
        self.github.on_pages_read = lambda numbers: _raise(_BAD_GATEWAY if len(numbers) > 10 else FetchError(OFFLINE))
        self.refresh()
        self.assertEqual([len(numbers) for numbers in self.github.page_reads], [50, 10])

    def test_what_github_cuts_short_is_read_in_smaller_ones(self) -> None:
        """It answers then, but leaves parts of the issues out, and says so."""
        for number in range(1, 31):
            self.add(number)

        def cut_short(numbers: list[int]) -> None:
            if len(numbers) > 10:
                pages = [self.github.issue_pages[("acme/app", number)] for number in numbers]
                nodes = [page | self.github._asked_of_an_issue(page) | {"title": "Cut short"} for page in pages]
                errors = [{"path": ["nodes", at, "parent"], "message": "Resource limits for this query exceeded."} for at in range(1, len(numbers))]
                raise FetchError("gh: Resource limits for this query exceeded.", json.dumps({"data": {"viewer": {"login": ME}, "nodes": nodes}, "errors": errors}).encode())

        self.github.on_pages_read = cut_short
        self.refresh()
        self.assertEqual([len(numbers) for numbers in self.github.page_reads], [30, 10, 10, 9])
        first = self.github.page_reads[0][0]
        for number in range(1, 31):
            self.assertIn("<span>Cut short</span>" if number == first else f"<span>Issue {number}</span>", self.offline_page(number))

    def test_one_that_github_refuses_does_not_keep_the_others_from_being_saved(self) -> None:
        self.add(1)
        self.add_issue(2)  # Without a page: GitHub says that it isn't there.
        self.refresh()
        self.offline_page(1)


class ChangedTests(ChangeCase, SavedIssueCase):
    """What is read again after the first time."""

    def setUp(self) -> None:
        super().setUp()
        self.add(1)
        self.add_issue(2, "ready-for-agent", **blocked_by(linked(1)))
        self.add_issue_page(2)
        self.fetch_later()
        self.assertEqual(sorted(sum(self.github.page_reads, [])), [1, 2])
        self.github.page_reads.clear()

    def test_none_when_nothing_changed(self) -> None:
        self.fetch_later()
        self.assertEqual(self.github.page_reads, [])

    def test_the_one_that_changed(self) -> None:
        self.github.change_issue("acme/app", 2, title="Renamed")
        self.fetch_later()
        self.assertEqual(self.github.page_reads, [[2]])
        self.assertIn("<span>Renamed</span>", self.offline_page(2))

    def test_one_that_github_does_not_date(self) -> None:
        self.github.close_issue("acme/app", 1)  # Its blocker: the row of #2 changes, its date doesn't.
        self.github.page_reads.clear()
        self.fetch_later()
        self.assertEqual(self.github.page_reads, [[2]])

    def test_one_that_was_not_saved(self) -> None:
        self.add_issue(3)  # Without a page yet.
        self.fetch_later()
        self.add_issue_page(3)
        self.github.page_reads.clear()
        self.fetch_later()
        self.assertEqual(self.github.page_reads, [[3]])

    def test_all_of_them_once_the_query_changes(self) -> None:
        self.change_queries()
        self.github.down = OFFLINE
        self.assertEqual(self.get("/issue/acme/app/1")[0], 502)  # The copy may lack what is read now.
        self.github.down = None
        self.fetch_later()
        self.assertEqual(sorted(sum(self.github.page_reads, [])), [1, 2])


class StoppedTests(SavedIssueCase):
    def test_the_next_fetch_goes_on_from_what_was_saved(self) -> None:
        for number in range(1, 111):
            self.add(number)
        reached, may_answer = threading.Event(), threading.Event()
        stuck: list[threading.Thread] = []  # The one that reads for the server that gets stopped.

        def never_again(numbers: list[int]) -> None:
            """From its second batch on, it gets no answer."""
            if not stuck and 1 not in numbers:
                stuck.append(threading.current_thread())
                reached.set()
            if threading.current_thread() in stuck:
                may_answer.wait(30)
                _fail(numbers)

        self.github.on_pages_read = never_again
        self.store.refresh()
        self.assertTrue(reached.wait(10))
        self.start_with(self.database.path)  # Another server on what this one saved.
        self.addCleanup(may_answer.set)  # First of all: what cleans up waits for that thread.
        self.offline_page(50)
        self.github.page_reads.clear()
        self.store.refresh()
        for thread in threading.enumerate():
            if thread.name == "saved-issues" and thread not in stuck:
                thread.join(30)
        self.assertEqual(sorted(sum(self.github.page_reads, [])), list(range(51, 111)))


class OpenedTests(SavedIssueCase):
    def test_one_that_is_not_on_the_lists_is_saved_once_opened(self) -> None:
        self.add_issue_page(7, bodyHTML="<p>Closed long ago</p>", state="CLOSED")
        self.page(7)
        page = self.offline_page(7)
        self.assertIn("<p>Closed long ago</p>", page)
        self.assertIn(OFFLINE, self.copy_note(page))

    def test_what_github_answers_is_shown_and_saved(self) -> None:
        self.add_issue_page(7)
        self.page(7)
        self.github.change_issue("acme/app", 7, title="Renamed")
        self.assertIn("<span>Renamed</span>", self.page(7))
        self.assertIn("<span>Renamed</span>", self.offline_page(7))

    def test_the_copy_shows_when_github_is_slow_and_the_answer_is_saved_all_the_same(self) -> None:
        self.add_issue_page(7)
        self.page(7)
        self.github.change_issue("acme/app", 7, title="Renamed")
        may_answer = threading.Event()
        self.addCleanup(may_answer.set)
        self.github.on_page_read = lambda number: may_answer.wait(30)
        with mock.patch("ghtracker.github.saved_issues._ANSWER_WAIT_SECONDS", 0.05):
            page = self.page(7)
        self.assertIn("<span>Issue 7</span>", page)
        self.assertIn("GitHub didn’t answer within 0.05 seconds.", self.copy_note(page))
        may_answer.set()
        wait_for("issue")
        self.assertIn("<span>Renamed</span>", self.offline_page(7))

    def test_the_copy_shows_when_github_refuses_or_fails(self) -> None:
        self.add_issue_page(7)
        self.page(7)
        for error, why in ((not_answered(403, SAML), SAML), (not_answered(502, "Bad Gateway"), "Bad Gateway")):
            with self.subTest(why), mock.patch.object(self.github, "on_page_read", mock.Mock(side_effect=error)):
                page = self.page(7)
                self.assertIn("<span>Issue 7</span>", page)
                self.assertIn(why, self.copy_note(page))

    def test_a_copy_that_cannot_be_read_is_replaced(self) -> None:
        self.add_issue_page(7)
        for damaged in (b"{\xff}", "{", "{}"):
            with self.subTest(damaged):
                self.page(7)
                self.rewrite("issue_pages", lambda _, damaged=damaged: damaged)  # type: ignore[misc]
                self.assertEqual(self.copy_note(self.page(7)), "")
                self.assertIn("<span>Issue 7</span>", self.offline_page(7))

    def test_none_shows_once_github_says_there_is_no_such_issue(self) -> None:
        self.add_issue_page(7)
        self.page(7)
        del self.github.issue_pages[("acme/app", 7)]
        status, page = self.get("/issue/acme/app/7")
        self.assertEqual(status, 404)
        self.assertIn("Could not resolve to an issue or pull request with the number of 7.", page)
        self.assertNotIn("Issue 7", page)
        self.github.down = OFFLINE
        status, page = self.get("/issue/acme/app/7")
        self.assertEqual(status, 502)
        self.assertNotIn("Issue 7", page)

    def test_an_older_answer_that_arrives_later_does_not_replace_it(self) -> None:
        self.add(1)
        reached, may_answer = threading.Event(), threading.Event()

        def late(numbers: list[int]) -> None:
            reached.set()
            may_answer.wait(30)

        self.github.on_pages_read = late
        self.store.refresh()
        self.addCleanup(may_answer.set)
        self.assertTrue(reached.wait(10))
        self.github.change_issue("acme/app", 1, title="Renamed")
        self.page()
        may_answer.set()
        wait_for("saved-issues")
        self.assertIn("<span>Renamed</span>", self.offline_page())

    def test_without_a_copy_the_page_waits_and_says_what_went_wrong(self) -> None:
        self.add_issue_page(7)
        may_answer = threading.Event()
        self.addCleanup(may_answer.set)

        def slow(number: int) -> None:
            may_answer.wait(0.2)  # Longer than a copy would be waited for.
            raise not_answered(502, "Bad Gateway")

        self.github.on_page_read = slow
        with mock.patch("ghtracker.github.saved_issues._ANSWER_WAIT_SECONDS", 0.05):
            status, page = self.get("/issue/acme/app/7")
        self.assertEqual(status, 502)
        self.assertIn("The issue can’t be shown.", page)
        self.assertIn("Bad Gateway", page)

    def test_your_drafts_show_and_are_kept_and_sending_asks_github(self) -> None:
        self.add(1, viewerCanUpdate=True)
        self.refresh()
        self.assertEqual(self.post("/issue/acme/app/1/text", {"title": "Issue 1", "body": "On it", "was": [""]}), (200, {}))
        self.github.down = OFFLINE
        page = self.page()
        self.assertIn(">\nOn it</textarea>", page)
        self.assertEqual(self.post("/issue/acme/app/1/text", {"title": "Issue 1", "body": "On it today", "was": ["On it"]}), (200, {}))
        self.assertIn(">\nOn it today</textarea>", self.page())
        status, answer = self.post("/issue/acme/app/1/comment", {"title": "Issue 1", "body": "On it today", "was": ["On it today"]})
        self.assertEqual((status, answer), (409, {"error": f"GitHub can’t be reached: {OFFLINE}"}))
        self.assertIn(">\nOn it today</textarea>", self.page())
        self.assertEqual(self.github.sent, [])


class KeptTests(ChangeCase, SavedIssueCase):
    """For how long a copy stays, as the fetch after that time shows. Opening one offline counts as opening it, so each is
    looked for once."""

    def setUp(self) -> None:
        super().setUp()
        for number in (1, 2, 3):
            self.add(number)
        self.fetch_later()

    def days_later(self, days: float) -> None:
        self.fetch_later(days * _DAY)

    def is_there(self, number: int) -> bool:
        self.github.down = OFFLINE
        try:
            return self.get(f"/issue/acme/app/{number}")[0] == 200
        finally:
            self.github.down = None

    def test_while_its_issue_is_on_the_lists(self) -> None:
        self.days_later(100)
        self.assertTrue(self.is_there(1))

    def test_two_weeks_after_its_issue_left_the_lists(self) -> None:
        self.days_later(100)
        for number in (1, 2):
            self.github.close_issue("acme/app", number)
        self.fetch_later()
        self.days_later(13.9)
        self.assertTrue(self.is_there(1))
        self.days_later(0.2)
        self.assertFalse(self.is_there(2))

    def test_two_weeks_after_it_was_last_opened_if_that_is_later(self) -> None:
        for number in (1, 2):
            self.github.close_issue("acme/app", number)
        self.add_issue_page(7)  # Never on the lists.
        self.add_issue_page(8)
        for number in (7, 8):
            self.page(number)
        self.fetch_later()
        self.days_later(10)
        self.page(1)  # With GitHub's answer, or without.
        self.assertTrue(self.is_there(2))
        self.assertTrue(self.is_there(7))
        self.days_later(5)
        self.assertTrue(self.is_there(1))
        self.assertTrue(self.is_there(2))
        self.assertFalse(self.is_there(8))
        self.days_later(15)
        for number in (1, 2, 7):
            self.assertFalse(self.is_there(number))

    def test_two_weeks_after_it_left_the_lists_though_it_was_opened_there_before(self) -> None:
        self.page(1)
        self.github.close_issue("acme/app", 1)
        self.days_later(15)  # The server didn't run meanwhile, say.
        self.assertTrue(self.is_there(1))

    def test_one_that_is_back_on_the_lists_stays(self) -> None:
        self.github.close_issue("acme/app", 1)
        self.fetch_later()
        self.days_later(10)
        self.github.on_pages_read = _fail  # Only the copy from before it left is there.
        self.github.reopen_issue("acme/app", 1)
        self.fetch_later()
        self.days_later(10)
        self.assertTrue(self.is_there(1))
