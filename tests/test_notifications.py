"""Notifications about pull requests that newly need you: what is sent after each fetch, on the server review_case.py
runs. How macOS shows them is checked by hand."""

from __future__ import annotations

import json
import re
import threading
import time
from contextlib import redirect_stderr
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from html import unescape
from io import StringIO
from pathlib import Path
from typing import Any
from unittest import mock

from ghtracker.config import load_config
from ghtracker.server import LocalServer, _handler, keep_fetching
from ghtracker.watch import Notification

from .review_case import ME, ReviewCase, user
from .test_triage import actions_check, asking, comment, requested, review, rollup

READY: dict[str, Any] = {"mergeStateStatus": "CLEAN", "reviewDecision": "APPROVED"}
UNKNOWN: dict[str, Any] = {"mergeable": "UNKNOWN", "mergeStateStatus": "UNKNOWN"}


def red() -> dict[str, Any]:
    return rollup("FAILURE", actions_check("test", 7))


class NotificationTests(ReviewCase):
    def setUp(self) -> None:
        super().setUp()
        self.commit = self.origin.open_pull(1, self.origin.commit_aside({"a.txt": "a\n"}))

    def mine(self, number: int = 1, **node: Any) -> None:
        self.add_pull(number, self.commit, "author:@me", author=user(ME), title=f"Mine {number}", **node)

    def theirs(self, number: int = 1, search: str = "review-requested:@me", **node: Any) -> None:
        node = {"reviewRequests": asking({"login": ME})} | node
        self.add_pull(number, self.commit, search, title=f"Theirs {number}", **node)

    def fetched(self, number: int = 1, **node: Any) -> list[Notification]:
        """What is sent by a fetch, once GitHub says that of the pull request."""
        self.github.nodes[number] |= node
        self.notified.clear()
        self.store.refresh()
        return list(self.notified)

    def bodies(self, number: int = 1, **node: Any) -> list[str]:
        return [notification.body for notification in self.fetched(number, **node)]

    def test_one_that_starts_to_need_you_is_notified_once(self) -> None:
        self.mine()
        self.assertEqual(self.fetched(), [])
        self.assertEqual(self.fetched(**READY), [Notification("Mine 1", "Ready to merge\nacme/app#1", "/review/acme/app/1")])
        self.assertEqual(self.fetched(), [])
        self.assertEqual(self.bodies(isDraft=True), [])
        self.assertEqual(self.bodies(isDraft=False, commits=red(), mergeStateStatus="BLOCKED"), ["Checks failing\nacme/app#1"])
        self.theirs(2)
        self.assertEqual(self.bodies(2), ["Review requested\nacme/app#2"])

    def test_the_first_fetch_after_a_start_is_silent(self) -> None:
        self.mine(**READY)
        self.assertEqual(self.fetched(), [])
        self.serve()
        self.theirs(2)
        self.assertEqual(self.fetched(), [])

    def test_one_that_already_needed_you_is_notified_for_what_is_said_and_asked(self) -> None:
        self.mine(commits=red())
        self.fetched()
        self.assertEqual(self.bodies(headRefOid="c9", updatedAt="2026-12-24T10:00:00Z"), [])  # More commits alone.
        self.assertEqual(self.bodies(comments={"nodes": [comment("alice")]}), ["Comment by @alice\nacme/app#1"])
        self.assertEqual(self.bodies(), [])
        self.assertEqual(self.bodies(reviews={"nodes": [review("alice", "CHANGES_REQUESTED")]}), ["Review by @alice: changes requested\nacme/app#1"])
        bots: dict[str, Any] = {"comments": {"nodes": [comment("alice"), comment("codecov", kind="Bot")]}, "reviews": {"nodes": [review("alice", "CHANGES_REQUESTED"), review("lint", "COMMENTED", kind="Bot")]}}
        self.assertEqual(self.bodies(1, **bots), [])

        self.theirs(2, timelineItems={"nodes": [requested("2026-12-20T10:00:00Z", ME)]})
        self.fetched(2)
        self.assertEqual(self.bodies(2, timelineItems={"nodes": [requested("2026-12-20T10:00:00Z", ME), requested("2026-12-21T10:00:00Z", "carol")]}), [])
        self.assertEqual(self.bodies(2, timelineItems={"nodes": [requested("2026-12-20T10:00:00Z", ME), requested("2026-12-22T10:00:00Z", ME)]}), ["Review requested\nacme/app#2"])
        replying: dict[str, Any] = {"reviews": {"nodes": [review("bob", "COMMENTED"), review(ME, "COMMENTED")]}}  # What GitHub makes of the author's replies, and your own.
        self.assertEqual(self.bodies(2, **replying), [])

    def test_one_that_already_needed_you_is_notified_when_it_fails_or_becomes_ready(self) -> None:
        self.mine(commits=red())
        self.fetched()
        green: dict[str, Any] = {"commits": rollup("SUCCESS", actions_check("test", 7, "SUCCESS"))}
        self.assertEqual(self.bodies(**green | READY), ["Ready to merge\nacme/app#1"])  # You pushed, and nothing was fetched meanwhile.
        self.assertEqual(self.bodies(), [])
        self.assertEqual(self.bodies(commits=red(), mergeStateStatus="BLOCKED"), ["Checks failing\nacme/app#1"])
        self.assertEqual(self.bodies(headRefOid="c9"), [])  # They fail again.
        self.assertEqual(self.bodies(mergeable="CONFLICTING", mergeStateStatus="DIRTY"), [])  # Another section, but not one of those two.

    def test_a_conflict_that_github_works_out_again_is_silent(self) -> None:
        """Failing checks show meanwhile."""
        conflict: dict[str, Any] = {"mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY"}
        self.mine(commits=red(), **conflict)
        self.fetched()
        self.assertEqual(self.bodies(**UNKNOWN), [])
        self.assertEqual(self.bodies(**conflict), [])
        self.assertEqual(self.bodies(mergeable="MERGEABLE", mergeStateStatus="BLOCKED"), ["Checks failing\nacme/app#1"])

    def test_answering_what_hid_that_it_is_ready_is_silent(self) -> None:
        self.mine(**READY)
        self.github.discuss(1, 100, "alice", "Why?")
        self.fetched()
        self.assertEqual(self.post("/review/acme/app/1/resolve", {"thread": "PRRT_100", "resolved": True})[0], 200)
        self.assertIn("lane-ready", self.get("/")[1])
        self.assertEqual(self.bodies(), [])

    def test_a_snoozed_one_is_silent_until_it_comes_back(self) -> None:
        self.mine(commits=red())
        self.fetched()
        address = {"url": "https://github.com/acme/app/pull/1"}
        self.post("/snooze", address)
        self.assertEqual(self.bodies(), [])
        self.assertEqual(self.bodies(headRefOid="c9"), ["Checks failing\nacme/app#1"])
        self.post("/snooze", address)
        self.assertEqual(self.bodies(), [])
        self.post("/wake", address)
        self.assertEqual(self.bodies(), [])  # You did it.

    def test_a_snoozed_conflict_that_github_works_out_again_is_silent(self) -> None:
        conflict: dict[str, Any] = {"mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY"}
        self.mine(commits=red(), **conflict)
        self.fetched()
        self.assertEqual(self.post("/snooze", {"url": "https://github.com/acme/app/pull/1"})[0], 200)
        self.assertEqual(self.bodies(**UNKNOWN), [])
        self.assertEqual(self.bodies(**conflict), [])

    def test_what_you_do_is_silent_and_what_comes_of_it_is_not(self) -> None:
        self.mine(commits=red())
        self.fetched()
        self.assertEqual(self.post("/review/acme/app/1/rerun", {})[0], 200)
        self.assertEqual(self.bodies(), [])
        self.assertEqual(self.bodies(commits=red()), ["Checks failing\nacme/app#1"])

        self.mine(2)
        self.github.discuss(2, 100, "alice", "Why?", isResolved=True)
        self.fetched(2)
        self.assertEqual(self.post("/review/acme/app/2/resolve", {"thread": "PRRT_100", "resolved": False})[0], 200)
        self.assertIn("lane-reply", self.get("/")[1])
        self.assertEqual(self.bodies(2), [])

    def test_what_others_say_while_you_act_is_news(self) -> None:
        self.mine(commits=red())
        self.mine(2)
        self.fetched()
        self.github.nodes[1]["comments"] = {"nodes": [comment("alice")]}
        self.assertEqual(self.post("/review/acme/app/1/rerun", {})[0], 200)  # It reads the pull request again.
        self.assertEqual(self.bodies(), ["Comment by @alice\nacme/app#1"])
        self.assertEqual(self.bodies(), [])

    def test_what_you_do_before_a_fetch_tells_its_news_does_not_hide_it(self) -> None:
        """It is on the page already, while the statistics are still being fetched."""
        for part, body, told in (
            ("viewed", {"file": "a.txt", "viewed": True}, ["Checks failing\nacme/app#1"]),  # Nothing on the list changes.
            ("comment", {"body": "Hello", "was": [""]}, []),
        ):
            with self.subTest(part):
                self.github.nodes.clear()
                self.github.listed["author:@me"].clear()
                self.mine(mergeStateStatus="BLOCKED", reviewDecision="REVIEW_REQUIRED")
                self.fetched()
                with mock.patch.object(self.store, "on_page_saved", lambda: self.post(f"/review/acme/app/1/{part}", body)):
                    self.assertEqual(self.bodies(commits=red()), told)
                self.assertEqual(told + self.bodies(), ["Checks failing\nacme/app#1"])

    def test_a_fetch_that_was_running_does_not_undo_what_you_did(self) -> None:
        """It read the pull request before."""
        self.mine(commits=red())
        self.fetched()
        failed = dict(self.github.nodes[1])
        with mock.patch.object(type(self.store), "is_refreshing", True):
            self.post("/review/acme/app/1/rerun", {})
        running, self.github.nodes[1] = self.github.nodes[1], failed
        self.assertEqual(self.bodies(), [])
        self.assertEqual(self.bodies(**running), [])
        self.assertEqual(self.bodies(commits=red()), ["Checks failing\nacme/app#1"])

    def test_mergeability_that_comes_and_goes_is_silent(self) -> None:
        optional = {"mergeStateStatus": "UNSTABLE", "reviewDecision": "APPROVED", "commits": red(), "autoMergeRequest": {"enabledAt": "2026-12-20T10:00:00Z"}}
        self.mine(**READY)
        self.mine(2, mergeable="CONFLICTING", mergeStateStatus="DIRTY")
        self.mine(3, **optional)
        self.mine(4, **READY | UNKNOWN)  # Unknown from the start.
        self.fetched()
        for number in (1, 2, 3):
            self.github.nodes[number] |= UNKNOWN
        self.assertEqual(self.fetched(4, **READY, mergeable="MERGEABLE"), [])
        self.github.nodes[1] |= READY | {"mergeable": "MERGEABLE"}
        self.github.nodes[2] |= {"mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY"}
        self.assertEqual(self.fetched(3, mergeable="MERGEABLE", **optional), [])

    def test_mergeability_that_is_known_at_last_is_notified(self) -> None:
        self.mine()
        self.mine(2, commits=red())
        self.fetched()
        self.assertEqual(self.bodies(**UNKNOWN), [])
        self.assertEqual(self.bodies(mergeable="CONFLICTING"), ["Needs rebase\nacme/app#1"])
        self.assertEqual(self.bodies(2, commits=rollup("PENDING", actions_check("test", 7, None, running=True)), **UNKNOWN), [])
        self.assertEqual(self.bodies(2, commits=red()), ["Checks failing\nacme/app#2"])

    def test_a_download_that_fails_and_comes_back_is_silent(self) -> None:
        self.theirs()
        self.github.failing_search = "review-requested:@me"  # From the start.
        self.fetched()
        self.github.failing_search = None
        self.assertEqual(self.bodies(), [])
        self.github.failing_search = "review-requested:@me"
        (self.build / "review-requested.json").unlink()  # As when gh-tracker's query changed.
        self.assertEqual(self.bodies(), [])
        self.github.failing_search = None
        self.assertEqual(self.bodies(), [])
        self.theirs(2)
        self.assertEqual(self.bodies(2), ["Review requested\nacme/app#2"])

    def test_your_teams_coming_back_is_silent(self) -> None:
        self.github.teams = None
        self.theirs(reviewRequests=asking({"login": ME}, {"slug": "core", "organization": {"login": "acme"}}), timelineItems={"nodes": [requested("2026-12-20T10:00:00Z", team="acme/core")]})
        self.fetched()
        self.github.teams = ["core"]
        self.assertEqual(self.bodies(), [])

    def test_several_are_in_one_notification(self) -> None:
        self.mine()
        self.fetched()
        self.theirs(2)
        self.assertEqual(self.fetched(**READY), [Notification("2 pull requests need you", "Mine 1: ready to merge\nTheirs 2: review requested", "/")])
        self.theirs(3)
        self.theirs(4)
        self.assertEqual([notification.path for notification in self.fetched(3)], ["/?view=reviews"])  # The list that has them.

    def test_only_what_the_page_shows_by_default_is_notified(self) -> None:
        old, recent = (f"{datetime.now(UTC) - timedelta(days=days):%Y-%m-%dT%H:%M:%SZ}" for days in (40, 2))
        self.mine()
        self.fetched()
        mention = {"comments": {"nodes": [comment("bob", body=f"@{ME}?")]}, "reviewRequests": {"nodes": []}}
        self.theirs(2, "involves:@me", updatedAt=old, **mention)
        self.assertEqual(self.bodies(2), [])
        self.assertEqual(self.bodies(2, updatedAt=recent), ["Replies to you\nacme/app#2"])

    def test_the_server_fetches_with_no_page_open(self) -> None:
        self.mine(**READY)
        with mock.patch.object(self.store, "_ttl", 0):
            stop = keep_fetching(self.store, every=0.01)
            self.addCleanup(stop.set)
            deadline = time.monotonic() + 10
            while not self.store.has_cache() and time.monotonic() < deadline:
                time.sleep(0.01)
        self.assertIn("Mine 1", self.get("/")[1])

    def test_the_server_goes_on_fetching_after_an_error(self) -> None:
        check, errors = self.store.refresh_in_background_if_stale, iter([OSError("Too many open files")])

        def failing_once() -> bool:
            for error in errors:
                raise error
            return check()

        self.mine(**READY)
        printed = StringIO()
        with mock.patch.object(self.store, "refresh_in_background_if_stale", failing_once), redirect_stderr(printed):
            stop = keep_fetching(self.store, every=0.01)
            self.addCleanup(stop.set)
            deadline = time.monotonic() + 10
            while not self.store.has_cache() and time.monotonic() < deadline:
                time.sleep(0.01)
            stop.set()
        self.assertTrue(self.store.has_cache())
        self.assertIn("Too many open files", printed.getvalue())

    def test_it_can_be_turned_off(self) -> None:
        env = Path(self.tmp / "config.env")
        env.write_text("")
        self.assertTrue(load_config(env).notifications)
        env.write_text("GHT_NOTIFICATIONS=off\n")
        self.assertFalse(load_config(env).notifications)
        env.write_text("GHT_NOTIFICATIONS=maybe\n")
        with self.assertRaises(ValueError):
            load_config(env)


