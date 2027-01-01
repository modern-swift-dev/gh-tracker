"""How the pages talk to gh-tracker, in a real browser: `make test-ui` runs these, and `make test` doesn't, as they need
Playwright and its browser."""

from __future__ import annotations

import itertools
import json
import os
import re
import shutil
import struct
import subprocess
import threading
import time
import zlib
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest import mock
from uuid import uuid4

from playwright.sync_api import Browser, Dialog, Locator, Page, Route, expect, sync_playwright

from ghtracker.config import Agent, Preference, load_config
from ghtracker.drafts import NewIssue
from ghtracker.github.command import FetchError
from ghtracker.github.issues import ISSUES_ELSEWHERE, YOUR_ISSUES
from ghtracker.github.store import Store
from ghtracker.github.unpicked import UNPICKED_PULLS
from ghtracker.issues import Meaning
from ghtracker.launch import LaunchError
from ghtracker.review_app import PullKey
from ghtracker.runs import findings_path, record_run
from ghtracker.sending import NotSent

from .review_case import ME, Files, GitHub, ReviewCase, days_ago, issue_reference, opened, person, pull_reference, said, user
from .test_checks import log, step
from .test_conversation import UNANSWERED as NOT_FOUND
from .test_drafts import UNANSWERED as REVIEW_NOT_FOUND
from .test_drafts import BEING_SENT, NEW, OTHER_TAB, DraftCase
from .test_fetching import FetchCase
from .test_merge import MergeCase, based_on
from .test_preferences import PreferenceCase
from .test_triage import STATUSES, TODAY, actions_check, asking, check_run, comment, comments, connection, issue_node, linked, part_of, repository, requested, review, rollup
from .test_unpicked import open_pull
from .test_writes import UNANSWERED, UNREAD

SILENT = "gh-tracker doesn’t answer. Is it still running?"
SAVED = "Saved, only you see it"
CHANGED = "This changed on GitHub since you started, so nothing was sent. Replace it, or cancel."
NO_CONNECTION = "error connecting to api.github.com"
LABELS_SAVED = "GitHub can’t be reached: these labels were read just now."

expect.set_options(timeout=10_000)


def snooze(button: Locator) -> None:
    """Until something new."""
    button.click()
    button.page.get_by_role("menuitem", name="Until something new").click()


class UiCase(ReviewCase):
    browser: Browser

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        playwright = sync_playwright().start()
        cls.addClassCleanup(playwright.stop)
        cls.browser = playwright.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def open(self, address: str) -> Page:
        """In a browser that has never been there, and says yes to every question."""
        context = self.browser.new_context(base_url=f"http://127.0.0.1:{self.port}")
        self.addCleanup(context.close)
        page = context.new_page()
        page.on("dialog", lambda dialog: dialog.accept())
        page.goto(address)
        return page

    def restart(self) -> None:
        """As when you start gh-tracker again: the pages that are open have the old token."""
        self.token = uuid4().hex
        self.serve()

    def back_to_the_list(self, page: Page) -> None:
        """From the page of an issue, to one repository's, once the script made that the link's address."""
        back = page.get_by_role("link", name="← Issues")
        expect(back).to_have_attribute("href", re.compile("repo="))
        back.click()

    def before_the_scripts(self, page: Page, address: str, act: Callable[[], None]) -> None:
        """Opens that page, and does this before any of its scripts ran."""
        held: list[Route] = []
        page.route("**/assets/*.js", held.append)
        page.goto(address, wait_until="commit")
        act()
        self.assertEqual(page.evaluate("document.readyState"), "loading")
        page.route("**/assets/*.js", lambda route: route.continue_())  # Takes the place of the other.
        for route in held:
            route.continue_()
        page.wait_for_load_state()

    def mark(self, page: Page) -> None:
        """A reload takes the mark away."""
        page.evaluate("document.body.dataset.isSame = ''")

    def come_back(self, page: Page) -> None:
        """The page then checks, as it does every minute."""
        with page.expect_response("**/status"):
            page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")


class ListTests(UiCase, MergeCase):
    def test_merging_after_a_restart(self) -> None:
        self.mine(1)
        self.mine(2)
        self.refresh()
        pages = [self.open("/review/acme/app/1"), self.open("/?view=mine")]
        self.restart()
        for number, page in enumerate(pages, 1):
            button = page.locator(f'[data-review$="/{number}"] .merge-button')
            button.click()
            page.get_by_role("button", name="Merge on GitHub").click()
            expect(button).to_have_count(0)
        self.assertEqual([sent["number"] for sent in self.github.sent if sent["operation"] == "merge"], [1, 2])

    def test_another_site_cannot_show_the_list_in_a_frame(self) -> None:
        self.mine(1)
        self.refresh()
        page = self.open(f"http://localhost:{self.port}/assets/requests.js")  # Another origin than the list's.
        with page.expect_console_message(lambda message: "frame-ancestors" in message.text, timeout=10_000):
            page.set_content(f'<iframe src="http://127.0.0.1:{self.port}/"></iframe>')
        expect(page.frame_locator("iframe").locator(".merge-button")).to_have_count(0)

    def test_moving_after_a_restart(self) -> None:
        for address in ("/?view=mine", "/review/acme/app/2"):
            with self.subTest(address):
                self.github.sent.clear()
                self.github.listed["author:@me"].clear()
                self.left()
                page = self.open(address)
                self.restart()
                page.locator(".move-button").click()
                expect(page.locator(".move-button")).to_have_count(0)
                self.assertEqual(self.github.sent, [{"operation": "move", "number": 2, "base": "main"}])

    def to_ask_again(self) -> Page:
        """The list, with one of yours whose reviewer can be asked again."""
        self.mine(1, reviewDecision="CHANGES_REQUESTED", mergeStateStatus="BLOCKED", reviews={"nodes": [review("alice", "CHANGES_REQUESTED", on="c1")]}, reviewRequests=asking())
        self.refresh()
        return self.open("/?view=mine")

    def test_a_button_after_a_restart(self) -> None:
        page = self.to_ask_again()
        self.restart()
        page.locator(".ask-again").click()
        expect(page.locator(".ask-again")).to_have_count(0)
        self.assertEqual([sent["reviewers"] for sent in self.github.sent], [["alice"]])

    def test_a_page_that_is_behind_acts_on_what_it_shows(self) -> None:
        page = self.to_ask_again()
        page.locator("#q").fill("Mine")  # It doesn't reload meanwhile.
        self.github.nodes[1]["reviews"]["nodes"].append(review("bob", "CHANGES_REQUESTED", on="c1", at="2026-12-02T12:00:00Z"))
        self.refresh()
        snooze(page.locator(".snooze"))
        expect(page.locator(".ask-again")).to_contain_text("@alice, @bob")  # It reloaded.
        expect(page.locator(".snooze")).to_have_count(1)
        page.locator("#q").fill("Mine")
        self.github.nodes[1]["reviews"]["nodes"].append(review("carol", "CHANGES_REQUESTED", on="c1", at="2026-12-02T13:00:00Z"))
        self.refresh()
        page.locator(".ask-again").click()
        expect(page.locator(".ask-again")).to_contain_text("Ask @carol to")
        self.assertEqual([sent["reviewers"] for sent in self.github.sent], [["alice", "bob"]])
        snooze(page.locator(".snooze"))
        expect(page.locator(".wake")).to_have_count(1)

    def test_without_gh_tracker_a_button_can_be_used_again(self) -> None:
        self.mine()
        self.refresh()
        page = self.open("/?view=mine")
        self.stop()
        snooze(page.locator(".snooze"))
        expect(page.locator("#toast")).to_have_text(SILENT)
        page.locator(".merge-button").click()
        expect(page.locator("dialog.merging [role=alert]")).to_have_text(SILENT)
        page.get_by_role("button", name="Close").click()
        self.restart()
        snooze(page.locator(".snooze"))
        expect(page.locator(".wake")).to_have_count(1)

    def test_without_gh_tracker_a_merge_can_be_tried_again(self) -> None:
        self.mine()
        self.refresh()
        page = self.open("/?view=mine")
        page.locator(".merge-button").click()
        submit = page.get_by_role("button", name="Merge on GitHub")
        expect(submit).to_be_visible()
        self.stop()
        submit.click()
        expect(page.locator("dialog.merging .refusal")).to_have_text(SILENT)
        self.restart()
        submit.click()
        expect(page.locator(".merge-button")).to_have_count(0)
        self.assertEqual([sent["number"] for sent in self.github.sent if sent["operation"] == "merge"], [1])

    def late(self, answer: str | NotSent, number: int = 1) -> tuple[Page, Callable[[], None]]:
        """The list, where you cancelled a merge while it was read again. Also what makes that answer come: what to
        confirm, or an error."""
        form, asked, comes, is_first = self.app.merges.form, threading.Event(), threading.Event(), itertools.count()

        def read(key: PullKey, heads: Sequence[str]) -> str:
            if next(is_first):
                return form(key, heads)
            asked.set()
            comes.wait(20)
            if isinstance(answer, NotSent):
                raise answer
            return answer

        patched = mock.patch.object(self.app.merges, "form", read)
        patched.start()
        self.addCleanup(patched.stop)
        self.addCleanup(comes.set)
        page = self.open("/?view=mine")
        page.route("**/merge?*", lambda route: route.continue_())  # Without its cache: Chrome would hold back the next one until this one is answered.
        page.locator(f'[data-review$="/{number}"] .merge-button').click()
        self.assertTrue(asked.wait(20))  # Else what a test then puts in the place of `read` could be asked instead.
        page.get_by_role("button", name="Cancel").click()

        def arrive() -> None:
            with page.expect_response(lambda response: f"/{number}/merge?" in response.url):
                comes.set()
            page.wait_for_timeout(300)  # For the page to use it, if it does.

        return page, arrive

    def test_a_late_answer_does_not_replace_what_to_confirm(self) -> None:
        answers: tuple[str | NotSent, ...] = ("<form>Late</form>", NotSent("Late"))
        for number, answer in enumerate(answers, 1):
            with self.subTest(type(answer).__name__):
                self.github.sent.clear()
                self.mine(number)
                self.refresh()
                page, arrive = self.late(answer, number)
                page.locator(".merge-button").click()
                page.get_by_label("Rebase and merge").check()
                page.get_by_label("Delete the branch").uncheck()
                arrive()
                expect(page.get_by_label("Rebase and merge")).to_be_checked()
                expect(page.get_by_label("Delete the branch")).not_to_be_checked()
                page.get_by_role("button", name="Merge on GitHub").click()
                expect(page.locator(".merge-button")).to_have_count(0)
                self.assertEqual([(sent["operation"], sent["merge_method"]) for sent in self.github.sent], [("merge", "rebase")])

    def test_an_answer_that_was_cancelled_is_not_shown_in_place_of_the_next(self) -> None:
        self.mine()
        self.refresh()
        page, arrive = self.late("<form>Late</form>")
        waits = threading.Event()
        self.addCleanup(waits.set)
        form = self.app.merges.form
        with mock.patch.object(self.app.merges, "form", lambda key, heads: waits.wait(20) and form(key, heads)):
            page.locator(".merge-button").click()
            arrive()
            expect(page.locator("dialog.merging")).to_contain_text("Reading it again on GitHub…")
            waits.set()
            expect(page.get_by_label("Squash and merge")).to_be_checked()

    def test_a_late_answer_does_not_replace_what_a_merge_or_a_move_shows(self) -> None:
        for answer in ("<form>Late</form>", NotSent("Late")):
            with self.subTest(type(answer).__name__):
                self.github.listed["author:@me"].clear()
                self.left()
                self.mine(3)
                self.refresh()
                self.github.failed_merge = "It has a merge conflict."
                waits = threading.Event()
                self.addCleanup(waits.set)
                merge, change_base = self.app.merges.merge, self.app.merges.change_base
                page, arrive = self.late(answer, 3)
                with mock.patch.object(self.app.merges, "merge", lambda *sent: waits.wait(20) and merge(*sent)):
                    page.locator('[data-review$="/3"] .merge-button').click()
                    page.get_by_role("button", name="Merge on GitHub").click()
                    arrive()
                    expect(page.get_by_role("button", name="Merging…")).to_be_disabled()
                    waits.set()
                    expect(page.locator("dialog.merging form .refusal")).to_have_text("GitHub refused to merge it: It has a merge conflict.")
                waits.clear()
                page, arrive = self.late(answer, 3)
                with mock.patch.object(self.app.merges, "change_base", lambda *sent: waits.wait(20) and change_base(*sent)):
                    page.locator(".move-button").click()
                    arrive()
                    expect(page.locator("dialog.merging")).to_contain_text("Changing its base branch on GitHub…")
                    waits.set()
                    expect(page.locator(".move-button")).to_have_count(0)

    def test_a_refused_snooze_or_wake_leaves_the_list_as_it_is(self) -> None:
        for button in (".snooze", ".wake"):
            with self.subTest(button):
                self.github.listed["author:@me"].clear()
                self.mine()
                self.refresh()
                if button == ".wake":
                    self.assertEqual(self.press("snooze")[0], 200)
                page = self.open("/?view=mine")
                page.locator("#q").fill("Mine")
                self.mark(page)
                self.github.listed["author:@me"].clear()  # It is closed meanwhile.
                self.refresh()
                press = snooze if button == ".snooze" else Locator.click
                press(page.locator(button))
                expect(page.locator("#toast")).to_have_class("toast is-error")
                expect(page.locator(button)).to_be_enabled()
                expect(page.locator("body[data-is-same]")).to_have_count(1)
                expect(page.locator("#q")).to_have_value("Mine")

    def test_a_lost_answer_shows_the_list_as_it_is_now(self) -> None:
        page = self.to_ask_again()
        self.github.lost, self.github.lost_answer = {"requested_reviewers"}, "timed out"
        page.locator(".ask-again").click()
        expect(page.locator("#toast")).to_have_text(UNANSWERED)
        expect(page.locator(".ask-again")).to_have_count(0)

    def test_it_says_when_the_list_could_not_be_read_again(self) -> None:
        page = self.to_ask_again()
        self.github.lost, self.github.lost_answer = {"requested_reviewers"}, "timed out"
        self.github.on_write = lambda: setattr(self.github, "hidden", "Something went wrong")
        page.locator(".ask-again").click()
        expect(page.locator("#toast")).to_have_text(UNREAD)

    def to_read(self) -> Page:
        """The list, where #1 is ready to merge and #2 has a comment and a failing check to read."""
        self.config = replace(self.config, agents=(Agent("claude", "true"),))
        self.serve()
        self.mine(1)
        self.mine(2, commits=rollup("FAILURE", actions_check("test", 7)))
        self.github.discuss(2, 100, "alice", "Why?")
        self.github.jobs[70], self.github.logs[70] = {"steps": [step("Test", "01", "05", "failure")]}, log(("02", "It failed"))
        self.refresh()
        return self.open_marked()

    def open_marked(self) -> Page:
        page = self.open("/?view=mine")
        page.set_viewport_size({"width": 1280, "height": 2000})  # Nothing to scroll to: that closes the Run menu.
        page.evaluate("localStorage.setItem('ght-tips-off', '1')")  # They can cover what is clicked.
        page.reload()
        self.mark(page)
        return page

    def fetch_another(self) -> None:
        """In the background: the list has one more."""
        number = max(self.heads) + 1
        self.mine(number)
        self.refresh()

    def expect_offer(self, page: Page) -> None:
        expect(page.locator("#refresh")).to_have_text("Show new data")
        expect(page.locator("#refresh")).to_be_enabled()
        expect(page.locator("body[data-is-same]")).to_have_count(1)

    def expect_reload(self, page: Page) -> None:
        expect(page.locator("body:not([data-is-same])")).to_have_count(1)
        expect(page.locator(f'[data-review$="/{max(self.heads)}"]')).to_have_count(1)

    def test_new_data_shows_by_itself_when_you_do_nothing(self) -> None:
        page = self.to_read()
        self.fetch_another()
        self.come_back(page)
        self.expect_reload(page)

    def test_what_you_are_doing_holds_new_data_back_until_you_are_done(self) -> None:
        def click(selector: str) -> Callable[[Page], None]:
            return lambda page: page.locator(selector).click()

        def read_log(page: Page) -> None:
            page.locator(".checks-toggle").click()
            page.locator(".check-log summary").click()
            expect(page.locator(".check-log pre")).to_have_text("It failed")

        doing: dict[str, tuple[Callable[[Page], None], Callable[[Page], None]]] = {
            "dialog": (click('[data-review$="/1"] .merge-button'), click(".merging .cancel")),
            "menu": (click('[data-review$="/1"] .run'), lambda page: page.keyboard.press("Escape")),
            "filter": (lambda page: page.locator("#q").fill("mine"), lambda page: page.keyboard.press("Escape")),
            "section": (click('.tile[data-lane="checks"]'), click('.tile[data-lane="checks"]')),
            "comments": (click(".comments-toggle"), click(".comments-toggle")),
            "log": (read_log, click(".checks-toggle")),
        }
        page = self.to_read()
        for name, (begin, end) in doing.items():
            with self.subTest(name):
                page = self.open_marked()
                begin(page)
                self.fetch_another()
                self.come_back(page)
                self.expect_offer(page)
                self.come_back(page)
                self.expect_offer(page)
                end(page)
                self.come_back(page)
                self.expect_reload(page)

    def test_refresh_does_not_interrupt_what_you_do_meanwhile(self) -> None:
        page = self.to_read()
        self.mine(3)
        goes_on, refresh = threading.Event(), self.store.refresh
        self.addCleanup(goes_on.set)
        with mock.patch.object(self.store, "refresh", lambda: goes_on.wait(20) and refresh()):
            page.locator("#refresh").click()
            page.locator('[data-review$="/1"] .merge-button').click()
            expect(page.get_by_role("button", name="Merge on GitHub")).to_be_visible()
            goes_on.set()
            self.expect_offer(page)
        page.locator(".merging .cancel").click()
        page.locator("#refresh").click()
        self.expect_reload(page)

    def test_the_filter_comes_back_after_a_reload_you_asked_for(self) -> None:
        page = self.to_read()
        page.locator("#q").fill("mine 1")
        page.locator('.tile[data-lane="ready"]').click()
        self.fetch_another()
        self.come_back(page)
        self.expect_offer(page)
        page.locator("#refresh").click()
        self.expect_reload(page)
        expect(page.locator(".tile[aria-pressed=true] .name")).to_have_text("Ready to merge")
        page.locator(".tile[aria-pressed=true]").click()
        for button in (".snooze", ".wake"):
            expect(page.locator("#q")).to_have_value("mine 1")
            expect(page.locator(".pr:visible")).to_have_count(1)
            self.mark(page)
            press = snooze if button == ".snooze" else Locator.click
            press(page.locator(f'[data-review$="/1"] {button}'))
            self.expect_reload(page)
        page.locator("#q").focus()
        page.keyboard.press("Escape")
        page.reload()
        expect(page.locator("#q")).to_have_value("")
        expect(page.locator(".pr")).to_have_count(3)

    def start(self, page: Page) -> None:
        page.locator('[data-review$="/1"] .run').click()
        page.get_by_role("button", name="Review PR").click()

    def test_an_agent_that_is_starting_is_shown_until_it_failed(self) -> None:
        page = self.to_read()
        page.clock.install()
        fails = threading.Event()
        self.addCleanup(fails.set)

        def launch(*_: object) -> None:
            fails.wait(20)
            raise LaunchError("No app for it")

        with mock.patch("ghtracker.server.launch", launch):
            self.start(page)
            starting = page.locator('[data-review$="/1"] .agent-run')
            expect(starting).to_have_text("Review PR starting…")
            page.clock.run_for(60_000)
            expect(starting).to_be_visible()
            self.fetch_another()
            self.come_back(page)
            self.expect_offer(page)
            fails.set()
            expect(page.locator("#toast")).to_have_text("No app for it")
            expect(starting).to_have_count(0)
        self.come_back(page)
        self.expect_offer(page)  # You are reading why.
        page.clock.run_for(20_000)
        self.come_back(page)
        self.expect_reload(page)

    def test_the_list_you_ask_for_again_waits_for_an_agent_that_is_starting(self) -> None:
        def merge(page: Page) -> None:
            page.locator('[data-review$="/1"] .merge-button').click()
            page.get_by_role("button", name="Merge on GitHub").click()
            expect(page.locator(".merging")).to_be_hidden()

        def show_new_data(page: Page) -> None:
            self.fetch_another()
            self.come_back(page)
            page.locator("#refresh").click()

        asking: dict[str, Callable[[Page], None]] = {"snooze": lambda page: snooze(page.locator('[data-review$="/2"] .snooze')), "show": show_new_data, "merge": merge}
        self.to_read()
        for name, ask in asking.items():
            with self.subTest(name):
                page = self.open_marked()
                page.clock.install()
                fails = threading.Event()
                self.addCleanup(fails.set)
                with mock.patch("ghtracker.server.launch", lambda *_, fails=fails: self.fail_once(fails)):
                    self.start(page)
                    starting = page.locator('[data-review$="/1"] .agent-run')
                    expect(starting).to_be_visible()
                    ask(page)
                    expect(page.locator("#toast")).to_contain_text("still starting")
                    expect(starting).to_be_visible()
                    self.expect_offer(page)
                    fails.set()
                    expect(page.locator("#toast")).to_have_text("No app for it")
                page.clock.run_for(20_000)
                self.come_back(page)
                self.expect_reload(page)

    def fail_once(self, fails: threading.Event) -> None:
        fails.wait(20)
        raise LaunchError("No app for it")

    def test_a_section_that_emptied_is_not_focused_once_it_fills_again(self) -> None:
        self.mine(1)
        self.refresh()
        page = self.open("/?section=checks")
        expect(page.locator(".pr")).to_have_count(1)
        expect(page).to_have_url(re.compile("/\\?view=mine$"))

    def test_why_an_agent_did_not_start_waits_for_you(self) -> None:
        page = self.to_read()
        page.clock.install()
        page.evaluate("Object.defineProperty(document, 'visibilityState', { value: 'hidden', configurable: true })")
        with mock.patch("ghtracker.server.launch", side_effect=LaunchError("No app for it")):
            self.start(page)
            expect(page.locator("#toast")).to_have_text("No app for it")
        page.clock.run_for(60_000)
        expect(page.locator("#toast")).to_be_visible()
        page.evaluate("delete document.visibilityState")
        self.come_back(page)
        expect(page.locator("#toast")).to_be_visible()
        page.clock.run_for(20_000)
        expect(page.locator("#toast")).to_be_hidden()

    def test_an_agent_that_started_shows_as_running(self) -> None:
        page = self.to_read()
        page.clock.install()

        def launch(*_: object) -> None:
            self.running(1)

        with mock.patch("ghtracker.server.launch", launch):
            self.start(page)
            expect(page.locator("#toast")).to_contain_text("Review PR: started claude on #1")
        page.clock.run_for(7_000)
        expect(page.locator('[data-review$="/1"] .agent-run')).to_contain_text("Fix it running")


class OpenListTests(UiCase, FetchCase):
    """My Reviews left open, with #7, while the server or another tab changes what it shows."""

    def setUp(self) -> None:
        super().setUp()
        self.page = self.open("/?view=reviews")
        self.mark(self.page)

    def expect_reload(self) -> None:
        """Once, however often it checks."""
        self.come_back(self.page)
        expect(self.page.locator("body:not([data-is-same])")).to_have_count(1)
        self.expect_none()

    def expect_none(self) -> None:
        self.mark(self.page)
        for _ in range(2):
            self.come_back(self.page)
            self.page.wait_for_timeout(200)
        expect(self.page.locator("body[data-is-same]")).to_have_count(1)
        expect(self.page.locator("#refresh")).to_have_text("Refresh")

    def test_a_fetch_that_failed_in_part(self) -> None:
        for number in (8, 9):  # The same download fails both times.
            self.add_pull(number, self.head, title="New")
            self.github.teams = None
            self.store.refresh()
            self.expect_reload()
            expect(self.page.locator(f'[data-review$="/{number}"]')).to_have_count(1)
            expect(self.page.locator(".error")).to_contain_text("Could not fetch your teams")
        self.store.refresh()
        self.expect_none()  # Nothing else changed.
        self.github.teams = []
        self.store.refresh()
        self.expect_reload()
        expect(self.page.locator(".error")).to_have_count(0)

    def test_a_fetch_that_failed(self) -> None:
        self.github.down = "no network"
        self.store.refresh()
        self.expect_reload()
        expect(self.page.locator(".error")).to_contain_text("no network")
        self.store.refresh()
        self.expect_none()

    def test_the_same_failure_in_other_words(self) -> None:
        for reference in ("C0DE:1A2B", "C0DE:3C4D"):  # GitHub gives each request its own.
            self.github.down = f"Something went wrong. Please include `{reference}` when reporting this issue."
            self.store.refresh()
        self.expect_reload()
        self.github.down = "Something went wrong. Please include `C0DE:5E6F` when reporting this issue."
        self.store.refresh()
        self.expect_none()
        self.github.down = "no network"
        self.store.refresh()
        self.expect_reload()

    def test_a_mergeability_that_github_worked_out_again(self) -> None:
        def works_it_out(seconds: float) -> None:
            self.github.nodes[7]["mergeable"] = "MERGEABLE"

        self.github.teams = None  # So that the age of the data stays too.
        self.store.refresh()
        self.expect_reload()
        self.github.nodes[7]["mergeable"] = "UNKNOWN"
        with mock.patch.object(self.github, "wait", works_it_out):
            self.store.refresh()
        self.assertEqual(self.github.nodes[7]["mergeable"], "MERGEABLE")
        self.expect_none()

    def test_a_new_action(self) -> None:
        with mock.patch("ghtracker.server.open_in_editor"):
            self.assertEqual(self.post("/new-action", {"name": "Tidy up"})[0], 200)
        self.expect_reload()
        expect(self.page.locator("#run-menu [data-action]", has_text="Tidy up")).to_have_count(1)

    def test_a_fetch_that_changes_nothing_while_the_page_watches(self) -> None:
        self.github.down = "no network"
        self.store.refresh()
        self.expect_reload()
        with self.running_fetch_that_fails():
            self.come_back(self.page)
            expect(self.page.locator("#refresh")).to_have_text("Refreshing…")
        expect(self.page.locator("#refresh")).to_have_text("Refresh")
        expect(self.page.locator("#refresh")).to_be_enabled()
        self.expect_none()

    @contextmanager
    def running_fetch_that_fails(self) -> Iterator[None]:
        ends, run = threading.Event(), self.github.run
        with mock.patch.object(self.github, "run", lambda *command: ends.wait(20) and run(*command)):
            fetch = threading.Thread(target=self.store.refresh)
            fetch.start()
            try:
                yield
            finally:
                ends.set()
                fetch.join(20)

    def test_what_you_do_in_another_tab(self) -> None:
        url = {"url": "https://github.com/acme/app/pull/7"}
        done: dict[str, Callable[[], object]] = {
            "snooze": lambda: self.press("snooze", 7),
            "wake": lambda: self.post("/wake", url),
            "write": lambda: self.write("Why?"),
            "delete": lambda: self.write(""),
            "send": lambda: self.send("APPROVE"),
        }
        shown = {"snooze": ".wake", "wake": ".snooze", "write": ".pr :text('1 unsent comment')", "delete": ".pr:not(:has-text('unsent'))", "send": '[data-lane="following"] .pr'}
        for name, act in done.items():
            with self.subTest(name):
                self.mark(self.page)
                act()
                self.expect_reload()
                expect(self.page.locator(shown[name])).to_have_count(1)

    def test_what_the_list_does_not_show_leaves_it_alone(self) -> None:
        self.write("Why?")
        self.expect_reload()
        self.write("Why not?")
        self.get("/review/acme/app/7/details")
        self.expect_none()

    def test_the_tab_where_you_did_something_reloads_once(self) -> None:
        snooze(self.page.locator(".snooze"))
        expect(self.page.locator(".wake")).to_have_count(1)
        self.expect_none()
        self.page.locator(".lane:has(.wake) > summary").click()
        self.page.locator(".wake").click()
        expect(self.page.locator(".snooze")).to_have_count(1)
        self.expect_none()

        self.mine(1)
        self.refresh()
        self.page = self.open("/?view=mine")
        self.page.locator(".merge-button").click()
        self.page.get_by_role("button", name="Merge on GitHub").click()
        expect(self.page.locator(".merge-button")).to_have_count(0)
        self.expect_none()

    def test_after_a_restart(self) -> None:
        self.github.down = "no network"
        self.store.refresh()
        self.store = Store(self.github, self.database, self.config.cache_ttl_seconds)
        self.restart()
        self.expect_reload()
        self.store.refresh()
        self.expect_reload()
        expect(self.page.locator(".error")).to_contain_text("no network")
        self.press("snooze", 7)
        self.expect_reload()
        expect(self.page.locator(".wake")).to_have_count(1)


class PickTests(UiCase, FetchCase):
    """What you pick on the list: on My Reviews, #7 is by bob, #8 by carol and #9 by noisy, whose checks fail."""

    def setUp(self) -> None:
        super().setUp()
        self.add_pull(8, self.head, author=user("carol"), title="Theirs 8")
        self.add_pull(9, self.head, author=user("noisy"), title="Theirs 9", commits=rollup("FAILURE", check_run("build", "FAILURE")))
        self.refresh()

    def pick(self, page: Page, button: str, *values: str) -> None:
        """Opens that menu, clicks those and closes it."""
        page.locator(button).click()
        for value in values:
            page.locator(f'.pick-menu:popover-open input[value="{value}"]').click()
        page.locator(".pick-menu:popover-open .pick-done").click()

    def test_a_review_goes_back_to_the_list_you_came_from(self) -> None:
        for address in ("/?view=reviews&days=7&repo=acme%2Fapp&hide-author=carol&failing=hide", "/?view=reviews", "/"):
            with self.subTest(address):
                page = self.open(address)
                page.locator("#q").fill("e")
                title = page.locator(".pr .title").first if address == "/" else page.locator('[data-review$="/7"] .title')
                if address == "/":
                    self.mine(1)
                    self.refresh()
                    page.reload()
                title.click()
                expect(page.locator("#details h2").first).to_be_visible()  # It was read again.
                page.reload()
                expect(page.locator("#details h2").first).to_be_visible()
                page.locator(".back").click()
                expect(page).to_have_url(re.compile(re.escape(address) + r"[?&]q=e$"))

    def test_so_does_the_next_review(self) -> None:
        page = self.open("/?view=reviews&days=7")
        page.locator('[data-review$="/7"] .title').click()
        expect(page.locator(".file").first).to_be_visible()
        page.locator("#finish").click()
        page.locator("#finishing [name=verdict][value=APPROVE]").check()
        page.locator("#finishing form [type=submit]").click()
        page.locator("#finishing .sent a").click()
        expect(page).to_have_url(re.compile("/review/acme/app/[89]$"))
        expect(page.locator(".back")).to_have_attribute("href", "/?view=reviews&days=7")  # Once the page's script has run.
        page.locator(".back").click()
        expect(page).to_have_url(re.compile(r"/\?view=reviews&days=7$"))

    def test_a_review_opened_directly_goes_to_the_plain_list(self) -> None:
        page = self.open("/review/acme/app/7")
        expect(page.locator("#details h2").first).to_be_visible()
        page.locator(".back").click()
        expect(page).to_have_url(re.compile(r":\d+/$"))

    def test_someone_new_shows_though_you_hid_an_author(self) -> None:
        page = self.open("/?view=reviews")
        self.pick(page, "#authors", "noisy")
        expect(page).to_have_url(re.compile(r"\?view=reviews&hide-author=noisy$"))
        expect(page.locator("#authors strong")).to_have_text("All but @noisy")
        expect(page.locator(".pr")).to_have_count(2)
        expect(page.locator(".headline")).to_have_text("2 pull requests need you.")
        self.add_pull(10, self.head, author=user("dave"), title="Theirs 10")
        self.refresh()
        self.come_back(page)
        expect(page.locator(".pr")).to_have_count(3)
        expect(page.locator(".headline")).to_have_text("3 pull requests need you.")
        expect(page.locator(".views [aria-current] .count")).to_have_text("3")
        self.pick(page, "#authors")
        expect(page.locator(".pr")).to_have_count(3)
        self.pick(page, "#authors", "bob", "carol", "dave")
        expect(page.locator(".pr")).to_have_count(0)
        expect(page.locator("#authors strong")).to_have_text("All but 4")
        page.locator("#authors").click()
        page.locator("#author-all").check()
        page.locator("#author-done").click()
        expect(page).to_have_url(re.compile(r"\?view=reviews$"))
        expect(page.locator(".pr")).to_have_count(4)

    def leave(self, page: Page, name: str) -> None:
        match name:
            case "period":
                page.locator("#days").select_option("90")
            case "failing":
                page.locator("#hide-failing").click()
            case "repositories":
                self.pick(page, "#repos", "acme/app")
            case "authors":
                self.pick(page, "#authors", "noisy")

    def expect_as_opened(self, page: Page) -> None:
        """The controls of the plain My Reviews."""
        expect(page.locator("#days")).to_have_value("30")
        expect(page.locator("#hide-failing")).not_to_be_checked()
        for menu, boxes, is_ticked in (("repo", 1, False), ("author", 3, True)):
            expect(page.locator(f"#{menu}-all")).to_be_checked()
            self.assertFalse(page.locator(f"#{menu}-all").evaluate("(box) => box.indeterminate"))
            self.assertEqual([box.is_checked() for box in page.locator(f'[name="{menu}"]').all()], [is_ticked] * boxes)
        self.mark(page)
        self.pick(page, "#repos")
        self.pick(page, "#authors")
        page.wait_for_timeout(300)
        expect(page.locator("body[data-is-same]")).to_have_count(1)
        expect(page).to_have_url(re.compile(r"/\?view=reviews$"))

    def test_after_back_the_controls_show_what_the_page_uses(self) -> None:
        for name in ("period", "failing", "repositories", "authors"):
            with self.subTest(name):
                page = self.open("/?view=reviews")
                with page.expect_navigation():
                    self.leave(page, name)
                page.go_back()
                self.expect_as_opened(page)

    def test_so_they_do_when_the_browser_had_kept_the_page(self) -> None:
        """The browser that runs these tests keeps none. One that does shows the page as you left it, and tells it so."""
        page = self.open("/?view=reviews")
        page.route("**/?*", lambda route: route.fulfill(status=204))  # It stays, with what was picked.
        for name in ("period", "failing", "repositories", "authors"):
            with self.subTest(name):
                self.leave(page, name)
                page.evaluate("dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }))")
                self.expect_as_opened(page)

    def test_so_they_do_when_the_browser_puts_the_picks_back_before_the_page_starts(self) -> None:
        """As Safari does, and the browser that runs these tests doesn't."""
        page = self.open("/?view=reviews")
        page.add_init_script("""
            const restorer = new MutationObserver(() => {
                for (const box of document.querySelectorAll('[name="repo"], [name="author"]')) box.checked = !box.defaultChecked;
            });
            restorer.observe(document, { childList: true, subtree: true });
            addEventListener("DOMContentLoaded", () => restorer.disconnect());
        """)
        page.reload()
        self.expect_as_opened(page)

    def test_stacks_folded_in_two_tabs_stay_folded(self) -> None:
        for bottom in (1, 3):
            self.mine(bottom)
            self.mine(bottom + 1, **based_on(bottom, f"topic-{bottom}"))
        self.refresh()
        one = self.open("/?view=mine")
        other = one.context.new_page()
        other.goto("/?view=mine")
        for page, number in ((one, 1), (other, 3)):
            page.locator(f'.stack:has([data-review$="/{number}"]) .stack-head').click()
        one.reload()
        expect(one.locator(".stack details:not([open])")).to_have_count(2)
        one.locator('.stack:has([data-review$="/3"]) .stack-head').click()
        other.reload()
        expect(other.locator(".stack details:not([open])")).to_have_count(1)


class IssuesViewTests(UiCase):
    """The Issues view, which leaves out the statistics that app.js looks for."""

    def setUp(self) -> None:
        super().setUp()
        self.errors: list[str] = []
        self.addCleanup(lambda: self.assertEqual(self.errors, []))

    def open_issues(self, address: str = "/?view=issues") -> Page:
        context = self.browser.new_context(base_url=f"http://127.0.0.1:{self.port}")
        self.addCleanup(context.close)
        page = context.new_page()
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.goto(address)
        return page

    def shown(self, page: Page) -> list[str]:
        return [str(ref) for ref in page.locator(".issue:visible").evaluate_all("(rows) => rows.map((row) => row.dataset.ref)")]

    def test_the_filter_and_the_tiles(self) -> None:
        self.add_issue(1, "ready-for-human", title="Fix the login")
        self.add_issue(12, "ready-for-agent", "area: api", title="Speed up")
        self.add_issue(3, "needs-info", repo="acme/lib", author=user("alice"))
        self.refresh()
        page = self.open_issues()
        for text, found in {
            "login": ["acme/app#1"], "area: api": ["acme/app#12"], "@alice": ["acme/lib#3"], "https://github.com/acme/app/issues/1": ["acme/app#1"],
            " github.com/acme/app/issues/12#issuecomment-1 ": ["acme/app#12"],
        }.items():
            with self.subTest(text):
                page.locator("#q").fill(text)
                self.assertEqual(self.shown(page), found)
        page.locator("#q").fill("nothing like it")
        expect(page.locator("#empty p")).to_have_text("No issues match this filter.")
        expect(page.locator("#empty")).to_be_visible()
        page.locator("#q").fill("")
        page.locator('.tile[data-lane="issue-waiting"]').click()
        self.assertEqual(self.shown(page), ["acme/lib#3"])
        self.assertIn("section=issue-waiting", page.url)
        page.reload()
        self.assertEqual(self.shown(page), ["acme/lib#3"])

    def test_a_repository_is_picked_from_the_menu(self) -> None:
        self.add_issue(1)
        self.add_issue(3, repo="acme/lib")
        self.refresh()
        page = self.open_issues("/?view=issues&days=7")
        page.locator("#repos").click()
        page.locator('#repo-menu input[value="acme/lib"]').check()
        page.locator("#repo-done").click()
        expect(page.locator(".issue")).to_have_count(1)
        self.assertIn("repo=acme%2Flib", page.url)
        self.assertIn("days=7", page.url)

    def test_an_issue_is_snoozed_and_unsnoozed_from_its_row(self) -> None:
        self.add_issue(1, "ready-for-human")
        self.add_issue(2, "needs-info")
        self.refresh()
        page = self.open_issues()
        waiting = page.locator('.lane[data-lane="issue-waiting"]')
        waiting.locator("> summary").click()
        expect(waiting.locator(".snooze")).to_have_count(0)
        snooze(page.locator(".issue .snooze"))
        snoozed = page.locator('.lane[data-lane="issue-snoozed"]')
        expect(page.locator('.tile[data-lane="issue-snoozed"] .count')).to_have_text("1")
        expect(page.locator(".headline")).to_contain_text("Nothing needs you")
        snoozed.locator("> summary").click()
        snoozed.locator(".wake").click()
        expect(page.locator('.lane[data-lane="issue-you"] .snooze')).to_be_visible()
        expect(snoozed).to_have_count(0)

    def test_it_shows_the_issues_once_they_are_fetched(self) -> None:
        self.add_issue(1)
        may_answer = threading.Event()
        self.addCleanup(may_answer.set)
        self.github.on_issues_read = lambda: may_answer.wait(30)
        page = self.open_issues()
        expect(page.locator("main")).to_contain_text("Fetching your issues…")
        may_answer.set()
        expect(page.locator(".issue")).to_have_count(1)

    def test_a_row_opens_on_the_comments_that_wait(self) -> None:
        self.add_issue(1, **comments(("alice", "Why?")))
        self.refresh()
        page = self.open_issues()
        toggle, panel = page.locator(".issue .comments-toggle"), page.locator(".issue .panel")
        expect(panel).to_be_hidden()
        toggle.click()
        expect(panel).to_contain_text("Why?")
        expect(toggle).to_have_attribute("aria-expanded", "true")

    def test_the_period_narrows_the_issues_elsewhere(self) -> None:
        self.add_issue(1)
        self.add_involving_issue(2, updated=(TODAY - timedelta(days=20)).isoformat())
        self.refresh()
        page = self.open_issues()
        expect(page.locator(".issue")).to_have_count(2)
        page.locator("#days").select_option("7")
        expect(page.locator(".issue")).to_have_count(1)

    def test_no_tip_points_at_a_row_as_at_a_pull_request(self) -> None:
        self.add_issue(1)
        self.refresh()
        page = self.open_issues()
        titles = []
        while page.locator("#tip").is_visible():
            titles.append(page.locator("#tip-title").inner_text())
            expect(page.locator(".issue .tip-target, .issue.tip-target")).to_have_count(0)
            page.locator("#tip-next").click()
        self.assertEqual(titles, ["Four views", "Most urgent first", "Find one quickly", "Narrow it down", "Period", "How fresh the data is", "More as you go"])

    def test_the_filter_shows_matching_sub_issues_under_their_parent(self) -> None:
        plan = part_of(100, total=3, title="The plan")
        self.add_issue(1, "ready-for-agent", title="Parse the file", **plan)
        self.add_issue(2, "ready-for-agent", title="Write the file", **plan)
        self.add_issue(3, "delayed", title="Parse it back", **plan)
        self.add_issue(4, "ready-for-agent", title="Plan a release")
        self.refresh()
        page = self.open_issues()
        heads = page.locator(".family-head:visible")
        agents = page.locator('.tile[data-lane="issue-agents"] .count')
        for text, found, groups, count in (
            ("write", ["acme/app#2"], 1, "1"),
            ("parse", ["acme/app#1", "acme/app#3"], 2, "1"),  # The blocked one's group unfolds.
            ("the plan", ["acme/app#1", "acme/app#2", "acme/app#3"], 2, "2"),
            ("plan", ["acme/app#1", "acme/app#2", "acme/app#4", "acme/app#3"], 2, "3"),
            ("https://github.com/acme/app/issues/100", ["acme/app#1", "acme/app#2", "acme/app#3"], 2, "2"),
            ("nothing like it", [], 0, "0"),
        ):
            with self.subTest(text):
                page.locator("#q").fill(text)
                self.assertCountEqual(self.shown(page), found)
                expect(heads).to_have_count(groups)
                expect(agents).to_have_text(count)
        page.locator("#q").fill("")
        self.assertCountEqual(self.shown(page), ["acme/app#1", "acme/app#2", "acme/app#4"])  # Blocked is folded again.
        page.locator('.lane[data-lane="issue-blocked"] > summary').click()
        expect(page.locator(".family.folds details:not([open])")).to_have_count(1)  # What the filter unfolded wasn't remembered.

    def test_a_blocked_group_you_unfold_stays_unfolded(self) -> None:
        self.add_issue(1, "delayed", **part_of(100, total=2))
        self.add_issue(2, "ready-for-agent", **part_of(100, total=2))
        self.refresh()
        page = self.open_issues()
        blocked = page.locator('.lane[data-lane="issue-blocked"]')
        agents = page.locator('.lane[data-lane="issue-agents"] .family details')
        folded = blocked.locator(".family details:not([open])")

        def see_blocked() -> None:
            page.reload()
            page.locator('.lane[data-lane="issue-blocked"] > summary').click()

        page.context.route("https://github.com/**", lambda route: route.fulfill(body=""))
        self.add_issue_page(100, title="The plan")
        blocked.locator("> summary").click()
        expect(folded).to_have_count(1)
        with page.context.expect_page() as opened:
            blocked.locator(".family-head .out").click()  # Opens the parent on GitHub, and folds nothing.
        self.assertEqual(opened.value.url, "https://github.com/acme/app/issues/100")
        expect(folded).to_have_count(1)
        blocked.locator(".family-head .title").click()  # Opens its page here, in the same tab.
        expect(page.locator("#header h1")).to_have_text("The plan")
        page.get_by_role("link", name="← Issues").click()
        blocked.locator("> summary").click()
        expect(folded).to_have_count(1)
        blocked.locator(".family-head .progress").click()
        agents.locator("summary .progress").click()  # Folding isn't remembered outside Blocked.
        see_blocked()
        expect(folded).to_have_count(0)
        expect(agents).to_have_attribute("open", "")
        blocked.locator(".family-head .progress").click()
        see_blocked()
        expect(folded).to_have_count(1)


class LongSectionCase(UiCase):
    """Every section that starts folded leaves its rows out, however few it has."""

    def setUp(self) -> None:
        super().setUp()
        fewer = mock.patch("ghtracker.render_list._MOST_ROWS_FOLDED", 0)
        fewer.start()
        self.addCleanup(fewer.stop)
        self.errors: list[str] = []
        self.addCleanup(lambda: self.assertEqual(self.errors, []))
        self.requested: list[str] = []  # The addresses of the rows that pages asked for.
        self.held: list[Route] = []

    def open_list(self, address: str) -> Page:
        """Without tips, and tall enough that nothing scrolls, which closes the Run menu."""
        context = self.browser.new_context(base_url=f"http://127.0.0.1:{self.port}", viewport={"width": 1280, "height": 2000})
        self.addCleanup(context.close)
        context.add_init_script("localStorage.setItem('ght-tips-off', '1')")
        page = context.new_page()
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.on("request", lambda request: self.requested.append(request.url) if "/rows?" in request.url else None)
        page.on("dialog", lambda dialog: dialog.accept())
        page.goto(address)
        return page

    def lane(self, page: Page, id: str) -> Locator:
        return page.locator(f'.lane[data-lane="{id}"]')

    def unfold(self, page: Page, id: str) -> Locator:
        lane = self.lane(page, id)
        lane.locator("> summary").click()
        return lane

    def hold(self, page: Page) -> None:
        """Keeps the answers about rows until release()."""
        page.route("**/rows?*", self.held.append)

    def release(self, page: Page, count: int) -> None:
        for _ in range(500):
            if len(self.held) >= count:
                break
            page.wait_for_timeout(10)
        self.assertEqual(len(self.held), count)
        for route in self.held:
            route.continue_()
        page.unroute("**/rows?*")
        self.held.clear()


class LongIssueSectionTests(LongSectionCase):
    def setUp(self) -> None:
        super().setUp()
        self.config = replace(self.config, agents=(Agent("claude", "true"),))
        self.serve()
        (self.tmp / "prompts" / "fix.md").write_text("---\nname: Fix it\nfor: issue\n---\nFix {{url}}")
        self.add_issue(1, "ready-for-human", title="Parse the file")
        self.add_issue(2, "needs-info", title="Parse the reply")
        self.add_issue(3, "needs-info", title="Write the file")
        self.add_issue(4, "delayed", title="Parse it back", **part_of(100, total=2))
        self.add_issue(5, "delayed", title="Release", **part_of(100, total=2))
        self.refresh()

    def shown(self, page: Page) -> list[str]:
        return [str(ref).rpartition("#")[2] for ref in page.locator(".issue:visible").evaluate_all("(rows) => rows.map((row) => row.dataset.ref)")]

    def counts(self, page: Page, id: str, count: int) -> None:
        expect(page.locator(f'.tile[data-lane="{id}"] .count')).to_have_text(str(count))
        expect(self.lane(page, id).locator(".pill")).to_have_text(str(count))

    def test_a_section_asks_for_its_rows_once_it_is_unfolded(self) -> None:
        page = self.open_list("/?view=issues")
        self.counts(page, "issue-waiting", 2)
        expect(self.lane(page, "issue-waiting").locator("h2")).to_have_text("Waiting on others")
        expect(page.locator(".issue")).to_have_count(1)
        self.assertEqual(self.requested, [])
        self.hold(page)
        waiting = self.unfold(page, "issue-waiting")
        expect(waiting.locator(".left-out p")).to_have_text("Loading…")
        expect(waiting.locator(".left-out p")).to_be_visible()
        expect(waiting.locator(".left-out button")).to_be_hidden()
        self.release(page, 1)
        expect(waiting.locator(".issue")).to_have_count(2)
        expect(waiting.locator(".left-out")).to_have_count(0)
        updated = waiting.locator(".issue time").first
        expect(updated).to_have_attribute("title", re.compile(r"\d:\d\d"))  # As every time on the page.
        expect(updated).not_to_contain_text("-")  # How long ago, not the date it came with.
        self.unfold(page, "issue-waiting")  # Folds it.
        self.unfold(page, "issue-waiting")
        self.assertEqual(self.shown(page), ["1", "2", "3"])
        self.assertEqual(len(self.requested), 1)

    def test_a_tile_and_the_address_that_focus_it_load_it(self) -> None:
        page = self.open_list("/?view=issues")
        page.locator('.tile[data-lane="issue-waiting"]').click()
        expect(page.locator(".issue:visible")).to_have_count(2)
        self.assertIn("section=issue-waiting", page.url)
        page.reload()
        expect(page.locator(".issue:visible")).to_have_count(2)
        self.counts(page, "issue-waiting", 2)
        self.assertEqual(len(self.requested), 2)

    def test_the_filter_loads_what_is_missing_and_loses_nothing_you_type(self) -> None:
        page = self.open_list("/?view=issues")
        self.hold(page)
        search = page.locator("#q")
        search.press_sequentially("par")
        expect(self.lane(page, "issue-waiting").locator(".left-out p")).to_be_visible()
        expect(self.lane(page, "issue-blocked").locator(".left-out p")).to_be_visible()
        self.counts(page, "issue-waiting", 2)  # Not known yet.
        search.press_sequentially("se")
        self.release(page, 2)
        expect(page.locator(".left-out")).to_have_count(0)
        expect(search).to_have_value("parse")
        self.assertCountEqual(self.shown(page), ["1", "2", "4"])
        for id in ("issue-you", "issue-waiting", "issue-blocked"):
            self.counts(page, id, 1)
        self.assertEqual(len(self.requested), 2)

    def test_the_filter_says_nothing_matches_only_once_everything_is_there(self) -> None:
        page = self.open_list("/?view=issues")
        self.hold(page)
        page.locator("#q").fill("nothing like it")
        expect(self.lane(page, "issue-waiting").locator(".left-out p")).to_be_visible()
        expect(page.locator("#empty")).to_be_hidden()
        self.release(page, 2)
        expect(page.locator("#empty")).to_be_visible()
        self.counts(page, "issue-waiting", 0)

    def test_a_filter_in_the_address_finds_what_was_left_out(self) -> None:
        page = self.open_list("/?view=issues&q=write")
        expect(page.locator(".issue:visible")).to_have_count(1)
        self.assertEqual(self.shown(page), ["3"])

    def test_a_group_of_loaded_rows_folds_and_is_remembered(self) -> None:
        page = self.open_list("/?view=issues")
        blocked = self.unfold(page, "issue-blocked")
        folded = blocked.locator(".family.folds details:not([open])")
        expect(folded).to_have_count(1)
        blocked.locator(".family-head .progress").click()
        expect(folded).to_have_count(0)
        page.reload()
        self.unfold(page, "issue-blocked")
        expect(blocked.locator(".issue:visible")).to_have_count(2)
        blocked.locator(".family-head .progress").click()
        page.reload()
        self.unfold(page, "issue-blocked")
        expect(folded).to_have_count(1)

    def test_an_agent_starts_on_a_loaded_row(self) -> None:
        page = self.open_list("/?view=issues")
        row = self.unfold(page, "issue-waiting").locator('.issue[data-ref="acme/app#2"]')
        with mock.patch("ghtracker.server.launch"):
            row.locator(".run").click()
            expect(page.locator("#run-menu-pr")).to_have_text("acme/app#2")
            page.get_by_role("button", name="Fix it").click()
            expect(page.locator("#toast")).to_contain_text("Fix it: started claude on #2 in ")

    def test_a_loaded_row_shows_its_comments_and_is_unsnoozed(self) -> None:
        self.add_issue(6, title="Ask me", **comments(("alice", "Why?")))
        self.refresh()
        page = self.open_list("/?view=issues")
        snooze(page.locator('.issue[data-ref="acme/app#6"] .snooze'))
        self.counts(page, "issue-snoozed", 1)
        snoozed = self.unfold(page, "issue-snoozed")
        toggle, panel = snoozed.locator(".comments-toggle"), snoozed.locator(".panel")
        expect(panel).to_be_hidden()
        toggle.click()
        expect(panel).to_contain_text("Why?")
        expect(toggle).to_have_attribute("aria-expanded", "true")
        snoozed.locator(".wake").click()
        expect(page.locator('.lane[data-lane="issue-reply"] .snooze')).to_be_visible()
        expect(snoozed).to_have_count(0)

    def test_rows_of_data_that_changed_are_not_shown(self) -> None:
        page = self.open_list("/?view=issues")
        self.mark(page)
        self.add_issue(6, "needs-info")
        self.refresh()
        waiting = self.unfold(page, "issue-waiting")
        expect(waiting.locator(".left-out p")).to_have_text("This changed since the page was loaded.")
        expect(page.locator("#refresh")).to_have_text("Show new data")
        self.come_back(page)  # It doesn't reload while you look at it.
        expect(page.locator("body[data-is-same]")).to_have_count(1)
        expect(waiting.locator(".issue")).to_have_count(0)
        waiting.get_by_role("button", name="Show new data").click()
        expect(page.locator("body:not([data-is-same])")).to_have_count(1)
        self.unfold(page, "issue-waiting")
        expect(waiting.locator(".issue")).to_have_count(3)

    def test_a_page_that_is_behind_reloads_once_the_section_is_folded(self) -> None:
        page = self.open_list("/?view=issues")
        self.mark(page)
        self.store.mark_changed()
        waiting = self.unfold(page, "issue-waiting")
        expect(waiting.get_by_role("button", name="Show new data")).to_be_visible()
        self.unfold(page, "issue-waiting")  # Folds it.
        page.locator("#q").blur()
        self.come_back(page)
        expect(page.locator("body:not([data-is-same])")).to_have_count(1)

    def test_rows_that_cannot_be_loaded_say_why_and_are_tried_again(self) -> None:
        page = self.open_list("/?view=issues")
        self.stop()
        waiting = self.unfold(page, "issue-waiting")
        expect(waiting.locator(".left-out p")).to_have_text(SILENT)
        page.locator("#q").fill("write")  # Doesn't ask again by itself.
        expect(self.lane(page, "issue-blocked").locator(".left-out p")).to_have_text(SILENT)
        expect(waiting.locator(".left-out")).to_be_visible()
        self.assertEqual(len(self.requested), 2)
        self.serve()
        waiting.get_by_role("button", name="Try again").click()
        expect(waiting.locator(".issue:visible")).to_have_count(1)
        self.counts(page, "issue-waiting", 1)

    def test_a_page_without_a_long_folded_section_asks_for_nothing_more(self) -> None:
        with mock.patch("ghtracker.render_list._MOST_ROWS_FOLDED", 100):
            page = self.open_list("/?view=issues")
            self.unfold(page, "issue-waiting")
            page.locator("#q").fill("parse")
            self.assertCountEqual(self.shown(page), ["1", "2", "4"])
        self.assertEqual(self.requested, [])


class LongPullSectionTests(LongSectionCase, MergeCase):
    def test_a_stack_of_loaded_rows_folds_and_is_remembered(self) -> None:
        self.mine(1, isDraft=True)
        self.mine(2, isDraft=True, **based_on(1, "topic-1"))
        self.refresh()
        page = self.open_list("/?view=mine")
        drafts = self.unfold(page, "draft")
        folded = drafts.locator(".stack details:not([open])")
        expect(drafts.locator(".pr:visible")).to_have_count(2)
        drafts.locator(".stack-head").click()
        expect(folded).to_have_count(1)
        page.reload()
        self.unfold(page, "draft")
        expect(folded).to_have_count(1)
        page.locator("#q").fill("Mine 2")  # Unfolds it while it matches.
        expect(folded).to_have_count(0)
        page.locator("#q").fill("")
        expect(folded).to_have_count(1)

    def test_the_buttons_of_loaded_rows(self) -> None:
        self.mine(1)
        self.mine(2, reviewDecision="CHANGES_REQUESTED", mergeStateStatus="BLOCKED", reviews={"nodes": [review("alice", "CHANGES_REQUESTED", on="c1")]}, reviewRequests=asking())
        self.refresh()
        page = self.open_list("/?view=mine")
        for number in (1, 2):
            snooze(page.locator(f'[data-review$="/{number}"] .snooze'))
            expect(page.locator('.tile[data-lane="snoozed"] .count')).to_have_text(str(number))
        snoozed = self.unfold(page, "snoozed")
        snoozed.locator(".ask-again").click()
        expect(page.locator(".ask-again")).to_have_count(0)  # It reloaded.
        self.assertEqual([sent["reviewers"] for sent in self.github.sent], [["alice"]])
        snoozed = self.unfold(page, "snoozed")
        snoozed.locator('[data-review$="/1"] .merge-button').click()
        page.get_by_role("button", name="Merge on GitHub").click()
        expect(page.locator('[data-review$="/1"]')).to_have_count(0)
        self.assertEqual([sent["number"] for sent in self.github.sent if sent.get("operation") == "merge"], [1])


class NobodyReviewingSectionTests(LongSectionCase):
    """Nobody is reviewing, with more rows than a folded section comes with."""

    others = (YOUR_ISSUES, ISSUES_ELSEWHERE, UNPICKED_PULLS)

    def setUp(self) -> None:
        super().setUp()
        for repo in ("acme/app", "acme/lib"):
            self.github.repositories[repo] = "ADMIN"
            self.github.open_pulls[repo] = [open_pull(number, repo) for number in range(1, 61)]
        self.refresh()

    def test_its_rows_come_once_it_is_unfolded_and_work_as_the_others_do(self) -> None:
        page = self.open_list("/?view=reviews")
        section = self.lane(page, "nobody")
        expect(section.locator("h2")).to_have_text("Nobody is reviewing")
        expect(section.locator(".pill")).to_have_text("120")
        expect(page.locator(".pr")).to_have_count(0)
        expect(page.locator('.tile[data-lane="nobody"] .count')).to_have_text("120")
        self.unfold(page, "nobody")
        expect(section.locator(".pr:visible")).to_have_count(120)
        expect(section.locator(".left-out")).to_have_count(0)
        row = section.locator('.pr[data-ref="acme/lib#7"]')
        expect(row.locator(".title")).to_have_attribute("href", "/pull/acme/lib/7")
        expect(row.locator("time")).not_to_contain_text("-")  # How long ago, not the date it came with.
        self.assertEqual(len(self.requested), 1)

    def test_the_filter_loads_them_and_finds_among_them(self) -> None:
        page = self.open_list("/?view=reviews")
        page.locator("#q").fill("acme/lib#7")
        expect(page.locator(".pr:visible")).to_have_count(1)
        expect(self.lane(page, "nobody").locator(".pill")).to_have_text("1")
        page.locator("#q").fill("")
        expect(self.lane(page, "nobody").locator(".pill")).to_have_text("120")


class OneIssueTests(UiCase):
    """The page of one issue, from the list and back."""

    def setUp(self) -> None:
        super().setUp()
        self.add_issue(7, "ready-for-human", title="Fix it")
        self.add_issue_page(7, title="Fix it", bodyHTML='<p>See <a href="/acme/app/wiki">the wiki</a></p>', closedByPullRequestsReferences=connection(linked(7, kind="pull")), comments=connection(
            {"author": user("ci", "Bot"), "bodyHTML": "<p>Built</p>", "createdAt": "2026-12-02T10:00:00Z", "url": "https://github.com/acme/app/issues/7#issuecomment-1"},
        ))
        self.origin.git("switch", "-q", "-c", "feature")
        head = self.origin.commit({"app.py": "new\n"})
        self.origin.open_pull(7, head)
        self.origin.git("switch", "-q", "main")
        self.add_pull(7, head)
        self.github.converse(7, "ci", "Built", is_bot=True)
        self.refresh()

    def test_a_title_opens_it_and_going_back_returns_to_the_list_as_left(self) -> None:
        page = self.open("/?view=issues&repo=acme%2Fapp")
        page.locator("#q").fill("fix")
        page.locator(".issue .title").click()
        expect(page.locator("#header h1")).to_have_text("Fix it")
        self.assertEqual(len(page.context.pages), 1)
        self.back_to_the_list(page)
        expect(page.locator("#q")).to_have_value("fix")
        for kept in ("view=issues", "repo=acme%2Fapp", "q=fix"):
            self.assertIn(kept, page.url)

    def test_by_way_of_its_pull_request_too(self) -> None:
        page = self.open("/?view=issues&repo=acme%2Fapp")
        page.locator(".issue .title").click()
        expect(page.locator("#header .back")).to_have_attribute("href", "/?view=issues&repo=acme%2Fapp")  # Its script ran.
        page.get_by_role("link", name="#7 Work 7").click()
        back = page.locator("#header .back")
        expect(page.locator("#header h1")).to_contain_text("Add feature")
        expect(back).to_have_attribute("href", "/?view=issues&repo=acme%2Fapp")
        page.go_back()
        expect(page.locator("#header .back")).to_have_attribute("href", "/?view=issues&repo=acme%2Fapp")

    def test_labels_have_their_colours_though_no_inline_style_is_allowed(self) -> None:
        self.add_issue_page(8, labels={"nodes": [{"name": "bug", "color": "d73a4a"}]})
        page = self.open("about:blank")
        errors: list[str] = []
        page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
        page.goto("/issue/acme/app/8")
        self.assertEqual(page.locator(".label").evaluate("(label) => getComputedStyle(label, '::before').backgroundColor"), "rgb(215, 58, 74)")
        self.assertEqual(errors, [])

    def test_opened_by_itself_it_goes_back_to_the_issues(self) -> None:
        page = self.open("/issue/acme/app/7")
        expect(page.locator("#header .back")).to_have_attribute("href", "/?view=issues")

    def test_bots_hidden_here_are_hidden_in_reviews_too(self) -> None:
        page = self.open("/issue/acme/app/7")
        comment = page.locator(".by-bot")
        expect(comment).to_be_visible()
        page.locator("#toggle-bots").click()
        expect(comment).to_be_hidden()
        page.goto("/review/acme/app/7")
        expect(page.locator("#toggle-bots")).to_have_text("Show 1 from a bot", use_inner_text=True)
        expect(comment).to_be_hidden()
        page.locator("#toggle-bots").click()
        expect(comment).to_be_visible()
        page.goto("/issue/acme/app/7")
        expect(comment).to_be_visible()

    def test_its_links_open_github_in_a_new_tab(self) -> None:
        page = self.open("/issue/acme/app/7")
        page.context.route("https://github.com/**", lambda route: route.fulfill(body="GitHub", content_type="text/html"))
        with page.context.expect_page() as opened:
            page.get_by_role("link", name="the wiki").click()
        self.assertEqual(opened.value.url, "https://github.com/acme/app/wiki")
        self.assertIn("/issue/acme/app/7", page.url)

    def test_its_links_to_issues_and_pull_requests_open_here_in_a_new_tab(self) -> None:
        here, github = f"http://127.0.0.1:{self.port}", "https://github.com"
        links = {
            "/acme/app/issues/8": f"{here}/issue/acme/app/8",
            f"{github}/acme/app/issues/8#issuecomment-1": f"{here}/issue/acme/app/8#issuecomment-1",
            f"{github}/other/library/issues/8": f"{here}/issue/other/library/8",
            f"{github}/acme/app/pull/7#issuecomment-1": f"{here}/review/acme/app/7#issuecomment-1",
            f"{github}/acme/app/pull/7/files": f"{here}/review/acme/app/7",
            f"{github}/other/library/pull/8": f"{github}/other/library/pull/8",
            f"{github}/acme/app/pull/7/changes#diff-1": f"{github}/acme/app/pull/7/changes#diff-1",
            f"{github}/acme/app/pull/7/commits": f"{github}/acme/app/pull/7/commits",
            f"{github}/acme/app/issues": f"{github}/acme/app/issues",
            "https://example.com/acme/app/issues/8": "https://example.com/acme/app/issues/8",
        }
        for repo in ("acme/app", "other/library"):
            self.add_issue_page(8, repo=repo)
        self.add_issue_page(7, bodyHTML="".join(f'<p><a href="{address}">Link {index}.</a></p>' for index, address in enumerate(links)))
        page = self.open("/issue/acme/app/7")
        for site in (github, "https://example.com"):
            page.context.route(f"{site}/**", lambda route: route.fulfill(body="Elsewhere", content_type="text/html"))
        for index, (address, expected) in enumerate(links.items()):
            for button in ("left", "middle") if index < 2 else ("left",):
                with self.subTest(address, button=button):
                    with page.context.expect_page() as opened:
                        page.get_by_text(f"Link {index}.").click(button="middle" if button == "middle" else "left")
                    expect(opened.value).to_have_url(expected)
                    self.assertEqual(len(page.context.pages), 2)
                    opened.value.close()
        self.assertIn("/issue/acme/app/7", page.url)

    def test_the_number_on_a_row_opens_it_here_and_the_arrow_on_github(self) -> None:
        page = self.open("/?view=issues")
        page.context.route("https://github.com/**", lambda route: route.fulfill(body="GitHub", content_type="text/html"))
        for view, row, github, here in (("issues", ".issue", "issues", "issue"), ("reviews", ".pr", "pull", "review")):
            with self.subTest(view):
                page.goto(f"/?view={view}")
                with page.context.expect_page() as opened:
                    page.locator(f"{row} .out").click()
                self.assertEqual(opened.value.url, f"https://github.com/acme/app/{github}/7")
                page.locator(f"{row} .ref").click()
                expect(page).to_have_url(f"http://127.0.0.1:{self.port}/{here}/acme/app/7")


class IssueLabelTests(UiCase):
    """The labels and the assignment, from an issue's page."""

    def setUp(self) -> None:
        super().setUp()
        self.add_issue(7, "needs-triage", title="Fix it")
        self.add_issue_page(7, title="Fix it", labels={"nodes": [{"name": "needs-triage", "color": "0e8a16"}]})
        self.github.repository_labels["acme/app"] = ["bug", "docs <b>", "needs-info", "needs-triage", "ready-for-human"]
        self.github.label_looks = {"bug": ("d73a4a", "Something <i>broken</i>")}
        self.refresh()

    def picker(self, page: Page) -> Locator:
        return page.get_by_role("dialog", name="Labels")

    def rows(self, page: Page) -> Locator:
        return self.picker(page).locator(".label-option:visible")

    def box(self, page: Page, name: str) -> Locator:
        return self.picker(page).get_by_role("checkbox", name=name)

    def edit(self, page: Page) -> Locator:
        return page.get_by_role("button", name="Edit labels")

    def apply(self, page: Page) -> Locator:
        return self.picker(page).get_by_role("button", name="Apply")

    def test_it_lists_every_label_with_those_on_the_issue_first(self) -> None:
        page = self.open("/issue/acme/app/7")
        expect(self.picker(page)).to_be_hidden()
        self.assertEqual(self.github.label_lists, [])
        self.edit(page).click()
        expect(self.rows(page)).to_have_text(["needs-triage", "bugSomething <i>broken</i>", "docs <b>", "needs-info", "ready-for-human"])
        expect(self.box(page, "needs-triage")).to_be_checked()
        expect(self.box(page, "bug")).not_to_be_checked()
        self.assertEqual(self.rows(page).nth(1).locator("i").evaluate("(dot) => getComputedStyle(dot).backgroundColor"), "rgb(215, 58, 74)")
        expect(self.apply(page)).to_be_disabled()
        self.box(page, "needs-info").check()
        expect(self.rows(page).nth(0)).to_have_text("needs-triage")
        expect(self.rows(page).nth(3)).to_have_text("needs-info")  # Nothing moves while you tick.
        expect(self.apply(page)).to_be_enabled()
        self.box(page, "needs-info").uncheck()
        expect(self.apply(page)).to_be_disabled()

    def test_without_a_connection_it_offers_those_last_read_and_says_from_when(self) -> None:
        page = self.open("/issue/acme/app/7")
        note = self.picker(page).locator(":scope > p")
        self.edit(page).click()
        expect(self.rows(page)).to_have_count(5)
        page.keyboard.press("Escape")
        self.github.down = NO_CONNECTION
        page.reload()
        self.edit(page).click()
        expect(note).to_have_text(LABELS_SAVED)
        expect(self.rows(page)).to_have_count(5)
        self.box(page, "bug").check()
        self.apply(page).click()
        expect(page.locator('.refusal[data-of="labels"]')).to_contain_text("GitHub can’t be reached")
        self.github.down = None
        self.github.repository_labels["acme/app"] = ["bug", "needs-triage"]
        self.edit(page).click()  # What was saved isn't kept in the page.
        expect(self.rows(page)).to_have_count(2)
        expect(note).to_have_text("")

    def test_closing_it_drops_what_you_ticked(self) -> None:
        page = self.open("/issue/acme/app/7")
        for by_click in (False, True):
            self.edit(page).click()
            self.box(page, "bug").check()
            if by_click:
                page.locator("#header h1").click()
            else:
                page.keyboard.press("Escape")
            expect(self.picker(page)).to_be_hidden()
            self.edit(page).click()
            expect(self.box(page, "bug")).not_to_be_checked()
            expect(self.apply(page)).to_be_disabled()
            page.keyboard.press("Escape")
        self.assertEqual((self.github.sent, self.github.label_lists), ([], ["acme/app"]))

    def test_typing_filters_it_and_the_keyboard_alone_is_enough(self) -> None:
        page = self.open("/issue/acme/app/7")
        page.get_by_role("textbox", name="Comment").fill("Half a thought")
        self.mark(page)
        self.edit(page).press("Enter")
        filter = self.picker(page).get_by_role("textbox", name="Filter labels")
        expect(filter).to_be_focused()
        expect(self.rows(page)).to_have_count(5)
        page.keyboard.type("BUG")
        expect(self.rows(page)).to_have_text(["bugSomething <i>broken</i>"])
        page.keyboard.type("x")
        expect(self.picker(page)).to_contain_text("No label matches.")
        filter.fill("needs")
        expect(self.rows(page)).to_have_text(["needs-triage", "needs-info"])
        page.keyboard.press("ArrowDown")
        page.keyboard.press("Space")
        page.keyboard.press("ArrowDown")
        page.keyboard.press("Space")
        page.keyboard.press("ControlOrMeta+Enter")
        expect(self.picker(page)).to_be_hidden()
        expect(page.locator(".about .label")).to_have_text(["needs-info"])
        expect(self.edit(page)).to_be_focused()
        expect(page.get_by_role("textbox", name="Comment")).to_have_value("Half a thought")
        expect(page.locator("body[data-is-same]")).to_have_count(1)

    def test_apply_sends_what_you_changed_only(self) -> None:
        page = self.open("/issue/acme/app/7")
        self.edit(page).click()
        self.box(page, "bug").check()
        self.github.label_issue("acme/app", 7, "docs <b>")  # Somebody else does, meanwhile.
        self.apply(page).click()
        expect(page.locator(".about .label")).to_have_text(["needs-triage", "docs <b>", "bug"])
        self.assertEqual([sent["labels"] for sent in self.github.sent], [["bug"]])
        self.edit(page).click()
        expect(self.rows(page)).to_have_text(["bugSomething <i>broken</i>", "docs <b>", "needs-triage", "needs-info", "ready-for-human"])

    def test_it_names_what_was_refused(self) -> None:
        self.github.kept_labels = {"needs-triage": "Not yours"}
        page = self.open("/issue/acme/app/7")
        self.edit(page).click()
        self.box(page, "needs-triage").uncheck()
        self.box(page, "bug").check()
        self.apply(page).click()
        expect(page.locator('.about [data-of="labels"]')).to_have_text("GitHub refused to remove needs-triage: Not yours")
        expect(page.locator(".about .label")).to_have_text(["needs-triage", "bug"])
        expect(self.edit(page)).to_be_enabled()

    def test_a_label_deleted_since_it_was_read_is_not_created(self) -> None:
        page = self.open("/issue/acme/app/7")
        self.edit(page).click()
        self.box(page, "bug").check()
        self.github.repository_labels["acme/app"].remove("bug")
        self.apply(page).click()
        expect(page.locator('.about [data-of="labels"]')).to_have_text("This repository has no bug label.")
        self.assertEqual(self.github.sent, [])
        self.edit(page).click()
        expect(self.rows(page)).to_have_count(4)

    def test_it_says_when_the_labels_cannot_be_read(self) -> None:
        self.github.unreadable = "/labels.graphql"
        self.github.repositories.pop("acme/app")
        page = self.open("/issue/acme/app/7")
        self.edit(page).click()
        expect(self.picker(page)).to_contain_text("The labels couldn’t be read. gh: Could not resolve to a Repository")
        expect(self.apply(page)).to_be_disabled()
        page.keyboard.press("Escape")
        self.github.repositories["acme/app"] = "ADMIN"
        self.edit(page).click()
        expect(self.rows(page)).to_have_count(5)  # It tries again.

    def test_it_stays_usable_with_many_long_labels(self) -> None:
        long = "a label with a very long name, fifty characters ok"
        self.github.repository_labels["acme/app"] = [long, *(f"area: {number:03}" for number in range(199))]
        page = self.open("/issue/acme/app/7")
        page.set_viewport_size({"width": 360, "height": 640})
        self.edit(page).click()
        expect(self.rows(page)).to_have_count(200)
        self.box(page, "area: 198").check()
        for part in (self.picker(page), self.apply(page)):
            bounds = part.bounding_box()
            assert bounds is not None
            self.assertTrue(bounds["x"] >= 0 and bounds["y"] >= 0 and bounds["x"] + bounds["width"] <= 360 and bounds["y"] + bounds["height"] <= 640, bounds)
        self.apply(page).click()
        expect(page.locator(".about .label")).to_have_text(["needs-triage", "area: 198"])

    def test_assigning_changes_in_place_and_says_why_not(self) -> None:
        page = self.open("/issue/acme/app/7")
        self.mark(page)
        page.get_by_role("button", name="Assign to me").click()
        expect(page.locator(".about .author")).to_have_text(["@me"])
        page.get_by_role("button", name="Unassign me").click()
        expect(page.get_by_text("Nobody is assigned.")).to_be_visible()
        expect(page.locator("body[data-is-same]")).to_have_count(1)
        self.github.refusal = "Not allowed"
        page.get_by_role("button", name="Assign to me").click()
        expect(page.locator('.about [data-of="assign"]')).to_have_text("GitHub refused it: Not allowed")
        expect(page.get_by_role("button", name="Assign to me")).to_be_enabled()

    def test_nothing_else_can_be_pressed_while_labels_are_applied(self) -> None:
        sending, may_answer = threading.Event(), threading.Event()
        self.addCleanup(may_answer.set)

        def hold() -> None:
            self.github.on_write = lambda: None
            sending.set()
            may_answer.wait(30)

        self.github.on_write = hold
        page = self.open("/issue/acme/app/7")
        self.edit(page).click()
        self.box(page, "bug").check()
        self.apply(page).click()
        self.assertTrue(sending.wait(30))
        for control in (page.get_by_role("button", name="Applying…"), page.get_by_role("button", name="Assign to me"), page.get_by_role("button", name="Comment", exact=True), page.get_by_role("button", name="Close as completed")):
            expect(control).to_be_disabled()
        may_answer.set()
        expect(self.edit(page)).to_be_enabled()
        expect(page.get_by_role("button", name="Assign to me")).to_be_enabled()


class TickTests(UiCase):
    """Giving several issues one triage label, from the list."""

    def issue(self, number: int, *labels: str, repo: str = "acme/app", **more: Any) -> None:
        """An open issue of yours, on the list and with a page."""
        node = self.add_issue(number, *labels, repo=repo, **{"title": f"Issue {number}"} | more)
        self.add_issue_page(number, repo, title=node["title"], labels=node["labels"])

    def open_list(self) -> Page:
        """In a browser that has never been there. Its questions are left to the test."""
        self.refresh()
        context = self.browser.new_context(base_url=f"http://127.0.0.1:{self.port}")
        self.addCleanup(context.close)
        page = context.new_page()
        errors: list[str] = []
        self.addCleanup(lambda: self.assertEqual(errors, []))
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto("/?view=issues")
        return page

    def tick(self, page: Page, *titles: str) -> None:
        for title in titles:
            page.get_by_role("checkbox", name=title, exact=True).check()

    def bar(self, page: Page) -> Locator:
        return page.get_by_role("region", name="Ticked issues")

    def menu(self, page: Page) -> Locator:
        return self.bar(page).get_by_role("combobox", name="Triage label")

    def test_issues_to_triage_can_be_ticked_and_a_group_at_once(self) -> None:
        plan = part_of(100, total=2, title="The plan")
        self.issue(1, **plan)
        self.issue(2, **plan)
        self.issue(3, "needs-triage")
        self.issue(4, "ready-for-human")
        page = self.open_list()
        expect(page.locator('.lane[data-lane="issue-triage"] .issue input[type=checkbox]')).to_have_count(3)
        expect(page.locator('.lane:not([data-lane="issue-triage"]) input[type=checkbox]')).to_have_count(0)
        expect(self.bar(page)).to_be_hidden()
        group = page.get_by_role("checkbox", name="The plan")
        first, second = (page.get_by_role("checkbox", name=f"Issue {number}") for number in (1, 2))
        first.check()
        expect(group).to_be_checked(indeterminate=True)
        expect(self.bar(page)).to_contain_text("1 ticked")
        group.click()
        expect(group).to_be_checked()
        expect(second).to_be_checked()
        expect(self.bar(page)).to_contain_text("2 ticked")
        expect(page.locator(".family details")).to_have_attribute("open", "")
        group.click()
        expect(first).not_to_be_checked()
        expect(self.bar(page)).to_be_hidden()
        page.locator(".family-head .progress").click()  # Folds the group.
        group.check()
        expect(self.bar(page)).to_contain_text("2 ticked")
        expect(page.locator(".family details:not([open])")).to_have_count(1)

    def test_only_the_labels_that_all_their_repositories_have_are_offered(self) -> None:
        self.issue(1)
        self.issue(2, repo="acme/lib")
        self.issue(3, repo="acme/docs")
        self.github.repository_labels = {"acme/lib": ["wontfix", "bug", "needs-info"], "acme/docs": ["delayed"]}
        page = self.open_list()
        self.tick(page, "Issue 1")
        expect(self.menu(page).locator("option")).to_have_text(["Label 1 issue…", "needs-triage", "delayed", "needs-info", "wontfix", "ready-for-human", "ready-for-agent"])
        self.tick(page, "Issue 2")
        expect(self.menu(page).locator("option")).to_have_text(["Label 2 issues…", "needs-info", "wontfix"])
        self.tick(page, "Issue 3")
        expect(self.bar(page)).to_contain_text("Their repositories have no triage label in common.")
        expect(self.menu(page)).to_have_count(0)
        self.bar(page).get_by_role("button", name="Untick all").click()
        expect(self.bar(page)).to_be_hidden()
        expect(page.locator("input.tick:checked")).to_have_count(0)
        self.tick(page, "Issue 1", "Issue 2")
        expect(self.menu(page)).to_be_visible()
        self.assertEqual(sorted(self.github.label_lists), ["acme/app", "acme/docs", "acme/lib"])

    def test_a_meaning_that_labels_call_differently_is_offered_by_its_name(self) -> None:
        self.issue(1)
        self.issue(2, repo="acme/lib")
        self.github.repository_labels = {"acme/app": ["Needs-Info", "seen"], "acme/lib": ["info-needed", "Seen"]}
        for repo, label, meaning in (("acme/lib", "info-needed", Meaning.NEEDS_INFO), ("acme/app", "seen", Meaning.TRIAGED), ("acme/lib", "Seen", Meaning.TRIAGED)):
            self.app.store.followed.say(f"R_{repo}", repo, label, meaning)
        page = self.open_list()
        self.tick(page, "Issue 1")
        expect(self.menu(page).locator("option")).to_have_text(["Label 1 issue…", "Needs-Info", "seen"])
        self.tick(page, "Issue 2")
        expect(self.menu(page).locator("option")).to_have_text(["Label 2 issues…", "Needs information", "seen"])
        self.menu(page).select_option(label="Needs information")
        expect(self.rows(page, "issue-waiting")).to_have_count(2)
        self.assertEqual([label["name"] for label in self.github.issue_pages[("acme/lib", 2)]["labels"]["nodes"]], ["info-needed"])

    def test_it_says_when_the_labels_cannot_be_read(self) -> None:
        self.issue(1)
        page = self.open_list()
        self.github.unreadable = "labels.graphql"
        self.tick(page, "Issue 1")
        expect(self.bar(page)).to_contain_text("The labels of acme/app couldn’t be read: gh: Bad Gateway (HTTP 502)")
        expect(self.menu(page)).to_have_count(0)


    def rows(self, page: Page, lane: str) -> Locator:
        return page.locator(f'.lane[data-lane="{lane}"] .issue')

    def names(self, locator: Locator) -> list[str]:
        return [str(ref) for ref in locator.evaluate_all("(rows) => rows.map((row) => row.dataset.ref)")]

    def test_the_label_picked_is_given_to_those_ticked(self) -> None:
        self.issue(1, "needs-triage", "bug")
        self.issue(2, repo="acme/lib")
        self.issue(3)
        page = self.open_list()
        self.tick(page, "Issue 1", "Issue 2")
        self.menu(page).select_option("ready-for-agent")
        expect(self.rows(page, "issue-agents")).to_have_count(2)
        self.assertEqual(sorted(self.names(self.rows(page, "issue-agents"))), ["acme/app#1", "acme/lib#2"])
        self.assertEqual(self.names(self.rows(page, "issue-triage")), ["acme/app#3"])
        expect(page.locator("input.tick:checked")).to_have_count(0)
        expect(self.bar(page)).to_be_hidden()
        expect(page.get_by_role("heading", name="Not labelled as you asked")).to_be_hidden()
        self.assertEqual([label["name"] for label in self.github.issue_pages[("acme/app", 1)]["labels"]["nodes"]], ["bug", "ready-for-agent"])

    def test_four_are_sent_at_a_time_and_nothing_else_can_be_done_meanwhile(self) -> None:
        for number in range(1, 7):
            self.issue(number)
        may_answer = threading.Semaphore(0)
        self.addCleanup(may_answer.release, 20)
        self.github.on_write = lambda: may_answer.acquire(timeout=30)
        page = self.open_list()
        sent: list[str] = []
        page.on("request", lambda request: sent.append(request.url) if request.url.endswith("/triage") else None)
        asked: list[str] = []

        def stay(dialog: Dialog) -> None:
            asked.append(dialog.type)
            dialog.dismiss()

        page.on("dialog", stay)
        self.tick(page, *(f"Issue {number}" for number in range(1, 7)))
        self.mark(page)
        self.menu(page).select_option("needs-info")
        expect(self.bar(page)).to_contain_text("Labelling… 0 of 6 done")
        for control in [*page.locator("input.tick").all(), self.menu(page), self.bar(page).get_by_role("button", name="Untick all")]:
            expect(control).to_be_disabled()
        page.locator("#q").fill("Issue 1")  # Those hidden are still sent.
        page.locator("#q").fill("")
        self.assertEqual(len(sent), 4)
        may_answer.release()
        expect(self.bar(page)).to_contain_text("Labelling… 1 of 6 done")
        page.get_by_role("link", name="My PRs").click(no_wait_after=True)
        page.wait_for_timeout(500)
        self.assertEqual(asked, ["beforeunload"])
        expect(page.locator("body[data-is-same]")).to_have_count(1)
        may_answer.release(5)
        expect(self.rows(page, "issue-waiting")).to_have_count(6)
        self.assertEqual(len(sent), 6)

    def test_those_that_failed_are_named_until_you_dismiss_it(self) -> None:
        self.issue(1)
        self.issue(2)
        self.issue(3, "needs-triage", "wontfix")
        self.github.lost, self.github.lost_answer, self.github.arrives = {"repos/acme/app/issues/2/labels"}, "timed out", False
        self.github.kept_labels = {"wontfix": "Not yours"}
        page = self.open_list()
        self.tick(page, "Issue 1", "Issue 2", "Issue 3")
        self.mark(page)
        self.menu(page).select_option("needs-info")
        expect(page.locator("body[data-is-same]")).to_have_count(0)  # The list was brought up to date.
        failed = page.get_by_role("region", name="Not labelled as you asked")
        said = [
            "acme/app#2 GitHub didn’t answer. What you see now is what it has: try again if that isn’t what you asked for.",
            "acme/app#3 needs-info was added. GitHub refused to remove wontfix: Not yours",
        ]
        expect(failed.get_by_role("listitem")).to_have_text(said)
        expect(failed.get_by_role("link", name="acme/app#2")).to_have_attribute("href", "/issue/acme/app/2")
        self.assertEqual(sorted(self.names(self.rows(page, "issue-waiting"))), ["acme/app#1", "acme/app#3"])
        self.assertEqual(self.names(self.rows(page, "issue-triage")), ["acme/app#2"])
        expect(page.locator("input.tick:checked")).to_have_count(0)
        page.reload()
        expect(failed.get_by_role("listitem")).to_have_text(said)
        failed.get_by_role("button", name="Dismiss").click()
        expect(failed).to_be_hidden()
        page.reload()
        expect(self.rows(page, "issue-triage")).to_have_count(1)
        expect(failed).to_be_hidden()

    def test_without_gh_tracker_the_page_stays_and_says_so(self) -> None:
        self.issue(1)
        page = self.open_list()
        self.tick(page, "Issue 1")
        expect(self.menu(page)).to_be_visible()
        self.stop()
        self.menu(page).select_option("needs-info")
        failed = page.get_by_role("region", name="Not labelled as you asked")
        expect(failed.get_by_role("listitem")).to_have_text([f"acme/app#1 {SILENT}"])
        expect(self.bar(page)).to_be_hidden()

    def test_only_those_the_filter_shows_stay_ticked(self) -> None:
        plan = part_of(100, total=2, title="The plan")
        self.issue(1, title="Parse the file", **plan)
        self.issue(2, title="Write the file", **plan)
        self.issue(3, "ready-for-human")
        page = self.open_list()
        self.tick(page, "Parse the file", "Write the file")
        page.locator("#q").fill("parse")
        expect(self.bar(page)).to_contain_text("1 ticked")
        expect(page.get_by_role("checkbox", name="The plan")).to_be_checked()
        page.locator("#q").fill("")
        expect(page.get_by_role("checkbox", name="Write the file")).not_to_be_checked()
        expect(page.get_by_role("checkbox", name="The plan")).to_be_checked(indeterminate=True)
        page.locator('.tile[data-lane="issue-you"]').click()
        expect(self.bar(page)).to_be_hidden()
        expect(page.locator("input.tick:checked")).to_have_count(0)

    def test_ticked_issues_hold_back_a_reload(self) -> None:
        self.issue(1)
        page = self.open_list()
        self.tick(page, "Issue 1")
        self.mark(page)
        self.add_issue(2)
        self.refresh()
        self.come_back(page)
        expect(page.get_by_role("button", name="Show new data")).to_be_visible()
        expect(page.locator("body[data-is-same]")).to_have_count(1)
        self.bar(page).get_by_role("button", name="Untick all").click()
        self.come_back(page)
        expect(self.rows(page, "issue-triage")).to_have_count(2)

    def test_the_bar_stays_in_view_and_covers_none_of_the_last_rows(self) -> None:
        for number in range(1, 16):
            self.issue(number)
        page = self.open_list()
        for width in (1200, 390):
            with self.subTest(width):
                page.set_viewport_size({"width": width, "height": 700})
                page.evaluate("scrollTo(0, 0)")
                self.tick(page, "Issue 1")
                expect(self.bar(page)).to_be_in_viewport(ratio=1)
                page.evaluate("scrollTo(0, document.body.scrollHeight)")
                expect(self.bar(page)).to_be_in_viewport(ratio=1)
                last, bar = self.rows(page, "issue-triage").last.bounding_box(), self.bar(page).bounding_box()
                assert last and bar
                self.assertLessEqual(last["y"] + last["height"], bar["y"])
                self.assertLessEqual(page.evaluate("document.body.scrollWidth"), width)


class IssueAgentTests(UiCase):
    """Agents started from an issue's row and its page, in your clone."""

    def setUp(self) -> None:
        super().setUp()
        self.config = replace(self.config, agents=(Agent("claude", "true"),))
        self.serve()
        (self.tmp / "prompts" / "fix.md").write_text("---\nname: Fix it\nfor: issue\n---\nFix {{url}}")
        self.add_issue(7, title="Broken")  # Without labels: its row has no third line until an agent does.
        self.add_issue_page(7, title="Broken")
        self.refresh()
        self.errors: list[str] = []
        self.addCleanup(lambda: self.assertEqual(self.errors, []))

    def open_watched(self, address: str) -> Page:
        """Keeps what goes wrong there, such as what the content security policy refuses."""
        context = self.browser.new_context(base_url=f"http://127.0.0.1:{self.port}")
        self.addCleanup(context.close)
        page = context.new_page()
        page.on("dialog", lambda dialog: dialog.accept("Tidy up"))  # What “New action…” asks.
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.on("console", lambda message: self.errors.append(message.text) if message.type == "error" and not re.search("status of 40[03]", message.text) else None)
        page.clock.install()
        page.goto(address)
        return page

    def run_menu(self, page: Page) -> list[str]:
        page.locator(".run").click()
        expect(page.locator("#run-menu-pr")).to_have_text("acme/app#7")
        return page.locator("#run-menu [data-action]").all_inner_texts()

    def test_it_starts_from_the_row_and_from_the_page(self) -> None:
        def running() -> None:
            """An agent on the issue, without a terminal."""
            script = self.build / "runs" / "fix.command"
            script.parent.mkdir(parents=True, exist_ok=True)
            script.write_text("#!/bin/zsh\nread\n")
            script.chmod(0o755)
            record_run(script, "https://github.com/acme/app/issues/7", "Fix it", "claude", datetime.now(UTC), self.clone)
            process = subprocess.Popen([str(script)], stdin=subprocess.PIPE)
            self.addCleanup(process.communicate, b"\n")

        for address in ("/?view=issues", "/issue/acme/app/7"):
            with self.subTest(address):
                shutil.rmtree(self.build / "runs", ignore_errors=True)
                page = self.open_watched(address)
                may_start = threading.Event()
                self.addCleanup(may_start.set)

                def launch(*_: object, may_start: threading.Event = may_start) -> None:
                    may_start.wait(20)
                    running()

                with mock.patch("ghtracker.server.launch", launch):
                    self.assertEqual(self.run_menu(page), ["Fix it"])
                    page.get_by_role("button", name="Fix it").click()
                    expect(page.locator(".agent-run")).to_have_text("Fix it starting…")
                    expect(page.locator(".agent-run")).to_be_visible()
                    may_start.set()
                    expect(page.locator("#toast")).to_contain_text("Fix it: started claude on #7 in ")
                self.mark(page)
                page.clock.run_for(7_000)
                expect(page.locator(".agent-run")).to_contain_text("Fix it running")
                # The list reloads to show it; the issue's page doesn't.
                self.assertEqual(page.evaluate("'isSame' in document.body.dataset"), address.startswith("/issue/"))

    def test_why_it_did_not_start_is_said(self) -> None:
        page = self.open_watched("/issue/acme/app/7")
        with mock.patch("ghtracker.server.launch", side_effect=LaunchError("No app for it")):
            self.run_menu(page)
            page.get_by_role("button", name="Fix it").click()
            expect(page.locator("#toast")).to_have_text("No app for it")
        expect(page.locator(".agent-run")).to_have_count(0)

    def test_a_new_action_from_the_page_is_for_issues_also_after_a_restart(self) -> None:
        page = self.open_watched("/issue/acme/app/7")
        self.restart()  # The page has the old token.
        with mock.patch("ghtracker.server.open_in_editor"):
            self.run_menu(page)
            page.locator("#new-action").click()
            expect(page.locator("#toast")).to_contain_text("Created ")
        self.assertIn("\nfor: issue\n", (self.tmp / "prompts" / "tidy-up.md").read_text())
        self.assertEqual(self.run_menu(page), ["Fix it", "Tidy up"])


class AnswerTests(UiCase):
    """Commenting on an issue, closing and reopening it, from its page."""

    def setUp(self) -> None:
        super().setUp()
        self.add_issue(7, "ready-for-human", title="Fix it")
        self.add_issue_page(7, title="Fix it")
        self.refresh()
        self.errors: list[str] = []
        self.addCleanup(lambda: self.assertEqual(self.errors, []))

    def issue(self) -> Page:
        page = self.open("about:blank")
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.goto("/issue/acme/app/7")
        return page

    def button(self, page: Page, name: str) -> Locator:
        return page.locator("#answer").get_by_role("button", name=name, exact=True)

    def write(self, page: Page, text: str) -> None:
        page.locator("#answer textarea").fill(text)
        expect(page.locator("#answer .saved")).to_have_text(SAVED)

    def test_what_you_write_is_saved_as_you_type(self) -> None:
        page = self.issue()
        self.write(page, "Half a thought")
        page.reload()
        expect(page.locator("#answer textarea")).to_have_value("Half a thought")
        page.locator("#answer textarea").fill("Typed right before leaving")
        page.goto("/?view=issues")
        expect(page.locator(".issue a.stat")).to_have_text("1 unsent comment")
        page.locator(".issue a.stat").click()
        expect(page.locator("#answer textarea")).to_have_value("Typed right before leaving")

    def test_what_you_type_right_before_a_reload_is_there_after_it(self) -> None:
        page = self.issue()
        area = page.locator("#answer textarea")
        for text in ("One", "Two"):
            area.fill(text)
            page.reload()
            expect(area).to_have_value(text)
            page.wait_for_load_state("networkidle")  # It loaded itself again, and its scripts ran.
        area.press("End")
        page.keyboard.type(" and more")
        expect(page.locator("#answer .saved")).to_have_text(SAVED)

    def test_what_you_type_before_the_scripts_ran_is_saved(self) -> None:
        page = self.issue()
        self.write(page, "Half a thought")
        self.before_the_scripts(page, "/issue/acme/app/7", lambda: page.locator("#answer textarea").fill("A whole one"))
        expect(page.locator("#answer .saved")).to_have_text(SAVED)
        page.reload()
        expect(page.locator("#answer textarea")).to_have_value("A whole one")

    def test_a_comment_is_sent_and_shown(self) -> None:
        page = self.issue()
        self.write(page, "On it")
        self.button(page, "Comment").click()
        expect(page.locator(".conversation .markdown")).to_have_text("On it")
        expect(page.locator("#answer textarea")).to_have_value("")
        self.assertEqual(len(self.github.sent), 1)

    def test_it_is_sent_with_the_keys_too(self) -> None:
        page = self.issue()
        page.locator("#answer textarea").fill("On it")
        page.keyboard.press("ControlOrMeta+Enter")
        expect(page.locator(".conversation .markdown")).to_have_text("On it")

    def test_while_it_is_sent_nothing_can_be_pressed_again(self) -> None:
        page = self.issue()
        held: list[Route] = []
        page.route(re.compile(r"/comment$"), held.append)
        self.write(page, "On it")
        self.button(page, "Comment").click()
        for name in ("Commenting…", "Close as completed", "Close as not planned"):
            expect(self.button(page, name)).to_be_disabled()
        expect(page.locator("#answer textarea")).not_to_be_editable()
        held[0].continue_()
        expect(page.locator(".conversation .markdown")).to_have_text("On it")

    def test_closing_and_reopening_move_it_in_other_tabs_too(self) -> None:
        page = self.issue()
        listing = self.open("/?view=issues")
        self.button(page, "Close as not planned").click()
        expect(page.locator("#header .state")).to_have_text("Not planned")
        self.assertEqual(self.github.sent[0]["state_reason"], "not_planned")
        self.come_back(listing)
        expect(listing.locator(".issue")).to_have_count(0)
        self.button(page, "Reopen").click()
        expect(page.locator("#header .state")).to_have_text("Open")
        self.come_back(listing)
        expect(listing.locator(".issue")).to_have_count(1)

    def test_a_refusal_keeps_what_you_wrote(self) -> None:
        page = self.issue()
        self.github.refused_state = "Forbidden"
        self.button(page, "Close as completed").click()
        expect(page.locator("#answer .refusal")).to_have_text("GitHub refused it: Forbidden")
        expect(self.button(page, "Close as completed")).to_be_enabled()
        self.github.refusal = "Blocked"
        self.write(page, "Done")
        self.button(page, "Close as completed").click()
        expect(page.locator("#answer .refusal")).to_contain_text("GitHub refused it: ")
        expect(page.locator("#answer textarea")).to_have_value("Done")

    def test_a_comment_sent_without_closing(self) -> None:
        page = self.issue()
        self.github.refused_state = "Forbidden"
        self.write(page, "Done")
        self.button(page, "Close as completed").click()
        expect(page.locator("#answer .refusal")).to_have_text("Your comment was sent, but the issue isn’t closed: GitHub refused it: Forbidden")
        expect(page.locator(".conversation .markdown")).to_have_text("Done")
        expect(page.locator("#answer textarea")).to_have_value("")
        self.github.refused_state = None
        self.button(page, "Close as completed").click()
        expect(page.locator("#header .state")).to_have_text("Done")
        self.assertEqual([sent.get("body", sent.get("state")) for sent in self.github.sent], ["Done", "closed"])

    def test_after_a_restart(self) -> None:
        page = self.issue()
        self.restart()
        self.write(page, "On it")
        self.button(page, "Comment").click()
        expect(page.locator(".conversation .markdown")).to_have_text("On it")

    def test_without_gh_tracker(self) -> None:
        page = self.issue()
        self.write(page, "On it")
        self.stop()
        self.button(page, "Comment").click()
        expect(page.locator("#answer .refusal")).to_have_text(SILENT)
        expect(page.locator("#answer textarea")).to_have_value("On it")

    def test_a_text_changed_in_another_tab_is_not_sent(self) -> None:
        one, other = self.issue(), self.issue()
        self.write(one, "From the first tab")
        other.locator("#answer textarea").fill("From the other")
        expect(other.locator("#answer .saved")).to_have_text(f"Not saved. {OTHER_TAB}")
        self.button(other, "Comment").click()
        expect(other.locator("#answer .refusal")).to_have_text(OTHER_TAB)
        self.assertEqual(self.github.sent, [])


def status(name: str) -> dict[str, Any]:
    """One that every repository of the fake GitHub has."""
    return next(found for found in STATUSES if found["name"] == name)


class SavedCopyTests(UiCase):
    """The page of an issue while GitHub can't be asked."""

    def test_you_write_on_it_and_it_is_gone_once_github_answers(self) -> None:
        self.add_issue(7, "ready-for-human")
        self.add_issue_page(7)
        self.refresh()
        self.github.down = "error connecting to api.github.com"
        page = self.open("/issue/acme/app/7")
        note = page.locator("#saved-copy")
        expect(note).to_contain_text("Saved copy, read just now. error connecting to api.github.com")
        page.locator("#answer textarea").fill("On it")
        expect(page.locator("#answer .saved")).to_have_text(SAVED)
        page.get_by_role("button", name="Assign to me").click()
        expect(page.locator('.refusal[data-of="assign"]')).to_contain_text("GitHub can’t be reached")
        expect(note).to_contain_text("Saved copy")
        self.github.down = None
        page.get_by_role("button", name="Assign to me").click()
        expect(page.get_by_role("button", name="Unassign me")).to_be_visible()
        expect(note).to_be_empty()
        expect(page.locator("#answer textarea")).to_have_value("On it")


class StatusTests(UiCase):
    """The menu of an issue's status, on its page."""

    def setUp(self) -> None:
        super().setUp()
        self.add_issue(7, "ready-for-human", title="Fix it", status=status("Todo"))
        self.add_issue_page(7, title="Fix it", status=status("Todo"), viewerCanSetStatus=True, viewerCanUpdate=True)
        self.add_issue_page(12, title="The first")
        self.refresh()
        self.errors: list[str] = []
        self.addCleanup(lambda: self.assertEqual(self.errors, []))

    def issue(self) -> Page:
        page = self.open("about:blank")
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.goto("/issue/acme/app/7")
        return page

    def badge(self, page: Page) -> Locator:
        return page.locator("#header .status-button")

    def option(self, page: Page, name: str) -> Locator:
        return page.locator("#status-menu").get_by_role("button", name=name, exact=True)

    def pick(self, page: Page, name: str) -> None:
        self.badge(page).click()
        self.option(page, name).click()

    def statuses_sent(self) -> list[str]:
        return [sent["status"] for sent in self.github.sent if sent.get("operation") == "SetStatus"]

    def test_picking_one_with_the_mouse_applies_it_at_once(self) -> None:
        page = self.issue()
        expect(self.badge(page)).to_have_text("Todo")
        expect(page.locator("#status-menu")).to_be_hidden()
        self.badge(page).click()
        groups = page.locator("#status-menu").get_by_role("group")
        expect(groups.first).to_have_accessible_name("Open")
        expect(groups.nth(1)).to_have_accessible_name("Closed")
        expect(self.option(page, "Todo")).to_have_attribute("aria-current", "true")
        menu, badge = page.locator("#status-menu").bounding_box(), self.badge(page).bounding_box()
        assert menu is not None and badge is not None
        self.assertGreater(menu["y"], badge["y"] + badge["height"])
        self.option(page, "In progress").click()
        expect(self.badge(page)).to_have_text("In progress")
        expect(page.locator("#status-menu")).to_be_hidden()
        self.assertEqual(self.statuses_sent(), ["IS_In_progress"])
        self.pick(page, "In progress")  # The current one.
        expect(page.locator("#status-menu")).to_be_hidden()
        self.assertEqual(self.statuses_sent(), ["IS_In_progress"])

    def test_with_the_keyboard(self) -> None:
        page = self.issue()
        self.badge(page).focus()
        page.keyboard.press("Enter")
        expect(self.option(page, "Todo")).to_be_focused()
        page.keyboard.press("ArrowUp")
        expect(self.option(page, "Backlog")).to_be_focused()
        page.keyboard.press("Escape")
        expect(page.locator("#status-menu")).to_be_hidden()
        expect(self.badge(page)).to_be_focused()
        page.keyboard.press("Space")
        expect(self.option(page, "Todo")).to_be_focused()
        page.keyboard.press("ArrowDown")
        page.keyboard.press("Enter")
        expect(self.badge(page)).to_have_text("In progress")
        expect(self.badge(page)).to_be_focused()
        self.assertEqual(self.statuses_sent(), ["IS_In_progress"])

    def test_an_edit_and_a_comment_being_written_stay(self) -> None:
        page = self.issue()
        page.get_by_role("button", name="Edit the title and description").click()
        form = page.locator('.edit-form[data-of="issue"]')
        form.locator("input").fill("Fix the crash")
        form.locator("textarea").fill("It crashes")
        page.locator("#answer textarea").fill("Half a thought")
        self.pick(page, "Done")
        expect(self.badge(page)).to_have_text("Done")
        expect(page.locator("#answer").get_by_role("button", name="Reopen")).to_be_enabled()
        expect(form.locator("input")).to_have_value("Fix the crash")
        expect(form.locator("textarea")).to_have_value("It crashes")
        expect(page.locator("#answer textarea")).to_have_value("Half a thought")
        self.assertEqual([sent["operation"] for sent in self.github.sent], ["SetStatus"])
        self.pick(page, "In review")
        expect(page.locator("#answer").get_by_role("button", name="Close as completed")).to_be_enabled()
        expect(page.locator("#answer textarea")).to_have_value("Half a thought")

    def test_while_it_is_sent_nothing_can_be_pressed_again(self) -> None:
        page = self.issue()
        held: list[Route] = []
        page.route(re.compile(r"/status$"), held.append)
        self.pick(page, "In review")
        expect(self.badge(page)).to_have_text("Changing…")
        expect(self.badge(page)).to_be_disabled()
        for name in ("Close as completed", "Comment"):
            expect(page.locator("#answer").get_by_role("button", name=name)).to_be_disabled()
        expect(page.get_by_role("button", name="Assign to me")).to_be_disabled()
        held[0].continue_()
        expect(self.badge(page)).to_have_text("In review")
        expect(self.badge(page)).to_be_enabled()

    def test_a_duplicate_asks_for_the_other_issue(self) -> None:
        page = self.issue()
        self.pick(page, "Duplicate")
        field = page.get_by_role("textbox", name="The issue it duplicates")
        expect(field).to_be_focused()
        expect(self.option(page, "Duplicate")).to_have_attribute("aria-expanded", "true")
        self.assertEqual(self.statuses_sent(), [])
        page.get_by_role("button", name="Apply").click()  # It asks for one first.
        expect(field).to_be_visible()
        page.keyboard.press("Escape")
        self.badge(page).click()
        expect(field).to_be_hidden()
        self.option(page, "Duplicate").click()
        field.fill("https://github.com/acme/app/issues/12")
        page.get_by_role("button", name="Apply").click()
        expect(self.badge(page)).to_have_text("Duplicate")
        expect(page.locator("#header .duplicate-of")).to_have_text("of #12")
        expect(page.locator("#header .duplicate-of a")).to_have_attribute("href", "/issue/acme/app/12")
        self.assertEqual(self.github.sent[-1]["duplicate"], "I_acme/app_12")

    def test_a_refusal_shows_under_the_header(self) -> None:
        page = self.issue()
        self.pick(page, "Duplicate")
        page.get_by_role("textbox", name="The issue it duplicates").fill("99")
        page.keyboard.press("Enter")
        refusal = page.locator('#header .refusal')
        expect(refusal).to_have_text("acme/app#99 isn’t an issue on GitHub, or you can’t see it.")
        expect(self.badge(page)).to_have_text("Todo")
        expect(self.badge(page)).to_be_enabled()
        self.github.refusal = "Resource not accessible"
        self.pick(page, "Done")
        expect(refusal).to_have_text("GitHub refused it: Resource not accessible")

    def test_without_the_right_it_opens_nothing(self) -> None:
        self.github.issue_pages[("acme/app", 7)]["viewerCanSetStatus"] = False
        page = self.issue()
        expect(page.locator("#header .state")).to_have_text("Todo")
        expect(self.badge(page)).to_have_count(0)


class EditTests(UiCase):
    """Editing an issue's title and description, and your comment there, on its page."""

    def setUp(self) -> None:
        super().setUp()
        self.add_issue(7, "ready-for-human", title="Fix it")
        self.add_issue_page(7, title="Fix it", viewerCanUpdate=True, labels={"nodes": [{"name": "ready-for-human", "color": "0e8a16"}]})
        self.github.comment_on_issue("acme/app", 7, ME, "Mine")
        self.refresh()
        self.errors: list[str] = []
        self.asked: list[str] = []
        self.addCleanup(lambda: self.assertEqual(self.errors, []))

    def issue(self) -> Page:
        page = self.open("about:blank")
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.on("dialog", lambda dialog: self.asked.append(dialog.message))
        page.goto("/issue/acme/app/7")
        return page

    def edit(self, page: Page, name: str = "Edit the title and description") -> None:
        page.get_by_role("button", name=name).click()

    def form(self, page: Page, of: str = "issue") -> Locator:
        return page.locator(f'.edit-form[data-of="{of}"]')

    def button(self, form: Locator, name: str) -> Locator:
        return form.get_by_role("button", name=name, exact=True)

    def write(self, form: Locator, text: str) -> None:
        form.locator("textarea").fill(text)
        expect(form.locator(".saved")).to_have_text(SAVED)

    def test_spaces_added_at_the_start_of_the_text_are_saved(self) -> None:
        page = self.issue()
        self.edit(page)
        self.write(self.form(page), "    What is wrong")
        self.button(self.form(page), "Save").click()
        expect(self.form(page)).to_be_hidden()
        self.assertEqual(self.github.sent[-1], {"path": "repos/acme/app/issues/7", "body": "    What is wrong"})

    def test_what_you_type_right_before_a_reload_or_before_the_scripts_ran_is_saved(self) -> None:
        page = self.issue()
        self.edit(page)
        form = self.form(page)
        form.locator("textarea").fill("Right before")
        page.reload()
        expect(form.locator("textarea")).to_have_value("Right before")
        self.before_the_scripts(page, "/issue/acme/app/7", lambda: form.locator("textarea").fill("Too early"))
        expect(form.locator(".saved")).to_have_text(SAVED)
        page.reload()
        expect(form.locator("textarea")).to_have_value("Too early")
        self.button(form, "Save").click()
        expect(form).to_be_hidden()
        self.assertEqual(self.github.sent[-1], {"path": "repos/acme/app/issues/7", "body": "Too early"})

    def test_it_opens_in_the_place_of_the_text_and_closes_without_asking(self) -> None:
        page = self.issue()
        expect(self.form(page)).to_be_hidden()
        self.edit(page)
        expect(self.form(page).locator("input")).to_have_value("Fix it")
        expect(self.form(page).locator("textarea")).to_have_value("What is wrong")
        expect(page.locator("#thread > section").first.locator(".markdown")).to_be_hidden()
        expect(page.get_by_role("button", name="Edit the title and description")).to_be_hidden()
        self.button(self.form(page), "Cancel").click()
        expect(self.form(page)).to_be_hidden()
        expect(page.locator("#thread > section").first.locator(".markdown")).to_have_text("What is wrong")
        self.assertEqual((self.asked, self.github.sent), ([], []))

    def test_the_title_and_description_are_saved_with_the_button(self) -> None:
        page = self.issue()
        self.edit(page)
        self.form(page).locator("input").fill("Fix the crash")
        self.form(page).locator("input").press("Enter")  # Alone, it saves nothing.
        self.write(self.form(page), "It crashes")
        self.button(self.form(page), "Save").click()
        expect(page.locator("#header h1")).to_have_text("Fix the crash")
        expect(page.locator("#thread > section").first.locator(".markdown")).to_have_text("It crashes")
        expect(self.form(page)).to_be_hidden()
        self.assertEqual(self.github.sent, [{"path": "repos/acme/app/issues/7", "title": "Fix the crash", "body": "It crashes"}])

    def test_your_comment_is_saved_with_the_keys(self) -> None:
        page = self.issue()
        self.edit(page, "Edit your comment of 2026-12-20 12:40")
        expect(self.form(page, "700").locator("textarea")).to_be_focused()
        page.keyboard.type(", fixed")
        page.keyboard.press("ControlOrMeta+Enter")
        expect(page.locator(".conversation .markdown")).to_have_text("Mine, fixed")
        expect(self.form(page, "700")).to_be_hidden()
        self.assertEqual(self.github.sent, [{"path": "repos/acme/app/issues/comments/700", "body": "Mine, fixed"}])

    def test_what_you_change_stays_open_after_a_reload_and_a_restart(self) -> None:
        page = self.issue()
        self.edit(page)
        self.write(self.form(page), "Half a thought")
        page.reload()
        expect(self.form(page).locator("textarea")).to_have_value("Half a thought")
        self.restart()
        page.reload()
        self.form(page).locator("textarea").fill("Typed right before leaving")
        page.goto("/?view=issues")
        expect(page.locator(".issue a.stat")).to_have_text("1 unsent edit")
        page.locator(".issue a.stat").click()
        expect(self.form(page).locator("textarea")).to_have_value("Typed right before leaving")

    def test_cancel_asks_and_drops_what_you_changed(self) -> None:
        page = self.issue()
        self.edit(page)
        self.write(self.form(page), "Never mind")
        self.button(self.form(page), "Cancel").click()
        expect(self.form(page)).to_be_hidden()
        self.assertEqual(self.asked, ["Drop your changes?"])
        self.assertTrue(self.app.drafts.of("acme/app", 7).is_empty)
        self.edit(page)
        expect(self.form(page).locator("textarea")).to_have_value("What is wrong")

    def test_what_changed_on_github_is_shown_and_can_be_replaced(self) -> None:
        page = self.issue()
        self.edit(page)
        self.write(self.form(page), "Mine <now>")
        self.github.issue_pages[("acme/app", 7)] |= {"title": "Renamed", "body": "Somebody’s <b>text</b>", "bodyHTML": "<p>Theirs</p>"}
        self.button(self.form(page), "Save").click()
        expect(self.form(page).locator(".refusal")).to_have_text(CHANGED)
        expect(self.form(page).locator(".now pre")).to_have_text("Somebody’s <b>text</b>")
        expect(self.form(page).locator("textarea")).to_have_value("Mine <now>")
        expect(self.form(page).locator("input")).to_have_value("Renamed")  # You left it alone.
        self.assertEqual(self.github.sent, [])
        page.reload()  # It still warns before it replaces anything.
        self.button(self.form(page), "Save").click()
        self.button(self.form(page), "Replace it").click()
        expect(self.form(page)).to_be_hidden()
        self.assertEqual(self.github.sent, [{"path": "repos/acme/app/issues/7", "body": "Mine <now>"}])

    def test_a_refusal_keeps_what_you_wrote(self) -> None:
        page = self.issue()
        self.github.refusal = "Body is too long"
        self.edit(page)
        self.write(self.form(page), "Long")
        self.button(self.form(page), "Save").click()
        expect(self.form(page).locator(".refusal")).to_have_text("GitHub refused it: Body is too long")
        expect(self.form(page).locator("textarea")).to_have_value("Long")
        expect(self.button(self.form(page), "Save")).to_be_enabled()

    def test_commenting_keeps_an_open_edit(self) -> None:
        page = self.issue()
        self.edit(page)
        self.form(page).locator("textarea").fill("Still writing")
        page.locator("#answer textarea").fill("On it")
        page.locator("#answer").get_by_role("button", name="Comment", exact=True).click()
        expect(page.locator(".conversation .markdown")).to_have_count(2)
        expect(self.form(page).locator("textarea")).to_have_value("Still writing")

    def test_labelling_keeps_what_you_type_meanwhile_and_the_cursor(self) -> None:
        page = self.issue()
        self.edit(page)
        self.write(self.form(page), "Before")
        held: list[Route] = []
        page.route(re.compile(r"/issue/acme/app/7$"), held.append)
        page.get_by_role("button", name="Edit labels").click()
        picker = page.get_by_role("dialog", name="Labels")
        picker.get_by_role("checkbox", name="needs-info").check()
        picker.get_by_role("button", name="Apply").click()
        while not held:
            page.wait_for_timeout(20)
        area = self.form(page).locator("textarea")
        area.fill("Before and after")
        area.evaluate("(area) => area.setSelectionRange(2, 4)")
        held[0].continue_()
        expect(page.get_by_role("button", name="Edit labels")).to_be_enabled()
        expect(area).to_have_value("Before and after")
        expect(area).to_be_focused()
        self.assertEqual(area.evaluate("(area) => [area.selectionStart, area.selectionEnd]"), [2, 4])
        page.keyboard.type("!")  # It is the same box, and still saves.
        expect(self.form(page).locator(".saved")).to_have_text(SAVED)
        page.unroute_all()
        while self.app.drafts.of("acme/app", 7).edits[None].new.body != "Be!re and after":  # The status said so already, of what was typed before.
            page.wait_for_timeout(20)
        page.reload()
        expect(self.form(page).locator("textarea")).to_have_value("Be!re and after")

    def test_an_edit_of_a_comment_that_is_gone_is_shown_until_you_delete_it(self) -> None:
        page = self.issue()
        self.edit(page, "Edit your comment of 2026-12-20 12:40")
        self.write(self.form(page, "700"), "Worth keeping")
        del self.github.issue_pages[("acme/app", 7)]["comments"]["nodes"][0]
        page.reload()
        expect(page.locator(".lost-edit pre")).to_have_text("Worth keeping")
        page.get_by_role("button", name="Delete this edit").click()
        expect(page.locator(".lost-edit")).to_have_count(0)
        self.assertEqual(self.asked, ["Delete this unsent edit?"])
        self.assertTrue(self.app.drafts.of("acme/app", 7).is_empty)

    def test_an_edit_changed_in_another_tab_is_not_saved_over(self) -> None:
        one, other = self.issue(), self.issue()
        self.edit(one)
        self.edit(other)
        self.write(self.form(one), "From the first tab")
        self.form(other).locator("textarea").fill("From the other")
        expect(self.form(other).locator(".saved")).to_have_text(f"Not saved. {OTHER_TAB}")
        self.button(self.form(other), "Save").click()
        expect(self.form(other).locator(".refusal")).to_have_text(OTHER_TAB)
        self.assertEqual(self.github.sent, [])


class NewIssueTests(UiCase):
    """The form for a new issue, from the list and to the issue it creates."""

    def setUp(self) -> None:
        super().setUp()
        self.add_issue(1, title="Old")
        self.add_issue(1, repo="acme/lib", title="Older")
        self.github.repository_labels["acme/lib"] = ["Delayed", "ready-for-human"]
        self.refresh()
        self.errors: list[str] = []
        self.addCleanup(lambda: self.assertEqual(self.errors, []))

    def form(self, address: str = "/new-issue?repo=acme%2Fapp") -> Page:
        page = self.open("about:blank")
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.goto(address)
        return page

    def fields(self, page: Page) -> tuple[Locator, Locator, Locator]:
        return tuple(page.locator(f"#new-issue [name={name}]") for name in ("repository", "title", "description"))  # type: ignore[return-value]

    def chips(self, page: Page) -> Locator:
        """The labels ticked, beside the button."""
        return page.locator("#new-issue .labels-row .label")

    def pick(self, page: Page, *names: str) -> None:
        """Ticks them in the picker, or unticks those that are."""
        self.button(page, "Choose labels").click()
        for name in names:
            page.get_by_role("dialog", name="Labels").get_by_role("checkbox", name=name).click()
        page.keyboard.press("Escape")

    def button(self, page: Page, name: str) -> Locator:
        return page.locator("#new-issue").get_by_role("button", name=name, exact=True)

    def test_the_label_that_means_needs_triage_starts_ticked(self) -> None:
        self.github.repository_labels["acme/lib"] = ["bug", "to-sort", "unsorted"]
        for name in ("to-sort", "unsorted"):
            self.app.store.followed.say("R_acme/lib", "acme/lib", name, Meaning.NEEDS_TRIAGE)
        page = self.form()
        repository, title, _ = self.fields(page)
        expect(self.chips(page)).to_have_text(["needs-triage"])
        title.fill("It breaks")
        expect(page.locator("#new-issue .saved")).to_have_text(SAVED)
        repository.select_option("acme/lib")
        expect(self.chips(page)).to_have_text(["to-sort"])  # The first of them.
        self.pick(page, "bug")
        expect(self.chips(page)).to_have_text(["bug", "to-sort"])
        repository.select_option("acme/app")  # Once you ticked one, what you ticked is what you get.
        expect(self.chips(page)).to_have_count(0)
        repository.select_option("acme/lib")
        expect(self.chips(page)).to_have_text(["bug", "to-sort"])

    def test_without_a_connection_it_offers_the_labels_last_read(self) -> None:
        self.assertEqual(self.get("/labels?repo=acme/lib")[0], 200)
        self.github.down = NO_CONNECTION
        page = self.form("/new-issue?repo=acme%2Flib")
        picker = page.get_by_role("dialog", name="Labels")
        self.button(page, "Choose labels").click()
        note = picker.locator(":scope > p")
        expect(note).to_have_text(LABELS_SAVED)
        expect(picker.locator(".label-option:visible")).to_have_text(["Delayed", "ready-for-human"])
        page.keyboard.press("Escape")
        self.github.down = None
        self.github.repository_labels["acme/lib"] = ["bug"]
        self.button(page, "Choose labels").click()
        expect(picker.locator(".label-option:visible")).to_have_text(["bug"])
        expect(note).to_have_text("")

    def test_from_the_list_to_the_new_issue_and_back(self) -> None:
        page = self.open("/?view=issues&repo=acme%2Fapp")
        page.get_by_role("link", name="New issue").click()
        repository, title, description = self.fields(page)
        expect(repository).to_have_value("acme/app")
        expect(self.chips(page)).to_have_text(["needs-triage"])
        title.fill("It breaks")
        description.fill("When I click.")
        self.button(page, "Create issue").click()
        expect(page.locator("#header h1")).to_have_text("It breaks")
        self.assertIn("/issue/acme/app/2", page.url)
        self.assertEqual(self.github.sent[0]["labels"], ["needs-triage"])
        self.back_to_the_list(page)
        expect(page.locator(".issue .title")).to_have_text(["It breaks", "Old"])
        expect(page.get_by_role("link", name="New issue")).to_be_visible()

    def test_each_tick_changes_the_form_at_once(self) -> None:
        page = self.form()
        title = self.fields(page)[1]
        title.fill("It breaks")
        self.button(page, "Choose labels").click()
        picker = page.get_by_role("dialog", name="Labels")
        expect(picker.get_by_role("button", name="Apply")).to_have_count(0)
        expect(picker.locator(".label-option").first).to_have_text("needs-triage")
        picker.get_by_role("checkbox", name="delayed").check()
        picker.get_by_role("checkbox", name="wontfix").check()
        expect(self.chips(page)).to_have_text(["delayed", "needs-triage", "wontfix"])
        picker.get_by_role("checkbox", name="needs-triage").uncheck()
        expect(self.chips(page)).to_have_text(["delayed", "wontfix"])
        page.keyboard.press("ControlOrMeta+Enter")  # In the picker it creates nothing.
        page.keyboard.press("Escape")
        expect(self.button(page, "Choose labels")).to_be_focused()
        expect(self.chips(page)).to_have_text(["delayed", "wontfix"])
        expect(page.locator("#new-issue .saved")).to_have_text(SAVED)
        self.assertEqual(self.github.sent, [])
        self.button(page, "Create issue").click()
        expect(page.locator(".about .label")).to_have_text(["delayed", "wontfix"])

    def test_the_labels_are_those_of_the_repository_picked(self) -> None:
        page = self.form("/new-issue")
        repository, title, _ = self.fields(page)
        expect(repository).to_have_value("")
        expect(self.button(page, "Choose labels")).to_be_disabled()
        repository.select_option("acme/app")
        expect(self.chips(page)).to_have_text(["needs-triage"])
        self.pick(page, "delayed", "wontfix")
        title.fill("It breaks")
        repository.select_option("acme/lib")
        expect(self.chips(page)).to_have_text(["Delayed"])  # It has that one too, in other capitals.
        self.pick(page, "ready-for-human")
        repository.select_option("acme/app")
        expect(self.chips(page)).to_have_text(["delayed", "needs-triage", "ready-for-human", "wontfix"])  # The others were kept.
        repository.select_option("acme/lib")
        self.button(page, "Create issue").click()
        expect(page.locator("#header h1")).to_have_text("It breaks")
        self.assertEqual(self.github.sent[0]["labels"], ["Delayed", "ready-for-human"])

    def test_what_you_type_right_before_a_reload_or_before_the_scripts_ran_is_saved(self) -> None:
        page = self.form()
        repository, title, description = self.fields(page)
        title.fill("It breaks")
        page.reload()
        expect(title).to_have_value("It breaks")

        def write() -> None:
            description.fill("Too early")
            repository.select_option("acme/lib")

        self.before_the_scripts(page, "/new-issue", write)
        expect(page.locator("#new-issue .saved")).to_have_text(SAVED)
        expect(self.chips(page)).to_have_count(0)  # Of the repository picked, where no label means needs triage.
        page.reload()
        expect(description).to_have_value("Too early")
        expect(repository).to_have_value("acme/lib")

    def test_it_is_not_offered_where_you_may_not_label_issues(self) -> None:
        self.github.repositories["acme/app"] = "READ"
        page = self.form()
        title = self.fields(page)[1]
        expect(page.locator("#new-issue .labels-field")).to_be_hidden()
        title.fill("It breaks")
        self.button(page, "Create issue").click()
        expect(page.locator("#header h1")).to_have_text("It breaks")
        self.assertEqual(self.github.sent[0]["labels"], [])

    def held_labels(self) -> tuple[Page, list[Route]]:
        """The form, with a title, while the labels of its repository are being read."""
        page = self.open("about:blank")
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        held: list[Route] = []
        page.route(re.compile(r"/labels\?"), held.append)
        page.goto("/new-issue?repo=acme%2Fapp")
        self.fields(page)[1].fill("It breaks")
        while not held:
            page.wait_for_timeout(50)
        return page, held

    def test_create_waits_for_the_labels(self) -> None:
        page, held = self.held_labels()
        page.keyboard.press("ControlOrMeta+Enter")
        expect(self.button(page, "Creating…")).to_be_disabled()
        held[0].continue_()
        expect(page.locator("#header h1")).to_have_text("It breaks")
        self.assertEqual(self.github.sent[0]["labels"], ["needs-triage"])

    def test_nothing_is_created_when_the_labels_cannot_be_read_while_create_waits(self) -> None:
        page, held = self.held_labels()
        self.button(page, "Create issue").click()
        held[0].fulfill(status=502, json={"error": "gh: Bad Gateway (HTTP 502)"})
        expect(page.locator(".labels-status")).to_contain_text("The labels couldn’t be read. You can create the issue without any.")
        expect(self.button(page, "Create issue")).to_be_enabled()
        expect(self.button(page, "Choose labels")).to_be_disabled()
        self.assertEqual(self.github.sent, [])
        self.button(page, "Create issue").click()
        expect(page.locator("#header h1")).to_have_text("It breaks")
        self.assertEqual(self.github.sent[0]["labels"], [])

    def test_labels_read_while_it_is_being_created_can_still_be_chosen(self) -> None:
        page, held = self.held_labels()
        self.github.refusal = "Forbidden"
        self.button(page, "Create issue").click()
        held[0].continue_()
        expect(page.locator("#new-issue .refusal")).to_have_text("GitHub refused it: Forbidden")
        expect(self.button(page, "Choose labels")).to_be_enabled()

    def test_without_the_labels_it_can_still_be_created(self) -> None:
        self.github.unreadable = "/labels.graphql"
        self.github.repositories.pop("acme/app")
        page = self.form()
        title = self.fields(page)[1]
        expect(page.locator(".labels-status")).to_contain_text("The labels couldn’t be read. You can create the issue without any. gh: Could not resolve")
        expect(self.button(page, "Choose labels")).to_be_disabled()
        title.fill("It breaks")
        self.github.repositories["acme/app"] = "ADMIN"
        page.keyboard.press("ControlOrMeta+Enter")
        expect(page.locator("#header h1")).to_have_text("It breaks")
        self.assertEqual(self.github.sent[0]["labels"], [])

    def test_what_you_write_is_saved_until_you_discard_it(self) -> None:
        page = self.form()
        repository, title, description = self.fields(page)
        expect(self.chips(page)).to_have_text(["needs-triage"])
        self.pick(page, "needs-triage", "wontfix")
        title.fill("Half a thought")
        description.fill("More")
        expect(page.locator("#new-issue .saved")).to_have_text(SAVED)
        repository.select_option("acme/lib")
        title.fill("Typed right before leaving")
        page.goto("/?view=issues")
        page.get_by_role("link", name="Continue your new issue").click()
        expect(repository).to_have_value("acme/lib")
        expect(title).to_have_value("Typed right before leaving")
        expect(description).to_have_value("More")
        expect(self.button(page, "Choose labels")).to_be_enabled()
        expect(self.chips(page)).to_have_count(0)  # acme/lib has none by that name.
        repository.select_option("acme/app")
        expect(self.chips(page)).to_have_text(["wontfix"])
        self.button(page, "Discard").click()
        expect(page.get_by_role("link", name="New issue")).to_be_visible()
        self.assertIsNone(self.app.drafts.new_issue())

    def test_enter_in_the_title_creates_nothing(self) -> None:
        page = self.form()
        title = self.fields(page)[1]
        title.fill("It breaks")
        title.press("Enter")
        expect(page.locator("#new-issue .saved")).to_have_text(SAVED)
        self.assertEqual(self.github.sent, [])

    def test_while_it_is_created_nothing_can_be_pressed_or_written(self) -> None:
        page = self.form()
        held: list[Route] = []
        page.route(re.compile(r"/new-issue/create$"), held.append)
        title = self.fields(page)[1]
        expect(self.chips(page)).to_have_text(["needs-triage"])
        title.fill("It breaks")
        with page.expect_request(re.compile(r"/new-issue/create$")):
            self.button(page, "Create issue").click()
        for control in (self.button(page, "Creating…"), self.button(page, "Discard"), self.button(page, "Choose labels"), *self.fields(page)):
            expect(control).to_be_disabled()
        while not held:
            page.wait_for_timeout(10)
        held[0].continue_()
        expect(page.locator("#header h1")).to_have_text("It breaks")

    def test_a_refusal_says_why_and_keeps_everything(self) -> None:
        self.github.refusal = "Issues has been disabled in this repository."
        page = self.form()
        title = self.fields(page)[1]
        expect(self.chips(page)).to_have_text(["needs-triage"])
        title.fill("It breaks")
        self.button(page, "Create issue").click()
        expect(page.locator("#new-issue .refusal")).to_have_text("GitHub refused it: Issues has been disabled in this repository.")
        expect(title).to_have_value("It breaks")
        expect(title).to_be_editable()
        expect(self.button(page, "Choose labels")).to_be_enabled()
        expect(self.chips(page)).to_have_text(["needs-triage"])
        self.github.refusal = None
        self.button(page, "Create issue").click()
        expect(page.locator("#header h1")).to_have_text("It breaks")

    def test_after_a_restart(self) -> None:
        page = self.form()
        self.restart()
        self.fields(page)[1].fill("It breaks")
        self.button(page, "Create issue").click()
        expect(page.locator("#header h1")).to_have_text("It breaks")

    def test_without_gh_tracker(self) -> None:
        page = self.form()
        title = self.fields(page)[1]
        title.fill("It breaks")
        expect(page.locator("#new-issue .saved")).to_have_text(SAVED)
        self.stop()
        self.button(page, "Create issue").click()
        expect(page.locator("#new-issue .refusal")).to_have_text(SILENT)
        expect(title).to_have_value("It breaks")

    def test_a_text_changed_in_another_tab_is_not_created(self) -> None:
        one, other = self.form(), self.form()
        self.fields(one)[1].fill("From the first tab")
        expect(one.locator("#new-issue .saved")).to_have_text(SAVED)
        self.fields(other)[1].fill("From the other")
        expect(other.locator("#new-issue .saved")).to_have_text(f"Not saved. {OTHER_TAB}")
        self.button(other, "Create issue").click()
        expect(other.locator("#new-issue .refusal")).to_have_text(OTHER_TAB)
        self.assertEqual(self.github.sent, [])


class SettingsTests(UiCase):
    """Choosing the repositories you follow, with the keyboard."""

    def setUp(self) -> None:
        super().setUp()
        self.add_issue(1, title="Mine")
        self.github.repositories["acme/lib"] = "WRITE"
        self.github.public["pub/tool"] = "READ"
        self.github.issues["pub/tool"] = [issue_node(2, repo="pub/tool", title="Theirs")]
        self.refresh()

    def followed(self) -> dict[str, bool | None]:
        return {choice.repo: choice.is_followed for choice in self.app.store.followed.choices().by_id.values()}

    def test_from_the_list_and_back(self) -> None:
        page = self.open("/?view=issues")
        page.get_by_role("link", name="Settings").click()
        expect(page.locator("#header h1")).to_have_text("Settings")
        page.get_by_role("link", name="← List").click()
        expect(page.locator(".issue .title")).to_have_text(["Mine"])
        self.assertTrue(page.url.endswith("/?view=issues"))

    def test_ticking_and_filtering_with_the_keyboard(self) -> None:
        page = self.open("/settings")
        rows = page.locator(".repositories li:visible")
        expect(rows).to_have_count(2)
        page.get_by_role("searchbox", name="Filter repositories by name").press_sequentially("LIB")
        expect(rows).to_have_count(1)
        box = page.get_by_role("checkbox", name="acme/lib")
        page.keyboard.press("Tab")
        expect(box).to_be_focused()
        with page.expect_response("**/settings/follow"):
            page.keyboard.press("Space")
        expect(box).to_be_checked()
        self.assertEqual(self.followed(), {"acme/lib": True})
        with page.expect_response("**/settings/follow"):
            page.keyboard.press("Space")
        expect(box).not_to_be_checked()
        self.assertEqual(self.followed(), {"acme/lib": False})
        page.get_by_role("searchbox").fill("nothing like it")
        expect(page.get_by_text("No repository matches this filter.")).to_be_visible()

    def test_a_tick_that_could_not_be_saved_is_taken_back(self) -> None:
        page = self.open("/settings")
        page.route("**/settings/follow", lambda route: route.abort())
        box = page.get_by_role("checkbox", name="acme/lib")
        box.click()
        expect(page.get_by_role("alert")).to_have_text(SILENT)
        expect(box).not_to_be_checked()

    def test_following_another_after_a_restart(self) -> None:
        page = self.open("/settings")
        self.restart()
        field = page.get_by_role("textbox", name="Follow another repository")
        field.fill("pub/nowhere")
        field.press("Enter")
        expect(page.get_by_role("alert")).to_contain_text("pub/nowhere can’t be read")
        field.fill("https://github.com/pub/tool")
        field.press("Enter")
        expect(page.get_by_role("checkbox", name="pub/tool")).to_be_checked()
        expect(field).to_have_value("")
        page.get_by_role("link", name="← List").click()
        page.goto("/?view=issues")
        expect(page.locator(".issue .title")).to_contain_text(["Mine", "Theirs"])

    def test_it_says_when_github_cannot_be_reached(self) -> None:
        self.github.down = NO_CONNECTION
        page = self.open("/settings")
        expect(page.get_by_role("alert")).to_contain_text("GitHub can’t be reached")
        field = page.get_by_role("textbox", name="Follow another repository")
        field.fill("pub/tool")
        field.press("Enter")
        expect(page.locator(".refusal")).to_contain_text("GitHub can’t be reached")


class PreferenceUiTests(UiCase, PreferenceCase):
    """Changing a setting of config.env, on the settings page."""

    def field(self, page: Page, preference: Preference) -> Locator:
        return page.locator(f"#{preference.value}")

    def said(self, page: Page, preference: Preference) -> Locator:
        return page.locator(f"#said-{preference.value}")

    def test_each_is_found_by_its_label_and_saved(self) -> None:
        self.refresh()
        page = self.open("/settings")
        page.get_by_role("checkbox", name="Notifications on this Mac").uncheck()
        for name, typed in (("Review goal per day", "3"), ("Review goal per week", "12"), ("Reviews a pull request needs", "1"), ("Longest wait for a review, in working hours", "4"), ("Minutes between fetches", "020")):
            field = page.get_by_role("textbox", name=name, exact=True)
            field.fill(typed)
            field.press("Tab")
        page.get_by_role("combobox", name="Agent picked first in the Run menu").select_option("codex")
        expect(page.locator(".preferences .said")).to_have_text(["Saved"] * 7)
        expect(self.field(page, Preference.CACHE_TTL)).to_have_value("20")
        self.assertEqual(self.env.read_text(), f"GHT_PORT={self.port}\nGHT_NOTIFICATIONS=off\nGHT_DAILY_REVIEW_GOAL=3\nGHT_WEEKLY_REVIEW_GOAL=12\n"
                         "GHT_REVIEWS_PER_PR=1\nGHT_REVIEW_TARGET_HOURS=4\nGHT_CACHE_TTL=1200\nGHT_AGENT=codex\n")
        self.assertEqual(load_config(self.env), self.app.config)
        page.reload()
        expect(self.field(page, Preference.NOTIFICATIONS)).not_to_be_checked()
        expect(self.field(page, Preference.DAILY_GOAL)).to_have_value("3")
        expect(self.field(page, Preference.AGENT)).to_have_value("codex")

    def test_a_goal_is_worked_out_again_once_emptied(self) -> None:
        self.start_from("GHT_DAILY_REVIEW_GOAL=3\n")
        page = self.open("/settings")
        field = self.field(page, Preference.DAILY_GOAL)
        field.fill("")
        field.press("Enter")
        expect(self.said(page, Preference.DAILY_GOAL)).to_have_text("Saved")
        expect(field).to_have_attribute("placeholder", "Worked out")
        self.assertIsNone(self.app.config.daily_review_goal)

    def test_a_wrong_value_is_refused_beside_its_field_until_corrected(self) -> None:
        before = self.env.read_bytes()
        page = self.open("/settings")
        field, said = self.field(page, Preference.CACHE_TTL), self.said(page, Preference.CACHE_TTL)
        field.fill("0")
        field.press("Enter")
        expect(said).to_have_text("Write a whole number from 1 to 9999.")
        expect(page.locator(".refusal:visible")).to_have_count(1)
        expect(field).to_have_value("0")
        expect(field).to_have_attribute("aria-invalid", "true")
        field.fill("15")  # As it was: there is nothing to save.
        field.press("Enter")
        expect(said).to_have_text("")
        expect(field).to_have_attribute("aria-invalid", "false")
        self.assertEqual(self.env.read_bytes(), before)

    def test_two_tabs(self) -> None:
        one, other = self.open("/settings"), self.open("/settings")
        self.field(one, Preference.NOTIFICATIONS).uncheck()
        expect(self.said(one, Preference.NOTIFICATIONS)).to_have_text("Saved")
        self.field(other, Preference.AGENT).select_option("codex")
        expect(self.said(other, Preference.AGENT)).to_contain_text("config.env changed since this page was loaded, so nothing was saved.")
        expect(self.field(other, Preference.AGENT)).to_have_value("claude")
        other.reload()
        expect(self.field(other, Preference.NOTIFICATIONS)).not_to_be_checked()
        self.field(other, Preference.AGENT).select_option("codex")
        expect(self.said(other, Preference.AGENT)).to_have_text("Saved")
        self.assertEqual(self.env.read_text(), f"GHT_PORT={self.port}\nGHT_NOTIFICATIONS=off\nGHT_AGENT=codex\n")

    def test_after_a_restart_and_without_gh_tracker(self) -> None:
        page = self.open("/settings")
        self.stop()
        box = self.field(page, Preference.NOTIFICATIONS)
        box.click()
        expect(self.said(page, Preference.NOTIFICATIONS)).to_have_text(SILENT)
        expect(box).to_be_checked()
        self.restart()
        box.click()
        expect(self.said(page, Preference.NOTIFICATIONS)).to_have_text("Saved")
        self.assertFalse(self.app.config.notifications)

    def test_the_agent_comes_first_though_another_was_picked_in_the_menu(self) -> None:
        self.add_pull(1, self.origin.commit_aside({"a.txt": "a\n"}))
        self.refresh()
        page = self.open("/?view=reviews")
        page.evaluate("localStorage.setItem('ght-agent', 'copilot')")
        page.reload()
        expect(page.locator("#agent")).to_have_value("copilot")
        page.goto("/settings")
        self.field(page, Preference.AGENT).select_option("codex")
        expect(self.said(page, Preference.AGENT)).to_have_text("Saved")
        page.goto("/?view=reviews")
        expect(page.locator("#agent")).to_have_value("codex")

    def test_one_that_an_environment_variable_sets_cannot_be_changed(self) -> None:
        os.environ["GHT_NOTIFICATIONS"] = "off"
        self.restart_from_file()
        page = self.open("/settings")
        box = page.get_by_role("checkbox", name="Notifications on this Mac")
        expect(box).to_be_disabled()
        expect(box).not_to_be_checked()
        expect(box).to_have_accessible_description(re.compile("The environment variable GHT_NOTIFICATIONS sets it"))

    def test_it_fits_and_can_be_read(self) -> None:
        self.add_issue(11)
        self.refresh()
        os.environ["GHT_REVIEWS_PER_PR"] = "4"
        self.start_from(f"GHT_AGENT_{'LONG_' * 12}NAME=x\n")
        self.env.write_text(self.env.read_text() + "GHT_AGENT_NEW=new\n")
        page = self.open("/settings")
        expect(page.locator(".behind")).to_be_visible()
        self.field(page, Preference.DAILY_GOAL).fill("3")
        self.field(page, Preference.DAILY_GOAL).press("Enter")
        expect(self.said(page, Preference.DAILY_GOAL)).to_have_text("Saved")
        self.field(page, Preference.CACHE_TTL).fill("soon")
        self.field(page, Preference.CACHE_TTL).press("Enter")
        expect(self.said(page, Preference.CACHE_TTL)).to_contain_text("Write a whole number")
        for scheme in ("light", "dark"):
            page.emulate_media(color_scheme=scheme, reduced_motion="reduce")
            for width in (1440, 1024, 768, 390):
                with self.subTest(scheme=scheme, width=width):
                    page.set_viewport_size({"width": width, "height": 900})
                    self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), width)
                    self.assertEqual(page.evaluate(TOO_FAINT), [])


class LabelMeaningTests(UiCase):
    """Saying what the labels of a repository mean, under its row of the settings page."""

    def setUp(self) -> None:
        super().setUp()
        self.add_issue(1, "Info-Needed", title="Mine")
        self.github.repositories["acme/lib"] = "WRITE"
        self.github.repository_labels["acme/app"] = ["bug", "Info-Needed"]
        self.github.label_looks = {"Info-Needed": ("d73a4a", "Waiting for the reporter")}
        self.refresh()

    def unfold(self, page: Page, repo: str = "acme/app") -> Locator:
        """The list of its labels, once its row shows them."""
        page.get_by_label(f"Labels of {repo}").click()
        return page.locator(f'li[data-repo="{repo}"] .meanings')

    def menu(self, page: Page, name: str) -> Locator:
        return page.get_by_role("combobox", name=f"What {name} means")

    def test_each_label_has_a_menu_and_what_you_pick_is_saved(self) -> None:
        page = self.open("/settings")
        expect(page.get_by_label("Labels of acme/lib")).to_be_hidden()  # Only those you follow have them.
        labels = self.unfold(page)
        expect(labels.locator("li span")).to_have_text(["bug", "Info-NeededWaiting for the reporter"])
        menu = self.menu(page, "Info-Needed")
        expect(menu).to_have_value("")
        expect(menu.locator("option")).to_have_text(["No meaning", "Needs triage", "Delayed", "Needs information", "Won’t be done", "Ready for a person", "Ready for an agent", "Triaged"])
        with page.expect_response("**/settings/label"):
            menu.select_option(label="Needs information")
        page.reload()
        self.unfold(page)
        expect(self.menu(page, "Info-Needed")).to_have_value("needs-info")
        page.goto("/?view=issues")
        expect(page.locator('.lane[data-lane="issue-waiting"] .issue')).to_have_count(1)

    def test_one_that_could_not_be_saved_is_taken_back(self) -> None:
        page = self.open("/settings")
        self.unfold(page)
        page.route("**/settings/label", lambda route: route.abort())
        menu = self.menu(page, "bug")
        menu.select_option("delayed")
        expect(page.locator(".settings > .refusal")).to_have_text(SILENT)
        expect(menu).to_have_value("")

    def test_one_that_is_gone_can_be_removed(self) -> None:
        self.app.store.followed.say("R_acme/app", "acme/app", "old", Meaning.DELAYED)
        page = self.open("/settings")
        gone = self.unfold(page).locator("li.gone")
        expect(gone).to_have_text("oldRenamed or deleted since. You said: Delayed.Remove")
        page.get_by_role("button", name="Remove old").click()
        expect(gone).to_have_count(0)
        self.assertEqual(self.app.store.followed.choices().by_id, {})

    def test_without_a_connection(self) -> None:
        self.assertEqual(self.get("/labels?repo=acme/app")[0], 200)
        self.github.down = NO_CONNECTION
        page = self.open("/settings")
        labels = self.unfold(page)
        expect(labels.locator("p")).to_have_text(LABELS_SAVED)
        with page.expect_response("**/settings/label"):
            self.menu(page, "bug").select_option("delayed")

    def test_labels_that_cannot_be_read_are_asked_for_again(self) -> None:
        page = self.open("/settings")
        self.github.unreadable = "labels.graphql"
        labels = self.unfold(page)
        expect(labels).to_contain_text("The labels couldn’t be read. gh: Bad Gateway (HTTP 502)")
        self.github.unreadable = None
        self.unfold(page)  # Folds it.
        self.unfold(page)
        expect(self.menu(page, "bug")).to_be_visible()


class FilterTests(UiCase, MergeCase):
    def numbers(self, page: Page) -> list[str]:
        return [str(ref).rpartition("#")[2] for ref in page.locator(".pr:visible").evaluate_all("(rows) => rows.map((row) => row.dataset.ref)")]

    def open_list(self, address: str = "/?view=mine", has_tips: bool = False) -> Page:
        page = self.open(address)
        if not has_tips:
            page.evaluate("localStorage.setItem('ght-tips-off', '1')")
            page.reload()
        return page

    def test_it_finds_a_row_by_what_it_shows_and_by_its_address(self) -> None:
        self.mine(1)
        self.mine(12)
        self.add_pull(13, self.heads[1], author=user("alice"), title="Pull the plug", headRefName="topic-13")
        self.refresh()
        page = self.open_list()
        for text, found in {
            "acme/app#12": ["12"], "#12": ["12"], "@me": ["1", "12"], "me": ["1", "12"], "topic-12": ["12"], "ACME/app": ["1", "12"], "pull": [], "github": [],
            "https://github.com/acme/app/pull/1": ["1"], "https://github.com/acme/app/pull/12/files#diff-1": ["12"], " github.com/acme/app/pull/12?w=1 ": ["12"],
            "https://github.com/acme/other/pull/1": [],
        }.items():
            with self.subTest(text):
                page.locator("#q").fill(text)
                self.assertCountEqual(self.numbers(page), found)
        page = self.open_list("/?view=reviews")
        for text in ("@alice", "alice", "acme/app#13", "pull the"):
            with self.subTest(text):
                page.locator("#q").fill(text)
                self.assertEqual(self.numbers(page), ["13"])

    def counts(self, page: Page) -> dict[str, tuple[str, str, int]]:
        """What the tile and the section say, and the rows shown, by section."""
        said = {}
        for lane in page.locator(".lane:visible").all():
            name = str(lane.get_attribute("data-lane"))
            said[name] = (page.locator(f'.tile[data-lane="{name}"] .count').inner_text(), lane.locator(".pill").inner_text(), lane.locator(".pr:visible").count())
        return said

    def test_the_counts_follow_the_text(self) -> None:
        self.mine(1)
        self.mine(2)
        self.mine(3, **based_on(2, "topic-2"))
        self.mine(4, title="Mine 1 too", mergeStateStatus="DIRTY", mergeable="CONFLICTING")
        self.refresh()
        page = self.open_list()
        everything = {"rebase": ("1", "1", 1), "ready": ("3", "3", 3)}
        self.assertEqual(self.counts(page), everything)
        for text, counts in {
            "mine 1": {"rebase": ("1", "1", 1), "ready": ("1", "1", 1)},
            "topic-3": {"ready": ("2", "2", 2)},  # Its stack is shown whole.
            "": everything,
        }.items():
            with self.subTest(text):
                page.locator("#q").fill(text)
                self.assertEqual(self.counts(page), counts)
                shown = {name: count for name, (count, _, _) in counts.items()}
                for tile in page.locator(".tile").all():
                    expect(tile.locator(".count")).to_have_text(shown.get(str(tile.get_attribute("data-lane")), "0"))
                expect(page.locator(".headline")).to_have_text("3 pull requests need you.")
        page.locator("#q").fill("mine 1")
        page.locator('.tile[data-lane="rebase"]').click()
        expect(page.locator('.tile[data-lane="ready"] .count')).to_have_text("1")  # What a click on it shows.

    def test_escape_closes_only_the_dialog(self) -> None:
        self.mine(1)
        self.mine(2)
        self.refresh()
        page = self.open_list()
        page.locator("#q").fill("mine 1")
        page.locator(".merge-button:visible").click()
        expect(page.get_by_role("button", name="Merge on GitHub")).to_be_visible()
        page.keyboard.press("Escape")
        expect(page.locator("dialog[open]")).to_have_count(0)
        expect(page.locator("#q")).to_have_value("mine 1")
        self.assertEqual(self.numbers(page), ["1"])
        page.keyboard.press("Escape")
        expect(page.locator("#q")).to_have_value("")

    def test_a_tip_points_at_what_it_explains(self) -> None:
        self.mine(1)
        self.github.discuss(1, 100, "alice", "Why?")
        self.refresh()
        self.post("/review/acme/app/1/text", {"about": "comment", "body": "Nice", "was": [""]})
        page = self.open_list(has_tips=True)
        expect(page.locator(".pr")).to_contain_text("1 unsent comment")
        said = {}
        while page.locator("#tip-next").is_visible():
            said[page.locator("#tip-title").inner_text()] = page.locator("#tip-body").inner_text()
            page.locator("#tip-next").click()
        self.assertNotIn("Only what's new", said)  # Nobody pushed since a review of yours.
        self.assertIn("Click one to open it in its review.", said["Read comments here"])
        page.locator(".comments-toggle").click()
        page.locator(".comment").click()
        expect(page).to_have_url(re.compile("/review/acme/app/1#"))

    def test_the_tip_on_what_is_new_waits_for_a_review_of_yours(self) -> None:
        self.mine(1, author=user("bob"), reviewRequests=asking({"login": ME}))
        self.github.listed = {"review-requested:@me": self.github.listed.pop("author:@me")}
        self.refresh()
        page = self.open_list("/?view=reviews", has_tips=True)
        expect(page.locator(".pr")).to_have_count(1)
        expect(page.locator(".pr .unseen")).to_have_count(0)  # You never reviewed it: nothing is said of its commits.
        said = []
        while page.locator("#tip-next").is_visible():
            said.append(page.locator("#tip-title").inner_text())
            page.locator("#tip-next").click()
        self.assertNotEqual(said, [])
        self.assertNotIn("Only what's new", said)

    def test_a_button_opens_the_panel_of_its_own_row(self) -> None:
        self.github_repo("acme/app-js")
        for number, name in ((1, "acme/app.js"), (2, "acme/app-js")):
            self.mine(number, title=name)
            self.github.discuss(number, number * 100, "alice", f"Why, {name}?")
            self.github.nodes[number] |= {"number": 1, "url": f"https://github.com/{name}/pull/1", "repository": repository(name)}
        self.store.refresh()
        page = self.open_list()
        for name in ("acme/app-js", "acme/app.js"):
            row = page.locator(f'[data-ref="{name}#1"]')
            row.locator(".comments-toggle").click()
            expect(row.locator(".panel")).to_be_visible()
            expect(row.locator(".panel")).to_contain_text(f"Why, {name}?")

    def test_a_long_word_in_a_title_stays_in_its_place(self) -> None:
        self.mine(1, title="W" * 200)
        self.mine(2, title="V" * 200, **based_on(1, "topic-1"))
        self.refresh()
        self.post("/review/acme/app/2/text", {"about": "comment", "body": "Nice", "was": [""]})
        page = self.open_list()
        for width in (1200, 360):
            for number in (1, 2):
                with self.subTest(width=width, number=number):
                    page.set_viewport_size({"width": width, "height": 800})
                    row = page.locator(f'[data-ref="acme/app#{number}"]')
                    title, main, actions = (row.locator(part).bounding_box() for part in (".title", ".main", ".actions"))
                    assert title and main and actions
                    self.assertLessEqual(title["x"] + title["width"], main["x"] + main["width"])
                    is_beside = actions["y"] < title["y"] + title["height"]
                    self.assertLessEqual(title["x"] + title["width"], actions["x"] if is_beside else width)
                    self.assertFalse(row.locator(".title").evaluate("(title) => title.scrollWidth > title.parentElement.clientWidth"))
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 360)


class ListPageTests(UiCase, MergeCase):
    """The header, statistics, keys and focus of the list."""

    def setUp(self) -> None:
        super().setUp()
        self.errors: list[str] = []
        self.addCleanup(lambda: self.assertEqual(self.errors, []))

    def visit(self, address: str = "/?view=mine", height: int = 900) -> Page:
        """Without tips, which would cover what is clicked."""
        context = self.browser.new_context(base_url=f"http://127.0.0.1:{self.port}", viewport={"width": 1440, "height": height})
        self.addCleanup(context.close)
        context.add_init_script("localStorage.setItem('ght-tips-off', '1')")
        page = context.new_page()
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.goto(address)
        return page

    def some(self, count: int = 3) -> None:
        """That many of yours, ready to be merged, and a draft, whose section is folded."""
        for number in range(1, count + 1):
            self.mine(number)
        self.mine(count + 1, isDraft=True)
        self.refresh()

    def rows(self, page: Page) -> list[str]:
        """Those you can see, in order."""
        return [str(ref) for ref in page.locator(".pr:visible").evaluate_all("(rows) => rows.map((row) => row.dataset.ref)")]

    def title(self, page: Page, ref: str) -> Locator:
        return page.locator(f'[data-ref="{ref}"] .line1 > .title')

    def reloads(self, page: Page, act: Callable[[], object]) -> None:
        self.mark(page)
        act()
        expect(page.locator("body:not([data-is-same])")).to_have_count(1)
        page.wait_for_load_state()

    def test_the_switch_between_views_stays_where_it_is(self) -> None:
        self.some()
        self.add_issue(11, "ready-for-human")
        self.refresh()
        page = self.visit()
        for width in (1440, 1024, 768, 390):
            with self.subTest(width=width):
                page.set_viewport_size({"width": width, "height": 900})
                tops = []
                for address in ("/", "/?view=mine", "/?view=reviews", "/?view=issues"):
                    page.goto(address)
                    box = page.locator(".views").bounding_box()
                    assert box
                    tops.append(box["y"])
                self.assertEqual(tops, [tops[0]] * 4)
                self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), width)

    def test_the_statistics_are_folded_until_you_unfold_them(self) -> None:
        self.some()
        page = self.visit()
        summary, tiles = page.locator("#stats > summary"), page.locator("#stats .kpis")
        expect(tiles).to_be_hidden()
        expect(summary).to_contain_text("Today 0")
        summary.click()
        page.wait_for_function("() => localStorage.getItem('ght-stats') === 'open'")
        page.goto("/?view=reviews")
        expect(tiles).to_be_visible()
        summary.click()
        page.wait_for_function("() => localStorage.getItem('ght-stats') === 'closed'")
        page.reload()
        expect(tiles).to_be_hidden()

    def test_j_and_k_go_through_the_rows_you_can_see(self) -> None:
        self.some()
        page = self.visit()
        first, second, third = self.rows(page)
        for key, focused in (("j", first), ("j", second), ("j", third), ("j", third), ("k", second), ("k", first), ("k", first)):
            page.keyboard.press(key)
            expect(self.title(page, focused)).to_be_focused()
        page.keyboard.press("Control+j")
        page.keyboard.press("Alt+j")
        expect(self.title(page, first)).to_be_focused()
        page.keyboard.press("/")
        page.keyboard.type("mine 2j")  # What you type is typed.
        expect(page.locator("#q")).to_have_value("mine 2j")
        page.locator("#q").fill("mine 2")
        page.locator("#q").blur()
        for key in ("j", "j", "k"):
            page.keyboard.press(key)
            expect(self.title(page, "acme/app#2")).to_be_focused()
        page.keyboard.press("Escape")
        expect(page.locator("#q")).to_have_value("")

    def test_k_starts_from_the_last_row_and_brings_it_on_screen(self) -> None:
        self.some(6)
        page = self.visit(height=400)
        page.keyboard.press("k")
        expect(self.title(page, self.rows(page)[-1])).to_be_focused()
        expect(self.title(page, self.rows(page)[-1])).to_be_in_viewport()

    def test_s_snoozes_and_goes_to_the_next_row_or_the_one_before(self) -> None:
        self.some()
        page = self.visit()
        first, second, third = self.rows(page)
        page.keyboard.press("j")
        page.keyboard.press("j")

        def snooze_by_keys() -> None:
            page.keyboard.press("s")
            page.keyboard.press("Enter")

        self.reloads(page, snooze_by_keys)
        self.assertEqual(self.rows(page), [first, third])
        expect(self.title(page, third)).to_be_focused()
        self.reloads(page, snooze_by_keys)  # The last one: the focus goes to the one before.
        self.assertEqual(self.rows(page), [first])
        expect(self.title(page, first)).to_be_focused()
        page.locator('.lane[data-lane="snoozed"] > summary').click()
        self.title(page, second).focus()
        self.reloads(page, lambda: page.keyboard.press("s"))  # Unsnoozes.
        self.assertIn(second, self.rows(page))

    def test_m_opens_merge_and_other_keys_wait_for_the_dialog(self) -> None:
        self.mine(1)
        self.mine(2, mergeStateStatus="BLOCKED", reviewDecision="REVIEW_REQUIRED", reviewRequests=asking({"login": "bob"}))
        self.refresh()
        page = self.visit()
        page.locator('.lane[data-lane="waiting"] > summary').click()
        self.title(page, "acme/app#2").focus()
        page.keyboard.press("m")  # It has no button.
        expect(page.locator("dialog[open]")).to_have_count(0)
        self.title(page, "acme/app#1").focus()
        page.keyboard.press("m")
        expect(page.get_by_role("button", name="Merge on GitHub")).to_be_visible()
        url = page.url
        for key in ("j", "2", "s"):
            page.keyboard.press(key)
        self.assertEqual(page.url, url)
        page.keyboard.press("Escape")
        expect(self.title(page, "acme/app#1")).to_be_focused()
        self.assertEqual(self.github.sent, [])

    def test_1_to_4_go_to_the_views_with_the_filters(self) -> None:
        self.some()
        page = self.visit("/?repo=acme%2Fapp&days=7")
        page.locator("#days").focus()
        page.keyboard.press("2")  # In a menu you type in, it's yours.
        expect(page).to_have_url(re.compile("/\\?repo=acme%2Fapp&days=7$"))
        page.locator("#days").blur()
        for key, view in (("3", "view=reviews&"), ("4", "view=issues&"), ("2", "view=mine&"), ("1", "")):
            page.keyboard.press(key)
            expect(page).to_have_url(re.compile(f"/\\?{view}repo=acme%2Fapp&days=7$"))

    def test_the_shortcuts_are_listed_in_a_dialog(self) -> None:
        self.some()
        page = self.visit()
        dialog = page.get_by_role("dialog", name="Keyboard shortcuts")
        openers: tuple[Callable[[], object], ...] = (lambda: page.keyboard.press("?"), page.locator(".help").click, page.locator("footer .opens-keys").click)
        for open_it in openers:
            expect(dialog).to_be_hidden()
            open_it()
            expect(dialog).to_contain_text("Snooze it until something new or a time, or unsnooze it")
            page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()
        expect(page.locator(".help")).to_have_attribute("aria-label", "Keyboard shortcuts")

    def test_the_first_stop_of_tab_skips_to_the_list(self) -> None:
        self.some()
        page = self.visit()
        skip = page.get_by_role("link", name="Skip to the list")
        hidden = skip.bounding_box()
        assert hidden
        self.assertLessEqual(hidden["width"], 1)
        page.keyboard.press("Tab")
        expect(skip).to_be_focused()
        shown = skip.bounding_box()
        assert shown
        self.assertGreater(shown["width"], 50)
        page.keyboard.press("Enter")
        expect(self.title(page, self.rows(page)[0])).to_be_focused()

    def test_the_row_keeps_the_focus_across_reloads_and_from_its_review(self) -> None:
        self.some()
        page = self.visit()
        second = self.rows(page)[1]
        page.keyboard.press("j")
        page.keyboard.press("j")
        self.reloads(page, page.reload)
        expect(self.title(page, second)).to_be_focused()
        self.mine(9)
        self.refresh()
        self.reloads(page, lambda: self.come_back(page))  # A title with the focus doesn't hold new data back.
        expect(self.title(page, second)).to_be_focused()
        page.keyboard.press("Enter")
        expect(page).to_have_url(re.compile("/review/acme/app/"))
        page.locator(".back").click()
        expect(self.title(page, second)).to_be_focused()
        page.locator(f'[data-ref="{second}"] .snooze').focus()
        self.reloads(page, page.reload)  # It wasn't on a title.
        self.assertEqual(page.evaluate("document.activeElement.tagName"), "BODY")

    def test_the_focus_comes_back_without_moving_the_page(self) -> None:
        self.some(8)
        page = self.visit(height=400)
        ref = self.rows(page)[3]
        title = self.title(page, ref)
        title.evaluate("(title) => { title.scrollIntoView({ block: 'center' }); title.focus({ preventScroll: true }); }")
        for where in ("on screen", "scrolled away"):
            with self.subTest(where):
                if where == "scrolled away":
                    page.evaluate("scrollTo(0, 0)")
                before = page.evaluate("scrollY")
                self.reloads(page, page.reload)
                expect(title).to_be_focused()
                page.wait_for_timeout(300)  # For the page to move, if it does.
                self.assertEqual(page.evaluate("scrollY"), before)
        title.evaluate("(title) => { title.scrollIntoView({ block: 'center' }); title.focus({ preventScroll: true }); }")
        page.keyboard.press("Enter")
        page.locator(".back").click()  # A new page, at its top.
        expect(title).to_be_focused()
        expect(title).to_be_in_viewport()

    def test_the_next_step_comes_first_and_stands_out(self) -> None:
        self.mine(1)
        failing = rollup("FAILURE", actions_check("test", 7))
        self.mine(2, commits=failing, reviewDecision="CHANGES_REQUESTED", mergeStateStatus="BLOCKED", reviews={"nodes": [review("alice", "CHANGES_REQUESTED", on="c1")]}, reviewRequests=asking())
        self.refresh()
        page = self.visit()
        for ref, steps in (("acme/app#1", ["Merge…"]), ("acme/app#2", ["Ask @alice to review again", "Re-run failed checks"])):
            with self.subTest(ref):
                buttons = page.locator(f'[data-ref="{ref}"] .actions > *')
                expect(buttons).to_have_text([*steps, "Snooze", "Run"])
                expect(page.locator(f'[data-ref="{ref}"] .next')).to_have_text(steps[0])
                colors = buttons.evaluate_all("(buttons) => buttons.map((button) => getComputedStyle(button).color)")
                self.assertEqual(len(set(colors[1:])), 1)  # The others look like Snooze.
                self.assertNotIn(colors[0], colors[1:])
        page.keyboard.press("j")  # Its row is coloured too.
        for scheme in ("light", "dark"):
            with self.subTest(scheme):
                page.emulate_media(color_scheme=scheme, reduced_motion="reduce")
                self.assertEqual(page.evaluate(TOO_FAINT), [])

    def test_the_tab_says_the_view_and_how_many_need_you(self) -> None:
        self.some()
        page = self.visit()
        for address, title in (("/", "(3) Needs you · gh-tracker"), ("/?view=mine", "(3) My PRs · gh-tracker"), ("/?view=reviews", "My Reviews · gh-tracker"), ("/?view=issues", "Issues · gh-tracker")):
            with self.subTest(address):
                page.goto(address)
                expect(page).to_have_title(title)

    def test_a_filter_that_finds_nothing_can_be_cleared(self) -> None:
        self.some()
        page = self.visit()
        page.locator("#q").fill("nothing like it")
        expect(page.locator("#empty p")).to_have_text("No pull requests match this filter.")
        page.get_by_role("button", name="Clear the filter").click()
        expect(page.locator("#q")).to_have_value("")
        expect(page.locator("#empty")).to_be_hidden()
        self.assertEqual(len(self.rows(page)), 3)


class SnoozeMenuTests(UiCase, MergeCase):
    """The menu of Snooze, on the list, and what Snoozed says of its rows. acme/app#1 to #3 are yours and ready to merge,
    and acme/app#11 is an issue for you to do."""

    def setUp(self) -> None:
        super().setUp()
        self.errors: list[str] = []
        self.addCleanup(lambda: self.assertEqual(self.errors, []))
        for number in (1, 2, 3):
            self.mine(number)
        self.add_issue(11, "ready-for-human")
        self.refresh()

    def visit(self, address: str = "/?view=mine", hour: int | None = 10, height: int = 900) -> Page:
        """Without tips, which would cover what is clicked. The page opens today at that hour, by its own clock and the
        snoozes'."""
        context = self.browser.new_context(base_url=f"http://127.0.0.1:{self.port}", viewport={"width": 1440, "height": height}, reduced_motion="reduce")
        self.addCleanup(context.close)
        context.add_init_script("localStorage.setItem('ght-tips-off', '1')")
        page = context.new_page()
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        if hour is not None:
            self.now = datetime.now().astimezone().replace(hour=hour, minute=30, second=0, microsecond=0)
            page.clock.install(time=self.now)
            self.enterContext(mock.patch("ghtracker.snooze._now", lambda: self.now.astimezone(UTC)))
        page.goto(address)
        return page

    def row(self, page: Page, number: int) -> Locator:
        return page.locator(f'[data-ref="acme/app#{number}"]')

    def title(self, page: Page, number: int) -> Locator:
        return self.row(page, number).locator(".line1 > .title")

    def choices(self, page: Page) -> Locator:
        return page.get_by_role("menuitem")

    def in_days(self, days: int) -> datetime:
        """9:00 on that day from now."""
        day = (self.now + timedelta(days=days)).date()
        return datetime(day.year, day.month, day.day, 9).astimezone()

    def unfold(self, page: Page, section: str = "snoozed") -> Locator:
        lane = page.locator(f'.lane[data-lane="{section}"]')
        lane.locator("> summary").click()
        return lane

    def test_it_says_what_each_choice_means(self) -> None:
        page = self.visit()
        for address, number in (("/?view=mine", 1), ("/?view=issues", 11), ("/", 11)):
            with self.subTest(address):
                page.goto(address)
                button = self.row(page, number).get_by_role("button", name="Snooze")
                button.click()
                expect(page.get_by_role("dialog", name="Snooze")).to_contain_text(f"acme/app#{number}")
                menu = page.get_by_role("menu", name="Snooze")
                expect(menu).to_have_accessible_description("Something new for you always brings it back sooner.")
                names = ("Until something new However long that takes", "Later today In 3 hours", "Tomorrow At 9:00", "Next week On Monday at 9:00", "Pick a day… At 9:00 on that day")
                expect(self.choices(page)).to_have_count(len(names))
                for choice, name in zip(self.choices(page).all(), names, strict=True):
                    expect(choice).to_have_accessible_name(name)
                button.click()  # Closes it.
                expect(menu).to_be_hidden()

    def test_later_today_is_offered_until_it_would_be_past_17_00(self) -> None:
        page = self.visit(hour=13)
        later = page.get_by_role("menuitem", name="Later today")
        button = self.row(page, 1).locator(".snooze")
        button.click()
        expect(later).to_be_visible()
        page.keyboard.press("Escape")
        page.clock.set_fixed_time(self.now.replace(hour=14))  # The page stayed open.
        button.click()
        expect(self.choices(page).first).to_be_visible()
        expect(later).to_be_hidden()

    def test_the_arrows_enter_and_esc_work(self) -> None:
        page = self.visit()
        page.keyboard.press("j")
        page.keyboard.press("s")
        choices = self.choices(page)
        expect(choices.nth(0)).to_be_focused()
        for key, at in (("ArrowDown", 1), ("ArrowDown", 2), ("ArrowUp", 1), ("End", 4), ("ArrowDown", 0), ("ArrowUp", 4), ("Home", 0)):
            page.keyboard.press(key)
            expect(choices.nth(at)).to_be_focused()
        page.locator("#q").evaluate("(input) => input.value = 'mine'")
        page.keyboard.press("Escape")
        expect(choices.first).to_be_hidden()
        expect(page.locator("#q")).to_have_value("mine")  # It only closed the menu.
        first = page.locator(".pr:visible .line1 > .title").first
        expect(first).to_be_focused()
        self.mark(page)
        page.keyboard.press("s")
        page.keyboard.press("ArrowDown")
        page.keyboard.press("ArrowDown")
        page.keyboard.press("Enter")
        expect(page.locator("body:not([data-is-same])")).to_have_count(1)
        self.unfold(page)
        expect(page.locator(".comes-back")).to_have_text("Back tomorrow at 9:00")

    def test_the_focus_goes_to_the_next_row_by_key_and_by_mouse(self) -> None:
        page = self.visit()
        refs = page.locator(".pr .line1 > .title").evaluate_all("(titles) => titles.map((title) => title.closest('[data-ref]').dataset.ref)")
        first, second, third = (int(ref.split("#")[1]) for ref in refs)
        self.title(page, first).focus()
        page.keyboard.press("s")
        page.keyboard.press("Enter")
        expect(page.locator('.tile[data-lane="snoozed"] .count')).to_have_text("1")
        expect(self.title(page, second)).to_be_focused()
        self.row(page, third).locator(".snooze").click()
        page.get_by_role("menuitem", name="Tomorrow").click()
        expect(page.locator('.tile[data-lane="snoozed"] .count')).to_have_text("2")
        expect(self.title(page, second)).to_be_focused()

    def test_a_day_is_picked_and_none_in_the_past(self) -> None:
        for hour, first in ((8, 0), (10, 1)):  # Before 9:00, today still is one.
            with self.subTest(hour=hour):
                page = self.visit(hour=hour)
                self.row(page, 1).locator(".snooze").click()
                page.get_by_role("menuitem", name="Pick a day…").click()
                day = page.get_by_label("Until 9:00 on")
                expect(day).to_be_focused()
                expect(day).to_have_attribute("min", self.in_days(first).date().isoformat())
                page.keyboard.press("/")  # As in 1/15/2027: it doesn't go to the filter.
                expect(day).to_be_focused()
                day.fill(self.in_days(first - 1).date().isoformat())
                self.assertFalse(day.evaluate("(input) => input.validity.valid"))
                self.mark(page)
                page.keyboard.press("Enter")
                page.wait_for_timeout(300)  # For it to be sent, if it is.
                expect(page.locator("body[data-is-same]")).to_have_count(1)
                expect(day).to_be_visible()
                page.keyboard.press("Escape")
                expect(day).to_be_hidden()
                self.row(page, 1).locator(".snooze").click()
                expect(self.choices(page).first).to_be_focused()  # It starts over.
                page.keyboard.press("Escape")
        picked = self.in_days(40)
        self.row(page, 1).locator(".snooze").click()
        page.get_by_role("menuitem", name="Pick a day…").click()
        day.fill(picked.date().isoformat())
        page.get_by_role("dialog", name="Snooze").get_by_role("button", name="Snooze").click()
        expect(page.locator("body:not([data-is-same])")).to_have_count(1)
        self.unfold(page)
        year = f", {picked.year}" if picked.year != self.now.year else ""
        expect(page.locator(".comes-back")).to_have_text(f"Back {picked:%a, %b} {picked.day}{year} at 9:00")

    def test_snoozed_says_until_when_soonest_first(self) -> None:
        page = self.visit(hour=None)
        self.now = datetime.now().astimezone()
        self.assertEqual(self.press("snooze", 1)[0], 200)
        self.assertEqual(self.press("snooze", 2, until="day", day=self.in_days(9).date().isoformat())[0], 200)
        self.assertEqual(self.press("snooze", 3, until="tomorrow")[0], 200)
        page.reload()
        lane = self.unfold(page)
        expect(lane.locator(".comes-back")).to_have_text(["Back tomorrow at 9:00", re.compile(r"^Back \w+, \w+ \d+(, \d+)? at 9:00$"), "Back when something is new"])
        expect(lane.locator("time.back").first).to_have_attribute("title", re.compile("9:00:00"))
        lane.locator(".wake").first.click()  # At once.
        expect(self.row(page, 3).locator(".snooze")).to_be_visible()

    def test_an_open_page_shows_it_at_its_next_check(self) -> None:
        page = self.visit()
        self.assertEqual(self.press("snooze", 1, until="tomorrow")[0], 200)
        page.reload()
        self.mark(page)
        self.come_back(page)
        expect(page.locator("body[data-is-same]")).to_have_count(1)
        expect(self.row(page, 1).locator(".snooze")).to_have_count(0)
        self.now = self.in_days(1)
        with mock.patch.object(self.store, "_start_locked", side_effect=AssertionError("It fetched")):
            self.come_back(page)
            expect(page.locator("body:not([data-is-same])")).to_have_count(1)
            expect(self.row(page, 1).locator(".snooze")).to_be_visible()

    def test_the_sentence_stays_right_past_midnight(self) -> None:
        page = self.visit(hour=23)
        self.assertEqual(self.press("snooze", 1, until="tomorrow")[0], 200)
        page.reload()
        self.unfold(page)
        expect(page.locator(".comes-back")).to_have_text("Back tomorrow at 9:00")
        page.clock.run_for(40 * 60 * 1000)
        expect(page.locator(".comes-back")).to_have_text("Back today at 9:00")

    def test_an_answer_that_refuses_says_why(self) -> None:
        page = self.visit(hour=13)
        self.row(page, 1).locator(".snooze").click()
        self.now = self.now.replace(hour=14, minute=31)  # It stayed open too long.
        page.get_by_role("menuitem", name="Later today").click()
        expect(page.locator("#toast")).to_have_text("It’s too late for later today: pick another time.")
        expect(self.row(page, 1).locator(".snooze")).to_be_enabled()

    def test_it_follows_its_button_and_moves_to_another(self) -> None:
        page = self.visit(height=500)
        menu = page.locator("#snooze-menu")
        buttons = page.locator(".pr .snooze")
        before = page.evaluate("scrollY")
        buttons.nth(0).click()
        expect(menu).to_be_visible()
        self.assertEqual(page.evaluate("scrollY"), before)  # The page doesn't move.
        page.evaluate("scrollBy(0, 40)")
        expect(menu).to_be_visible()
        buttons.nth(1).click()
        expect(menu).to_contain_text(str(page.locator(".pr").nth(1).get_attribute("data-ref")))
        expect(self.choices(page).first).to_be_focused()

    def test_it_fits_every_width_in_light_and_dark(self) -> None:
        page = self.visit()
        for address, number in (("/?view=mine", 1), ("/?view=issues", 11)):
            for width, height in ((1440, 900), (1024, 768), (768, 1024), (390, 844), (844, 390)):
                for scheme in ("light", "dark"):
                    with self.subTest(address, width=width, scheme=scheme):
                        page.set_viewport_size({"width": width, "height": height})
                        page.emulate_media(color_scheme="dark" if scheme == "dark" else "light", reduced_motion="reduce")
                        page.goto(address)
                        self.row(page, number).locator(".snooze").click()
                        menu = page.locator("#snooze-menu")
                        expect(menu).to_have_attribute("style", re.compile("top"))  # It was put in its place.
                        for part in (self.choices(page).first, page.get_by_label("Until 9:00 on")):
                            expect(part).to_be_visible()
                            box = menu.bounding_box()
                            assert box
                            self.assertGreaterEqual(box["x"], 8)
                            self.assertGreaterEqual(box["y"], 8)
                            self.assertLessEqual(box["x"] + box["width"], width - 8)
                            self.assertLessEqual(box["y"] + box["height"], height)
                            self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), width)
                            self.assertLessEqual(menu.evaluate("(menu) => menu.scrollWidth - menu.clientWidth"), 0)
                            self.assertEqual(page.evaluate(TOO_FAINT), [])
                            if self.choices(page).count():
                                page.get_by_role("menuitem", name="Pick a day…").click()


class SavedReviewTests(UiCase, DraftCase):
    """The review of a pull request while GitHub can't be asked."""

    def test_its_description_threads_and_diff_show_and_what_you_write_stays(self) -> None:
        self.github.discuss(7, 100, "bob", "Why?")
        self.get("/review/acme/app/7/details")
        shutil.rmtree(self.tmp / "github")  # Nor can its code be fetched.
        self.github.down = NO_CONNECTION
        page = self.open("/review/acme/app/7")
        details = page.locator("#details")
        expect(details).to_contain_text(f"Saved copy, read just now. {NO_CONNECTION}")
        expect(details).to_contain_text("What it does")
        expect(page.locator(".file .thread")).to_contain_text("Why?")
        area = page.locator("#general textarea")
        area.fill("Later")
        page.get_by_role("button", name="Comment on GitHub").click()
        expect(page.locator("#general .refusal")).to_contain_text(f"GitHub can’t be reached: {NO_CONNECTION}")
        expect(area).to_have_value("Later")


class ReviewUiCase(UiCase, DraftCase):
    """On #7, by bob, where bob asked something on a line."""

    def setUp(self) -> None:
        super().setUp()
        self.github.discuss(7, 100, "bob", "Why?")

    def review(self) -> Page:
        page = self.open("about:blank")
        with page.expect_response("**/drafts?base=*") as saved:  # What you type before that is saved at once, or not taken yet.
            page.goto("/review/acme/app/7")
        saved.value.finished()
        page.wait_for_timeout(300)  # For the page to use it.
        expect(page.locator(".file .thread")).to_be_visible()
        return page

    def texts(self) -> dict[str, Any]:
        return dict(self.drafts()["texts"])

    def assert_soon_saved(self, texts: dict[str, Any]) -> None:
        deadline = time.monotonic() + 10
        while self.texts() != texts and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(self.texts(), texts)

    def reply(self, page: Page, text: str) -> tuple[Locator, Locator]:
        """Writes it in the thread. Returns the thread and where it was written."""
        thread = page.locator(".thread")
        thread.locator(".reply").click()
        thread.locator("textarea").fill(text)
        expect(thread.locator(".saved")).to_have_text(SAVED)
        return thread, thread.locator("textarea")

    def number(self, page: Page, line: int) -> Locator:
        """Of a line of the new app.py. Clicking it makes that the current one."""
        return page.locator(f'.file[data-file="app.py"] .line i:nth-child(2)[data-n="{line}"]')

    def finish(self, page: Page, summary: str) -> Locator:
        page.locator("#finish").click()
        form = page.locator("#finishing form")
        form.locator("[name=summary]").fill(summary)
        form.locator("[name=verdict][value=COMMENT]").check()
        return form

    def found(self, *findings: tuple[int, str]) -> None:
        """An agent found that, on those lines of app.py."""
        script = self.build / "runs" / "20261225-review-pr-acme-app-7.command"
        script.parent.mkdir(exist_ok=True)
        record_run(script, "https://github.com/acme/app/pull/7", "Review PR", "claude", datetime.now(UTC), Path("/w"))
        findings_path(script).write_text(json.dumps({"commit": self.head, "findings": [{"file": "app.py", "line": line, "severity": "low", "text": text} for line, text in findings]}))


class ReviewTests(ReviewUiCase):
    def test_what_you_type_is_saved_after_a_restart(self) -> None:
        page = self.review()
        self.restart()
        page.locator("#general textarea").fill("Nice")
        expect(page.locator("#general .saved")).to_have_text(SAVED)
        self.reply(page, "Because")
        self.assertEqual(self.texts(), {"comment": "Nice", "PRRT_100": "Because"})

    def test_what_you_type_without_gh_tracker_is_saved_once_it_is_back(self) -> None:
        page = self.review()
        page.clock.install()
        self.stop()
        page.locator("#general textarea").fill("Nice")
        page.clock.run_for(300)
        expect(page.locator("#general .saved")).to_have_text(f"Not saved. {SILENT}")
        self.restart()
        page.clock.run_for(5000)
        expect(page.locator("#general .saved")).to_have_text(SAVED)
        self.assertEqual(self.texts(), {"comment": "Nice"})

    def test_a_damaged_draft_is_left_as_it_is(self) -> None:
        why = f"Your draft on acme/app#7, in {self.database.path}, can’t be read."
        self.app.drafts.save_text("acme/app", 7, "", "comment", "Before", [""])
        self.damage("drafts")
        page = self.review()
        expect(page.locator(".error")).to_contain_text(why)
        expect(page.locator("#said")).to_contain_text(why)
        expect(page.locator("#general textarea")).not_to_be_editable()

        self.repair("drafts")
        page.reload()
        expect(page.locator(".error")).to_have_count(0)
        expect(page.locator("#general textarea")).to_have_value("Before")
        page.locator("#general textarea").fill("Nice")
        expect(page.locator("#general .saved")).to_have_text(SAVED)
        self.damage("drafts")
        page.locator("#general textarea").fill("Nice one")
        expect(page.locator("#general .saved")).to_contain_text(f"Not saved. {why}")
        self.repair("drafts")
        self.assertEqual(self.texts(), {"comment": "Nice"})

    def test_what_you_type_is_saved_when_you_leave_the_page(self) -> None:
        page = self.review()
        page.clock.install()
        page.clock.pause_at(datetime.now() + timedelta(minutes=1))  # It isn't saved by itself.
        page.locator("#general textarea").fill("Nice")
        self.assertEqual(self.texts(), {})
        page.goto("about:blank")
        self.assert_soon_saved({"comment": "Nice"})

    def test_the_times_of_threads_are_told_however_late_they_show(self) -> None:
        self.push({"app.py": NEW, "package-lock.json": "{}\n"})
        self.github.discuss(7, 200, "bob", "Locked?", path="package-lock.json", line=1)
        page = self.open("about:blank")
        page.clock.set_fixed_time(datetime(2026, 12, 29, tzinfo=UTC))  # Nine days after they were written.
        held: list[Route] = []
        page.route("**/review/acme/app/7/diff?*", held.append)
        page.goto("/review/acme/app/7")
        expect(page.locator("#details")).to_contain_text("2 threads")  # The code comes after them.
        page.route("**/review/acme/app/7/diff?*", lambda route: route.continue_())  # Takes the place of the other.
        for route in held:
            route.continue_()

        def assert_told(thread: Locator) -> None:
            expect(thread.locator("time")).to_have_text(["last week", "last week"])
            self.assertTrue(thread.locator("time").evaluate_all("(times) => times.every((time) => time.title === new Date(time.dateTime).toLocaleString())"))

        assert_told(page.locator('.thread[data-file="app.py"]'))
        lock = page.locator('.file[data-file="package-lock.json"]')
        expect(lock.locator(".thread")).to_have_count(0)  # Its lines aren't read while it is folded.
        lock.locator(".unfold").click()
        assert_told(lock.locator(".thread"))

    def test_without_gh_tracker_a_button_can_be_used_again(self) -> None:
        page = self.review()
        thread = page.locator(".thread")
        self.stop()
        thread.locator(".resolve").click()
        expect(thread.locator(".refusal")).to_have_text(SILENT)
        page.locator(".viewed input").first.click()
        expect(page.locator("#said")).to_have_text(SILENT)
        expect(page.locator(".viewed input").first).not_to_be_checked()
        self.restart()
        thread.locator(".resolve").click()
        expect(thread.locator(".resolve")).to_have_text("Unresolve on GitHub")
        self.assertEqual(self.github.sent, [{"operation": "Resolve", "thread": "PRRT_100"}])

    def test_a_refusal_keeps_your_reply(self) -> None:
        page = self.review()
        thread, area = self.reply(page, "Because")
        self.github.refusal = "Resource not accessible"
        thread.locator("form [type=submit]").click()
        expect(thread.locator(".refusal")).to_have_text("GitHub refused it: Resource not accessible")
        expect(area).to_have_value("Because")
        self.github.refusal = None
        thread.locator("form [type=submit]").click()
        expect(area).to_be_hidden()
        self.assertEqual([sent["body"] for sent in self.github.sent], ["Because"])

    def test_a_lost_answer_keeps_what_you_wrote(self) -> None:
        page = self.review()
        self.lose("comments", "replies", "reviews", arrives=False)
        thread, area = self.reply(page, "Because")
        thread.locator("form [type=submit]").click()
        expect(thread.locator(".refusal")).to_have_text(NOT_FOUND)
        expect(area).to_have_value("Because")
        general = page.locator("#general")
        general.locator("textarea").fill("Nice")
        general.locator("[type=submit]").click()
        expect(general.locator(".refusal")).to_have_text(NOT_FOUND)
        expect(general.locator("textarea")).to_have_value("Nice")
        form = self.finish(page, "Good")
        form.locator("[type=submit]").click()
        expect(form.locator(".refusal")).to_have_text(REVIEW_NOT_FOUND)
        expect(form.locator("[name=summary]")).to_have_value("Good")
        self.assertEqual(self.texts(), {"PRRT_100": "Because", "comment": "Nice", "summary": "Good"})

    def test_a_review_is_sent_once_after_a_restart(self) -> None:
        page = self.review()
        self.restart()
        self.finish(page, "Good").locator("[type=submit]").click()
        expect(page.locator("#finishing .sent")).to_contain_text("Your review was sent.")
        self.assertEqual([sent["body"] for sent in self.github.sent], ["Good"])

    def test_it_says_when_the_pull_request_could_not_be_read_again(self) -> None:
        page = self.review()
        self.lose("Resolve", "MarkViewed", arrives=False)
        self.github.hidden, self.github.unreadable = "Something went wrong", "viewed.graphql"
        thread = page.locator(".thread")
        thread.locator(".resolve").click()
        expect(thread.locator(".refusal")).to_have_text(UNREAD)
        page.locator(".viewed input").first.click()
        expect(page.locator("#said")).to_have_text(UNREAD)


class OnceTests(ReviewUiCase):
    """However many times you click."""

    def test_a_reply_right_after_typing(self) -> None:
        page = self.review()
        asked: list[str] = []  # gh-tracker refuses a second one, but the page shouldn't even ask.
        page.on("request", lambda request: asked.append(request.post_data or "") if request.url.endswith("/reply") else None)
        thread = page.locator(".thread")
        area = thread.locator("textarea")

        def press_twice() -> None:
            area.press("Meta+Enter")
            area.press("Meta+Enter")

        for send in (thread.locator("form [type=submit]").dblclick, press_twice):
            self.github.sent.clear()
            asked.clear()
            thread.locator(".reply").click()
            area.fill("Because")
            send()
            expect(area).to_be_hidden()
            self.assertEqual(([sent["body"] for sent in self.github.sent], len(asked)), (["Because"], 1))

    def test_a_reply_that_was_not_saved_can_be_sent_later(self) -> None:
        page = self.review()
        thread = page.locator(".thread")
        thread.locator(".reply").click()
        self.stop()
        thread.locator("textarea").fill("Because")
        thread.locator("form [type=submit]").click()
        expect(thread.locator(".saved")).to_have_text(f"Not saved. {SILENT}")
        self.restart()
        thread.locator("textarea").fill("Because of that")
        thread.locator("form [type=submit]").click()
        expect(thread.locator("textarea")).to_be_hidden()
        self.assertEqual([sent["body"] for sent in self.github.sent], ["Because of that"])

    def test_what_another_tab_is_sending(self) -> None:
        page = self.review()
        thread, area = self.reply(page, "Because")

        arrived, answered = threading.Event(), threading.Event()

        def wait() -> None:
            arrived.set()
            answered.wait(30)

        self.github.on_write = wait
        other = threading.Thread(target=self.say, args=("Because", 100))
        other.start()
        try:
            self.assertTrue(arrived.wait(30))
            thread.locator("form [type=submit]").click()
            expect(thread.locator(".refusal")).to_have_text(BEING_SENT)
            expect(area).to_have_value("Because")
        finally:
            answered.set()
            other.join()
        self.assertEqual([sent["body"] for sent in self.github.sent], ["Because"])

    def test_keeping_a_finding(self) -> None:
        self.found((11, "Off by one"))
        page = self.review()
        page.get_by_role("button", name="Keep").dblclick()
        expect(page.locator(".finding")).to_have_count(0)
        expect(page.locator(".draft")).to_have_count(1)
        self.assertEqual(self.bodies(), ["Off by one"])

    def test_moving_a_finding_to_the_summary(self) -> None:
        self.found((20, "Far away"))
        page = self.review()
        page.get_by_role("button", name="Move it to the summary").dblclick()
        expect(page.locator(".finding")).to_have_count(0)
        self.assertEqual(self.texts(), {"summary": "`app.py`, line 20:\nFar away"})

    def test_placing_and_moving_a_lost_comment(self) -> None:
        self.write("Hm")
        self.write("Well", id=2)
        self.push({"app.py": NEW.replace("new\n", "newer\n")})
        page = self.review()
        expect(page.locator(".draft.lost")).to_have_count(2)
        page.locator(".draft.lost").first.get_by_role("button", name="Place it again").click()
        self.number(page, 12).click()
        page.get_by_role("button", name="Place it here").dblclick()
        expect(page.locator(".draft.lost")).to_have_count(1)
        self.assertEqual(sorted(self.bodies()), ["Hm", "Well"])
        page.locator(".draft.lost").get_by_role("button", name="Move it to the summary").dblclick()
        expect(page.locator(".draft.lost")).to_have_count(0)
        self.assertEqual((self.bodies(), self.texts()["summary"].count("Well")), (["Hm"], 1))


class SavingTests(ReviewUiCase):
    """What you write, with the review open in two tabs, on a slow or a stopped gh-tracker."""

    def test_a_comment_changed_in_another_tab(self) -> None:
        self.write("One")
        one, other = self.review(), self.review()
        one.locator(".draft textarea").fill("Long, from the first tab")
        expect(one.locator(".draft .saved")).to_have_text(SAVED)
        other.locator(".draft textarea").fill("One!")
        expect(other.locator(".draft .saved")).to_have_text(f"Not saved. {OTHER_TAB}")
        other.locator(".draft").get_by_role("button", name="Delete").click()
        expect(other.locator(".draft .saved")).to_have_text(f"Not deleted. {OTHER_TAB}")
        expect(other.locator(".draft textarea")).to_have_value("One!")
        self.assertEqual(self.bodies(), ["Long, from the first tab"])
        one.locator(".draft").get_by_role("button", name="Delete").click()
        expect(one.locator(".draft")).to_have_count(0)
        self.assertEqual(self.bodies(), [])

    def test_a_general_comment_and_a_reply_changed_in_another_tab(self) -> None:
        self.save("comment", "Short")
        self.save("PRRT_100", "Short")
        one, other = self.review(), self.review()
        for name in ("#general", ".thread"):
            expect(other.locator(name).locator("textarea")).to_have_value("Short")
            one.locator(name).locator("textarea").fill("Much longer")
            expect(one.locator(name).locator(".saved")).to_have_text(SAVED)
            other.locator(name).locator("[type=submit]").click()
            expect(other.locator(name).locator(".refusal")).to_have_text(OTHER_TAB)
            expect(other.locator(name).locator("textarea")).to_have_value("Short")
        self.assertEqual((self.github.sent, self.texts()), ([], {"comment": "Much longer", "PRRT_100": "Much longer"}))
        for name in ("#general", ".thread"):
            one.locator(name).locator("[type=submit]").click()
            expect(one.locator(name).locator("textarea")).to_have_value("")
        self.assertEqual([sent["body"] for sent in self.github.sent], ["Much longer", "Much longer"])
        other.locator(".thread .cancel").click()
        expect(other.locator(".thread textarea")).to_be_hidden()  # There is nothing left to delete.

    def test_a_review_sent_from_another_tab(self) -> None:
        self.save("summary", "Good")
        pages = [self.review(), self.review()]
        for page in pages:
            page.locator("#finish").click()
            expect(page.locator("#finishing [name=summary]")).to_have_value("Good")
        pages[0].locator("#finishing [type=submit]").click()
        expect(pages[0].locator("#finishing .sent")).to_be_visible()
        pages[1].locator("#finishing [type=submit]").click()
        expect(pages[1].locator("#finishing .refusal")).to_contain_text("in another tab")
        expect(pages[1].locator("#finishing [name=summary]")).to_have_value("")
        self.assertEqual([sent["body"] for sent in self.github.sent], ["Good"])

    def test_clearing_what_another_tab_changed(self) -> None:
        self.write("One")
        self.save("comment", "Short")
        page = self.review()
        self.write("One, longer")
        self.save("comment", "Longer", "Short")
        for area in (page.locator(".draft textarea"), page.locator("#general textarea")):
            area.fill("")
        expect(page.locator(".draft .saved")).to_have_text(f"Not saved. {OTHER_TAB}")
        expect(page.locator("#general .saved")).to_have_text(f"Not saved. {OTHER_TAB}")
        form = self.finish(page, "")
        form.locator("[type=submit]").click()
        expect(form.locator(".refusal")).to_contain_text("in another tab")
        expect(page.locator(".draft textarea")).to_have_value("One, longer")
        expect(page.locator("#general textarea")).to_have_value("Longer")
        self.assertEqual(self.github.sent, [])
        form.locator("[type=submit]").click()
        expect(page.locator("#finishing .sent")).to_be_visible()
        page.keyboard.press("Escape")
        page.locator("#general [type=submit]").click()
        expect(page.locator("#general textarea")).to_have_value("")
        self.assertEqual(len(self.github.sent), 2)

    def test_what_was_sent_does_not_come_back(self) -> None:
        self.save("comment", "Nice")
        page = self.open("about:blank")
        held: list[Route] = []  # The first of them: it reads your drafts again once it has the diff.
        page.route(re.compile(r"/drafts\?"), lambda route: route.continue_() if held else held.append(route))
        page.goto("/review/acme/app/7")
        expect(page.locator(".file .thread")).to_be_visible()
        expect(page.locator("#general textarea")).to_have_value("Nice")
        self.write("From another tab")
        old = self.drafts()
        page.locator("#general [type=submit]").click()
        expect(page.locator("#general textarea")).to_have_value("")
        held[0].fulfill(json=old)
        expect(page.locator(".draft")).to_be_visible()
        expect(page.locator("#general textarea")).to_have_value("")
        self.assertEqual(len(self.github.sent), 1)

    def test_the_summary_waits_for_what_was_saved(self) -> None:
        self.save("summary", "Good")
        self.found((20, "Far away"))
        page, _ = self.held("**/drafts*")
        page.get_by_role("button", name="Move it to the summary").click()
        expect(page.locator("#said")).to_have_text("What you wrote before isn’t read yet.")
        page.unroute("**/drafts*")
        expect(page.locator("#general textarea")).to_be_editable()
        page.get_by_role("button", name="Move it to the summary").click()
        expect(page.locator(".finding")).to_have_count(0)
        self.assertEqual(self.texts(), {"summary": "Good\n\n`app.py`, line 20:\nFar away"})

    def test_typing_faster_than_it_saves(self) -> None:
        page = self.review()
        self.number(page, 11).click()
        page.keyboard.press("c")
        page.locator(".draft textarea").press_sequentially("One comment, typed slowly", delay=60)
        expect(page.locator(".draft .saved")).to_have_text(SAVED)
        page.locator("#general textarea").press_sequentially("Another one", delay=60)
        self.assert_soon_saved({"comment": "Another one"})  # The start of it can be saved first.
        expect(page.locator("#general .saved")).to_have_text(SAVED)
        self.assertEqual(self.bodies(), ["One comment, typed slowly"])

    def test_deleting_without_gh_tracker(self) -> None:
        self.write("Delete me")
        self.save("PRRT_100", "Me too")
        page = self.review()
        self.stop()
        for box, name in ((page.locator(".draft"), "Delete"), (page.locator(".thread"), "Cancel")):
            box.get_by_role("button", name=name).click()
            expect(box.locator(".saved")).to_have_text(f"Not deleted. {SILENT}")
        expect(page.locator(".draft textarea")).to_have_value("Delete me")
        expect(page.locator(".thread textarea")).to_have_value("Me too")
        self.restart()
        self.assertEqual((self.bodies(), self.texts()), (["Delete me"], {"PRRT_100": "Me too"}))
        page.locator(".draft").get_by_role("button", name="Delete").click()
        expect(page.locator(".draft")).to_have_count(0)
        page.locator(".thread .cancel").click()
        expect(page.locator(".thread textarea")).to_be_hidden()
        self.assertEqual((self.bodies(), self.texts()), ([], {}))

    def test_a_comment_github_would_not_take_can_be_closed(self) -> None:
        page = self.review()
        page.locator(".gap [data-show=all]").first.click()
        self.number(page, 1).click()
        page.keyboard.press("c")
        expect(page.locator(".draft .saved")).to_contain_text("Not saved. GitHub only")
        page.locator(".draft").get_by_role("button", name="Delete").click()
        expect(page.locator(".draft")).to_have_count(0)

    def held(self, address: str) -> tuple[Page, list[Route]]:
        """A review that gets no answer from there yet."""
        page = self.open("about:blank")
        routes: list[Route] = []
        page.route(address, routes.append)
        page.goto("/review/acme/app/7")
        return page, routes

    def test_a_general_comment_while_the_diff_is_slow(self) -> None:
        self.save("comment", "Yesterday’s text")
        page, routes = self.held("**/diff?*")
        area = page.locator("#general textarea")
        expect(area).to_have_value("Yesterday’s text")
        area.press("End")
        area.press_sequentially(", and today’s")
        expect(page.locator("#general .saved")).to_have_text(SAVED)
        for route in routes:
            route.continue_()
        expect(page.locator(".file .thread")).to_be_visible()
        expect(area).to_have_value("Yesterday’s text, and today’s")
        self.assert_soon_saved({"comment": "Yesterday’s text, and today’s"})

    def test_nothing_can_be_typed_before_what_was_saved_is_known(self) -> None:
        self.save("comment", "Yesterday’s text")
        page, _ = self.held("**/drafts*")
        expect(page.locator(".file .thread")).to_be_visible()
        page.locator(".thread .reply").click()
        areas = [page.locator("#general textarea"), page.locator(".thread textarea")]
        for area in areas:
            expect(area).not_to_be_editable()
        page.unroute("**/drafts*")  # They go on.
        for area in areas:
            expect(area).to_be_editable()
        expect(areas[0]).to_have_value("Yesterday’s text")


class PlaceTests(ReviewUiCase):
    """Your place in what you write, and what you wrote, whatever comes meanwhile."""

    def setUp(self) -> None:
        super().setUp()
        self.github.discuss(7, 200, "bob", "And this file?", path="gone.py", line=None)

    def in_the_left_one(self, page: Page, text: str) -> Locator:
        """Writes that in the thread on a file that isn't changed anymore."""
        page.locator(".left-threads > summary").click()
        thread = page.locator(".left-threads .thread")
        thread.locator(".reply").click()
        thread.locator("textarea").press_sequentially(text)
        return thread.locator("textarea")

    def come_back(self, page: Page) -> None:
        """To the page: it reads what agents found meanwhile."""
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")

    def lock(self, thread: int) -> None:
        for known in self.github.details[7]["reviewThreads"]["nodes"]:
            if known["id"] == f"PRRT_{thread}":
                known["viewerCanReply"] = False

    def delete_there(self, thread: int) -> None:
        threads = self.github.details[7]["reviewThreads"]
        threads["nodes"] = [known for known in threads["nodes"] if known["id"] != f"PRRT_{thread}"]
        threads["totalCount"] -= 1

    def test_you_go_on_typing_while_findings_and_lines_arrive(self) -> None:
        page = self.review()
        area = self.in_the_left_one(page, "I was ng")
        area.press("ArrowLeft")
        area.press("ArrowLeft")
        self.found((11, "Off by one"), (20, "Far away"))
        self.come_back(page)
        expect(page.locator(".finding")).to_have_count(2)
        page.keyboard.type("ty")
        page.evaluate("document.querySelector('.gap [data-show=all]').click()")  # Without the cursor going there.
        expect(self.number(page, 1)).to_be_visible()
        page.keyboard.type("pi")
        expect(area).to_have_value("I was typing")
        expect(area).to_be_focused()
        self.assertEqual(self.github.sent, [])

    def test_a_section_you_opened_stays_open(self) -> None:
        page = self.review()
        page.locator(".left-threads > summary").click()
        self.found((20, "Far away"))
        self.come_back(page)
        page.locator(".lost-findings > summary").click()
        page.keyboard.press("s")
        expect(page.locator(".line.pair").first).to_be_visible()
        expect(page.locator(".left-threads .thread")).to_be_visible()
        expect(page.locator(".lost-findings .finding")).to_be_hidden()

    def test_you_go_on_typing_while_its_thread_is_read_again(self) -> None:
        page = self.review()
        routes: list[Route] = []
        page.route("**/details", routes.append)
        area = self.in_the_left_one(page, "I was ng")
        with page.expect_request("**/details"):
            page.locator(".file .thread .resolve").click()
        self.github.discuss(7, 200, "bob", "Anyone?")
        area.click()
        area.press("End")
        area.press("ArrowLeft")
        area.press("ArrowLeft")
        page.unroute("**/details")
        expect(page.locator(".left-threads")).to_contain_text("Anyone?")
        page.keyboard.type("typi")
        expect(area).to_have_value("I was typing")
        self.assertEqual([sent["operation"] for sent in self.github.sent], ["Resolve"])

    def lose_while_you_write(self, lose: Callable[[int], None]) -> None:
        page = self.review()
        routes: list[Route] = []
        page.route("**/details", routes.append)
        area = self.in_the_left_one(page, "I was ")
        with page.expect_request("**/details"):
            page.locator(".file .thread .resolve").click()
        area.click()
        area.press("End")
        area.press_sequentially("typ")
        lose(200)
        page.unroute("**/details")
        expect(page.locator("#drafts textarea")).to_have_value("I was typ")  # At once, as you were in it.
        page.keyboard.type("v")
        expect(page.locator("#details")).to_contain_text("What it does")
        expect(page.locator(".file .thread")).to_be_visible()
        self.assertNotIn("MarkViewed", [sent["operation"] for sent in self.github.sent])
        page.locator("#drafts").get_by_role("button", name="Delete").click()
        expect(page.locator("#drafts")).to_be_hidden()
        self.assertEqual(self.texts(), {})

    def test_a_thread_that_takes_no_more_replies_while_you_write(self) -> None:
        self.lose_while_you_write(self.lock)

    def test_a_thread_that_is_gone_while_you_write(self) -> None:
        self.lose_while_you_write(self.delete_there)

    def lose_while_you_send(self, lose: Callable[[int], None], why: str) -> None:
        page = self.review()
        area = self.in_the_left_one(page, "Because")
        lose(200)
        self.github.refusal = "No"
        area.press("Meta+Enter")
        expect(page.locator("#drafts textarea")).to_have_value("Because")
        expect(page.locator("#drafts")).to_contain_text(why)
        page.keyboard.type("v")
        page.keyboard.press("Escape")
        expect(page.locator("#show-drafts")).to_have_text("1 unsent comment")
        self.assertNotIn("MarkViewed", [sent["operation"] for sent in self.github.sent if "operation" in sent])

    def test_a_thread_that_took_no_more_replies_when_you_sent_yours(self) -> None:
        self.lose_while_you_send(self.lock, "takes no more replies")

    def test_a_thread_that_was_gone_when_you_sent_your_reply(self) -> None:
        self.lose_while_you_send(self.delete_there, "is gone")

    def test_you_go_on_typing_in_the_list_of_drafts_while_the_diff_arrives(self) -> None:
        self.write("I was ng")
        self.write("Another", id=2)
        page = self.open("about:blank")
        routes: list[Route] = []
        page.route("**/diff?*", routes.append)
        page.goto("/review/acme/app/7")
        expect(page.locator("#general textarea")).to_be_editable()
        page.keyboard.press("d")
        area = page.locator("#drafts textarea").first
        area.press("End")
        area.press("ArrowLeft")
        area.press("ArrowLeft")
        page.keyboard.type("ty")
        page.unroute("**/diff?*")
        expect(page.locator(".file .thread")).to_be_attached()
        expect(page.locator("#drafts textarea")).to_have_count(2)
        page.keyboard.type("pi")
        expect(area).to_have_value("I was typing")
        expect(area).to_be_focused()

    def test_a_reply_whose_thread_is_gone_can_be_read_and_deleted(self) -> None:
        self.save("PRRT_100", "Half an hour of typing")
        self.save("PRRT_200", "Locked since")
        self.save("PRRT_300", "Gone since")
        self.write("On a line")
        self.lock(200)
        page = self.review()
        expect(page.locator("#show-drafts")).to_have_text("3 unsent comments")  # The one that can be sent is in its thread.
        page.keyboard.press("d")
        listed = page.locator("#drafts li")
        expect(listed).to_have_count(3)
        self.assertEqual([area.input_value() for area in listed.locator("textarea").all()], ["On a line", "Locked since", "Gone since"])
        expect(listed.nth(1)).to_contain_text("takes no more replies")
        expect(listed.nth(2)).to_contain_text("is gone")
        self.stop()
        listed.nth(2).get_by_role("button", name="Delete").click()
        expect(listed.nth(2)).to_contain_text(f"Not deleted. {SILENT}")
        self.restart()
        for left in (2, 1):
            listed.last.get_by_role("button", name="Delete").click()
            expect(listed).to_have_count(left)
        self.assertEqual((self.bodies(), self.texts()), (["On a line"], {"PRRT_100": "Half an hour of typing"}))
        expect(page.locator("#show-drafts")).to_have_text("1 unsent comment")

    def test_a_new_comment_where_a_lost_one_was(self) -> None:
        self.write("Old remark")
        self.push({"app.py": NEW.replace("new\n", "newer\n")})
        page = self.review()
        expect(page.locator(".draft.lost")).to_have_count(1)
        self.number(page, 11).click()
        page.keyboard.press("c")
        expect(page.locator(".draft:not(.lost) textarea")).to_be_focused()
        page.locator(".draft:not(.lost) textarea").fill("New one")
        expect(page.locator(".draft:not(.lost) .saved")).to_have_text(SAVED)
        self.assertEqual(self.bodies(), ["Old remark", "New one"])


class DiffUiCase(ReviewUiCase):
    def read(self, before: Files, *after: Files) -> Page:
        """The review of a pull request whose commits do that, once everything was read."""
        self.origin.commit(before)
        self.origin.git("switch", "-qc", "feature")
        for number, files in enumerate(after[:-1], 1):
            self.origin.commit(files, f"Commit {number}")
        self.push(after[-1])
        return self.review_again()

    def review_again(self) -> Page:
        page = self.open("about:blank")
        with page.expect_response(re.compile(r"/viewed$")):
            page.goto("/review/acme/app/7")
        expect(page.locator(".left-threads")).to_be_visible()
        expect(page.locator("#general textarea")).to_be_editable()
        return page


class SearchTests(DiffUiCase):
    def search(self, page: Page, text: str, expected: str | re.Pattern[str]) -> None:
        """Waits for its only result."""
        page.keyboard.press("/")
        page.locator("#search-text").fill(text)
        expect(page.locator("#search-results a")).to_have_text(expected)

    def test_enter_goes_to_what_you_typed_not_to_the_text_before(self) -> None:
        page = self.read({"a.txt": "x\n"}, {"a.txt": "alpha\nbeta\nbeta again\n"})
        self.search(page, "alpha", "alphachanged")
        page.route("**/search?*", lambda route: None)  # No answer yet.
        page.locator("#search-text").fill("beta")
        page.keyboard.press("Enter")
        expect(page.locator("#search")).to_be_visible()
        page.unroute("**/search?*")
        expect(page.locator(".line.at code")).to_have_text("beta")
        expect(page.locator("#search")).to_be_hidden()

    def test_enter_then_other_text_goes_nowhere(self) -> None:
        page = self.read({"a.txt": "x\n"}, {"a.txt": "alpha\nbeta\n"})
        page.keyboard.press("/")
        page.route("**/search?*q=alpha", lambda route: None)
        page.locator("#search-text").fill("alpha")
        page.keyboard.press("Enter")
        page.locator("#search-text").fill("beta")
        expect(page.locator("#search-results a")).to_have_text("betachanged")
        with page.expect_response("**/search?*q=alpha"):
            page.unroute("**/search?*q=alpha")
        page.wait_for_timeout(200)
        expect(page.locator("#search")).to_be_visible()

    def test_enter_never_goes_to_results_that_were_there_before(self) -> None:
        page = self.read({"a.txt": "x\n"}, {"a.txt": "alpha\nbeta\n"})
        self.search(page, "alpha", "alphachanged")
        held: list[Route] = []
        page.route("**/search?*", held.append)
        page.locator("#search-text").fill("beta")
        page.keyboard.press("Enter")
        with page.expect_request("**/search?*q=betax"):
            page.keyboard.type("x")
        with page.expect_request("**/search?*q=beta"):
            page.keyboard.press("Backspace")
        held[0].continue_()
        page.wait_for_timeout(300)
        expect(page.locator("#search")).to_be_visible()
        held[-1].continue_()
        expect(page.locator("#search-results a")).to_have_text("betachanged")

    def test_the_results_are_those_of_the_diff_shown(self) -> None:
        page = self.read({"a.txt": "x\n", "b.txt": "x\n"}, {"a.txt": "alpha one\n"}, {"b.txt": "alpha two\n"})
        self.search(page, "alpha one", "alpha onechanged")
        page.mouse.click(5, 5)  # Outside.
        page.keyboard.press("K")
        expect(page.locator(".file")).to_have_count(1)
        page.keyboard.press("/")
        expect(page.locator("#search-results")).to_have_text("No match in the files it changes.")
        page.keyboard.press("Enter")
        expect(page.locator("#search")).to_be_visible()

    def test_the_diff_that_arrives_while_you_search_is_searched(self) -> None:
        page = self.read({"a.txt": "x\n", "b.txt": "x\n"}, {"a.txt": "alpha one\n"}, {"b.txt": "alpha two\n"})
        page.route("**/diff?*", lambda route: None)
        page.keyboard.press("K")
        self.search(page, "one", "alpha onechanged")
        page.unroute("**/diff?*")
        expect(page.locator("#search-results")).to_have_text("No match in the files it changes.")

    def test_a_result_in_a_file_without_a_changed_line(self) -> None:
        text = "".join(f"line {number}\n" for number in range(1, 60))
        page = self.read({"old.txt": f"{text}far away\n", "ws.js": "f(a, b); // right here\n"}, {"old.txt": None, "new.txt": f"{text}far away\n", "ws.js": "f(a,  b); // right here\n"})
        for words, name in (("far away", "new.txt"), ("right here", "ws.js")):
            with self.subTest(name):
                self.search(page, words, re.compile(words))
                page.keyboard.press("Enter")
                expect(page.locator(f'.file[data-file="{name}"] .line.at code')).to_contain_text(words)


def long(name: str, lines: int = 150) -> str:
    """Taller than the window, by default."""
    return "".join(f"{name} {number}\n" for number in range(1, lines + 1))


LONG: Files = {f"f{number}.txt": long(f"f{number}") for number in range(1, 6)}  # Few enough lines for a single page.
# From 1 to 60, with 6 changes that are far from each other.
EDITED, EDITS = long("line", 60), re.sub(r"(line \d*0)\n", r"\1 changed\n", long("line", 60))


class ReadingTests(DiffUiCase):
    """Whatever you press, you stay where you were reading, and keys apply to the file you're looking at."""

    def top(self, page: Page, name: str) -> float:
        """Where a file starts, from the top of the window."""
        return float(page.locator(f'.file[data-file="{name}"]').evaluate("file => file.getBoundingClientRect().top"))

    def line(self, page: Page, name: str, number: int) -> Locator:
        return page.locator(f'.file[data-file="{name}"] .line:has(i:last-of-type[data-n="{number}"])')

    def scroll(self, page: Page, name: str, number: int, to: int = 60) -> None:
        """As with a trackpad: that line gets that far from the top of the window."""
        self.line(page, name, number).evaluate("(row, to) => scrollBy(0, row.getBoundingClientRect().top - to)", to)
        page.evaluate("new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)))")

    def current(self, page: Page) -> str:
        return str(page.locator(".files [aria-current]").get_attribute("title"))

    def reload(self, page: Page, key: str) -> None:
        """What a key does to the whole diff, or a reload, once it is done."""
        page.evaluate("document.querySelector('.diffs').id = 'old'")
        if key == "reload":
            page.wait_for_timeout(300)  # You look at it for a moment.
            page.reload()
        else:
            page.keyboard.press(key)
        if key == "l":
            page.evaluate("document.querySelector('.diffs').id = ''")
        expect(page.locator(".diffs:not(#old) .file").first).to_be_attached()
        page.wait_for_timeout(300)

    def assert_on_screen(self, page: Page, name: str) -> None:
        self.assertTrue(-1 <= self.top(page, name) < 600, self.top(page, name))

    def test_folding_a_file_from_its_end(self) -> None:
        self.read({}, LONG)
        for key, onward in (("e", "j"), ("v", "j"), ("e", "n"), ("v", "n")):
            with self.subTest(key=key, onward=onward):
                self.github.viewed_files.clear()
                page = self.review_again()
                self.scroll(page, "f2.txt", 125)
                page.keyboard.press(key)
                expect(page.locator('.file[data-file="f2.txt"]')).to_have_class(re.compile("folded"))
                self.assert_on_screen(page, "f2.txt")
                self.assert_on_screen(page, "f3.txt")
                page.keyboard.press(onward)
                expect(page.locator(".files [aria-current]")).to_have_attribute("title", "f3.txt")
                self.assert_on_screen(page, "f3.txt")
                if onward == "n":
                    expect(self.line(page, "f3.txt", 1)).to_have_class(re.compile(r"\bat\b"))

    def test_the_line_you_read_stays_where_it_is(self) -> None:
        page = self.read({}, LONG)
        for key in ("s", "w", "t", "l", "l", "s"):
            with self.subTest(key):
                self.scroll(page, "f4.txt", 100)
                self.reload(page, key)
                self.assertAlmostEqual(self.line(page, "f4.txt", 100).evaluate("row => row.getBoundingClientRect().top"), 60, delta=3)
                self.assertEqual(self.current(page), "f4.txt")

    def test_so_it_does_with_a_button_in_use(self) -> None:
        page = self.read({}, LONG)
        for key in ("s", "l"):
            with self.subTest(key):
                page.locator(".left-threads > summary").click()
                self.scroll(page, "f4.txt", 100)
                self.reload(page, key)
                self.assertAlmostEqual(self.line(page, "f4.txt", 100).evaluate("row => row.getBoundingClientRect().top"), 60, delta=3)
                self.assertEqual(self.current(page), "f4.txt")

    def test_so_it_does_in_a_file_that_loads_after_the_page(self) -> None:
        names = ("f1.txt", "f2.txt", "f3.txt")
        page = self.read({name: long("old", 300) for name in names}, {name: long("new", 300) for name in names})
        page.keyboard.press("l")
        for key in ("s", "w", "s"):  # Side by side, it has half as many rows.
            with self.subTest(key):
                expect(self.line(page, "f1.txt", 250)).to_be_attached()
                self.scroll(page, "f1.txt", 250)
                self.reload(page, key)
                self.assertAlmostEqual(self.line(page, "f1.txt", 250).evaluate("row => row.getBoundingClientRect().top"), 60, delta=3)
                self.assertEqual(self.current(page), "f1.txt")

    def test_a_reload_keeps_the_file_you_scrolled_to(self) -> None:
        page = self.read({}, LONG)
        self.scroll(page, "f4.txt", 100)
        self.reload(page, "reload")
        self.assertEqual(self.current(page), "f4.txt")
        self.assert_on_screen(page, "f4.txt")

    def test_a_page_you_did_not_touch_stays_at_its_top(self) -> None:
        page = self.read({}, LONG)
        for key in ("s", "w", "t", "reload", "l", "s", "l", "reload"):
            with self.subTest(key):
                self.reload(page, key)
                self.assertEqual(page.evaluate("scrollY"), 0)
                self.assertEqual(self.current(page), "f1.txt")

    def test_the_file_that_fills_the_screen_is_current(self) -> None:
        page = self.read({}, LONG | {"z.txt": "short\n"})
        page.keyboard.press("j")
        page.keyboard.press("j")
        self.scroll(page, "f2.txt", 125)
        page.keyboard.press("C")
        expect(page.locator('.file[data-file="f2.txt"] .draft')).to_be_visible()
        page.keyboard.press("Escape")
        self.scroll(page, "f3.txt", 1, to=690)
        page.keyboard.press("v")
        expect(page.locator(".is-viewed")).to_have_text("f2.txt")
        for _ in range(4):
            page.keyboard.press("j")
        page.wait_for_timeout(300)  # Its lines came.
        page.keyboard.press("v")
        expect(page.locator(".is-viewed")).to_have_text(["f2.txt", "z.txt"])
        expect(page.locator(".viewed input:disabled")).to_have_count(0)
        self.assertEqual([sent["path"] for sent in self.github.sent], ["f2.txt", "z.txt"])

    def test_short_files_are_gone_through_one_by_one(self) -> None:
        page = self.read({}, {f"s{number}.txt": "short\n" for number in range(1, 7)})
        seen = [self.current(page)]
        for key in "jjjjjkk":
            page.keyboard.press(key)
            page.wait_for_timeout(150)
            seen.append(self.current(page))
        self.assertEqual([name[:2] for name in seen], ["s1", "s2", "s3", "s4", "s5", "s6", "s5", "s4"])

    def test_a_short_file_stays_current_while_those_above_load(self) -> None:
        files: Files = dict.fromkeys(LONG, long("words " * 60, 250))  # Lines that take several rows.
        page = self.read({}, files | {"z.txt": "short\n"})
        held: list[Route] = []
        page.route("**/file?*", held.append)
        page.keyboard.press("l")
        for _ in range(5):
            page.keyboard.press("j")
        self.assertEqual(self.current(page), "z.txt")
        page.unroute("**/file?*")
        expect(self.line(page, "f5.txt", 250)).to_be_visible()
        page.wait_for_timeout(300)
        page.keyboard.press("e")
        expect(page.locator(".file.folded")).to_have_attribute("data-file", "z.txt")

    def test_the_list_shows_the_file_you_scroll_to(self) -> None:
        page = self.read({}, LONG)
        self.scroll(page, "f3.txt", 100)
        expect(page.locator(".files [aria-current]")).to_have_attribute("title", "f3.txt")

    def test_changes_of_folded_files_are_skipped(self) -> None:
        page = self.read({name: EDITED for name in ("a.txt", "b.txt", "c.txt")}, {name: EDITS for name in ("a.txt", "b.txt", "c.txt")})
        for layout in ("single", "files"):
            with self.subTest(layout):
                expect(page.locator(f'.diffs[data-layout="{layout}"]')).to_be_attached()
                page.keyboard.press("n")
                page.keyboard.press("n")
                expect(page.locator(".line.at code")).to_have_text("line 20")
                page.keyboard.press("j")
                expect(page.locator(".files [aria-current]")).to_have_attribute("title", "b.txt")
                page.keyboard.press("e")
                page.keyboard.press("n")
                expect(page.locator(".line.at")).to_be_visible()
                self.assertEqual(self.current(page), "c.txt")
                page.keyboard.press("k")
                page.keyboard.press("p")
                expect(page.locator('.file[data-file="a.txt"] .line.at')).to_be_visible()
                page.keyboard.press("j")
                page.keyboard.press("e")
                page.keyboard.press("k")
                page.keyboard.press("l")

    def test_the_current_line_is_never_under_the_header(self) -> None:
        name = "/".join(["a_folder_with_a_long_name"] * 12) + "/f.txt"
        page = self.read({}, {name: long("line"), "short.txt": long("short")})
        for file in (name.replace("/", "%2F"), "short.txt"):
            with self.subTest(file):
                self.scroll(page, file, 100, to=300)
                self.line(page, file, 100).locator("i").last.click()
                for _ in range(30):
                    page.keyboard.press("ArrowUp")
                    line, header = (page.locator(selector).evaluate("el => [el.getBoundingClientRect().top, el.getBoundingClientRect().bottom]") for selector in (".line.at", f'.file[data-file="{file}"] > header'))
                    self.assertGreaterEqual(line[0], header[1] - 0.5)

    def test_the_current_line_stays_current(self) -> None:
        page = self.read({"a.txt": EDITED}, {"a.txt": EDITS})
        for _ in range(3):
            page.keyboard.press("n")
        self.reload(page, "s")
        page.keyboard.press("n")
        expect(self.line(page, "a.txt", 40)).to_have_class(re.compile(r"\bat\b"))

    def test_the_filter_holds(self) -> None:
        page = self.read({}, {"f1.txt": "1\n"}, {"f2.txt": "2\n", "g.txt": "2\n"})
        page.keyboard.press("f")
        page.keyboard.type("f")
        page.keyboard.press("Enter")
        for key, left in (("s", 2), ("w", 2), ("t", 2), ("K", 1), ("K", 1)):
            with self.subTest(key):
                self.reload(page, key)
                expect(page.locator("#file-filter")).to_have_value("f")
                expect(page.locator(".files li:not([hidden])")).to_have_count(left)

    def test_you_go_on_typing_in_the_filter_while_the_diff_arrives(self) -> None:
        page = self.read({}, LONG)
        page.route("**/diff?*", lambda route: None)
        page.keyboard.press("s")
        page.keyboard.press("f")
        page.keyboard.type("f")
        page.unroute("**/diff?*")
        expect(page.locator(".line.pair").first).to_be_attached()
        page.keyboard.type("4")
        expect(page.locator("#file-filter")).to_have_value("f4")
        expect(page.locator(".files li:not([hidden])")).to_have_count(1)

    def test_going_through_commits_quickly(self) -> None:
        commits: list[Files] = [{"a.txt": f"{number}\n"} for number in range(1, 6)]
        page = self.read({}, *commits)
        summary = page.locator(".commits .summary")
        for key, times, at in (("J", 3, "Commit 3 of 5"), ("K", 2, "Commit 1 of 5"), ("J", 1, "Commit 2 of 5")):
            page.evaluate(f"for (let at = 0; at < {times}; at++) document.body.dispatchEvent(new KeyboardEvent('keydown', {{ key: '{key}', bubbles: true }}))")
            expect(summary).to_contain_text(at)

    def test_marks_that_arrive_late_leave_you_where_you_read(self) -> None:
        self.read({}, LONG)
        self.github.viewed_files = {name: "VIEWED" for name in ("f1.txt", "f2.txt")}
        page = self.open("about:blank")
        page.route("**/viewed", lambda route: None)
        page.goto("/review/acme/app/7")
        expect(page.locator(".file").first).to_be_visible()
        page.evaluate("document.documentElement.style.overflowAnchor = 'none'")  # As in browsers that don't make up for it.
        self.scroll(page, "f4.txt", 100)
        page.unroute("**/viewed")
        expect(page.locator(".file.folded")).to_have_count(2)
        page.wait_for_timeout(200)
        self.assertAlmostEqual(self.line(page, "f4.txt", 100).evaluate("row => row.getBoundingClientRect().top"), 60, delta=3)
        self.assertEqual(self.current(page), "f4.txt")


WIDTHS = (1200, 1024, 901, 900, 768, 390)
TITLE = "Retry a sync that lost its connection halfway, without uploading again what had already arrived"
DEEP = "Sources/Networking/Synchronisation/ConflictResolutionCoordinatorTests.swift"

# Wide enough to read: never a column of letters.
IS_WIDE = """(el) => {
  const range = document.createRange();
  range.selectNodeContents(el);
  return el.getBoundingClientRect().width >= 150 || range.getClientRects().length === 1;
}"""


def assert_fits(case: UiCase, page: Page, texts: str) -> None:
    """The page doesn't scroll sideways, and each of those texts has room."""
    case.assertEqual(page.evaluate("document.documentElement.scrollWidth - innerWidth"), 0)
    for text in page.locator(texts).all():
        case.assertTrue(text.evaluate(IS_WIDE), text.inner_text())


class NarrowPageTests(UiCase):
    def test_the_other_pages_with_that_header_fit_narrow_windows(self) -> None:
        self.add_issue(11, title=TITLE)
        self.add_issue_page(11, title=TITLE)
        self.refresh()
        for address in ("/issue/acme/app/11", "/new-issue", "/settings"):
            page = self.open(address)
            for width in WIDTHS:
                with self.subTest(address, width=width):
                    page.set_viewport_size({"width": width, "height": 700})
                    assert_fits(self, page, "#header h1")


class ReviewLayoutTests(DiffUiCase):
    def long_review(self) -> Page:
        """With a long title, long names, and a button for an unsent comment."""
        self.github.nodes[7]["title"] = TITLE
        self.refresh()
        self.read({}, LONG | {DEEP: "x\n"})
        self.write("x", start=None, path="f1.txt")
        page = self.review_again()
        expect(page.locator("#show-drafts")).to_be_visible()
        return page

    def test_it_fits_narrow_windows(self) -> None:
        page = self.long_review()
        for width in WIDTHS:
            with self.subTest(width=width):
                page.set_viewport_size({"width": width, "height": 700})
                assert_fits(self, page, "#header h1 span:last-child, .file .name")
                if width == 1024:
                    self.assertGreaterEqual(page.locator(".diffs").evaluate("diffs => diffs.offsetWidth"), 500)

    def test_review_stays_at_hand_once_the_header_is_out_of_sight(self) -> None:
        page = self.long_review()
        page.evaluate("document.documentElement.style.overflowAnchor = 'none'")  # As in Safari, which doesn't keep your place by itself.
        finish, header, body = page.get_by_role("button", name="Review…"), page.locator("#header"), page.locator("body")
        line = page.locator('.file[data-file="f1.txt"] .line:has(i:last-of-type[data-n="30"])')
        past = re.compile("past-header")

        def box(locator: Locator) -> tuple[float, float, float, float]:
            """Its left, top, right and bottom, from the window's."""
            left, top, right, bottom = locator.evaluate("el => { const { left, top, right, bottom } = el.getBoundingClientRect(); return [left, top, right, bottom]; }")
            return left, top, right, bottom

        for width in (1200, 920, 500, 390):  # At 920 and 500, the header has a row less without the button.
            with self.subTest(width=width):
                page.set_viewport_size({"width": width, "height": 700})
                page.evaluate("scrollTo(0, 0)")
                expect(body).not_to_have_class(past)
                at_top, height = box(finish), box(header)[3]
                finish.focus()
                page.evaluate("(to) => scrollTo(0, to)", height - 2)  # The header's last pixels still show.
                expect(body).not_to_have_class(past)
                before = box(line)[1]
                page.evaluate("scrollBy(0, 4)")
                expect(body).to_have_class(past)
                self.assertAlmostEqual(box(line)[1], before - 4, delta=0.5)
                self.assertEqual(box(finish)[2:], (width - 20, 700 - 12))
                expect(finish).to_be_focused()
                expect(finish).to_have_attribute("title", "Finish the review (a)")
                # Messages go above it.
                page.keyboard.press("c")
                page.locator('.file[data-file="f1.txt"] .line i:nth-child(2)[data-n="3"]').dispatch_event("click")
                expect(page.locator("#writer")).to_be_visible()
                for said in ("#said", "#writer"):
                    self.assertLessEqual(box(page.locator(said))[3], box(finish)[1])
                page.keyboard.press("a")
                expect(page.locator("#finishing")).to_be_visible()
                page.keyboard.press("Escape")
                expect(page.locator("#finishing")).to_be_hidden()
                page.keyboard.press("Escape")  # No current line anymore.
                page.evaluate("scrollTo(0, 0)")
                expect(body).not_to_have_class(past)
                self.assertEqual(box(finish), at_top)

    def test_the_controls_of_a_file_are_easy_to_hit(self) -> None:
        self.push({"app.py": NEW, "package-lock.json": "{}\n"})
        page = self.review()
        file = page.locator('.file[data-file="app.py"]')
        fold = file.get_by_role("button", name="Fold or unfold")
        expect(fold.locator("svg.chev")).to_be_visible()
        expect(fold).to_have_attribute("aria-expanded", "true")
        expect(page.locator('.file[data-file="package-lock.json"] .fold')).to_have_attribute("aria-expanded", "false")
        width, height = fold.evaluate("el => [el.offsetWidth, el.offsetHeight]")
        self.assertGreaterEqual(min(width, height), 24)
        middles = []
        for selector in (".whitespace", ".touched-by", ".comment-on", ".viewed", ".viewed input"):
            top, height = file.locator(f"header {selector}").evaluate("el => [el.getBoundingClientRect().top, el.getBoundingClientRect().height]")
            middles.append(top + height / 2)
            if selector != ".viewed input":
                self.assertGreaterEqual(height, 24, selector)
        self.assertLessEqual(max(middles) - min(middles), 1, middles)
        fold.click()
        expect(file).to_have_class(re.compile("folded"))
        expect(fold).to_have_attribute("aria-expanded", "false")
        page.keyboard.press("e")
        expect(fold).to_have_attribute("aria-expanded", "true")

    def test_the_list_of_keys_has_a_title(self) -> None:
        page = self.review()
        page.keyboard.press("?")
        expect(page.get_by_role("dialog", name="Keyboard shortcuts").get_by_role("heading")).to_have_text("Keyboard shortcuts")


def png(red: int) -> bytes:
    """A picture of one colour, 40 pixels wide and high."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", 40, 40, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress((b"\0" + bytes((red, 0, 0)) * 40) * 40)) + chunk(b"IEND", b"")


class FilesTests(DiffUiCase):
    """Marking files as viewed, loading them, and comparing images."""

    def of(self, page: Page, name: str) -> Locator:
        return page.locator(f'.file[data-file="{name}"]')

    def test_a_mark_made_while_those_of_github_load(self) -> None:
        self.read({}, {f"f{number}.txt": "1\n" for number in range(1, 5)})
        for is_answer_late in (False, True):  # GitHub's, to the mark.
            with self.subTest(is_answer_late=is_answer_late):
                self.github.sent.clear()
                self.github.viewed_files = {"f3.txt": "VIEWED"}
                old = json.loads(self.get("/review/acme/app/7/viewed")[1])
                page = self.open("about:blank")
                held: dict[str, Route] = {}
                page.route("**/viewed", lambda route: held.update({route.request.method: route}))
                with page.expect_request("**/viewed"):
                    page.goto("/review/acme/app/7")
                expect(self.of(page, "f1.txt")).to_be_visible()
                page.keyboard.press("v")
                while "POST" not in held:
                    page.wait_for_timeout(10)
                if not is_answer_late:
                    held["POST"].continue_()
                    expect(self.of(page, "f1.txt").locator(".viewed input")).to_be_enabled()
                held["GET"].fulfill(json=old)
                expect(self.of(page, "f3.txt").locator(".viewed input")).to_be_checked()
                if is_answer_late:
                    held["POST"].continue_()
                expect(self.of(page, "f1.txt").locator(".viewed input")).to_be_enabled()
                expect(self.of(page, "f1.txt").locator(".viewed input")).to_be_checked()
                expect(page.locator(".is-viewed")).to_have_text(["f1.txt", "f3.txt"])
                expect(page.locator("#files-left")).to_have_text(", 2 left")
                page.unroute("**/viewed")
                page.keyboard.press("v")
                expect(page.locator(".is-viewed")).to_have_text(["f3.txt"])
                expect(page.locator("#files-left")).to_have_text(", 3 left")
                expect(self.of(page, "f1.txt").locator(".viewed input")).to_be_enabled()
                self.assertEqual([sent["operation"] for sent in self.github.sent], ["MarkViewed", "UnmarkViewed"])

    def test_going_through_many_files_quickly(self) -> None:
        self.read({}, {f"f{number:03}.txt": long("line", 8) for number in range(1, 151)})
        page = self.open("about:blank")
        page.add_init_script("""
            const change = history.replaceState.bind(history);
            let changes = 0;
            window.isRefusing = true;
            history.replaceState = (...how) => {
              if (window.isRefusing && ++changes > 100) throw new DOMException("Attempt to use history.replaceState() more than 100 times per 10 seconds", "SecurityError"); // As Safari does.
              change(...how);
            };
        """)
        page.goto("/review/acme/app/7")
        expect(self.of(page, "f001.txt").locator(".line").first).to_be_visible()
        page.evaluate("for (let at = 0; at < 149; at++) document.body.dispatchEvent(new KeyboardEvent('keydown', { key: 'j', bubbles: true }))")
        expect(self.of(page, "f150.txt").locator(".line").first).to_be_visible(timeout=60_000)  # After all those it went by.
        page.evaluate("window.isRefusing = false")
        page.wait_for_url("**/7#f150.txt", timeout=10_000)

    def test_a_file_that_failed_to_load_is_asked_for_again(self) -> None:
        self.read({}, {"a.txt": long("a", 600), "b.txt": long("b", 600)})
        page = self.open("about:blank")
        page.route("**/file?*path=b.txt", lambda route: route.fulfill(status=502, body="git took more than 60 seconds"))
        page.goto("/review/acme/app/7")
        expect(self.of(page, "a.txt").locator(".line").first).to_be_visible()
        page.keyboard.press("j")
        expect(self.of(page, "b.txt")).to_contain_text("git took more than 60 seconds")
        page.unroute("**/file?*path=b.txt")
        page.keyboard.press("k")
        page.keyboard.press("j")
        expect(self.of(page, "b.txt").locator(".line").first).to_be_visible()
        expect(self.of(page, "b.txt")).not_to_contain_text("git took more than 60 seconds")

    def test_so_it_is_when_you_scroll_back_to_it(self) -> None:
        self.read({}, {f"f{number}.txt": long("line", 300) for number in range(1, 5)})
        page = self.open("about:blank")
        page.route("**/file?*path=f2.txt", lambda route: route.fulfill(status=502, body="git took more than 60 seconds"))
        page.goto("/review/acme/app/7")
        expect(self.of(page, "f1.txt").locator(".line").first).to_be_visible()
        page.keyboard.press("l")
        expect(self.of(page, "f2.txt")).to_contain_text("git took more than 60 seconds")
        for name in ("f2.txt", "f3.txt"):
            self.of(page, name).evaluate("(file) => file.scrollIntoView()")
            page.wait_for_timeout(200)
        page.unroute("**/file?*path=f2.txt")
        self.of(page, "f2.txt").evaluate("(file) => file.scrollIntoView()")
        expect(self.of(page, "f2.txt").locator(".line").first).to_be_visible()

    def images(self) -> Page:
        return self.read({"a.png": png(10), "b.png": b"\x89PNG broken", "c.txt": "1\n"}, {"a.png": png(200), "b.png": png(200), "c.txt": "2\n"})

    def test_the_keys_after_the_slider(self) -> None:
        page = self.images()
        its = self.of(page, "a.png")
        its.get_by_role("button", name="Swipe").click()
        its.locator(".at").click()
        page.keyboard.press("ArrowRight")
        expect(its.locator(".at")).to_have_value("51")
        page.keyboard.press("j")
        expect(page.locator(".files [aria-current]")).to_have_attribute("title", "b.png")
        page.keyboard.press("ArrowLeft")
        expect(its.locator(".at")).to_have_value("50")

    def test_changed_pixels_show_once(self) -> None:
        page = self.images()
        its = self.of(page, "a.png")
        its.get_by_role("button", name="Changed pixels").dblclick()
        expect(its.locator("canvas")).to_have_count(1)
        page.wait_for_timeout(200)
        expect(its.locator("canvas")).to_have_count(1)
        expect(its.locator(".differing")).to_have_text("100.0% of the pixels differ")

    def test_a_version_that_cannot_be_read(self) -> None:
        page = self.images()
        its = self.of(page, "b.png")
        for _ in range(2):  # Before it is known, and after.
            its.get_by_role("button", name="Changed pixels").click()
            expect(its.locator(".unavailable")).to_have_text("Before: this image can’t be shown.")
            expect(its.locator("img")).to_be_visible()
            expect(its.locator("canvas")).to_have_count(0)
            expect(its.get_by_role("button", name="Side by side")).to_have_attribute("aria-pressed", "true")
            expect(page.locator("#said")).to_contain_text("can’t be read")

    def test_web_assembly_is_coloured(self) -> None:
        page = self.read({}, {name: '(module (func $add (param i32) (result i32)))\n' for name in ("a.wat", "b.wast")})
        for name in ("a.wat", "b.wast"):
            expect(self.of(page, name).locator(".hl-keyword").first).to_be_visible()


SELECT = "(area, [start, end]) => { area.focus(); area.setSelectionRange(start, end) }"
# What is written, and what of it is selected.
WRITTEN = "(area) => [area.value, area.value.slice(area.selectionStart, area.selectionEnd)]"
CURSOR = "(area) => [area.value, area.selectionStart, area.selectionEnd]"
TOOLS = ("Heading", "Bold", "Italic", "Quote", "Code", "Link", "Bulleted list", "Numbered list", "Task list")


class Writing(UiCase):
    """What the tests of a box's toolbar and preview share."""

    def box(self, area: Locator) -> Locator:
        """The box with its toolbar, around `area`."""
        return area.locator("xpath=..")

    def tool(self, box: Locator, name: str) -> Locator:
        return box.get_by_role("button", name=name, exact=True)

    def tab(self, box: Locator, name: str) -> Locator:
        return box.get_by_role("tab", name=name, exact=True)

    def select(self, area: Locator, text: str, part: str) -> None:
        area.fill(text)
        area.evaluate(SELECT, [text.index(part), text.index(part) + len(part)])


class ToolbarTests(Writing):
    """The toolbar of the comment on an issue, and of the edits there."""

    def setUp(self) -> None:
        super().setUp()
        self.add_issue(7, "ready-for-human", title="Fix it")
        self.add_issue_page(7, title="Fix it", viewerCanUpdate=True, labels={"nodes": [{"name": "ready-for-human", "color": "0e8a16"}]})
        self.github.comment_on_issue("acme/app", 7, ME, "Mine")
        self.refresh()
        self.errors: list[str] = []
        self.addCleanup(lambda: self.assertEqual(self.errors, []))

    def issue(self) -> tuple[Page, Locator, Locator]:
        """The page, the comment's box and what is written in it."""
        page = self.open("about:blank")
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.goto("/issue/acme/app/7")
        area = page.locator("#answer textarea")
        return page, self.box(area), area

    def saved(self) -> str:
        return self.app.drafts.of("acme/app", 7).texts.get("comment", "")

    def assert_soon_saved(self, page: Page, text: str) -> None:
        deadline = time.monotonic() + 10
        while self.saved() != text and time.monotonic() < deadline:
            page.wait_for_timeout(20)
        self.assertEqual(self.saved(), text)

    def test_each_button_acts_on_the_selection_and_the_marks_come_off_again(self) -> None:
        _, box, area = self.issue()
        for name, text, part, result, selected, comes_off in (
            ("Heading", "Title", "itl", "### Title", "itl", True),
            ("Bold", "a big dog", "big ", "a **big** dog", "big", True),
            ("Italic", "a big dog", "big", "a _big_ dog", "big", True),
            ("Quote", "one\ntwo", "ne\nt", "> one\n> two", "ne\n> t", True),
            ("Code", "run ls now", "ls", "run `ls` now", "ls", True),
            ("Code", "a ``` b\nc", "a ``` b\nc", "````\na ``` b\nc\n````", "a ``` b\nc", True),
            ("Link", "see docs", "docs", "see [docs](url)", "url", False),
            ("Link", "at https://x.dev/a now", "https://x.dev/a", "at [text](https://x.dev/a) now", "text", False),
            ("Bulleted list", "one\ntwo\nrest", "one\ntwo", "- one\n- two\nrest", "one\n- two", True),
            ("Numbered list", "one\ntwo\n\nthree", "one\ntwo\n\nthree", "1. one\n2. two\n\n3. three", "one\n2. two\n\n3. three", True),
            ("Task list", "  one\n  two", "one\n  two", "  - [ ] one\n  - [ ] two", "one\n  - [ ] two", True),
        ):
            with self.subTest(name, text=text):
                self.select(area, text, part)
                self.tool(box, name).click()
                self.assertEqual(area.evaluate(WRITTEN), [result, selected])
                expect(area).to_be_focused()
                if comes_off:
                    self.tool(box, name).click()
                    self.assertEqual(area.evaluate(WRITTEN), [text, part.strip()])

    def test_marks_around_the_selection_come_off_and_others_stay(self) -> None:
        _, box, area = self.issue()
        for name, text, part, result in (
            ("Bold", "a __big__ dog", "__big__", "a big dog"),
            ("Italic", "a *big* dog", "big", "a big dog"),
            ("Italic", "a **big** dog", "big", "a **_big_** dog"),
            ("Bold", "a ***big*** dog", "big", "a *big* dog"),
            ("Code", "run ``a`b`` now", "a`b", "run a`b now"),
            ("Code", "a\n```\nx\ny\n```\nb", "x\ny", "a\nx\ny\nb"),
            ("Quote", "> one\ntwo", "> one\ntwo", "> one\n> two"),
            ("Heading", "# one", "one", "### one"),
        ):
            with self.subTest(name, text=text):
                self.select(area, text, part)
                self.tool(box, name).click()
                expect(area).to_have_value(result)

    def test_each_button_acts_where_the_cursor_is(self) -> None:
        _, box, area = self.issue()
        for name, result, start, end, again in (
            ("Heading", "### ", 4, 4, ""),
            ("Bold", "****", 2, 2, ""),
            ("Italic", "__", 1, 1, ""),
            ("Quote", "> ", 2, 2, ""),
            ("Code", "``", 1, 1, ""),
            ("Link", "[text](url)", 7, 10, None),
            ("Bulleted list", "- ", 2, 2, ""),
            ("Numbered list", "1. ", 3, 3, ""),
            ("Task list", "- [ ] ", 6, 6, ""),
        ):
            with self.subTest(name):
                area.fill("")
                self.tool(box, name).click()
                self.assertEqual(area.evaluate(CURSOR), [result, start, end])
                if again is not None:
                    self.tool(box, name).click()
                    expect(area).to_have_value(again)

    def test_a_list_of_another_kind_takes_the_place_of_the_one_there(self) -> None:
        _, box, area = self.issue()
        self.select(area, "- a\n- b", "a\n- b")
        for name, result in (("Numbered list", "1. a\n2. b"), ("Task list", "- [ ] a\n- [ ] b"), ("Bulleted list", "- a\n- b")):
            self.tool(box, name).click()
            expect(area).to_have_value(result)

    def test_undo_takes_back_what_a_button_did(self) -> None:
        page, box, area = self.issue()
        for name, result in (("Bold", "one\n**two**"), ("Bulleted list", "one\n- two"), ("Code", "```\none\ntwo\n```")):
            with self.subTest(name):
                area.fill("")
                area.press_sequentially("one\ntwo")
                area.evaluate(SELECT, [0, 7] if name == "Code" else [4, 7])
                self.tool(box, name).click()
                expect(area).to_have_value(result)
                page.keyboard.press("ControlOrMeta+z")
                expect(area).to_have_value("one\ntwo")

    def test_what_a_button_writes_is_saved(self) -> None:
        page, box, area = self.issue()
        self.select(area, "Fixed", "Fixed")
        self.tool(box, "Bold").click()
        self.assert_soon_saved(page, "**Fixed**")
        page.reload()
        expect(area).to_have_value("**Fixed**")

    def test_the_shortcuts_are_those_of_github(self) -> None:
        page, box, area = self.issue()
        for key, name, result in (("b", "Bold", "**it**"), ("i", "Italic", "_it_"), ("e", "Code", "`it`"), ("k", "Link", "[it](url)")):
            with self.subTest(name):
                self.select(area, "it", "it")
                page.keyboard.press(f"ControlOrMeta+{key}")
                expect(area).to_have_value(result)
                expect(self.tool(box, name)).to_have_attribute("title", re.compile(f"{name} \\((⌘|Ctrl\\+){key.upper()}\\)"))

    def test_enter_goes_on_with_a_list_and_ends_it_on_an_empty_item(self) -> None:
        page, _, area = self.issue()
        for before, after in (
            ("- one", "- one\n- "),
            ("  * one", "  * one\n  * "),
            ("9. nine", "9. nine\n10. "),
            ("1) one", "1) one\n2) "),
            ("- [x] done", "- [x] done\n- [ ] "),
            ("- one\n- ", "- one\n"),
            ("  2. ", ""),
            ("- [ ] ", ""),
            ("plain", "plain\n"),
        ):
            with self.subTest(before):
                area.fill(before)
                area.evaluate(SELECT, [len(before), len(before)])
                page.keyboard.press("Enter")
                expect(area).to_have_value(after)
        self.select(area, "- one two", " two")
        area.evaluate(SELECT, [5, 5])
        page.keyboard.press("Enter")
        expect(area).to_have_value("- one\n-  two")
        page.keyboard.press("ControlOrMeta+z")
        expect(area).to_have_value("- one two")
        area.fill("- one")
        page.keyboard.press("Shift+Enter")
        expect(area).to_have_value("- one\n")
        area.fill("- one")
        self.assertFalse(area.evaluate("(area) => !area.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', isComposing: true, bubbles: true, cancelable: true }))"))
        expect(area).to_have_value("- one")

    def test_the_toolbar_is_one_stop_with_arrows_between_its_buttons(self) -> None:
        page, box, area = self.issue()
        expect(box.get_by_role("toolbar", name="Formatting")).to_be_visible()
        self.assertEqual([button.get_attribute("aria-label") for button in box.get_by_role("toolbar").get_by_role("button").all()], [*TOOLS, "Add images or videos"])
        area.fill("x")
        page.keyboard.press("Shift+Tab")
        expect(self.tool(box, "Heading")).to_be_focused()
        page.keyboard.press("ArrowRight")
        expect(self.tool(box, "Bold")).to_be_focused()
        page.keyboard.press("End")
        expect(self.tool(box, "Add images or videos")).to_be_focused()
        page.keyboard.press("ArrowRight")
        expect(self.tool(box, "Heading")).to_be_focused()
        page.keyboard.press("ArrowLeft")
        page.keyboard.press("Tab")
        expect(area).to_be_focused()
        page.keyboard.press("Shift+Tab")
        expect(self.tool(box, "Add images or videos")).to_be_focused()
        page.keyboard.press("ArrowLeft")
        expect(self.tool(box, "Task list")).to_be_focused()
        page.keyboard.press("Enter")
        expect(area).to_have_value("- [ ] x")
        expect(area).to_be_focused()
        page.keyboard.press("Shift+Tab")
        page.keyboard.press("Shift+Tab")
        expect(self.tab(box, "Write")).to_be_focused()

    def test_a_box_that_is_locked_takes_nothing(self) -> None:
        page, box, area = self.issue()
        held: list[Route] = []
        page.route("**/issue/acme/app/7/comment", held.append)
        area.fill("Nice")
        page.locator("#answer").get_by_role("button", name="Comment", exact=True).click()
        for name in TOOLS:
            expect(self.tool(box, name)).to_be_disabled()
        while not held:
            page.wait_for_timeout(20)
        held[0].abort()
        expect(self.tool(box, "Bold")).to_be_enabled()

    def test_an_edit_has_the_toolbar_on_its_text_and_saves_what_it_writes(self) -> None:
        page, _, _ = self.issue()
        page.get_by_role("button", name="Edit the title and description").click()
        form = page.locator('.edit-form[data-of="issue"]')
        expect(form.get_by_role("toolbar")).to_have_count(1)
        area = form.locator("textarea")
        self.select(area, "What is wrong", "wrong")
        page.keyboard.press("ControlOrMeta+b")
        expect(form.locator(".saved")).to_have_text(SAVED)
        page.get_by_role("button", name="Assign to me").click()  # The thread is replaced around the open edit.
        expect(page.get_by_role("button", name="Unassign me")).to_be_enabled()
        expect(form.get_by_role("toolbar")).to_have_count(1)
        form.get_by_role("button", name="Save", exact=True).click()
        expect(form).to_be_hidden()
        self.assertEqual(self.github.sent[-1], {"path": "repos/acme/app/issues/7", "body": "What is **wrong**"})

    def preview(self, box: Locator) -> Locator:
        self.tab(box, "Preview").click()
        return box.get_by_role("tabpanel", name="Preview")

    def test_the_preview_shows_what_github_renders_and_going_back_keeps_your_place(self) -> None:
        page, box, area = self.issue()
        self.select(area, "See <b> #1 now", "#1")
        pane = self.preview(box)
        expect(pane.locator(".markdown")).to_have_text("See <b> #1 now")
        expect(area).to_be_hidden()
        expect(self.tab(box, "Preview")).to_have_attribute("aria-selected", "true")
        self.assertEqual(self.github.rendered, [{"mode": "gfm", "context": "acme/app", "text": "See <b> #1 now"}])
        self.tab(box, "Write").click()
        expect(area).to_be_focused()
        expect(pane).to_have_count(0)
        self.assertEqual(area.evaluate(WRITTEN), ["See <b> #1 now", "#1"])
        self.assertEqual(self.github.sent, [])

    def test_a_long_text_stays_scrolled_where_you_were(self) -> None:
        _, box, area = self.issue()
        area.fill("line\n" * 60)
        area.evaluate("(area) => { area.setSelectionRange(12, 12); area.scrollTop = 200 }")
        self.preview(box)
        self.tab(box, "Write").click()
        self.assertEqual(area.evaluate("(area) => [area.scrollTop, area.selectionStart]"), [200, 12])

    def test_an_empty_box_has_nothing_to_preview(self) -> None:
        _, box, area = self.issue()
        area.fill(" \n ")
        expect(self.preview(box)).to_have_text("Nothing to preview.")
        self.assertEqual(self.github.rendered, [])

    def test_a_preview_that_is_refused_says_why_and_keeps_the_text(self) -> None:
        _, box, area = self.issue()
        self.github.unrendered = "The text is too large"
        area.fill("Long")
        expect(self.preview(box)).to_have_text("GitHub refused it: The text is too large")
        self.tab(box, "Write").click()
        expect(area).to_have_value("Long")

    def test_a_preview_without_gh_tracker_says_so(self) -> None:
        _, box, area = self.issue()
        area.fill("Hello")
        self.stop()
        expect(self.preview(box)).to_have_text(SILENT)

    def test_only_the_answer_about_what_was_asked_last_shows(self) -> None:
        page, box, area = self.issue()
        held: list[Route] = []
        page.route("**/preview", held.append)
        area.fill("Before")
        expect(self.preview(box)).to_have_text("Rendering…")
        self.tab(box, "Write").click()
        area.fill("After")
        pane = self.preview(box)
        while len(held) < 2:
            page.wait_for_timeout(20)
        held[1].continue_()
        expect(pane).to_have_text("After")
        held[0].continue_()
        page.wait_for_timeout(300)
        expect(pane).to_have_text("After")

    def test_commenting_from_the_preview_sends_and_goes_back_to_write(self) -> None:
        page, box, area = self.issue()
        area.fill("On it")
        expect(self.preview(box)).to_contain_text("On it")
        page.keyboard.press("ControlOrMeta+Enter")
        expect(page.locator(".conversation .markdown")).to_have_count(2)
        self.assertEqual([sent["body"] for sent in self.github.sent], ["On it"])

    def test_an_edit_is_previewed_and_saved_from_there(self) -> None:
        page, _, _ = self.issue()
        page.get_by_role("button", name="Edit your comment of 2026-12-20 12:40").click()
        form = page.locator('.edit-form[data-of="700"]')
        area = form.locator("textarea")
        area.fill("Mine, fixed")
        expect(self.preview(self.box(area))).to_have_text("Mine, fixed")
        page.keyboard.press("ControlOrMeta+Enter")
        expect(form).to_be_hidden()
        self.assertEqual(self.github.sent, [{"path": "repos/acme/app/issues/comments/700", "body": "Mine, fixed"}])

    def test_a_cancelled_edit_opens_on_write_again(self) -> None:
        page, _, _ = self.issue()
        page.get_by_role("button", name="Edit your comment of 2026-12-20 12:40").click()
        form = page.locator('.edit-form[data-of="700"]')
        area = form.locator("textarea")
        expect(self.preview(self.box(area))).to_have_text("Mine")
        form.get_by_role("button", name="Cancel").click()
        expect(form.locator("[role=tabpanel]")).to_have_count(0)
        page.get_by_role("button", name="Edit your comment of 2026-12-20 12:40").click()
        expect(area).to_be_focused()


class NewIssueWritingTests(Writing):
    def setUp(self) -> None:
        super().setUp()
        self.add_issue(1, title="Old")
        self.add_issue(1, repo="acme/lib", title="Older")
        self.refresh()

    def test_the_description_is_previewed_for_the_repository_picked(self) -> None:
        page = self.open("/new-issue")
        area = page.get_by_label("Description", exact=True)
        box = self.box(area)
        expect(page.get_by_role("toolbar")).to_have_count(1)  # The title has none.
        area.fill("See #1")
        self.tab(box, "Preview").click()
        expect(box.get_by_role("tabpanel")).to_have_text("See #1")
        page.locator("#new-issue [name=repository]").select_option("acme/lib")
        expect(box.get_by_role("tabpanel")).to_have_text("See #1")
        deadline = time.monotonic() + 10
        while len(self.github.rendered) < 2 and time.monotonic() < deadline:
            page.wait_for_timeout(20)
        self.assertEqual(self.github.rendered, [{"mode": "gfm", "text": "See #1"}, {"mode": "gfm", "context": "acme/lib", "text": "See #1"}])
        self.tab(box, "Write").click()
        page.locator("#new-issue [name=title]").fill("It breaks")
        area.evaluate(SELECT, [0, 3])
        self.tool(box, "Bold").click()
        while "**See** #1" not in ((draft := self.app.drafts.new_issue()) and draft.body or "") and time.monotonic() < deadline:
            page.wait_for_timeout(20)
        assert draft is not None
        self.assertIn("**See** #1", draft.body)


class ReviewWritingTests(Writing, ReviewUiCase):
    """The toolbar of the boxes of a review."""

    def comment(self) -> tuple[Page, Locator, Locator]:
        """On line 11: the page, the comment's box and what is written in it."""
        page = self.review()
        self.number(page, 11).click()
        page.keyboard.press("c")
        area = page.locator(".draft textarea")
        expect(area).to_be_focused()
        return page, self.box(area), area

    def test_a_comment_on_a_line_shows_its_toolbar_while_you_write_without_moving(self) -> None:
        page, box, area = self.comment()
        bar = box.locator(".writing-bar")
        expect(bar).to_have_css("opacity", "1")
        place = area.bounding_box()
        area.blur()
        expect(bar).to_have_css("opacity", "0")
        self.assertEqual(area.bounding_box(), place)

    def test_a_comment_on_a_line_takes_the_buttons_and_the_preview(self) -> None:
        page, box, area = self.comment()
        area.fill("x = 1\ny = 2")
        area.evaluate(SELECT, [0, 11])
        self.tool(box, "Code").click()
        expect(area).to_have_value("```\nx = 1\ny = 2\n```")
        deadline = time.monotonic() + 10
        while [comment["body"] for comment in self.drafts()["comments"]] != ["```\nx = 1\ny = 2\n```"] and time.monotonic() < deadline:
            page.wait_for_timeout(20)
        self.assertEqual([comment["body"] for comment in self.drafts()["comments"]], ["```\nx = 1\ny = 2\n```"])
        self.tab(box, "Preview").click()
        pane = box.get_by_role("tabpanel")
        expect(pane.locator(".markdown")).to_contain_text("x = 1")
        area.blur()
        expect(box.locator(".writing-bar")).to_have_css("opacity", "1")  # To go back.
        self.assertEqual(self.github.rendered[-1]["context"], "acme/app")
        self.tab(box, "Write").click()
        expect(area).to_be_focused()

    def test_code_in_a_preview_shows_like_elsewhere(self) -> None:
        """A comment on a line hides the code it is on, not the code you write."""
        page, box, area = self.comment()
        page.route("**/preview", lambda route: route.fulfill(json={"html": '<div class="markdown"><p>Text</p><pre>code</pre></div>'}))
        area.fill("x")
        self.tab(box, "Preview").click()
        expect(box.get_by_role("tabpanel").locator("pre")).to_be_visible()
        self.assertEqual(box.get_by_role("tabpanel").locator("p").evaluate("(p) => getComputedStyle(p).display"), "block")

    def test_keys_on_a_toolbar_and_a_preview_do_nothing_to_the_page(self) -> None:
        page, box, area = self.comment()
        area.fill("x")
        page.keyboard.press("Shift+Tab")
        expect(self.tool(box, "Heading")).to_be_focused()
        page.keyboard.press("?")
        page.keyboard.press("a")
        expect(page.locator("#keys")).to_be_hidden()
        expect(page.locator("#finishing")).to_be_hidden()
        self.tab(box, "Preview").click()  # It hides the button that has the focus.
        expect(box.get_by_role("tabpanel")).to_be_focused()
        page.keyboard.press("?")
        expect(page.locator("#keys")).to_be_hidden()

    def test_a_reply_is_sent_from_its_preview_and_the_box_goes_back_to_write(self) -> None:
        page = self.review()
        thread, area = self.reply(page, "Because")
        box = self.box(area)
        area.evaluate(SELECT, [0, 7])
        self.tool(box, "Italic").click()
        expect(area).to_have_value("_Because_")
        self.tab(box, "Preview").click()
        expect(box.get_by_role("tabpanel")).to_contain_text("_Because_")
        page.keyboard.press("ControlOrMeta+Enter")
        expect(thread.locator("form")).to_be_hidden()
        expect(thread.locator("[role=tabpanel]")).to_have_count(0)
        self.assertEqual([sent["body"] for sent in self.github.sent], ["_Because_"])
        thread.locator(".reply").click()
        expect(area).to_be_focused()

    def test_the_general_comment_and_the_summary_have_the_toolbar(self) -> None:
        page = self.review()
        general = self.box(page.locator("#general textarea"))
        expect(general.get_by_role("toolbar")).to_be_visible()
        self.finish(page, "")
        summary = page.locator("#finishing [name=summary]")
        box = self.box(summary)
        summary.fill("Good")
        summary.evaluate(SELECT, [0, 4])
        self.tool(box, "Bold").click()
        expect(page.locator("#finishing .saved")).to_have_text(SAVED)
        self.assertEqual(self.texts(), {"summary": "**Good**"})
        self.tab(box, "Preview").click()
        expect(box.get_by_role("tabpanel")).to_contain_text("**Good**")
        page.keyboard.press("ControlOrMeta+Enter")
        expect(page.locator("#finishing .sent")).to_contain_text("Your review was sent.")
        self.assertEqual([sent["body"] for sent in self.github.sent], ["**Good**"])

    def test_the_list_of_keys_has_those_of_the_boxes(self) -> None:
        page = self.review()
        page.keyboard.press("?")
        expect(page.locator("#keys dt", has_text="⌘B")).to_be_visible()


def know(github: GitHub) -> None:
    """What `#` and `@` suggest in acme/app."""
    github.repositories.setdefault("acme/app", "ADMIN")
    github.mentionable["acme/app"] = [person("alice", "Alice Example"), person("bob"), person("zed", "Bobby Friend"), person("carol", "Carol Sample"), person("erin", "Erin Away")]
    github.active_issues["acme/app"] = [opened(person("alice", "Alice Example"), 1, [said(person("bob"), 2), said(person("zed", "Bobby Friend"), 3), said(person("carol", "Carol Sample"), 4)])]
    github.conversations[("acme/app", 7)] = [person("carol", "Carol Sample")]
    github.references["acme/app"] = [
        issue_reference(1, "Crash when saving", updated="2026-12-05T00:00:00Z"),
        pull_reference(2, "Save in the background", updated="2026-12-09T00:00:00Z"),
        issue_reference(10, "Dark mode", "CLOSED", "COMPLETED", updated="2026-11-01T00:00:00Z"),
        pull_reference(100, "Rounded corners", "MERGED", updated="2026-12-20T00:00:00Z"),
    ]


ACTIVE = ("InIssues", "InPulls", "InCommits", "InConversation")  # What the people active lately are read with, all at once.


def many(github: GitHub) -> None:
    """More than the lists that are read hold, with one of each that only asking GitHub finds."""
    github.references["acme/app"] = [
        *(issue_reference(number, f"Issue number {number}", updated="2026-12-01T00:00:00Z") for number in range(1, 121)),
        issue_reference(900, "Ancient wording", updated="2020-01-01T00:00:00Z"),
        issue_reference(901, "Relic of old", updated="2020-01-01T00:00:00Z"),
    ]


class Completing(Writing):
    """What the tests of the suggestions share."""

    def setUp(self) -> None:
        super().setUp()
        know(self.github)
        self.errors: list[str] = []
        self.addCleanup(lambda: self.assertEqual(self.errors, []))

    def popup(self, page: Page) -> Locator:
        return page.locator(".completions:popover-open")

    def options(self, page: Page) -> Locator:
        return page.get_by_role("option")

    def expect_numbers(self, page: Page, *numbers: int) -> None:
        expect(page.locator(".suggested-number")).to_have_text([f"#{number}" for number in numbers])

    def expect_logins(self, page: Page, *logins: str) -> None:
        expect(page.locator(".suggested-login")).to_have_text([f"@{login}" for login in logins])

    def asked(self) -> list[str]:
        return [asked["operationName"] for asked in self.github.completion_asks]


class CompletionTests(Completing):
    """In the comment on an issue."""

    def setUp(self) -> None:
        super().setUp()
        self.add_issue(7, "ready-for-human", title="Fix it")
        self.add_issue_page(7, title="Fix it", labels={"nodes": [{"name": "ready-for-human", "color": "0e8a16"}]})
        self.refresh()

    def issue(self) -> tuple[Page, Locator]:
        page = self.open("about:blank")
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.goto("/issue/acme/app/7")
        area = page.locator("#answer textarea")
        area.click()
        return page, area

    def test_without_a_connection_it_suggests_what_is_saved_narrowed_as_you_type(self) -> None:
        self.add_issue(8, title="Dark mode", author=user("carol"), updatedAt="2026-12-09T00:00:00Z")
        self.refresh()
        page, area = self.issue()
        self.github.down = NO_CONNECTION
        area.fill("See #")
        self.expect_numbers(page, 8, 7)
        area.fill("See #fix")
        self.expect_numbers(page, 7)
        area.fill("See #nothing")
        expect(self.popup(page)).to_be_hidden()
        area.fill("Ask @")
        self.expect_logins(page, "bob", "carol")  # Those of this conversation first.
        area.fill("Ask @car")
        self.expect_logins(page, "carol")

    def test_losing_the_connection_meanwhile_narrows_what_is_saved_too(self) -> None:
        self.add_issue(8, title="Dark mode", author=user("dan"))
        self.refresh()
        page, area = self.issue()
        area.fill("Ask @")
        self.expect_logins(page, "carol", "alice", "bob", "zed")
        self.github.down = NO_CONNECTION
        area.fill("Ask @da")
        self.expect_logins(page, "dan")

    def test_an_issue_or_a_pull_request_is_picked_with_enter_tab_and_the_mouse(self) -> None:
        page, area = self.issue()
        for how in ("Enter", "Tab", "mouse"):
            with self.subTest(how):
                area.fill("See #sa")
                self.expect_numbers(page, 2, 1)
                expect(self.options(page).first).to_have_attribute("aria-selected", "true")
                expect(self.options(page).first.get_by_role("img", name="Open pull request")).to_be_visible()
                if how == "mouse":
                    self.options(page).nth(1).click()
                else:
                    page.keyboard.press("ArrowDown")
                    expect(self.options(page).nth(1)).to_have_attribute("aria-selected", "true")
                    expect(area).to_have_attribute("aria-activedescendant", self.options(page).nth(1).get_attribute("id") or "")
                    page.keyboard.press(how)
                expect(area).to_have_value("See #1 ")
                expect(area).to_be_focused()
                expect(self.popup(page)).to_be_hidden()
                expect(area).not_to_have_attribute("aria-controls", re.compile(""))

    def test_a_person_is_picked_with_enter_tab_and_the_mouse(self) -> None:
        page, area = self.issue()
        for how in ("Enter", "Tab", "mouse"):
            with self.subTest(how):
                area.fill("cc @")
                self.expect_logins(page, "carol", "alice", "bob", "zed")  # The conversation's first.
                expect(self.options(page).first).to_contain_text("Carol Sample")
                if how == "mouse":
                    self.options(page).nth(2).click()
                else:
                    page.keyboard.press("ArrowUp")  # Around to the last.
                    page.keyboard.press("ArrowUp")
                    page.keyboard.press(how)
                expect(area).to_have_value("cc @bob ")
                expect(area).to_be_focused()

    def test_typing_narrows_by_number_words_login_and_name(self) -> None:
        page, area = self.issue()
        area.press_sequentially("#")
        self.expect_numbers(page, 100, 2, 1, 10)
        area.press_sequentially("1")
        self.expect_numbers(page, 1, 100, 10)  # The one of that number first.
        area.fill("#saving CRA")
        self.expect_numbers(page, 1)
        area.fill("#background save")
        self.expect_numbers(page, 2)
        for typed, logins in (("@AL", ["alice"]), ("@bo", ["bob", "zed"]), ("@sam", ["carol"]), ("@ar", ["carol"]), ("@lice", ["alice"])):
            with self.subTest(typed):
                area.fill(typed)
                self.expect_logins(page, *logins)
        self.assertEqual(self.asked()[0], "Recent")
        self.assertCountEqual(self.asked()[1:], ACTIVE)  # Once each: these are all of them.
        area.fill("@nobody")
        expect(self.popup(page)).to_contain_text("Looking…")
        expect(self.popup(page)).to_be_hidden()

    def test_someone_not_active_lately_is_only_found_when_nobody_else_matches(self) -> None:
        self.github.mentionable["acme/app"].append(person("alicia"))
        page, area = self.issue()
        area.fill("@ali")
        self.expect_logins(page, "alice")
        page.wait_for_timeout(400)
        self.assertNotIn("Mentionable", self.asked())
        area.press_sequentially("ci")
        self.expect_logins(page, "alicia")
        area.fill("@away")
        self.expect_logins(page, "erin")
        page.keyboard.press("Enter")
        expect(area).to_have_value("@erin ")

    def test_nobody_is_suggested_before_a_letter_where_nobody_was_active(self) -> None:
        self.github.active_issues.clear()
        self.github.conversations.clear()
        page, area = self.issue()
        area.fill("@")
        expect(self.popup(page)).to_contain_text("Looking…")
        expect(self.popup(page)).to_be_hidden()
        area.press_sequentially("b")
        self.expect_logins(page, "bob", "zed")

    def test_the_one_with_the_number_typed_comes_first_however_old(self) -> None:
        self.github.references["acme/app"] = [*(issue_reference(number, f"Issue number {number}") for number in range(120, 240)), issue_reference(12, "Ancient", updated="2020-01-01T00:00:00Z")]
        page, area = self.issue()
        area.fill("#12")
        expect(self.popup(page)).to_contain_text("Looking…")
        page.keyboard.press("Enter")  # Picks no other that starts with it.
        expect(area).to_have_value("#12\n")
        area.fill("#12")
        self.expect_numbers(page, 12, 120, 121, 122, 123, 124, 125, 126)
        page.keyboard.press("Enter")
        expect(area).to_have_value("#12 ")

    def test_what_the_list_lacks_is_asked_of_github_once(self) -> None:
        many(self.github)
        page, area = self.issue()
        area.fill("#issue")
        expect(self.options(page)).to_have_count(8)
        page.wait_for_timeout(400)
        self.assertEqual(self.asked(), ["Recent"])  # Eight are enough.
        area.fill("#ancient")
        self.expect_numbers(page, 900)
        area.press_sequentially(" ")
        self.expect_numbers(page, 900)
        page.keyboard.press("Backspace")
        self.expect_numbers(page, 900)
        page.wait_for_timeout(400)
        self.assertEqual(self.asked(), ["Recent", "Titled"])
        area.fill("#901")
        self.expect_numbers(page, 901)
        area.fill("@erin")
        self.expect_logins(page, "erin")
        area.press_sequentially(" ")
        page.keyboard.press("Backspace")
        page.keyboard.press("Backspace")
        self.expect_logins(page, "erin")
        self.assertEqual(self.asked()[:3], ["Recent", "Titled", "Numbered"])
        self.assertCountEqual(self.asked()[3:7], ACTIVE)
        self.assertEqual(self.asked()[7:], ["Mentionable", "Mentionable"])  # Of `erin`, then of `eri`.

    def test_what_github_finds_comes_after_what_the_list_has(self) -> None:
        many(self.github)
        self.github.references["acme/app"].append(issue_reference(902, "Wording of the new", updated="2026-12-30T00:00:00Z"))
        page, area = self.issue()
        area.fill("#wording")
        self.expect_numbers(page, 902, 900)

    def test_github_is_asked_after_a_pause_in_typing(self) -> None:
        many(self.github)
        page, area = self.issue()
        area.fill("#")
        expect(self.options(page)).to_have_count(8)
        area.press_sequentially("ancient")
        self.expect_numbers(page, 900)
        self.assertEqual([asked.get("q") for asked in self.github.completion_asks], [None, "repo:acme/app in:title ancient"])

    def test_what_was_found_for_earlier_text_is_not_shown(self) -> None:
        many(self.github)
        release = threading.Event()
        self.addCleanup(release.set)
        self.github.on_completions = lambda asked: asked.get("q", "").endswith("ancient") and release.wait(20)
        page, area = self.issue()
        area.fill("#ancient")
        expect(self.popup(page)).to_have_text("Looking…")
        deadline = time.monotonic() + 10
        while len(self.github.completion_asks) < 2 and time.monotonic() < deadline:
            page.wait_for_timeout(20)
        area.fill("#relic")
        self.expect_numbers(page, 901)
        with page.expect_response(lambda response: "q=ancient" in response.url) as late:
            release.set()
        late.value.finished()
        page.wait_for_timeout(100)
        self.expect_numbers(page, 901)

    def test_while_it_looks_the_keys_do_what_they_always_do(self) -> None:
        release = threading.Event()
        self.addCleanup(release.set)
        self.github.on_completions = lambda asked: release.wait(20)
        page, area = self.issue()
        area.fill("- #sa")
        expect(self.popup(page)).to_have_text("Looking…")
        page.keyboard.press("Enter")
        expect(area).to_have_value("- #sa\n- ")
        release.set()

    def test_it_says_why_when_github_cannot_be_asked_and_never_blocks_writing(self) -> None:
        self.github.failing_completions = "Bad Gateway (HTTP 502)"
        page, area = self.issue()
        area.fill("- #sa")
        expect(self.popup(page)).to_contain_text("GitHub couldn’t be asked.")
        expect(self.popup(page)).to_contain_text("Bad Gateway")
        area.press_sequentially("ve")
        expect(self.popup(page)).to_contain_text("GitHub couldn’t be asked.")
        self.assertEqual(self.asked(), ["Recent"])  # Not again at every key.
        page.keyboard.press("Enter")
        expect(area).to_have_value("- #save\n- ")
        self.github.failing_completions = None
        area.press_sequentially("#sav")
        self.expect_numbers(page, 2, 1)

    def test_it_does_not_open_in_code_in_words_in_headings_or_in_addresses(self) -> None:
        page, area = self.issue()
        for text in (
            "word#1", "a@b", "a@b.c", "owner/repo#1", "https://x.dev/page#s", "https://x.dev/_#s", "www.x.dev/(@a", "# ", "## ", "##s", "# Sa",
            "#1 ", "#1 then", "#1.", "(#1)", "**#1**", "_#1_", "#1, #2:", "#sa  ", "#a b c d e f", "`@al", "a `b` `#sa", "``a ` @al", "```\n@al", "```py @al", "~~~\n#sa", "> ```\n> @al", "- ```\n  @al",
            "1. ~~~\n   @al", "````\n```\n@al", "```\n~~~\n@al", "``` \n``` not a closing\n@al",
        ):
            with self.subTest(text):
                area.fill("")
                area.fill(text)
                expect(self.popup(page)).to_be_hidden()
        for text in (
            "@al", "(@al", "[#sa", "{#sa", '"@al', "'@al", "**@al", "_#sa", "~~@al", "> @al", "see:@al", "a,#sa", "a;@al", "```\ncode\n```\n@al",
            "`code` @al", "\\` @al", "```a``` @al", "> ```\n> x\n\n@al", "#sa ", "line\n#sa", "https://x.dev/a (#sa",
        ):
            with self.subTest(text):
                area.fill("")
                area.fill(text)
                expect(self.popup(page)).to_be_visible()

    def test_escape_closes_it_for_that_word(self) -> None:
        page, area = self.issue()
        area.press_sequentially("@al")
        self.expect_logins(page, "alice")
        page.keyboard.press("Escape")
        expect(self.popup(page)).to_be_hidden()
        expect(area).to_be_focused()
        area.press_sequentially("i")
        expect(area).to_have_value("@ali")
        expect(self.popup(page)).to_be_hidden()
        page.keyboard.press("ArrowLeft")
        expect(self.popup(page)).to_be_hidden()
        page.keyboard.press("ArrowRight")
        area.press_sequentially(" @")
        expect(self.popup(page)).to_be_visible()
        page.keyboard.press("Escape")
        page.keyboard.press("Backspace")
        area.press_sequentially("@")  # Another one, where the closed one was.
        expect(self.popup(page)).to_be_visible()

    def test_enter_in_a_list_picks_and_continues_the_list_when_nothing_is_shown(self) -> None:
        page, area = self.issue()
        area.fill("- one @al")
        self.expect_logins(page, "alice")
        page.keyboard.press("Enter")
        expect(area).to_have_value("- one @alice ")
        page.keyboard.press("Enter")
        expect(area).to_have_value("- one @alice \n- ")
        area.press_sequentially("@nobody")
        expect(self.popup(page)).to_be_hidden()
        page.keyboard.press("Enter")
        expect(area).to_have_value("- one @alice \n- @nobody\n- ")

    def test_no_second_space_and_undo_takes_a_pick_back(self) -> None:
        page, area = self.issue()
        area.press_sequentially("See  now")
        area.evaluate(SELECT, [4, 4])
        area.press_sequentially("@al")
        self.expect_logins(page, "alice")
        page.keyboard.press("Enter")
        expect(area).to_have_value("See @alice now")
        self.assertEqual(area.evaluate(CURSOR), ["See @alice now", 11, 11])
        page.keyboard.press("ControlOrMeta+z")
        expect(area).to_have_value("See @al now")

    def test_what_is_picked_is_saved(self) -> None:
        page, area = self.issue()
        area.press_sequentially("See #back")
        self.expect_numbers(page, 2)
        page.keyboard.press("Enter")
        expect(page.locator("#answer .saved")).to_have_text(SAVED)
        deadline = time.monotonic() + 10
        while "See #2" not in self.app.drafts.of("acme/app", 7).texts.get("comment", "") and time.monotonic() < deadline:
            page.wait_for_timeout(20)
        self.assertIn("See #2", self.app.drafts.of("acme/app", 7).texts.get("comment", ""))

    def test_it_closes_when_the_caret_leaves_the_word_the_box_the_focus_or_for_a_preview(self) -> None:
        page, area = self.issue()
        area.press_sequentially("x @al")
        self.expect_logins(page, "alice")
        page.keyboard.press("ArrowLeft")
        self.expect_logins(page, "alice", "carol")  # Of what is before the caret.
        page.keyboard.press("Home")
        expect(self.popup(page)).to_be_hidden()
        page.keyboard.press("End")
        expect(self.popup(page)).to_be_hidden()  # Moving there doesn't open it.
        area.press_sequentially("i")
        expect(self.popup(page)).to_be_visible()
        page.keyboard.press("Shift+ArrowLeft")
        expect(self.popup(page)).to_be_hidden()
        area.fill("@al")
        area.blur()
        expect(self.popup(page)).to_be_hidden()
        area.fill("@ali")
        self.tab(self.box(area), "Preview").click()
        expect(self.popup(page)).to_be_hidden()

    def test_with_shift_or_the_sending_keys_it_lets_the_box_do_its_part(self) -> None:
        page, area = self.issue()
        area.press_sequentially("@al")
        page.keyboard.press("Shift+Enter")
        expect(area).to_have_value("@al\n")
        area.fill("@al")
        self.expect_logins(page, "alice")
        page.keyboard.press("ControlOrMeta+Enter")
        expect(page.locator("#thread")).to_contain_text("@al")
        self.assertEqual([sent["body"] for sent in self.github.sent], ["@al"])

    def test_it_stays_in_a_narrow_window_by_its_sign(self) -> None:
        page, area = self.issue()
        page.set_viewport_size({"width": 360, "height": 640})
        area.fill("A line long enough to reach the right side of a narrow box where you write @al")
        popup = self.popup(page)
        expect(popup).to_be_visible()
        place = popup.bounding_box()
        assert place
        self.assertTrue(place["x"] >= 0 and place["x"] + place["width"] <= 360, place)
        area.fill("@al")
        box, place = area.bounding_box(), popup.bounding_box()
        assert box and place
        self.assertAlmostEqual(place["x"], box["x"] + 11, delta=3)  # The sign, inside the border and the padding.
        self.assertTrue(box["y"] < place["y"] < box["y"] + 50, (box, place))
        page.evaluate("window.scrollBy(0, 40)")
        expect(popup).to_be_visible()
        page.wait_for_timeout(100)
        moved, field = popup.bounding_box(), area.bounding_box()
        assert moved and field
        self.assertAlmostEqual(moved["y"] - field["y"], place["y"] - box["y"], delta=2)

    def test_it_goes_above_the_line_without_room_under_it(self) -> None:
        page, area = self.issue()
        area.scroll_into_view_if_needed()
        box = area.bounding_box()
        assert box
        page.set_viewport_size({"width": 900, "height": int(box["y"] + 40)})
        area.fill("@")
        popup = self.popup(page)
        expect(popup).to_be_visible()
        place, field = popup.bounding_box(), area.bounding_box()
        assert place and field
        self.assertLess(place["y"] + place["height"], field["y"] + 12)


class CompletionNewIssueTests(Completing):
    def setUp(self) -> None:
        super().setUp()
        self.add_issue(1, title="Old")
        self.add_issue(1, repo="acme/lib", title="Older")
        self.github.references["acme/lib"] = [issue_reference(5, "Of the library")]
        self.refresh()

    def test_the_description_suggests_for_the_repository_picked_once_there_is_one(self) -> None:
        page = self.open("/new-issue")
        area = page.get_by_label("Description", exact=True)
        area.fill("See #")
        page.wait_for_timeout(200)
        expect(self.popup(page)).to_be_hidden()
        self.assertEqual(self.asked(), [])
        page.locator("#new-issue [name=repository]").select_option("acme/lib")
        area.fill("About #")
        self.expect_numbers(page, 5)
        page.locator("#new-issue [name=repository]").select_option("acme/app")
        area.fill("Then @")
        self.expect_logins(page, "alice", "bob", "zed", "carol")  # No conversation yet.
        page.keyboard.press("Enter")
        expect(area).to_have_value("Then @alice ")
        page.locator("#new-issue [name=title]").fill("@al")
        expect(self.popup(page)).to_be_hidden()


class CompletionReviewTests(Completing, ReviewUiCase):
    def test_a_comment_on_a_line_suggests_and_escape_keeps_it(self) -> None:
        page = self.review()
        self.number(page, 11).click()
        page.keyboard.press("c")
        area = page.locator(".draft textarea")
        area.press_sequentially("@")
        self.expect_logins(page, "carol", "alice", "bob", "zed")
        page.keyboard.press("Escape")
        expect(self.popup(page)).to_be_hidden()
        expect(area).to_be_focused()
        expect(area).to_have_value("@")
        area.press_sequentially("al")
        page.keyboard.press("Backspace")
        page.keyboard.press("Backspace")
        page.keyboard.press("Backspace")
        area.press_sequentially("see #back")
        self.expect_numbers(page, 2)
        page.keyboard.press("Tab")
        expect(area).to_have_value("see #2 ")
        expect(area).to_be_focused()

    def test_the_summary_in_its_dialog_suggests_and_escape_leaves_the_dialog_open(self) -> None:
        page = self.review()
        self.finish(page, "")
        summary = page.locator("#finishing [name=summary]")
        summary.press_sequentially("#sa")
        self.expect_numbers(page, 2, 1)
        page.keyboard.press("Escape")
        expect(self.popup(page)).to_be_hidden()
        expect(page.locator("#finishing")).to_be_visible()
        expect(summary).to_be_focused()
        summary.fill("")
        summary.press_sequentially("#sa")
        self.options(page).nth(1).click()
        expect(summary).to_have_value("#1 ")
        expect(summary).to_be_focused()
        expect(page.locator("#finishing")).to_be_visible()
        page.keyboard.press("Escape")
        expect(page.locator("#finishing")).to_be_hidden()

    def test_the_general_comment_and_a_reply_suggest(self) -> None:
        page = self.review()
        general = page.locator("#general textarea")
        general.press_sequentially("@al")
        self.expect_logins(page, "alice")
        page.keyboard.press("Enter")
        expect(general).to_have_value("@alice ")
        page.locator(".thread .reply").click()
        area = page.locator(".thread textarea")
        area.press_sequentially("@al")
        self.expect_logins(page, "alice")
        page.keyboard.press("Enter")
        expect(area).to_have_value("@alice ")
        expect(page.locator(".thread .saved")).to_have_text(SAVED)


# A file as a test gives it to a page: its name, its type and what it holds.
type Sample = tuple[str, str, str]
SHOT: Sample = ("shot.png", "image/png", "picture")
ASSET = "https://github.com/user-attachments/assets/"
STILL = "A file is still being uploaded. Wait until it’s done."
TAKEN = "GitHub takes png, jpg, jpeg, gif, webp and svg up to 10 MB, and mp4, mov and webm up to 100 MB."
_DATA = """const data = new DataTransfer();
for (const [name, type, content] of files) data.items.add(new File([content], name, { type }));
"""
PASTE = f"""(area, [files, text]) => {{ {_DATA}
  if (text) data.setData("text/plain", text);
  return !area.dispatchEvent(new ClipboardEvent("paste", {{ clipboardData: data, bubbles: true, cancelable: true }}));
}}"""
DRAG = f"""(target, [files, events]) => {{ {_DATA}
  return events.map((type) => !target.dispatchEvent(new DragEvent(type, {{ dataTransfer: data, bubbles: true, cancelable: true }})));
}}"""
LEAVING_ASKS = "() => !dispatchEvent(new Event('beforeunload', { cancelable: true }))"


class FileCase(Writing):
    """What the tests of the files added to a box share."""

    def paste(self, area: Locator, *files: Sample, text: str = "") -> bool:
        """Returns whether the page took it, instead of the box."""
        return bool(area.evaluate(PASTE, [files, text]))

    def drop(self, area: Locator, *files: Sample) -> None:
        area.evaluate(DRAG, [files, ["dragenter", "dragover", "drop"]])

    def pick(self, page: Page, box: Locator, file: Sample | Path) -> None:
        with page.expect_file_chooser() as chooser:
            self.tool(box, "Add images or videos").click()
        chooser.value.set_files(file if isinstance(file, Path) else {"name": file[0], "mimeType": file[1], "buffer": file[2].encode()})

    def status(self, box: Locator) -> Locator:
        return box.locator(".attaching")

    def hold(self) -> Callable[[], None]:
        """Keeps GitHub from answering about the files sent from now on, until what is returned is called."""
        release = threading.Event()
        self.github.on_upload = lambda name: release.wait(30)
        self.addCleanup(release.set)
        return release.set

    def names(self) -> list[str]:
        return [sent["name"] for sent in self.github.uploaded]

    def wait_for(self, page: Page, check: Callable[[], bool]) -> None:
        deadline = time.monotonic() + 10
        while not check() and time.monotonic() < deadline:
            page.wait_for_timeout(20)
        self.assertTrue(check())


class IssueFileTests(FileCase):
    """Files added to the comment on an issue, and to the edits there."""

    def setUp(self) -> None:
        super().setUp()
        self.add_issue(7, "ready-for-human", title="Fix it")
        self.add_issue_page(7, title="Fix it", viewerCanUpdate=True, viewerCanClose=True)
        self.github.comment_on_issue("acme/app", 7, ME, "Mine")
        self.refresh()
        self.errors: list[str] = []
        self.addCleanup(lambda: self.assertEqual(self.errors, []))

    def issue(self) -> tuple[Page, Locator, Locator]:
        """The page, the comment's box and what is written in it."""
        page = self.open("about:blank")
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.goto("/issue/acme/app/7")
        area = page.locator("#answer textarea")
        return page, self.box(area), area

    def edit(self, page: Page) -> tuple[Locator, Locator, Locator]:
        """Opens the edit of your comment: its form, box and what is written in it."""
        page.get_by_role("button", name=re.compile("^Edit your comment")).click()
        form = page.locator(".edit-form:not([hidden])")
        return form, self.box(form.locator("textarea")), form.locator("textarea")

    def saved(self, page: Page) -> str:
        expect(page.locator("#answer .saved")).to_have_text(SAVED)
        return self.app.drafts.of("acme/app", 7).texts["comment"]

    def test_a_picked_image_goes_where_the_cursor_is_and_can_be_undone(self) -> None:
        page, box, area = self.issue()
        area.fill("Before after")
        area.evaluate(SELECT, [6, 6])
        with page.expect_file_chooser() as chooser:
            self.tool(box, "Add images or videos").click()
        self.assertTrue(chooser.value.is_multiple())
        self.assertEqual(chooser.value.element.get_attribute("accept"), ".png,.jpg,.jpeg,.gif,.webp,.svg,.mp4,.mov,.webm")
        chooser.value.set_files({"name": "shot.png", "mimeType": "image/png", "buffer": b"picture"})
        expect(area).to_have_value(f"Before ![shot]({ASSET}1) after")
        expect(area).to_be_focused()
        expect(self.status(box)).to_have_text("")
        self.assertEqual(self.saved(page), f"Before ![shot]({ASSET}1) after")
        page.keyboard.press("ControlOrMeta+z")
        expect(area).to_have_value("Before after")

    def test_a_pasted_picture_without_a_name_gets_the_date_and_time(self) -> None:
        page, box, area = self.issue()
        area.focus()
        self.assertTrue(self.paste(area, ("image.png", "image/png", "picture")))
        expect(area).to_have_value(re.compile(rf"^!\[image-\d{{4}}(-\d\d){{5}}\]\({ASSET}1\)$"))
        self.assertRegex(self.names()[0], r"^image-\d{4}(-\d\d){5}\.png$")

    def test_pasted_text_stays_as_it_is_with_a_picture_of_it_too(self) -> None:
        page, box, area = self.issue()
        area.focus()
        self.assertFalse(self.paste(area, ("image.png", "image/png", "picture"), text="The words"))
        self.assertFalse(self.paste(area, text="The words"))
        page.wait_for_timeout(200)
        self.assertEqual(self.github.uploaded, [])
        expect(self.status(box)).to_have_text("")

    def test_files_pasted_with_their_names_as_text_are_files(self) -> None:
        page, box, area = self.issue()
        area.focus()
        self.assertTrue(self.paste(area, SHOT, ("two.gif", "image/gif", "2"), text="shot.png\ntwo.gif"))
        expect(area).to_have_value(f"![shot]({ASSET}1) ![two]({ASSET}2)")

    def test_dropped_files_are_sent_one_after_the_other(self) -> None:
        page, box, area = self.issue()
        release = self.hold()
        area.evaluate(DRAG, [[SHOT], ["dragenter", "dragover"]])
        expect(box).to_have_class(re.compile(r"\bdragging\b"))
        area.evaluate(DRAG, [[SHOT], ["dragleave"]])
        expect(box).not_to_have_class(re.compile(r"\bdragging\b"))
        self.drop(area, ("one.png", "image/png", "1"), ("two.gif", "image/gif", "2"))
        expect(box).not_to_have_class(re.compile(r"\bdragging\b"))
        expect(self.status(box)).to_have_text("Uploading one.png… (1 of 2)")
        self.assertEqual(self.status(box).get_attribute("role"), "status")
        page.wait_for_timeout(200)
        expect(area).to_have_value("")  # Nothing stands for them meanwhile.
        release()
        expect(area).to_have_value(f"![one]({ASSET}1) ![two]({ASSET}2)")
        expect(self.status(box)).to_have_text("")
        self.assertEqual(self.names(), ["one.png", "two.gif"])

    def test_a_video_goes_on_a_line_of_its_own(self) -> None:
        page, box, area = self.issue()
        area.fill("Before\nafter")
        area.evaluate(SELECT, [6, 6])
        self.drop(area, ("demo.mp4", "video/mp4", "film"))
        expect(area).to_have_value(f"Before\n\n{ASSET}1\n\nafter")
        self.assertEqual(area.evaluate("(area) => area.value.slice(area.selectionStart)"), "after")

    def test_you_can_write_elsewhere_while_it_is_uploaded(self) -> None:
        page, box, area = self.issue()
        release = self.hold()
        area.fill("See")
        self.drop(area, SHOT)
        expect(self.status(box)).to_have_text("Uploading shot.png…")
        area.press_sequentially(": ")
        form, _, other = self.edit(page)
        other.fill("Elsewhere")
        release()
        expect(area).to_have_value(f"See: ![shot]({ASSET}1)")
        expect(other).to_be_focused()
        expect(other).to_have_value("Elsewhere")
        self.assertEqual(self.saved(page), f"See: ![shot]({ASSET}1)")

    def test_it_is_written_while_the_preview_is_shown(self) -> None:
        page, box, area = self.issue()
        release = self.hold()
        area.fill("See")
        self.drop(area, SHOT)
        self.tab(box, "Preview").click()
        expect(box.get_by_role("tabpanel")).to_have_text("See")
        release()
        expect(area).to_have_value(f"See ![shot]({ASSET}1)")
        expect(area).to_be_visible()

    def test_a_box_that_is_read_only_for_a_moment_takes_it_after(self) -> None:
        page, box, area = self.issue()
        release = self.hold()
        self.drop(area, SHOT)
        expect(self.status(box)).to_have_text("Uploading shot.png…")
        area.evaluate("(area) => (area.readOnly = true)")
        release()
        page.wait_for_timeout(300)
        expect(area).to_have_value("")
        area.evaluate("(area) => (area.readOnly = false)")
        expect(area).to_have_value(f"![shot]({ASSET}1)")

    def test_another_type_or_too_large_a_file_is_said_until_you_type(self) -> None:
        page, box, area = self.issue()
        area.fill("Kept")
        large = self.tmp / "large.png"
        with large.open("wb") as file:
            file.truncate(10 * 1024 * 1024 + 1)
        self.pick(page, box, large)
        expect(self.status(box)).to_have_text(f"large.png: {TAKEN}")
        self.drop(area, ("notes.pdf", "application/pdf", "x"), SHOT)
        expect(area).to_have_value(f"Kept ![shot]({ASSET}1)")
        expect(self.status(box)).to_have_text(f"notes.pdf: {TAKEN}")
        self.assertEqual(self.names(), ["shot.png"])
        area.press_sequentially("!")
        expect(self.status(box)).to_have_text("")

    def test_a_refusal_and_a_lost_answer_are_said_and_nothing_changes(self) -> None:
        page, box, area = self.issue()
        area.fill("Kept")
        self.github.upload_permission = "READ"
        self.drop(area, SHOT)
        expect(self.status(box)).to_have_text("shot.png: GitHub only takes files from people who can write to the repository.")
        self.github.upload_permission = "WRITE"
        self.github.failed_upload = FetchError("Could not run gh: timed out")
        self.drop(area, SHOT)
        expect(self.status(box)).to_have_text("shot.png: GitHub didn’t answer: add the file again.")
        expect(area).to_have_value("Kept")

    def test_a_page_left_open_over_a_restart_sends_files_too(self) -> None:
        page, box, area = self.issue()
        self.restart()
        self.drop(area, SHOT)
        expect(area).to_have_value(f"![shot]({ASSET}1)")

    def test_nothing_is_commented_or_closed_while_a_file_is_uploaded(self) -> None:
        page, box, area = self.issue()
        release = self.hold()
        area.fill("Done")
        self.drop(area, SHOT)
        refusal = page.locator("#answer .refusal")
        for name in ("Comment", "Close as completed"):
            page.locator("#answer").get_by_role("button", name=name, exact=True).click()
            expect(refusal).to_have_text(STILL)
        area.press("ControlOrMeta+Enter")
        expect(refusal).to_have_text(STILL)
        self.assertTrue(page.evaluate(LEAVING_ASKS))
        page.wait_for_timeout(300)
        self.assertEqual(self.github.sent, [])
        release()
        expect(area).to_have_value(f"Done ![shot]({ASSET}1)")
        expect(refusal).to_be_hidden()
        self.saved(page)
        self.assertFalse(page.evaluate(LEAVING_ASKS))
        page.locator("#answer").get_by_role("button", name="Comment", exact=True).click()
        self.wait_for(page, lambda: bool(self.github.sent))
        self.assertEqual(self.github.sent[0]["body"], f"Done ![shot]({ASSET}1)")

    def test_an_edit_is_not_saved_or_dropped_while_its_file_is_uploaded(self) -> None:
        page, _, _ = self.issue()
        release = self.hold()
        form, box, area = self.edit(page)
        self.drop(area, SHOT)
        form.get_by_role("button", name="Save", exact=True).click()  # Nothing changed yet: it must not close.
        expect(form.locator(".refusal")).to_have_text(STILL)
        expect(area).to_be_visible()
        area.press("ControlOrMeta+Enter")
        release()
        expect(area).to_have_value(f"Mine ![shot]({ASSET}1)")
        self.assertEqual(self.github.sent, [])
        form.get_by_role("button", name="Save", exact=True).click()
        self.wait_for(page, lambda: bool(self.github.sent))
        self.assertEqual(self.github.sent[0]["body"], f"Mine ![shot]({ASSET}1)")

    def test_an_edit_that_is_cancelled_drops_its_files(self) -> None:
        page, _, _ = self.issue()
        release = self.hold()
        form, box, area = self.edit(page)
        self.drop(area, SHOT, ("two.png", "image/png", "2"))
        expect(self.status(box)).to_have_text("Uploading shot.png… (1 of 2)")
        form.get_by_role("button", name="Cancel", exact=True).click()
        expect(page.locator(".edit-form:not([hidden])")).to_have_count(0)
        self.assertFalse(page.evaluate(LEAVING_ASKS))
        release()
        page.wait_for_timeout(300)
        _, box, area = self.edit(page)
        expect(area).to_have_value("Mine")
        expect(self.status(box)).to_have_text("")
        self.assertEqual(self.names(), ["shot.png"])  # The second one isn't sent.

    def test_an_edit_that_moves_into_a_new_thread_still_gets_its_file(self) -> None:
        page, _, _ = self.issue()
        release = self.hold()
        _, _, area = self.edit(page)
        self.drop(area, SHOT)
        thread = page.locator("#thread").element_handle()
        page.locator(".about .assign").click()
        page.wait_for_function("(thread) => !thread.isConnected", arg=thread)
        release()
        expect(page.locator(".edit-form:not([hidden]) textarea")).to_have_value(f"Mine ![shot]({ASSET}1)")

    def test_a_file_dropped_beside_the_boxes_does_not_leave_the_page(self) -> None:
        page, _, _ = self.issue()
        self.assertEqual(page.locator("#header h1").evaluate(DRAG, [[SHOT], ["dragover", "drop"]]), [True, True])
        page.wait_for_timeout(200)
        self.assertEqual(self.github.uploaded, [])


class NewIssueFileTests(FileCase):
    def setUp(self) -> None:
        super().setUp()
        self.add_issue(1, title="Old")
        self.add_issue(1, repo="acme/lib", title="Older")
        self.refresh()

    def form(self, address: str = "/new-issue?repo=acme%2Fapp") -> tuple[Page, Locator, Locator]:
        page = self.open(address)
        area = page.get_by_label("Description", exact=True)
        return page, self.box(area), area

    def test_a_repository_is_picked_first(self) -> None:
        page, box, area = self.form("/new-issue")
        self.drop(area, SHOT)
        expect(self.status(box)).to_have_text("Choose a repository first: files belong to one.")
        self.assertEqual(self.github.uploaded, [])
        page.locator("#new-issue [name=repository]").select_option("acme/lib")
        self.drop(area, SHOT)
        expect(area).to_have_value(f"![shot]({ASSET}1)")
        page.locator("#new-issue [name=repository]").select_option("acme/app")
        expect(area).to_have_value(f"![shot]({ASSET}1)")

    def test_files_are_pasted_dropped_and_picked_and_the_issue_waits_for_them(self) -> None:
        page, box, area = self.form()
        page.locator("#new-issue [name=title]").fill("It breaks")
        area.focus()
        self.assertTrue(self.paste(area, ("one.png", "image/png", "1")))
        expect(area).to_have_value(f"![one]({ASSET}1)")
        self.drop(area, ("two.png", "image/png", "2"))
        expect(area).to_have_value(f"![one]({ASSET}1) ![two]({ASSET}2)")
        release = self.hold()
        self.pick(page, box, ("demo.webm", "video/webm", "film"))
        expect(self.status(box)).to_have_text("Uploading demo.webm…")
        page.get_by_role("button", name="Create issue").click()
        refusal = page.locator("#new-issue .refusal")
        expect(refusal).to_have_text(STILL)
        area.press("ControlOrMeta+Enter")
        page.wait_for_timeout(300)
        self.assertEqual(self.github.sent, [])
        release()
        body = f"![one]({ASSET}1) ![two]({ASSET}2)\n\n{ASSET}3\n\n"
        expect(area).to_have_value(body)
        page.get_by_role("button", name="Create issue").click()
        self.wait_for(page, lambda: bool(self.github.sent))
        self.assertEqual(self.github.sent[0]["body"], body)


class ReviewFileTests(FileCase, ReviewUiCase):
    """Files added to the boxes of a review."""

    def comment(self) -> tuple[Page, Locator, Locator]:
        """On line 11: the page, the comment's box and what is written in it."""
        page = self.review()
        self.number(page, 11).click()
        page.keyboard.press("c")
        area = page.locator(".draft textarea")
        expect(area).to_be_focused()
        return page, self.box(area), area

    def bodies(self) -> list[str]:
        return [comment["body"] for comment in self.drafts()["comments"]]

    def test_a_comment_on_a_line_takes_files_pasted_dropped_and_picked(self) -> None:
        page, box, area = self.comment()
        self.assertTrue(self.paste(area, ("one.png", "image/png", "1")))
        expect(area).to_have_value(f"![one]({ASSET}1)")
        self.drop(area, ("two.png", "image/png", "2"))
        expect(area).to_have_value(f"![one]({ASSET}1) ![two]({ASSET}2)")
        self.pick(page, box, ("three.svg", "image/svg+xml", "<svg/>"))
        body = f"![one]({ASSET}1) ![two]({ASSET}2) ![three]({ASSET}3)"
        expect(area).to_have_value(body)
        self.wait_for(page, lambda: self.bodies() == [body])

    def test_a_review_is_not_sent_while_a_comment_on_a_line_waits_for_its_file(self) -> None:
        page, _, area = self.comment()
        release = self.hold()
        self.drop(area, SHOT)
        form = self.finish(page, "Good")
        form.get_by_role("button", name="Send comment on GitHub").click()
        expect(form.locator(".refusal")).to_have_text(STILL)
        page.wait_for_timeout(300)
        self.assertEqual(self.github.sent, [])
        release()
        self.wait_for(page, lambda: self.bodies() == [f"![shot]({ASSET}1)"])  # The dialog stays where you write.
        expect(form.locator("[name=summary]")).to_have_value("Good")
        form.get_by_role("button", name="Send comment on GitHub").click()
        expect(page.locator("#finishing .sent")).to_be_visible()
        self.assertEqual([comment["body"] for comment in self.github.sent[0]["comments"]], [f"![shot]({ASSET}1)"])

    def test_a_review_is_not_sent_while_its_summary_waits_for_a_file(self) -> None:
        page = self.review()
        release = self.hold()
        form = self.finish(page, "Good")
        summary = form.locator("[name=summary]")
        self.drop(summary, SHOT)
        summary.press("ControlOrMeta+Enter")
        expect(form.locator(".refusal")).to_have_text(STILL)
        page.wait_for_timeout(300)
        self.assertEqual(self.github.sent, [])
        release()
        expect(summary).to_have_value(f"Good ![shot]({ASSET}1)")

    def test_a_reply_and_a_general_comment_wait_for_their_files_and_no_other(self) -> None:
        page = self.review()
        release = self.hold()
        thread, reply = self.reply(page, "Because")
        self.drop(reply, SHOT)
        page.keyboard.press("ControlOrMeta+Enter")
        expect(thread.locator(".refusal")).to_have_text(STILL)
        general = page.locator("#general textarea")
        general.fill("Nice")
        self.drop(general, ("two.png", "image/png", "2"))
        page.locator("#general [type=submit]").click()
        expect(page.locator("#general .refusal")).to_have_text(STILL)
        page.wait_for_timeout(300)
        self.assertEqual(self.github.sent, [])
        release()
        expect(reply).to_have_value(re.compile(rf"^Because !\[shot\]\({ASSET}\d\)$"))
        expect(general).to_have_value(re.compile(rf"^Nice !\[two\]\({ASSET}\d\)$"))
        self.assert_soon_saved({"PRRT_100": reply.input_value(), "comment": general.input_value()})

    def test_a_comment_that_is_deleted_drops_its_file(self) -> None:
        page, _, area = self.comment()
        release = self.hold()
        self.drop(area, SHOT)
        page.locator(".draft").get_by_role("button", name="Delete").click()
        expect(page.locator(".draft")).to_have_count(0)
        self.assertFalse(page.evaluate(LEAVING_ASKS))
        release()
        page.wait_for_timeout(300)
        self.assertEqual(self.bodies(), [])


# What is too hard to read or to find, with its contrast. Colours are blended up to the first opaque background.
TOO_FAINT = r"""() => {
  const rgba = (color) => {
    const [r, g, b, alpha = 1] = color.match(/[\d.e-]+/g).map(Number);
    return color.startsWith("color(") ? [r * 255, g * 255, b * 255, alpha] : [r, g, b, alpha];
  };
  const over = (top, under) => {
    const alpha = top[3] + under[3] * (1 - top[3]);
    return [...[0, 1, 2].map((i) => (top[i] * top[3] + under[i] * under[3] * (1 - top[3])) / (alpha || 1)), alpha];
  };
  const luminance = (color) => {
    const [r, g, b] = color.map((value) => (value / 255 <= 0.04045 ? value / 255 / 12.92 : ((value / 255 + 0.055) / 1.055) ** 2.4));
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  };
  const contrast = (from, color) => {
    let [front, back] = [rgba(color), [0, 0, 0, 0]], isShown = true;
    for (let element = from; element && back[3] < 1; element = element.parentElement) {
      const style = getComputedStyle(element), under = rgba(style.backgroundColor);
      [front, back] = [over(front, under), over(back, under)];
      front[3] *= style.opacity;
      back[3] *= style.opacity;
      isShown &&= style.opacity !== "0";
    }
    const [low, high] = [luminance(front), luminance(back)].sort((a, b) => a - b);
    return isShown ? (high + 0.05) / (low + 0.05) : Infinity;
  };
  const found = new Set();
  const check = (element, what, color, least) => {
    const ratio = contrast(element, color);
    if (ratio < least) found.add(`${what} of ${element.tagName.toLowerCase()}.${element.className}: ${ratio.toFixed(2)}`);
  };
  for (const element of document.body.querySelectorAll("*:not(svg, svg *)")) {
    if (!element.checkVisibility({ visibilityProperty: true })) continue;
    const style = getComputedStyle(element), isLarge = parseFloat(style.fontSize) >= 24;
    if ([...element.childNodes].some((node) => node.nodeType === Node.TEXT_NODE && node.data.trim())) check(element, "text", style.color, isLarge ? 3 : 4.5);
    if (element.matches(".line i")) check(element, "number", getComputedStyle(element, "::before").color, 4.5);
    if (!element.matches("input:not([type=checkbox], [type=radio], [type=hidden]), textarea, select")) continue;
    if (element.placeholder) check(element, "placeholder", getComputedStyle(element, "::placeholder").color, 4.5);
    if (style.borderTopWidth !== "0px") check(element.parentElement, `edge of ${element.tagName.toLowerCase()} in`, style.borderTopColor, 3);
  }
  return [...found];
}"""


class ContrastTests(ReviewUiCase):
    def assert_readable(self, page: Page) -> None:
        for scheme in ("light", "dark"):
            with self.subTest(page.url, scheme=scheme):
                page.emulate_media(color_scheme=scheme, reduced_motion="reduce")
                self.assertEqual(page.evaluate(TOO_FAINT), [])

    def test_the_lists(self) -> None:
        for number, label in enumerate(("ready-for-human", "ready-for-agent", "needs-info", "needs-triage"), 11):
            self.add_issue(number, label, title=label)
        self.refresh()
        for address in ("/", "/?view=mine", "/?view=reviews", "/?view=issues"):
            self.assert_readable(self.open(address))

    def test_the_settings(self) -> None:
        self.add_issue(11)
        self.github.repositories["acme/lib"] = "WRITE"
        self.github.repository_labels["acme/app"] = ["needs-info"]
        self.github.label_looks = {"needs-info": ("d73a4a", "Waiting for the reporter")}
        self.refresh()
        self.app.store.followed.say("R_acme/app", "acme/app", "old", Meaning.DELAYED)
        page = self.open("/settings")
        page.get_by_label("Labels of acme/app").click()
        expect(page.locator(".meanings li")).to_have_count(2)
        self.assert_readable(page)

    def test_an_issue_and_a_new_one(self) -> None:
        self.add_issue(11, "ready-for-human", title="Fix it")
        self.add_issue_page(11, title="Fix it")
        self.refresh()
        for address in ("/issue/acme/app/11", "/new-issue?repo=acme%2Fapp"):
            self.assert_readable(self.open(address))

    def test_the_menu_of_an_issue_s_status(self) -> None:
        for number, name in enumerate(("Draft", "Todo", "In progress", "Duplicate"), 11):
            self.add_issue(number, "ready-for-human", title=name, status=status(name))
            self.add_issue_page(number, title=name, status=status(name), viewerCanSetStatus=True, duplicateOf={
                "id": "I_1", "number": 1, "title": "The first", "url": "https://github.com/acme/app/issues/1", "repository": {"nameWithOwner": "acme/app"},
            } if name == "Duplicate" else None, state="CLOSED" if name == "Duplicate" else "OPEN", blockedBy=connection(linked(2)), issueDependenciesSummary={"blockedBy": 1})
        self.refresh()
        self.assert_readable(self.open("/?view=issues"))
        for number in range(11, 15):
            page = self.open(f"/issue/acme/app/{number}")
            page.locator(".status-button").click()
            expect(page.locator("#status-menu")).to_be_visible()
            if number == 11:
                page.get_by_role("button", name="Duplicate", exact=True).click()
                page.get_by_role("textbox", name="The issue it duplicates").blur()
            self.assert_readable(page)

    def test_what_is_suggested(self) -> None:
        know(self.github)
        self.add_issue(7, "ready-for-human", title="Fix it")
        self.add_issue_page(7, title="Fix it")
        self.refresh()
        page = self.open("/issue/acme/app/7")
        area = page.locator("#answer textarea")
        for typed in ("#", "@"):
            area.fill(typed)
            page.get_by_role("option").nth(1).hover()
            expect(page.get_by_role("option").nth(1)).to_have_attribute("aria-selected", "true")
            self.assert_readable(page)
        self.github.failing_completions = "Bad Gateway (HTTP 502)"
        expect(page.locator("#answer .saved")).to_have_text(SAVED)  # Else the page loads itself again, which closes them.
        page.reload()
        area.fill("#")
        expect(page.locator(".completions")).to_contain_text("GitHub couldn’t be asked.")
        self.assert_readable(page)

    def test_the_pickers_of_people(self) -> None:
        staff(self.github)
        self.github.unassignable = {"carol"}
        self.add_issue(7, "ready-for-human", title="Fix it", assignees=people(person("bob")))
        self.add_issue_page(7, title="Fix it", assignees=people(person("bob")))
        self.refresh()
        page = self.open("/issue/acme/app/7")
        opener = page.get_by_role("button", name="Edit assignees")
        opener.click()
        page.get_by_role("checkbox", name="@carol").check()
        self.assert_readable(page)
        page.get_by_role("dialog", name="Assignees").get_by_role("button", name="Apply").click()
        expect(page.locator('.refusal[data-of="assignees"]')).to_be_visible()
        self.assert_readable(page)
        page.reload()
        opener.click()
        expect(page.get_by_role("checkbox", name="@carol")).to_be_visible()  # The picker is ready to be typed in.
        page.get_by_role("textbox", name="Filter people").fill("nobody at all")
        expect(page.get_by_role("dialog", name="Assignees")).to_contain_text("Nobody matches.")
        self.assert_readable(page)
        page = self.open("/new-issue?repo=acme%2Fapp")
        page.get_by_role("button", name="Choose assignees").click()
        page.get_by_role("checkbox", name="@alice").check()
        self.assert_readable(page)

    def test_a_review(self) -> None:
        page = self.review()
        self.reply(page, "Because")
        page.locator(".line.added i:nth-child(2)").first.click()
        self.assert_readable(page)
        page.locator("#finish").click()
        submit = page.locator("#finishing .primary")
        expect(submit).to_be_visible()
        submit.evaluate("(button) => { button.disabled = true; }")  # As while it's sent.
        self.assert_readable(page)


NO_ASSIGN = " You or they may not be allowed to in this repository."
LOST_ASSIGN = "GitHub didn’t answer about assigning @carol: look there before you try again."
UNREAD_PEOPLE = "The people couldn’t be read."


def staff(github: GitHub) -> None:
    """Who was active in acme/app lately, as `know` says, and who can be assigned there: zed was active and can't be, dave
    and erin can and weren't."""
    know(github)
    github.assignable["acme/app"] = [
        person("alice", "Alice Example"), person("bob"), person("carol", "Carol Sample"), person("dave", "Dave Away"), person("erin", "Erin Away"),
    ]


def people(*nodes: dict[str, str]) -> dict[str, Any]:
    """Those assigned, as queries/issue.graphql and queries/review.graphql read them."""
    return {"nodes": list(nodes)}


class Picking(UiCase):
    """What the tests of the pickers of people share."""

    def setUp(self) -> None:
        super().setUp()
        staff(self.github)
        self.errors: list[str] = []
        self.addCleanup(lambda: self.assertEqual(self.errors, []))

    def watch(self, page: Page) -> Page:
        """So that a script that fails is said."""
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        return page

    def visit(self, address: str) -> Page:
        page = self.watch(self.open("about:blank"))
        page.goto(address)
        return page

    def picker(self, page: Page, name: str = "Assignees") -> Locator:
        return page.get_by_role("dialog", name=name)

    def rows(self, page: Page, name: str = "Assignees") -> Locator:
        return self.picker(page, name).locator(".person-option:visible")

    def box(self, page: Page, login: str, name: str = "Assignees") -> Locator:
        return self.picker(page, name).get_by_role("checkbox", name=f"@{login}")

    def filter(self, page: Page, name: str = "Assignees") -> Locator:
        return self.picker(page, name).get_by_role("textbox", name="Filter people")

    def apply(self, page: Page, name: str = "Assignees") -> Locator:
        return self.picker(page, name).get_by_role("button", name="Apply")

    def searched(self) -> list[str]:
        """What GitHub was asked for among all who can be assigned."""
        return [asked["q"] for asked in self.github.completion_asks if asked["operationName"] == "Assignable"]

    def changes(self) -> list[tuple[str, str, list[str]]]:
        """What was sent: the method, what of it, and whom."""
        return [(sent.get("method", "POST"), sent["path"].rpartition("/")[2], sent.get("assignees") or sent["reviewers"]) for sent in self.github.sent]

    def assert_fits_a_phone(self, page: Page, name: str, opener: Locator) -> None:
        page.set_viewport_size({"width": 360, "height": 640})
        width = page.evaluate("document.documentElement.scrollWidth")
        opener.click()
        expect(self.rows(page, name).first).to_be_visible()
        box = self.picker(page, name).bounding_box()
        assert box is not None
        self.assertTrue(box["x"] >= 0 and box["x"] + box["width"] <= 360 and box["y"] >= 0 and box["y"] + box["height"] <= 640, box)
        self.assertEqual(page.evaluate("document.documentElement.scrollWidth"), width)  # It makes the page no wider.


class IssueAssigneeTests(Picking):
    """The picker of assignees on an issue's page."""

    def setUp(self) -> None:
        super().setUp()
        self.assign(person("dave", "Dave Away"), person("bob"))

    def assign(self, *nodes: dict[str, str], **more: Any) -> None:
        self.github.issues.pop("acme/app", None)
        self.add_issue(7, "ready-for-human", title="Fix it", assignees=people(*nodes))
        self.add_issue_page(7, title="Fix it", assignees=people(*nodes), **more)
        self.refresh()

    def edit(self, page: Page) -> Locator:
        return page.get_by_role("button", name="Edit assignees")

    def assigned(self, page: Page) -> Locator:
        return page.locator(".about .assignees .author")

    def refusal(self, page: Page) -> Locator:
        return page.locator('.about .refusal[data-of="assignees"]')

    def pick(self, page: Page, *logins: str) -> None:
        """Ticks them, or unticks those that are, and applies."""
        self.edit(page).click()
        for login in logins:
            self.box(page, login).click()
        self.apply(page).click()

    def test_an_at_sign_before_a_login_changes_nothing(self) -> None:
        page = self.visit("/issue/acme/app/7")
        self.edit(page).click()
        self.filter(page).fill("@")
        expect(self.rows(page)).to_have_count(4)
        self.filter(page).fill("@ali")
        expect(self.rows(page)).to_have_text(["@alice Alice Example"])
        self.filter(page).fill("@eri")
        expect(self.rows(page)).to_have_text(["@erin Erin Away"])
        self.assertEqual(self.searched(), ["eri"])

    def test_several_are_picked_and_removed_at_once(self) -> None:
        page = self.visit("/issue/acme/app/7")
        page.get_by_role("textbox", name="Comment").fill("Half a thought")
        self.mark(page)
        self.assertEqual(self.github.completion_asks, [])
        self.edit(page).click()
        # Those assigned first, active or not, then the others active lately who can be, the latest first.
        expect(self.rows(page)).to_have_text(["@dave Dave Away", "@bob", "@alice Alice Example", "@carol Carol Sample"])
        for login, is_ticked in (("dave", True), ("bob", True), ("alice", False), ("carol", False)):
            expect(self.box(page, login)).to_be_checked(checked=is_ticked)
        expect(self.apply(page)).to_be_disabled()
        name = self.rows(page).first.locator("small")
        self.assertEqual(name.evaluate("(small) => getComputedStyle(small).display"), "inline")  # Beside the login.
        for login in ("alice", "carol", "dave", "bob"):
            self.box(page, login).click()
        self.apply(page).click()
        expect(self.picker(page)).to_be_hidden()
        expect(self.assigned(page)).to_have_text(["@alice", "@carol"])
        expect(self.edit(page)).to_be_focused()
        expect(page.get_by_role("button", name="Assign to me")).to_be_visible()
        expect(page.get_by_role("textbox", name="Comment")).to_have_value("Half a thought")
        expect(page.locator("body[data-is-same]")).to_have_count(1)
        self.assertEqual(self.changes(), [("DELETE", "assignees", ["dave", "bob"]), ("POST", "assignees", ["alice", "carol"])])
        self.assertEqual(self.searched(), [])

    def test_someone_not_active_lately_is_found_when_nobody_active_matches(self) -> None:
        page = self.visit("/issue/acme/app/7")
        self.edit(page).press("Enter")
        expect(self.filter(page)).to_be_focused()
        expect(self.rows(page)).to_have_count(4)
        self.filter(page).fill("ali")
        expect(self.rows(page)).to_have_text(["@alice Alice Example"])
        page.wait_for_timeout(400)  # Longer than the pause before asking.
        self.assertEqual(self.searched(), [])
        self.filter(page).fill("erin")
        expect(self.rows(page)).to_have_text(["@erin Erin Away"])
        self.assertEqual(self.searched(), ["erin"])
        page.keyboard.press("ArrowDown")
        page.keyboard.press("Space")
        self.filter(page).fill("")
        expect(self.rows(page)).to_have_text(["@dave Dave Away", "@bob", "@erin Erin Away", "@alice Alice Example", "@carol Carol Sample"])
        expect(self.box(page, "erin")).to_be_checked()
        self.filter(page).fill("nobody at all")
        expect(self.rows(page).filter(has_not_text="@erin")).to_have_count(0)
        expect(self.picker(page)).to_contain_text("Nobody matches.")
        page.keyboard.press("ControlOrMeta+Enter")
        expect(self.picker(page)).to_be_hidden()
        expect(self.assigned(page)).to_have_text(["@dave", "@bob", "@erin"])
        expect(self.edit(page)).to_be_focused()
        self.assertEqual(self.changes(), [("POST", "assignees", ["erin"])])

    def test_an_answer_about_what_you_typed_before_is_ignored(self) -> None:
        page = self.visit("/issue/acme/app/7")
        held: list[Route] = []
        page.route(re.compile(r"/completions\?.*q=erin"), held.append)
        self.edit(page).click()
        expect(self.rows(page)).to_have_count(4)
        self.filter(page).fill("erin")
        expect(self.picker(page)).to_contain_text("Looking…")
        while not held:
            page.wait_for_timeout(20)
        self.filter(page).fill("ali")
        with page.expect_response(re.compile(r"q=erin")) as late:
            held[0].continue_()
        late.value.finished()
        page.wait_for_timeout(100)  # For the page to have had it.
        expect(self.rows(page)).to_have_text(["@alice Alice Example"])

    def test_what_github_did_not_do_is_said(self) -> None:
        self.github.unassignable = {"carol"}
        page = self.visit("/issue/acme/app/7")
        self.pick(page, "alice", "carol")
        expect(self.refusal(page)).to_have_text("GitHub didn’t assign @carol." + NO_ASSIGN)
        expect(self.assigned(page)).to_have_text(["@dave", "@bob", "@alice"])
        expect(self.edit(page)).to_be_focused()
        self.github.unassignable, self.github.refusal = set(), "Forbidden"
        self.pick(page, "carol")
        expect(self.refusal(page)).to_have_text("GitHub refused to assign @carol: Forbidden")
        self.github.refusal = None
        self.github.lost_answer, self.github.lost, self.github.arrives = "gh: timeout", {"assignees"}, False
        self.pick(page, "carol")
        expect(self.refusal(page)).to_have_text(LOST_ASSIGN)
        expect(self.assigned(page)).to_have_text(["@dave", "@bob", "@alice"])
        self.github.arrives = True  # Its answer is lost all the same, and the issue says it was done.
        self.pick(page, "carol")
        expect(self.assigned(page)).to_have_text(["@dave", "@bob", "@alice", "@carol"])
        expect(self.refusal(page)).to_be_hidden()

    def test_those_assigned_can_be_removed_when_the_others_cannot_be_read(self) -> None:
        self.github.failing_completions = "Bad Gateway (HTTP 502)"
        page = self.visit("/issue/acme/app/7")
        self.edit(page).click()
        expect(self.picker(page)).to_contain_text(UNREAD_PEOPLE)
        expect(self.rows(page)).to_have_text(["@dave Dave Away", "@bob"])
        self.box(page, "dave").uncheck()
        self.apply(page).click()
        expect(self.assigned(page)).to_have_text(["@bob"])

    def test_at_most_ten_can_be_ticked(self) -> None:
        self.assign(*(person(f"user{number}") for number in range(10)))
        page = self.visit("/issue/acme/app/7")
        self.edit(page).click()
        expect(self.box(page, "alice")).to_be_disabled()
        expect(self.picker(page)).to_contain_text("GitHub takes at most 10 assignees.")
        self.box(page, "user3").uncheck()
        expect(self.box(page, "alice")).to_be_enabled()
        self.box(page, "alice").check()
        expect(self.box(page, "carol")).to_be_disabled()

    def test_there_is_no_button_where_you_may_not_assign(self) -> None:
        self.assign(person("bob"), viewerCanAssign=False)
        page = self.visit("/issue/acme/app/7")
        expect(self.assigned(page)).to_have_text(["@bob"])
        expect(self.edit(page)).to_have_count(0)
        expect(page.get_by_role("button", name="Assign to me")).to_have_count(0)

    def test_the_picker_fits_a_phone(self) -> None:
        page = self.visit("/issue/acme/app/7")
        self.assert_fits_a_phone(page, "Assignees", self.edit(page))


class NewIssuePeopleTests(Picking):
    """The picker of assignees in the form for a new issue."""

    def setUp(self) -> None:
        super().setUp()
        self.add_issue(1, title="Old")
        self.add_issue(1, repo="acme/lib", title="Older")
        self.github.assignable["acme/lib"] = [person("alice")]
        self.refresh()

    def form(self) -> Page:
        return self.visit("/new-issue?repo=acme%2Fapp")

    def choose(self, page: Page) -> Locator:
        return page.locator("#new-issue").get_by_role("button", name="Choose assignees")

    def chips(self, page: Page) -> Locator:
        return page.locator("#new-issue .assignees-field .author")

    def title(self, page: Page) -> Locator:
        return page.locator("#new-issue [name=title]")

    def pick(self, page: Page, *logins: str) -> None:
        self.choose(page).click()
        for login in logins:
            self.box(page, login).click()
        page.keyboard.press("Escape")

    def create(self, page: Page) -> None:
        page.locator("#new-issue").get_by_role("button", name="Create issue").click()
        expect(page.locator("#header h1")).to_have_text("It breaks")

    def test_each_tick_changes_the_form_and_the_issue_is_created_with_them(self) -> None:
        page = self.form()
        self.title(page).fill("It breaks")
        expect(self.choose(page)).to_be_enabled()  # Once the labels are read. A key on it does nothing until then.
        self.choose(page).press("Enter")
        expect(self.filter(page)).to_be_focused()
        expect(self.apply(page)).to_have_count(0)
        expect(self.rows(page)).to_have_text(["@alice Alice Example", "@bob", "@carol Carol Sample"])
        for _ in range(3):
            page.keyboard.press("ArrowDown")
            page.keyboard.press("Space")
        expect(self.chips(page)).to_have_text(["@alice", "@bob", "@carol"])
        self.box(page, "bob").uncheck()
        expect(self.chips(page)).to_have_text(["@alice", "@carol"])
        self.filter(page).fill("erin")
        self.box(page, "erin").check()
        expect(self.chips(page)).to_have_text(["@alice", "@carol", "@erin"])
        page.keyboard.press("ControlOrMeta+Enter")  # In the picker it creates nothing.
        page.keyboard.press("Escape")
        expect(self.choose(page)).to_be_focused()
        self.assertEqual(self.github.sent, [])
        self.create(page)
        self.assertEqual(self.github.sent[0]["assignees"], ["alice", "carol", "erin"])
        expect(page.locator(".about .assignees .author")).to_have_text(["@alice", "@carol", "@erin"])

    def test_they_are_saved_with_what_you_wrote(self) -> None:
        page = self.form()
        self.title(page).fill("It breaks")
        self.pick(page, "carol")
        expect(page.locator("#new-issue .saved")).to_have_text(SAVED)
        page.reload()
        expect(self.chips(page)).to_have_text(["@carol"])
        self.choose(page).click()
        expect(self.rows(page)).to_have_text(["@carol Carol Sample", "@alice Alice Example", "@bob"])
        expect(self.box(page, "carol")).to_be_checked()

    def test_a_draft_without_any_loads_and_sends_none(self) -> None:
        self.app.drafts.save_new_issue(NewIssue("acme/app", "It breaks", "", ()), [None])
        page = self.form()
        expect(self.title(page)).to_have_value("It breaks")
        expect(self.choose(page)).to_be_enabled()
        expect(self.chips(page)).to_have_count(0)
        self.create(page)
        self.assertNotIn("assignees", self.github.sent[0])

    def test_changing_the_repository_clears_them(self) -> None:
        page = self.form()
        self.title(page).fill("It breaks")
        self.pick(page, "alice")
        page.locator("#new-issue [name=repository]").select_option("acme/lib")
        expect(self.chips(page)).to_have_count(0)
        self.choose(page).click()
        expect(self.picker(page)).to_contain_text("Nobody who was active here in the last 30 days can be picked. Type to find someone else.")
        self.filter(page).fill("ali")
        expect(self.rows(page)).to_have_text(["@alice"])
        page.keyboard.press("Escape")
        self.create(page)
        self.assertNotIn("assignees", self.github.sent[0])

    def test_those_github_did_not_assign_are_said_on_the_issue(self) -> None:
        self.github.unassignable = {"carol"}
        page = self.form()
        self.title(page).fill("It breaks")
        self.pick(page, "alice", "carol")
        self.create(page)
        refusal = page.locator('.about .refusal[data-of="assignees"]')
        expect(refusal).to_have_text("GitHub didn’t assign @carol." + NO_ASSIGN)
        expect(page.locator(".about .assignees .author")).to_have_text(["@alice"])
        page.reload()
        expect(refusal).to_be_hidden()

    def test_the_issue_can_be_created_when_the_people_cannot_be_read(self) -> None:
        self.github.failing_completions = "Bad Gateway (HTTP 502)"
        page = self.form()
        self.title(page).fill("It breaks")
        self.choose(page).click()
        expect(self.picker(page)).to_contain_text(UNREAD_PEOPLE)
        page.keyboard.press("Escape")
        self.create(page)

    def test_it_is_not_offered_where_you_may_not_label_issues(self) -> None:
        self.github.repositories["acme/app"] = "READ"
        page = self.form()
        expect(page.locator("#new-issue .assignees-field")).to_be_hidden()

    def test_the_picker_fits_a_phone(self) -> None:
        page = self.form()
        self.assert_fits_a_phone(page, "Assignees", self.choose(page))


class ReviewPeopleTests(Picking, ReviewUiCase):
    """The pickers of reviewers and of assignees on a review's page: #7, by bob, assigned to dave, with a review asked of
    carol, dave and a team."""

    def setUp(self) -> None:
        super().setUp()
        self.github.nodes[7] |= {
            "assignees": people(person("dave", "Dave Away")),
            "reviewRequests": {"nodes": [{"requestedReviewer": who} for who in (user("carol"), user("dave"), {"__typename": "Team", "slug": "core"})]},
        }

    def edit(self, page: Page, what: str) -> Locator:
        return page.get_by_role("button", name=f"Edit {what}")

    def listed(self, page: Page, what: str) -> Locator:
        return page.locator(f"#details .{what} .author")

    def refusal(self, page: Page, what: str) -> Locator:
        return page.locator(f'#details .refusal[data-of="{what}"]')

    def pick(self, page: Page, what: str, *logins: str) -> None:
        self.edit(page, what).click()
        for login in logins:
            self.box(page, login, what.title()).click()
        self.apply(page, what.title()).click()

    def test_teams_are_only_shown_and_the_author_is_not_asked(self) -> None:
        page = self.watch(self.review())
        expect(page.get_by_role("heading", name="Asked to review")).to_be_visible()
        expect(self.listed(page, "reviewers")).to_have_text(["@carol", "@dave", "@acme/core"])
        self.edit(page, "reviewers").click()
        expect(self.rows(page, "Reviewers")).to_have_text(["@carol Carol Sample", "@dave", "@alice Alice Example"])
        self.filter(page, "Reviewers").fill("bob")
        expect(self.picker(page, "Reviewers")).to_contain_text("Nobody matches.")
        expect(self.rows(page, "Reviewers")).to_have_count(0)
        self.assertEqual(self.searched(), ["bob"])

    def test_several_are_asked_and_unasked_at_once(self) -> None:
        page = self.watch(self.review())
        _, area = self.reply(page, "Half a thought")
        self.mark(page)
        self.edit(page, "reviewers").click()
        self.box(page, "alice", "Reviewers").check()
        self.box(page, "carol", "Reviewers").uncheck()
        self.filter(page, "Reviewers").fill("erin")
        self.box(page, "erin", "Reviewers").check()
        self.apply(page, "Reviewers").click()
        expect(self.listed(page, "reviewers")).to_have_text(["@dave", "@alice", "@erin", "@acme/core"])
        expect(self.edit(page, "reviewers")).to_be_focused()
        expect(area).to_have_value("Half a thought")
        expect(page.locator("body[data-is-same]")).to_have_count(1)
        self.assertEqual(self.changes(), [("DELETE", "requested_reviewers", ["carol"]), ("POST", "requested_reviewers", ["alice", "erin"])])

    def test_assignees_are_picked_with_the_keyboard_and_its_keys_do_nothing_else(self) -> None:
        page = self.watch(self.review())
        self.edit(page, "assignees").press("Enter")
        expect(self.filter(page)).to_be_focused()
        expect(self.rows(page)).to_have_text(["@dave Dave Away", "@alice Alice Example", "@bob", "@carol Carol Sample"])
        page.keyboard.press("ArrowDown")
        page.keyboard.press("Space")
        page.keyboard.press("ArrowDown")
        page.keyboard.press("Space")
        page.keyboard.press("a")  # Would open the form that finishes the review.
        page.keyboard.press("h")  # And this would close the description.
        expect(page.locator("#finishing form")).to_be_hidden()
        expect(self.picker(page)).to_be_visible()
        page.keyboard.press("ArrowDown")
        page.keyboard.press("ArrowDown")
        page.keyboard.press("Space")
        page.keyboard.press("ControlOrMeta+Enter")
        expect(self.picker(page)).to_be_hidden()
        expect(self.listed(page, "assignees")).to_have_text(["@alice", "@carol"])
        expect(self.edit(page, "assignees")).to_be_focused()
        self.assertEqual(self.changes(), [("DELETE", "assignees", ["dave"]), ("POST", "assignees", ["alice", "carol"])])

    def test_what_github_did_not_do_is_said(self) -> None:
        page = self.watch(self.review())
        self.github.refused_reviewers = "Reviews may only be requested from collaborators."
        self.pick(page, "reviewers", "alice")
        expect(self.refusal(page, "reviewers")).to_have_text("GitHub refused to ask @alice: Reviews may only be requested from collaborators.")
        expect(self.listed(page, "reviewers")).to_have_text(["@carol", "@dave", "@acme/core"])
        expect(self.edit(page, "reviewers")).to_be_focused()
        self.github.unassignable = {"carol"}
        self.pick(page, "assignees", "alice", "carol")
        expect(self.refusal(page, "assignees")).to_have_text("GitHub didn’t assign @carol." + NO_ASSIGN)
        expect(self.listed(page, "assignees")).to_have_text(["@dave", "@alice"])
        self.github.refused_reviewers, self.github.unassignable = None, set()
        self.github.lost_answer, self.github.lost, self.github.arrives = "gh: timeout", {"requested_reviewers"}, False
        self.pick(page, "reviewers", "alice")
        expect(self.refusal(page, "reviewers")).to_have_text("GitHub didn’t answer about asking @alice: look there before you try again.")
        self.github.arrives = True
        self.pick(page, "reviewers", "alice")
        expect(self.listed(page, "reviewers")).to_have_text(["@carol", "@dave", "@alice", "@acme/core"])
        expect(self.refusal(page, "reviewers")).to_be_hidden()

    def test_there_are_no_buttons_where_you_may_not_change_them(self) -> None:
        self.github.repositories["acme/app"], self.github.can_assign = "READ", False
        page = self.watch(self.review())
        expect(self.listed(page, "reviewers")).to_have_text(["@carol", "@dave", "@acme/core"])
        expect(self.listed(page, "assignees")).to_have_text(["@dave"])
        expect(page.locator("#details .people-edit")).to_have_count(0)

    def test_nobody_is_asked_of_a_closed_pull_request(self) -> None:
        self.github.details[7]["state"] = "CLOSED"
        page = self.watch(self.review())
        expect(self.edit(page, "assignees")).to_be_visible()
        expect(self.edit(page, "reviewers")).to_have_count(0)

    def test_the_pickers_fit_a_phone(self) -> None:
        page = self.watch(self.review())
        self.assert_fits_a_phone(page, "Reviewers", self.edit(page, "reviewers"))
        page.keyboard.press("Escape")
        self.assert_fits_a_phone(page, "Assignees", self.edit(page, "assignees"))


class NeedsYouTests(UiCase, MergeCase):
    """The view that gathers what needs you, and what its rows do there."""

    def setUp(self) -> None:
        super().setUp()
        self.errors: list[str] = []
        self.addCleanup(lambda: self.assertEqual(self.errors, []))

    def visit(self, address: str = "/", width: int = 1440, height: int = 900) -> Page:
        """Without tips, which would cover what is clicked."""
        context = self.browser.new_context(base_url=f"http://127.0.0.1:{self.port}", viewport={"width": width, "height": height})
        self.addCleanup(context.close)
        context.add_init_script("localStorage.setItem('ght-tips-off', '1')")
        page = context.new_page()
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.on("dialog", lambda dialog: dialog.accept())
        page.goto(address)
        return page

    def row(self, page: Page, number: int) -> Locator:
        return page.locator(f'[data-ref="acme/app#{number}"]')

    def theirs_too(self) -> None:
        self.add_pull(2, self.origin.head, title="Theirs")

    def issue(self, number: int, *labels: str, **more: Any) -> None:
        """An open issue, on the list and with a page."""
        node = self.add_issue(number, *labels, **more)
        self.add_issue_page(number, title=node["title"], labels=node["labels"])

    def test_each_that_needs_you_is_there_once_and_what_others_wait_for_longest_is_first(self) -> None:
        self.mine(1)
        self.add_pull(2, self.origin.head, timelineItems={"nodes": [requested(days_ago(1), ME)]})
        self.add_issue(3, comments={"nodes": [comment("alice", days_ago(5))]})
        self.add_pull(4, self.origin.head, isDraft=True)  # How long its request has waited isn't counted.
        self.add_issue(5)
        self.mine(6, isDraft=True)
        self.refresh()
        page = self.visit()
        expect(page.locator(".headline")).to_have_text("5 pull requests and issues need you.")
        refs = page.locator("main [data-ref]").evaluate_all("rows => rows.map((row) => row.dataset.ref)")
        self.assertEqual(refs, [f"acme/app#{number}" for number in (3, 2, 4, 1, 5)])

    def test_merge_ask_again_and_move_work_from_its_rows(self) -> None:
        self.left()  # #2, on #1, which was merged.
        self.mine(3)
        self.mine(4, reviewDecision="CHANGES_REQUESTED", mergeStateStatus="BLOCKED", reviews={"nodes": [review("alice", "CHANGES_REQUESTED", on="c1")]}, reviewRequests=asking())
        self.refresh()
        page = self.visit()
        self.row(page, 2).locator(".move-button").click()
        expect(page.locator(".move-button")).to_have_count(0)
        self.row(page, 4).locator(".ask-again").click()
        expect(page.locator(".ask-again")).to_have_count(0)
        self.row(page, 3).locator(".merge-button").click()
        page.get_by_role("button", name="Merge on GitHub").click()
        expect(self.row(page, 3)).to_have_count(0)
        self.assertEqual([(sent["operation"], sent["number"]) for sent in self.github.sent if sent.get("operation") in ("move", "merge")], [("move", 2), ("merge", 3)])
        self.assertEqual([sent["reviewers"] for sent in self.github.sent if "reviewers" in sent], [["alice"]])

    def test_comments_failing_checks_and_re_running_them_work_from_its_rows(self) -> None:
        self.mine(1, commits=rollup("FAILURE", actions_check("test", 7)))
        self.github.discuss(1, 100, "alice", "Why?")
        self.github.jobs[70], self.github.logs[70] = {"steps": [step("Test", "01", "05", "failure")]}, log(("02", "It failed"))
        self.refresh()
        page = self.visit()
        row = self.row(page, 1)
        row.locator(".comments-toggle").click()
        expect(row.locator(".comment-body")).to_have_text("Why?")
        row.locator(".checks-toggle").click()
        row.locator(".check-log summary").click()
        expect(row.locator(".check-log pre")).to_contain_text("It failed")
        with page.expect_response(lambda response: response.url.endswith("/rerun")):
            row.locator(".rerun").click()
        self.assertIn("repos/acme/app/actions/runs/7/rerun-failed-jobs", [sent.get("path") for sent in self.github.sent])

    def test_snooze_and_run_work_from_its_rows_with_the_actions_for_each(self) -> None:
        self.config = replace(self.config, agents=(Agent("claude", "true"),))
        self.serve()
        (self.tmp / "prompts" / "fix.md").write_text("---\nname: Fix it\nfor: issue\n---\nFix {{url}}")
        self.mine(1)
        self.issue(2, "ready-for-human")
        self.refresh()
        page = self.visit(height=2000)  # Nothing to scroll to: that closes the Run menu.
        offered = page.locator("#run-menu [data-action]:visible")
        with mock.patch("ghtracker.server.launch") as launched:
            self.row(page, 2).locator(".run").click()
            expect(offered).to_have_text(["Fix it"])
            offered.click()
            expect(page.locator("#toast")).to_contain_text("started claude on #2")
            self.row(page, 1).locator(".run").click()
            expect(offered).to_have_count(1)
            expect(offered).to_contain_text("Review PR")
            page.keyboard.press("Escape")
        self.assertEqual(launched.call_count, 1)
        for number in (1, 2):
            snooze(self.row(page, number).locator(".snooze"))
            expect(self.row(page, number)).to_have_count(0)
        expect(page.locator(".headline")).to_contain_text("all caught up")

    def test_the_keys_of_the_list_work_on_its_rows(self) -> None:
        self.mine(1)
        self.issue(2, "ready-for-human")
        self.refresh()
        page = self.visit()
        first, second = (self.row(page, number).locator(".line1 > .title") for number in (1, 2))
        page.keyboard.press("j")
        expect(first).to_be_focused()
        page.keyboard.press("j")
        expect(second).to_be_focused()
        page.keyboard.press("k")
        expect(first).to_be_focused()
        page.keyboard.press("m")
        expect(page.locator("dialog.merging")).to_be_visible()
        page.get_by_role("button", name="Not now").click()
        page.keyboard.press("/")
        expect(page.locator("#q")).to_be_focused()
        page.keyboard.type("issue 2")
        expect(self.row(page, 1)).to_be_hidden()
        page.keyboard.press("Escape")
        expect(self.row(page, 1)).to_be_visible()
        second.focus()
        page.keyboard.press("s")
        page.keyboard.press("Enter")
        expect(self.row(page, 2)).to_have_count(0)
        for key, address in (("2", "/?view=mine"), ("3", "/?view=reviews"), ("4", "/?view=issues"), ("1", "/")):
            page.keyboard.press(key)
            expect(page).to_have_url(f"http://127.0.0.1:{self.port}{address}")
        page.keyboard.press("j")
        page.keyboard.press("Enter")
        expect(page).to_have_url(re.compile("/review/acme/app/1$"))

    def test_coming_back_from_a_review_or_an_issue_goes_to_the_view_you_came_from(self) -> None:
        self.mine(1)
        self.issue(2, "ready-for-human", title="Fix it")
        self.refresh()
        page = self.visit()
        self.row(page, 1).locator(".title").click()
        page.locator("#header .back").click()
        expect(page).to_have_url(f"http://127.0.0.1:{self.port}/")
        expect(self.row(page, 1).locator(".title")).to_be_focused()
        self.row(page, 2).locator(".title").click()
        expect(page.locator("#header h1")).to_have_text("Fix it")
        page.get_by_role("link", name="← List").click()
        expect(page).to_have_url(f"http://127.0.0.1:{self.port}/")
        page.goto("/?view=mine")
        self.row(page, 1).locator(".title").click()
        back = page.locator("#header .back")
        expect(back).to_have_attribute("href", re.compile("view=mine"))  # Once the page's script ran.
        back.click()
        expect(page).to_have_url(f"http://127.0.0.1:{self.port}/?view=mine")

    def test_a_tag_opens_its_section_in_its_view(self) -> None:
        self.mine(1)
        self.mine(2, isDraft=True)
        self.refresh()
        page = self.visit()
        self.row(page, 1).get_by_role("link", name="Ready to merge").click()
        expect(page).to_have_url(f"http://127.0.0.1:{self.port}/?view=mine&section=ready")
        expect(page.locator('.tile[data-lane="ready"]')).to_have_attribute("aria-pressed", "true")
        expect(page.locator('.lane[data-lane="draft"]')).to_be_hidden()

    def test_when_nothing_needs_you_its_link_leads_to_what_waits_on_others(self) -> None:
        self.mine(1, mergeStateStatus="BLOCKED", reviewDecision="REVIEW_REQUIRED", reviewRequests=asking({"login": "alice"}))
        self.refresh()
        page = self.visit()
        expect(page.locator(".headline")).to_have_text("You're all caught up. Nothing needs you right now.")
        page.get_by_role("link", name="1 pull request").click()
        expect(page.locator('.lane[data-lane="waiting"]')).to_have_attribute("open", "")
        expect(self.row(page, 1)).to_be_visible()

    def test_the_issues_come_once_they_are_fetched(self) -> None:
        self.mine(1)
        self.issue(2, "ready-for-human")
        may_answer = threading.Event()
        self.addCleanup(may_answer.set)
        self.github.on_issues_read = lambda: may_answer.wait(30)
        page = self.visit()  # The very first fetch: the page doesn't wait for the issues.
        expect(self.row(page, 1)).to_be_visible()
        expect(page.locator("main")).to_contain_text("Fetching your issues…")
        may_answer.set()
        expect(self.row(page, 2)).to_be_visible(timeout=30_000)  # The page reloads itself.
        expect(page.locator("main")).not_to_contain_text("Fetching your issues…")

    def test_a_long_to_triage_starts_folded_and_its_issues_can_be_ticked(self) -> None:
        plan = part_of(1000, total=2, title="The plan")
        for number in range(1, 103):
            self.issue(number, **plan if number <= 2 else {})
        self.refresh()
        page = self.visit()
        lane = page.locator('.lane[data-lane="need-triage"]')
        expect(lane.locator("li")).to_have_count(0)
        lane.locator("> summary").click()
        expect(lane.locator(".issue")).to_have_count(102)
        bar = page.get_by_role("region", name="Ticked issues")
        lane.get_by_role("checkbox", name="The plan").check()
        expect(bar).to_contain_text("2 ticked")
        lane.get_by_role("checkbox", name="Issue 5", exact=True).check()
        expect(bar).to_contain_text("3 ticked")
        bar.get_by_role("combobox").select_option("ready-for-agent")
        expect(bar).to_be_hidden()
        expect(page.locator(".headline")).to_have_text("99 pull requests and issues need you.")

    def test_it_fits_every_width_with_the_four_views_on_two_rows_of_two_on_a_phone(self) -> None:
        self.mine(1, title="A title that goes on and on, long enough to fill more than one line of a phone")
        self.theirs_too()
        self.issue(3)
        self.issue(4, "ready-for-human")
        self.refresh()
        page = self.visit()
        for width in (1440, 1024, 768, 390):
            page.set_viewport_size({"width": width, "height": 900})
            for address in ("/", "/?view=mine", "/?view=reviews", "/?view=issues"):
                with self.subTest(width=width, address=address):
                    page.goto(address)
                    self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), width)
                    boxes = [box for box in (view.bounding_box() for view in page.locator(".view").all()) if box]
                    tops = [round(box["y"]) for box in boxes]
                    if width < 480:
                        self.assertEqual(tops, [tops[0], tops[0], tops[2], tops[2]])
                        self.assertGreater(tops[2], tops[0])
                    else:
                        self.assertEqual(len(set(tops)), 1)

    def test_the_first_row_is_near_the_top(self) -> None:
        self.mine(1)
        self.theirs_too()
        self.issue(3)
        self.refresh()
        page = self.visit()
        expect(page.locator("#stats")).not_to_have_attribute("open", "")
        box = page.locator("main .title").first.bounding_box()
        assert box
        self.assertLessEqual(box["y"], 420)


class ReplyTests(FileCase, DraftCase, MergeCase):
    """Replying to a comment that waits, under it on the list. #7 is by bob, who answered you in a thread and mentions you in the
    conversation; #8, by you, got a question on a line; and alice said two things on the issue #11."""

    def setUp(self) -> None:
        super().setUp()
        know(self.github)
        self.github.discuss(7, 100, ME, "Why?")
        self.github.discuss(7, 100, "bob", "Because")
        self.github.converse(7, "bob", f"Ready for another look, @{ME}?")
        self.mine(8)
        self.github.discuss(8, 200, "alice", "Is this needed?")
        self.add_issue(11, title="Broken sync")
        self.add_issue_page(11, title="Broken sync")
        for text in ("It fails here too", "Any news?"):
            self.github.comment_on_issue("acme/app", 11, "alice", text)
        self.refresh()
        self.notified.clear()
        self.errors: list[str] = []
        self.addCleanup(lambda: self.assertEqual(self.errors, []))

    def visit(self, address: str = "/?view=reviews", width: int = 1440, height: int = 900) -> Page:
        """Without tips, which would cover what is clicked."""
        context = self.browser.new_context(base_url=f"http://127.0.0.1:{self.port}", viewport={"width": width, "height": height})
        self.addCleanup(context.close)
        context.add_init_script("localStorage.setItem('ght-tips-off', '1')")
        page = context.new_page()
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.on("console", lambda message: self.errors.append(message.text) if "Content Security Policy" in message.text else None)
        page.on("dialog", lambda dialog: dialog.accept())
        page.goto(address)
        return page

    def row(self, page: Page, number: int) -> Locator:
        return page.locator(f'[data-ref="acme/app#{number}"]')

    def comment(self, page: Page, text: str) -> Locator:
        return page.locator(".comments > li", has_text=text)

    def reply_button(self, page: Page, text: str) -> Locator:
        return self.comment(page, text).locator(".reply")

    def reply(self, page: Page, number: int, to: str, text: str = "") -> Locator:
        """Opens the box under that comment, and writes in it, if anything. Returns the box's form."""
        if not self.comment(page, to).is_visible():
            self.row(page, number).locator(".comments-toggle").click()
        self.reply_button(page, to).click()
        form = self.comment(page, to).locator("form.replying")
        expect(form.locator("textarea")).to_be_focused()
        if text:
            form.locator("textarea").fill(text)
            expect(form.locator(".saved")).to_have_text(SAVED)
        return form

    def press_send(self, form: Locator) -> None:
        form.locator("[type=submit]").click()

    def reloads(self, page: Page, act: Callable[[], object]) -> None:
        self.mark(page)
        act()
        expect(page.locator("body:not([data-is-same])")).to_have_count(1)
        page.wait_for_load_state()

    def sent_to(self) -> list[tuple[str, str]]:
        return [(sent["path"].removeprefix("repos/acme/app/"), sent["body"]) for sent in self.github.sent]

    def texts(self, number: int) -> dict[str, str]:
        return dict(self.app.drafts.of("acme/app", number).texts)

    # Where it goes.

    def test_it_answers_in_the_thread_or_in_the_conversation_from_every_view(self) -> None:
        for view, number, to, address in (
            ("/?view=reviews", 7, "Because", "pulls/7/comments/100/replies"),
            ("/", 7, "another look", "issues/7/comments"),
            ("/?view=mine", 8, "Is this needed?", "pulls/8/comments/200/replies"),
            ("/?view=issues", 11, "Any news?", "issues/11/comments"),
        ):
            with self.subTest(view):
                self.github.sent.clear()
                page = self.visit(view)
                form = self.reply(page, number, to, "On it")
                expect(form.locator("textarea")).to_have_attribute("placeholder", {100: "", 7: "Comment on the pull request, in Markdown", 11: "Comment on the issue, in Markdown"}[number] if "issues/" in address else "Reply in the thread, in Markdown")
                self.reloads(page, lambda: self.press_send(form))
                self.assertEqual(self.sent_to(), [(address, "On it")])
                expect(self.comment(page, to)).to_have_count(0)
        self.assertEqual((self.notified, self.texts(7), self.texts(8), self.texts(11)), ([], {}, {}, {}))

    def test_the_row_leaves_the_section_once_nothing_waits(self) -> None:
        self.github.converse(8, "alice", "And the tests?")
        self.refresh()
        self.notified.clear()
        page = self.visit("/?view=mine")
        for to, lane in (("Is this needed?", "reply"), ("And the tests?", "ready")):
            expect(page.locator('.lane[data-lane="reply"] [data-ref]')).to_have_count(1)
            self.reply(page, 8, to, "Fine").locator("textarea").press("ControlOrMeta+Enter")
            expect(self.comment(page, to)).to_have_count(0)
            expect(page.locator(f'.lane[data-lane="{lane}"] [data-ref]')).to_have_count(1)
        expect(self.row(page, 8).locator(".comments-toggle")).to_have_count(0)
        self.store.refresh()
        self.assertEqual(self.notified, [])

    def test_a_reply_to_the_description_of_an_issue_is_a_comment(self) -> None:
        self.add_involving_issue(3, bodyText=f"Can you look, @{ME}?", repo="other/tool", title="Elsewhere")
        self.refresh()
        page = self.visit("/?view=issues")
        page.locator('[data-ref="other/tool#3"] .comments-toggle').click()
        self.reply_button(page, "Can you look").click()
        page.locator(".replying textarea").fill("Yes")
        page.keyboard.press("ControlOrMeta+Enter")
        expect(self.comment(page, "Can you look")).to_have_count(0)
        self.assertEqual([(sent["path"], sent["body"]) for sent in self.github.sent], [("repos/other/tool/issues/3/comments", "Yes")])

    def test_it_is_only_offered_where_github_takes_it(self) -> None:
        self.github.discuss(8, 200, "alice", "Well?", viewerCanReply=False)
        self.github.nodes[7]["locked"] = True
        self.github.nodes[7]["repository"] = repository("acme/app") | {"viewerPermission": "READ"}
        self.refresh()
        page = self.visit()
        self.row(page, 7).locator(".comments-toggle").click()
        expect(self.reply_button(page, "another look")).to_have_count(0)
        expect(self.reply_button(page, "Because")).to_be_visible()
        page.goto("/?view=mine")
        self.row(page, 8).locator(".comments-toggle").click()
        expect(self.comment(page, "Well?")).to_be_visible()
        expect(self.reply_button(page, "Well?")).to_have_count(0)

    # The draft.

    def test_the_draft_is_the_one_of_the_review_s_page(self) -> None:
        self.save("PRRT_100", "From the review")
        self.save("comment", "There too")
        page = self.visit()
        form = self.reply(page, 7, "Because")
        expect(form.locator("textarea")).to_have_value("From the review")
        form.locator("textarea").fill("From the list")
        expect(form.locator(".saved")).to_have_text(SAVED)
        general = self.reply(page, 7, "another look")
        expect(general.locator("textarea")).to_have_value("There too")
        self.assertEqual(self.texts(7), {"PRRT_100": "From the list", "comment": "There too"})
        review = self.visit("/review/acme/app/7")
        expect(review.locator(".thread textarea")).to_have_value("From the list")
        expect(review.locator("#general textarea")).to_have_value("There too")

    def test_the_draft_is_the_one_of_the_issue_s_page_and_of_all_its_comments(self) -> None:
        page = self.visit("/?view=issues")
        self.reply(page, 11, "It fails here too", "From the list")
        issue = self.visit("/issue/acme/app/11")
        expect(issue.locator("#answer textarea")).to_have_value("From the list")
        issue.locator("#answer textarea").fill("From its page")
        expect(issue.locator("#answer .saved")).to_have_text(SAVED)
        page.keyboard.press("Escape")
        expect(page.locator(".replying")).to_be_hidden()
        form = self.reply(page, 11, "Any news?")  # The same box, which reads it again.
        expect(form.locator("textarea")).to_have_value("From its page")
        self.reply_button(page, "It fails here too").click()
        expect(self.comment(page, "It fails here too").locator("textarea")).to_be_focused()
        expect(page.locator(".replying")).to_have_count(1)
        expect(page.locator(".replying textarea")).to_have_value("From its page")
        self.reloads(page, lambda: page.keyboard.press("ControlOrMeta+Enter"))
        self.assertEqual(self.sent_to(), [("issues/11/comments", "From its page")])

    def test_what_you_type_right_before_leaving_is_kept(self) -> None:
        page = self.visit()
        for text, address in (("One", "/?view=reviews"), ("Two", "/review/acme/app/7")):
            self.reply(page, 7, "Because").locator("textarea").fill(text)
            page.goto(address)
            self.wait_for(page, lambda: self.texts(7) == {"PRRT_100": text})
            page.wait_for_timeout(500)  # It may load itself again.

    def test_a_damaged_draft_is_said_and_nothing_opens(self) -> None:
        self.save("PRRT_100", "Mine")
        self.rewrite("drafts", lambda content: "{", 7)
        page = self.visit()
        self.row(page, 7).locator(".comments-toggle").click()
        self.reply_button(page, "Because").click()
        expect(page.locator("#toast")).to_be_visible()
        expect(page.locator(".replying:not([hidden])")).to_have_count(0)

    # The focus and the keys.

    def test_the_focus_goes_into_the_box_and_back(self) -> None:
        page = self.visit("/?view=reviews&q=acme")
        closes: tuple[Callable[[], None], ...] = (lambda: page.keyboard.press("Escape"), lambda: page.get_by_role("button", name="Close").click())
        for close in closes:
            form = self.reply(page, 7, "Because", "Half a thought")
            expect(self.reply_button(page, "Because")).to_be_hidden()
            close()
            expect(form).to_be_hidden()
            expect(self.reply_button(page, "Because")).to_be_focused()
        expect(page.locator("#q")).to_have_value("acme")  # Esc clears the filter elsewhere.
        self.assertEqual((self.texts(7), self.github.sent), ({"PRRT_100": "Half a thought"}, []))

    def test_escape_closes_it_from_its_toolbar_and_its_preview_too(self) -> None:
        page = self.visit()
        for name in ("Bold", "Preview"):
            form = self.reply(page, 7, "Because", "Half a thought")
            if name == "Preview":
                form.get_by_role("tab", name=name).click()
                expect(form.locator(".preview .markdown")).to_be_visible()
            else:
                self.tool(form, name).focus()
            page.keyboard.press("Escape")
            expect(form).to_be_hidden()
            expect(self.reply_button(page, "Because")).to_be_focused()

    def test_the_list_s_keys_are_only_letters_in_it(self) -> None:
        page = self.visit()
        form = self.reply(page, 7, "Because")
        page.keyboard.type("jksm1234?/")
        expect(form.locator("textarea")).to_have_value("jksm1234?/")
        expect(form.locator("textarea")).to_be_focused()
        expect(page.locator("dialog[open]")).to_have_count(0)
        self.assertTrue(page.url.endswith("view=reviews"))

    def test_once_sent_it_goes_to_the_next_comment_then_to_the_next_row(self) -> None:
        self.add_pull(9, self.origin.head, title="Next")
        self.refresh()
        page = self.visit(height=500)
        form = self.reply(page, 7, "Because", "I see")
        self.reloads(page, lambda: form.locator("textarea").press("ControlOrMeta+Enter"))
        expect(self.reply_button(page, "another look")).to_be_focused()
        expect(self.reply_button(page, "another look")).to_be_in_viewport()
        page.keyboard.press("Enter")
        expect(page.locator(".replying textarea")).to_be_focused()
        page.keyboard.type("Looking")
        self.reloads(page, lambda: page.keyboard.press("ControlOrMeta+Enter"))
        expect(self.row(page, 9).locator(".line1 > .title")).to_be_focused()
        expect(self.row(page, 9).locator(".line1 > .title")).to_be_in_viewport()

    def test_the_focus_stays_where_you_went_while_it_was_sent(self) -> None:
        page = self.visit("/")
        held: list[Route] = []
        page.route(re.compile(r"/reply$"), held.append)
        first = self.reply(page, 7, "Because", "I see")
        first.locator("textarea").press("ControlOrMeta+Enter")
        expect(first.locator("[type=submit]")).to_have_text("Sending…")
        second = self.reply(page, 8, "Is this needed?", "Ye")
        self.mark(page)
        held[0].continue_()
        expect(self.comment(page, "Because").locator(".replied")).to_have_text("Sent")
        page.keyboard.type("s")
        expect(second.locator("textarea")).to_have_value("Yes")
        expect(page.locator("#refresh")).to_have_text("Show new data")
        expect(page.locator("body[data-is-same]")).to_have_count(1)

    # When the page reloads.

    def test_it_never_reloads_while_a_box_is_open(self) -> None:
        self.add_pull(9, self.origin.head, title="Next")
        self.refresh()
        page = self.visit()
        self.mark(page)
        form = self.reply(page, 7, "Because", "Half a thought")
        self.add_pull(10, self.origin.head, title="New")
        self.refresh()
        self.come_back(page)
        expect(page.locator("#refresh")).to_have_text("Show new data")
        page.locator("#refresh").click()
        expect(page.locator("#toast")).to_contain_text("You’re replying to a comment")
        self.row(page, 9).locator(".snooze").click()
        expect(page.locator("#toast")).to_be_hidden()
        page.get_by_role("menuitem", name="Until something new").click()
        expect(page.locator("#toast")).to_contain_text("You’re replying to a comment")
        page.wait_for_timeout(300)
        expect(page.locator("body[data-is-same]")).to_have_count(1)
        expect(form.locator("textarea")).to_have_value("Half a thought")
        form.get_by_role("button", name="Close").click()
        expect(form).to_be_hidden()
        self.reloads(page, page.locator("#refresh").click)
        expect(self.row(page, 10)).to_be_visible()

    def test_it_never_reloads_while_it_is_sent(self) -> None:
        page = self.visit()
        held: list[Route] = []
        page.route(re.compile(r"/reply$"), held.append)
        form = self.reply(page, 7, "Because", "I see")
        self.press_send(form)
        expect(form.locator("[type=submit]")).to_have_text("Sending…")
        expect(form.locator("textarea")).not_to_be_editable()
        self.mark(page)
        page.keyboard.press("Escape")  # It stays open too.
        self.row(page, 7).locator(".comments-toggle").click()  # Even out of sight.
        self.add_pull(10, self.origin.head, title="New")
        self.refresh()
        self.come_back(page)
        expect(page.locator("#refresh")).to_have_text("Show new data")
        page.locator("#refresh").click()
        expect(page.locator("#toast")).to_contain_text("You’re replying to a comment")
        expect(page.locator("body[data-is-same]")).to_have_count(1)
        self.reloads(page, lambda: held[0].continue_())
        self.assertEqual(self.sent_to(), [("pulls/7/comments/100/replies", "I see")])

    # Never twice, and never lost.

    def test_however_many_times_you_ask(self) -> None:
        page = self.visit()
        asked: list[str] = []
        page.on("request", lambda request: asked.append(request.url) if re.search(r"/(reply|comment)$", request.url) else None)
        form = self.reply(page, 7, "Because", "I see")
        self.reloads(page, form.locator("[type=submit]").dblclick)
        self.reply(page, 7, "another look").locator("textarea").fill("Looking")

        def press_twice() -> None:
            page.keyboard.press("ControlOrMeta+Enter")
            page.keyboard.press("ControlOrMeta+Enter")

        self.reloads(page, press_twice)
        self.assertEqual((self.sent_to(), len(asked)), ([("pulls/7/comments/100/replies", "I see"), ("issues/7/comments", "Looking")], 2))

    def test_in_two_tabs(self) -> None:
        one, other = self.visit(), self.visit("/review/acme/app/7")
        other.locator(".thread .reply").click()
        other.locator(".thread textarea").fill("From the review")
        expect(other.locator(".thread .saved")).to_have_text(SAVED)
        form = self.reply(one, 7, "Because")
        other.locator(".thread [type=submit]").click()
        expect(other.locator(".thread textarea")).to_be_hidden()
        self.press_send(form)
        expect(form.locator(".refusal")).to_contain_text(OTHER_TAB)
        expect(form.locator("textarea")).to_have_value("From the review")
        form.locator("textarea").fill("From the list")
        expect(form.locator(".saved")).to_have_text(f"Not saved. {OTHER_TAB}")
        one.keyboard.press("Escape")  # It would be lost.
        expect(form).to_be_visible()
        self.assertEqual(self.sent_to(), [("pulls/7/comments/100/replies", "From the review")])

    def test_what_is_being_sent_already(self) -> None:
        arrived, answered = threading.Event(), threading.Event()

        def wait() -> None:
            arrived.set()
            answered.wait(30)

        page = self.visit()
        form = self.reply(page, 7, "Because", "I see")
        self.github.on_write = wait
        self.press_send(form)
        try:
            self.assertTrue(arrived.wait(30))
            page.reload()  # It is still being sent.
            form = self.reply(page, 7, "Because")
            expect(form.locator("textarea")).to_have_value("I see")
            self.press_send(form)
            expect(form.locator(".refusal")).to_contain_text(BEING_SENT)
        finally:
            answered.set()
        self.wait_for(page, lambda: not self.texts(7))
        self.press_send(form)
        expect(form.locator(".refusal")).to_contain_text(OTHER_TAB)
        self.assertEqual(self.sent_to(), [("pulls/7/comments/100/replies", "I see")])

    def test_a_refusal_keeps_it_and_links_to_the_page(self) -> None:
        for view, number, to, name in (("/?view=reviews", 7, "Because", "Open the review"), ("/?view=issues", 11, "Any news?", "Open the issue")):
            with self.subTest(view):
                self.github.refusal = "This conversation was locked"
                page = self.visit(view)
                form = self.reply(page, number, to, "On it")
                self.press_send(form)
                expect(form.locator(".refusal")).to_contain_text("GitHub refused it: ")
                expect(form.locator(".refusal")).to_contain_text("This conversation was locked")
                expect(form.locator("textarea")).to_have_value("On it")
                expect(form.locator("textarea")).to_be_focused()
                form.locator("textarea").fill("On it!")
                form.get_by_role("link", name=name).click()
                expect(page.locator(".thread textarea" if number == 7 else "#answer textarea")).to_have_value("On it!")
                self.assertEqual(self.github.sent, [])

    def test_a_lost_answer(self) -> None:
        self.lose("replies", "comments", arrives=False)
        page = self.visit()
        form = self.reply(page, 7, "Because", "I see")
        self.press_send(form)
        expect(form.locator(".refusal")).to_contain_text(NOT_FOUND)
        expect(form.locator("textarea")).to_have_value("I see")
        self.assertEqual(self.github.sent, [])
        self.lose("replies", "comments")
        self.reloads(page, lambda: self.press_send(form))  # It is there: it counts as sent.
        expect(self.comment(page, "Because")).to_have_count(0)
        self.assertEqual((self.sent_to(), self.texts(7)), ([("pulls/7/comments/100/replies", "I see")], {}))

    def test_without_a_connection(self) -> None:
        page = self.visit()
        form = self.reply(page, 7, "Because", "I see")
        self.github.down = NO_CONNECTION
        self.press_send(form)
        expect(form.locator(".refusal")).to_contain_text("GitHub can’t be reached")
        expect(form.locator("textarea")).to_have_value("I see")
        self.assertEqual((self.github.sent, self.texts(7)), ([], {"PRRT_100": "I see"}))

    def test_without_gh_tracker_then_after_a_restart(self) -> None:
        page = self.visit()
        self.row(page, 7).locator(".comments-toggle").click()
        self.stop()
        self.reply_button(page, "Because").click()
        expect(page.locator("#toast")).to_have_text(SILENT)
        self.restart()
        form = self.reply(page, 7, "Because", "I see")
        self.stop()
        self.press_send(form)
        expect(form.locator(".refusal")).to_have_text(SILENT)
        form.locator("textarea").fill("I see now")
        page.keyboard.press("Escape")
        expect(form.locator(".saved")).to_have_text(f"Not saved. {SILENT}")
        expect(form).to_be_visible()
        self.restart()
        self.reloads(page, lambda: self.press_send(form))
        self.assertEqual(self.sent_to(), [("pulls/7/comments/100/replies", "I see now")])

    # The box.

    def test_it_loads_what_it_takes_to_write_only_then(self) -> None:
        page = self.visit()
        loaded = "performance.getEntriesByType('resource').map(({ name }) => name.split('/assets/')[1]).filter((name) => name && name !== 'icon.svg')"
        self.row(page, 7).locator(".comments-toggle").click()
        self.assertEqual(page.evaluate(loaded), [])
        self.reply(page, 7, "Because")
        names = ["writing.css", "reading.js", "composing.js", "attaching.js", "completing.js", "writing.js", "replying.js"]
        self.assertEqual(page.evaluate(loaded), names)
        self.reply(page, 7, "another look")
        self.assertEqual(page.evaluate(loaded), names)

    def test_it_has_the_toolbar_the_suggestions_the_preview_and_images(self) -> None:
        page = self.visit("/?view=issues&q=sync")
        form = self.reply(page, 11, "Any news?")
        area = form.locator("textarea")
        self.select(area, "On it", "it")
        self.tool(form, "Bold").click()
        expect(area).to_have_value("On **it**")
        area.press("End")
        page.keyboard.type(" @")
        expect(page.locator(".completions [role=option]").first).to_be_visible()
        page.keyboard.press("Escape")
        expect(page.locator(".completions:popover-open")).to_have_count(0)
        expect(form).to_be_visible()
        expect(page.locator("#q")).to_have_value("sync")
        area.fill("See")
        self.paste(area, ("shot.png", "image/png", "pixels"))
        expect(area).to_have_value(re.compile(r"See.*!\[shot\]\(https://github.com/user-attachments/assets/", re.DOTALL))
        form.get_by_role("tab", name="Preview").click()
        expect(form.locator(".preview .markdown")).to_be_visible()

    def test_the_preview_looks_as_on_the_other_pages(self) -> None:
        html = '<div class="markdown"><h3>Steps</h3><ul><li>One</li></ul></div>'
        looks = []
        for address in ("/?view=issues", "/issue/acme/app/11"):
            page = self.visit(address)
            page.route("**/preview", lambda route: route.fulfill(json={"html": html}))
            box = self.reply(page, 11, "Any news?") if address == "/?view=issues" else page.locator("#answer")
            box.locator("textarea").fill("x")
            box.get_by_role("tab", name="Preview").click()
            expect(box.locator(".preview li")).to_be_visible()
            looks.append([box.locator(f".preview {tag}").evaluate("(el) => { const look = getComputedStyle(el); return [look.textTransform, el.matches('h3') || look.listStyleType, look.display, look.paddingLeft] }") for tag in ("h3", "ul", "li")])
        self.assertEqual(looks[0], looks[1])

    def test_a_file_on_its_way_keeps_the_page(self) -> None:
        release = self.hold()
        page = self.visit()
        form = self.reply(page, 7, "Because")
        self.paste(form.locator("textarea"), ("shot.png", "image/png", "pixels"))
        expect(form.locator(".attaching")).to_contain_text("shot.png")
        self.press_send(form)
        expect(form.locator(".refusal")).to_have_text(STILL)
        page.keyboard.press("Escape")
        expect(form).to_be_hidden()
        self.mark(page)
        page.locator("#refresh").click()
        expect(page.locator("#refresh")).to_have_text("Show new data")
        page.locator("#refresh").click()
        expect(page.locator("#toast")).to_contain_text("You’re replying to a comment")
        release()
        self.wait_for(page, lambda: "shot" in self.texts(7).get("PRRT_100", ""))
        expect(page.locator("body[data-is-same]")).to_have_count(1)
        expect(self.reply(page, 7, "Because").locator("textarea")).to_have_value(re.compile("shot"))

    def test_it_fits_and_can_be_read(self) -> None:
        self.github.refusal = "Locked"
        wide = "| " + " | ".join("column" for _ in range(40)) + " |"
        for view, number, to in (("/?view=reviews", 7, "Because"), ("/?view=issues", 11, "Any news?"), ("/", 8, "Is this needed?")):
            page = self.visit(view)
            form = self.reply(page, number, to, f"{wide}\n{'long' * 100}")
            self.press_send(form)
            expect(form.locator(".refusal")).to_be_visible()
            for width in (1440, 1024, 768, 390):
                for scheme in ("light", "dark"):
                    with self.subTest(view, width=width, scheme=scheme):
                        page.emulate_media(color_scheme=scheme, reduced_motion="reduce")
                        page.set_viewport_size({"width": width, "height": 800})
                        assert_fits(self, page, "#header h1")
                        for part in ("textarea", ".buttons button >> nth=0", "[type=submit]", ".refusal"):
                            self.assertTrue(form.locator(part).evaluate("(el) => { const { left, right } = el.getBoundingClientRect(); return left >= 0 && right <= innerWidth }"), part)
                        self.assertEqual(page.evaluate(TOO_FAINT), [])
