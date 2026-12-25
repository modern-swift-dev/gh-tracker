"""Notifications about pull requests that newly need you: what is sent after each fetch, on the server review_case.py
runs. How macOS shows them is checked by hand."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest import mock

from ghtracker.config import load_config
from ghtracker.server import keep_fetching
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
        self.github.refresh()
        return list(self.notified)

    def bodies(self, number: int = 1, **node: Any) -> list[str]:
        return [notification.body for notification in self.fetched(number, **node)]

    def test_one_that_starts_to_need_you_is_notified_once(self) -> None:
        self.mine()
        self.assertEqual(self.fetched(), [])
        self.assertEqual(self.fetched(**READY), [Notification("Mine 1", "Ready to merge\nacme/app#1", "/review/acme/app/1")])
        self.assertEqual(self.fetched(), [])
        self.assertEqual(self.bodies(commits=red(), mergeStateStatus="BLOCKED"), [])  # It already needed you.
        self.assertEqual(self.bodies(isDraft=True), [])
        self.assertEqual(self.bodies(isDraft=False), ["Checks failing\nacme/app#1"])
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

    def test_a_fetch_that_was_running_does_not_undo_what_you_did(self) -> None:
        """It read the pull request before."""
        self.mine(commits=red())
        self.fetched()
        failed = dict(self.github.nodes[1])
        with mock.patch.object(type(self.github), "is_refreshing", True):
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
        with mock.patch.object(self.github, "_ttl", 0):
            stop = keep_fetching(self.github, every=0.01)
            self.addCleanup(stop.set)
            deadline = time.monotonic() + 10
            while not self.github.has_cache() and time.monotonic() < deadline:
                time.sleep(0.01)
        self.assertIn("Mine 1", self.get("/")[1])

    def test_it_can_be_turned_off(self) -> None:
        env = Path(self.tmp / ".env")
        env.write_text("")
        self.assertTrue(load_config(env).notifications)
        env.write_text("GHT_NOTIFICATIONS=off\n")
        self.assertFalse(load_config(env).notifications)
        env.write_text("GHT_NOTIFICATIONS=maybe\n")
        with self.assertRaises(ValueError):
            load_config(env)