class ProblemTests(ReviewCase):
    """Why notifications can't be shown, in the page."""

    def problem(self) -> str:
        """What the page says once the notifier is done, as the status it asks for does."""
        _ = self.notified
        _, page = self.get("/")
        found = re.search(r'<p class="error" role="alert"><strong>Notifications can&#x27;t be shown.</strong> (.*?)</p>', page, re.DOTALL)
        said = unescape(found[1]) if found else ""
        self.assertEqual(json.loads(self.get("/status")[1])["problem"], said)
        return said

    def start(self) -> None:
        self.serve()
        assert self.app.notifier is not None
        self.app.notifier.check()
        self.store.refresh()

    def test_nothing_is_said_when_they_can_be(self) -> None:
        self.start()
        self.assertEqual(self.problem(), "")
        self.assertEqual((self.mac.compiled, self.notified), (1, []))

    def test_when_macos_does_not_allow_them(self) -> None:
        self.mac.answer = "denied"
        self.start()
        self.assertIn("System Settings > Notifications > gh-tracker", self.problem())
        self.assertIn("GHT_NOTIFICATIONS=off", self.problem())

    def test_when_the_developer_tools_are_missing(self) -> None:
        self.mac.has_tools = False
        self.start()
        self.assertIn("xcode-select --install", self.problem())

    def test_when_the_app_cannot_be_compiled_or_started(self) -> None:
        self.mac.compiler_error = "main.swift:4:1: error: no such module <'UserNotifications'>"
        self.start()
        self.assertIn(self.mac.compiler_error, self.problem())
        self.mac.compiler_error, self.mac.answer = "", ""
        self.get("/status")
        self.assertIn("stopped without an answer", self.problem())

    def test_one_that_was_refused_is_said_too(self) -> None:
        self.start()
        self.assertEqual(self.problem(), "")
        self.mac.answer = "denied"
        self.add_pull(1, self.origin.commit_aside({"a.txt": "a\n"}), reviewRequests=asking({"login": ME}))
        self.store.refresh()
        self.assertIn("System Settings", self.problem())

    def test_it_goes_away_once_they_can_be_shown_again(self) -> None:
        self.mac.answer = "denied"
        self.start()
        self.assertNotEqual(self.problem(), "")
        self.mac.answer = "allowed"
        self.assertEqual(json.loads(self.get("/status")[1])["problem"], "")
        self.assertEqual(self.problem(), "")

    def test_nothing_is_said_when_they_are_off(self) -> None:
        self.app = replace(self.app, notifier=None)
        self.stop()
        self.server = LocalServer(("127.0.0.1", self.port), _handler(self.app))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.store.refresh()
        self.assertEqual(self.problem(), "")
