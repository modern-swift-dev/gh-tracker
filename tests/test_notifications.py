"""Notifications about pull requests and issues that newly need you: what is sent after each fetch, on the server
review_case.py runs. How macOS shows them is checked by hand."""

from __future__ import annotations

import json
import re
import shutil
import threading
import time
from collections.abc import Callable
from contextlib import redirect_stderr
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from functools import partial
from html import unescape
from io import StringIO
from itertools import product
from pathlib import Path
from typing import Any
from unittest import mock

from ghtracker.config import load_config
from ghtracker.github.command import FetchError
from ghtracker.github.store import Snapshot
from ghtracker.server import LocalServer, _handler, keep_fetching
from ghtracker.snooze import Snoozed
from ghtracker.triage import is_gone_quiet, set_quiet_aside
from ghtracker.watch import Notification

from .review_case import ME, SAML, ReviewCase, shown_by, user
from .test_offline import NO_NAME
from .test_server import fetched_at, run, wait_for
from .test_triage import TODAY, actions_check, asking, assigned, blocked_by, comment, comments, commit, linked, part_of, requested, review, rollup, split_into, thread

READY: dict[str, Any] = {"mergeStateStatus": "CLEAN", "reviewDecision": "APPROVED"}
UNKNOWN: dict[str, Any] = {"mergeable": "UNKNOWN", "mergeStateStatus": "UNKNOWN"}


def red() -> dict[str, Any]:
    return rollup("FAILURE", actions_check("test", 7))


class NotificationCase(ReviewCase):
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


class NotificationTests(NotificationCase):
    def test_one_that_starts_to_need_you_is_notified_once(self) -> None:
        self.mine()
        self.assertEqual(self.fetched(), [])
        self.assertEqual(self.fetched(**READY), [Notification("Mine 1", "Ready to merge\nacme/app#1", "/review/acme/app/1")])
        self.assertEqual(self.fetched(), [])
        self.assertEqual(self.bodies(isDraft=True), [])
        self.assertEqual(self.bodies(isDraft=False, commits=red(), mergeStateStatus="BLOCKED"), ["Checks failing\nacme/app#1"])
        self.theirs(2)
        self.assertEqual(self.bodies(2), ["Review requested\nacme/app#2"])

    def test_the_very_first_fetch_is_silent(self) -> None:
        self.mine(**READY)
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
        self.assertIn("lane-ready", self.get("/?view=mine")[1])
        self.assertEqual(self.bodies(), [])

    def test_a_snoozed_one_is_silent_until_it_comes_back(self) -> None:
        self.mine(commits=red())
        self.fetched()
        address = {"url": "https://github.com/acme/app/pull/1"}
        self.press("snooze")
        self.assertEqual(self.bodies(), [])
        self.assertEqual(self.bodies(headRefOid="c9"), ["Checks failing\nacme/app#1"])
        self.press("snooze")
        self.assertEqual(self.bodies(), [])
        self.post("/wake", address)
        self.assertEqual(self.bodies(), [])  # You did it.

    def test_a_snoozed_conflict_that_github_works_out_again_is_silent(self) -> None:
        conflict: dict[str, Any] = {"mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY"}
        self.mine(commits=red(), **conflict)
        self.fetched()
        self.assertEqual(self.press("snooze")[0], 200)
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
        self.assertIn("lane-reply", self.get("/?view=mine")[1])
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

    def test_what_is_said_while_github_works_out_a_conflict_is_told_at_once(self) -> None:
        changes: tuple[dict[str, Any], ...] = ({}, {"commits": red()})
        for more in changes:
            with self.subTest(**more):
                self.github.listed["author:@me"].clear()
                self.start_over()
                self.mine(**CONFLICT, **more)
                self.fetched()
                self.assertEqual(self.bodies(**UNKNOWN, comments={"nodes": [comment("alice")]}), ["Comment by @alice\nacme/app#1"])
                self.assertEqual(self.bodies(**CONFLICT), [])

    def test_a_new_one_is_told_for_what_mergeability_decides_once_it_is_known(self) -> None:
        optional: dict[str, Any] = {"mergeStateStatus": "UNSTABLE", "reviewDecision": "APPROVED", "commits": red()}
        self.store.refresh()
        for number, known, reason in ((1, READY, "Ready to merge"), (2, CONFLICT, "Needs rebase"), (3, optional, "Ready to merge")):
            with self.subTest(reason, **known):
                self.mine(number, **known | UNKNOWN)
                self.assertEqual(self.bodies(number), [])
                self.assertEqual(self.bodies(number, **{"mergeable": "MERGEABLE"} | known), [f"{reason}\nacme/app#{number}"])

    def test_a_download_that_fails_and_comes_back_is_silent(self) -> None:
        self.theirs()
        self.github.failing_search = "review-requested:@me"  # From the start.
        self.fetched()
        self.github.failing_search = None
        self.assertEqual(self.bodies(), [])
        self.github.failing_search = "review-requested:@me"
        self.change_queries()
        self.assertEqual(self.bodies(), [])
        self.github.failing_search = None
        self.assertEqual(self.bodies(), [])
        self.theirs(2)
        self.assertEqual(self.bodies(2), ["Review requested\nacme/app#2"])

    def test_a_download_that_could_not_reach_github_and_comes_back_is_silent(self) -> None:
        self.theirs()
        self.github.search_failure = NO_NAME
        self.github.failing_search = "review-requested:@me"  # From the start.
        self.fetched()
        self.github.failing_search = None
        self.assertEqual(self.bodies(), [])
        self.github.failing_search = "review-requested:@me"
        self.change_queries()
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
        old, recent = days_ago(40), days_ago(2)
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
        self.assertIn("Mine 1", self.get("/?view=mine")[1])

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


CONFLICT: dict[str, Any] = {"mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY"}
SETTLED: dict[str, Any] = {"mergeable": "MERGEABLE", "mergeStateStatus": "BLOCKED"}


def running() -> dict[str, Any]:
    return rollup("PENDING", actions_check("test", 7, None, running=True))


def green() -> dict[str, Any]:
    return rollup("SUCCESS", actions_check("test", 7, "SUCCESS"))


class NewsWhileYouActTests(NotificationCase):
    """What happens by itself before or after what you do is told by the next fetch, once."""

    HAPPENS: tuple[tuple[str, dict[str, Any]], ...] = (("Checks failing", {"commits": red()}), ("Ready to merge", {"commits": green()} | READY), ("Needs rebase", CONFLICT))

    def setUp(self) -> None:
        super().setUp()
        self.mine(commits=running())
        self.before = deepcopy(self.github.nodes[1])

    def start(self, **node: Any) -> None:
        """A server that has fetched the pull request as it was, with that."""
        self.github.nodes[1] = deepcopy(self.before) | node
        self.start_over()
        self.assertEqual(self.fetched(), [])

    def act(self, part: str, body: dict[str, Any], number: int = 1) -> None:
        self.assertEqual(self.post(f"/review/acme/app/{number}/{part}", body)[0], 200)

    def assert_told(self, reason: str, number: int = 1, **node: Any) -> None:
        self.assertEqual(self.bodies(number, **node), [f"{reason}\nacme/app#{number}"])
        self.assertEqual(self.bodies(number), [])

    def test_what_happened_before(self) -> None:
        for reason, change in self.HAPPENS:
            for part, body in (("comment", {"body": "Hello", "was": [""]}), ("reply", {"thread": "PRRT_100", "comment": 100, "body": "Because", "was": [""]}), ("resolve", {"thread": "PRRT_100", "resolved": True})):
                with self.subTest(part, reason=reason):
                    self.github.details[1]["reviewThreads"] = {"totalCount": 0, "nodes": []}
                    self.github.nodes[1] = deepcopy(self.before)
                    if part != "comment":
                        self.github.discuss(1, 100, "alice", "Why?")
                    self.start(reviewThreads=self.github.nodes[1]["reviewThreads"])
                    self.github.nodes[1] |= deepcopy(change)
                    self.act(part, body)
                    self.assert_told(reason)

    def failing_reads(self, times: int) -> Any:
        """GitHub doesn't answer the next times that a pull request is read."""
        run, left = self.github.run, iter(range(times))

        def flaky(command: tuple[str, ...], stdin: bytes | None = None) -> bytes:
            if any(part.startswith("ids[]=") for part in command) and next(left, None) is not None:
                raise FetchError("gh: Bad Gateway (HTTP 502)")
            return run(command, stdin)

        return mock.patch.object(self.github, "run", flaky)

    def test_what_happened_before_when_reading_it_fails_once(self) -> None:
        self.start()
        self.github.nodes[1] |= {"commits": red()}
        with self.failing_reads(1):
            self.act("comment", {"body": "Hello", "was": [""]})
        self.assert_told("Checks failing")

    def test_what_you_do_is_done_though_it_can_not_be_read_before(self) -> None:
        self.start()
        with self.failing_reads(2):
            self.act("comment", {"body": "Hello", "was": [""]})
        self.assertEqual([sent["body"] for sent in self.github.sent], ["Hello"])

    def test_what_happened_under_a_comment_that_you_answer(self) -> None:
        """Both came since the last fetch."""
        self.start()
        self.github.nodes[1] |= {"commits": green()} | READY
        self.github.discuss(1, 100, "alice", "Why?")
        self.act("resolve", {"thread": "PRRT_100", "resolved": True})
        self.assert_told("Ready to merge")

    def test_what_ended_a_snooze_before(self) -> None:
        for reason, news in (("Checks failing", {"headRefOid": "c9"}), ("Needs rebase", CONFLICT)):
            with self.subTest(reason):
                self.start(commits=red())
                self.assertEqual(self.press("snooze")[0], 200)
                self.assertEqual(self.bodies(), [])
                self.github.nodes[1] |= news
                self.act("comment", {"body": "Hello", "was": [""]})
                self.assert_told(reason)
                self.post("/wake", {"url": "https://github.com/acme/app/pull/1"})

    def test_commits_pushed_before(self) -> None:
        self.theirs(2, "involves:@me", reviewRequests=asking(), reviews={"nodes": [review(ME, "COMMENTED", on=self.commit)]})
        self.fetched(2)
        self.github.nodes[2] |= {"headRefOid": "c9", "allCommits": {"totalCount": 2, "nodes": [commit(self.commit), commit("c9")]}}
        self.act("comment", {"body": "Hello", "was": [""]}, 2)
        self.assert_told("New commits", 2)

    def test_what_happens_after_a_push_whose_mergeability_is_not_known_yet(self) -> None:
        for name, was in (("conflict", CONFLICT), ("ready", READY)):
            for reason, change in self.HAPPENS:
                if change is was or name == "ready" and reason == "Ready to merge":
                    continue  # As the last time.
                with self.subTest(name, reason=reason):
                    self.start(commits=green(), **was)
                    self.github.nodes[1] |= {"headRefOid": "c9", "commits": running()} | UNKNOWN
                    self.act("comment", {"body": "Rebased", "was": [""]})
                    self.assertEqual(self.bodies(1, **SETTLED | deepcopy(change)), [] if name == "ready" and reason == "Needs rebase" else [f"{reason}\nacme/app#1"])  # Needs rebase is only told of one that didn't need you.
                    self.assertEqual(self.bodies(), [])

    def test_what_happens_when_mergeability_was_not_known_at_the_start(self) -> None:
        for reason, change in (("Checks failing", {"commits": red()}), ("Awaiting your reply", {"comments": {"nodes": [comment("alice")]}}), ("Ready to merge", {"commits": green()} | READY)):
            for later in (SETTLED, UNKNOWN):
                if reason == "Ready to merge" and later is UNKNOWN:
                    continue
                with self.subTest(reason, **later):
                    self.start(**UNKNOWN)
                    self.assert_told(reason, 1, **later | deepcopy(change))

    def test_what_mergeability_alone_explains_is_silent(self) -> None:
        """It was so already at the start, as far as can be told."""
        optional: dict[str, Any] = {"mergeStateStatus": "UNSTABLE", "reviewDecision": "APPROVED", "commits": red()}
        for known in ({"commits": green()} | READY, CONFLICT, optional, optional | {"mergeStateStatus": "BLOCKED"}):
            with self.subTest(**known):
                self.start(**known | UNKNOWN)
                self.assertEqual(self.bodies(), [])
                self.assertEqual(self.bodies(1, **{"mergeable": "MERGEABLE"} | known), [])

    def test_what_mergeability_explains_after_you_changed_the_base_is_silent(self) -> None:
        self.mine(5, headRefName="topic-5", state="MERGED")
        self.start(commits=green(), baseRefName="topic-5", baseRef={"associatedPullRequests": {"nodes": []}}, **READY)
        self.github.on_write = lambda: self.github.nodes[1].update(UNKNOWN)
        self.act("base", {"from": "topic-5", "to": "main"})
        self.assertEqual(self.bodies(1, **READY, mergeable="MERGEABLE"), [])

    def test_a_conflict_known_at_last_is_silent_even_if_the_rest_changed(self) -> None:
        self.start(**UNKNOWN)
        self.assertEqual(self.bodies(1, commits=green(), **CONFLICT), [])

    def test_a_conflict_that_comes_with_a_push_is_news_even_if_none_was_known_before(self) -> None:
        self.start(**UNKNOWN)
        self.assert_told("Needs rebase", headRefOid="c9", **CONFLICT)

    def test_a_conflict_that_github_works_out_when_you_comment(self) -> None:
        for says in (CONFLICT, UNKNOWN):  # While you do, or after.
            with self.subTest(**says):
                self.start()
                self.github.nodes[1] |= UNKNOWN
                self.github.on_write = partial(self.github.nodes[1].update, says)
                self.act("comment", {"body": "Hello", "was": [""]})
                self.github.on_write = lambda: None
                self.assert_told("Needs rebase", **CONFLICT)

    def test_a_conflict_from_before_you_opened_a_thread_again(self) -> None:
        """Both need you."""
        self.github.discuss(1, 100, "alice", "Why?", isResolved=True)
        self.start(reviewThreads=self.github.nodes[1]["reviewThreads"])
        self.github.nodes[1] |= CONFLICT
        self.act("resolve", {"thread": "PRRT_100", "resolved": False})
        self.assert_told("Needs rebase")

    def test_being_ready_after_you_resolved_what_came_since_the_last_fetch_is_silent(self) -> None:
        self.start(commits=green())
        self.github.discuss(1, 100, "alice", "Why?")
        self.github.on_write = lambda: self.github.nodes[1].update(READY)
        self.act("resolve", {"thread": "PRRT_100", "resolved": True})
        self.github.on_write = lambda: None
        self.assertIn("lane-ready", self.get("/?view=mine")[1])
        self.assertEqual(self.bodies(), [])

    def test_unsnoozing_while_mergeability_is_not_known_is_silent(self) -> None:
        self.start()
        self.fetched(commits=red(), **CONFLICT)
        self.assertEqual(self.press("snooze")[0], 200)
        self.assertEqual(self.bodies(**UNKNOWN), [])
        self.post("/wake", {"url": "https://github.com/acme/app/pull/1"})
        self.assertEqual(self.bodies(), [])
        self.assertEqual(self.bodies(**CONFLICT), [])
        self.assertEqual(self.bodies(comments={"nodes": [comment("alice")]}), ["Comment by @alice\nacme/app#1"])

    def test_unsnoozing_what_no_fetch_had_told_yet_is_silent(self) -> None:
        self.start()
        self.github.nodes[1] |= {"commits": red()}
        self.act("comment", {"body": "Hello", "was": [""]})  # The page shows it then.
        self.assertEqual(self.press("snooze")[0], 200)
        self.post("/wake", {"url": "https://github.com/acme/app/pull/1"})
        self.assertIn("lane-checks", self.get("/?view=mine")[1])
        self.assertEqual(self.bodies(), [])

    def test_a_rerun_that_fails_again_while_another_check_kept_failing(self) -> None:
        lint, test = actions_check("lint", 8), actions_check("test", 7)
        self.start()
        self.fetched(commits=rollup("FAILURE", lint, test))
        self.assertEqual(self.bodies(commits=rollup("FAILURE", lint, actions_check("test", 7, None, running=True, job=71, attempt=2))), [])
        self.assert_told("Checks failing", commits=rollup("FAILURE", lint, actions_check("test", 7, job=71, attempt=2)))

    def test_a_rerun_in_which_another_job_fails_while_another_check_kept_failing(self) -> None:
        def checks(name: str, job: int, attempt: int, **more: Any) -> dict[str, Any]:
            return rollup("FAILURE", actions_check("lint", 8, job=80), actions_check(name, 7, job=job, attempt=attempt, **more))

        self.start()
        self.assert_told("Checks failing", commits=checks("a", 71, 1))
        self.assert_told("Checks failing", commits=checks("b", 72, 2, running=True))
        self.assertEqual(self.bodies(commits=checks("b", 72, 2)), [])
        self.assert_told("Checks failing", commits=checks("a", 73, 3))

    def test_two_jobs_of_one_name_are_told_once(self) -> None:
        self.start()
        self.assert_told("Checks failing", commits=rollup("FAILURE", actions_check("test", 7, job=71, running=True)))
        self.assertEqual(self.bodies(commits=rollup("FAILURE", actions_check("test", 7, job=71), actions_check("test", 7, job=72))), [])

    def test_a_job_that_failed_before_shows_as_part_of_the_rerun(self) -> None:
        self.start()
        self.assert_told("Checks failing", commits=rollup("FAILURE", actions_check("test", 7, job=71)))
        self.assertEqual(self.bodies(commits=rollup("FAILURE", actions_check("test", 7, job=71, attempt=2, running=True))), [])
        self.assert_told("Checks failing", commits=rollup("FAILURE", actions_check("test", 7, job=72, attempt=2)))

    def test_a_rerun_is_told_once_however_many_of_its_jobs_fail_again(self) -> None:
        def jobs(attempt: int, *numbers: int) -> dict[str, Any]:
            return rollup("FAILURE", *(actions_check(name, 7, job=number, attempt=attempt) for name, number in zip("ab", numbers)))

        self.start()
        self.assert_told("Checks failing", commits=jobs(1, 71, 72))
        self.assertEqual(self.bodies(commits=running()), [])
        self.assert_told("Checks failing", commits=jobs(2, 73))
        self.assertEqual(self.bodies(commits=jobs(2, 73, 74)), [])
        self.assertEqual(self.bodies(commits=running()), [])
        self.assert_told("Checks failing", commits=jobs(3, 75))

    def test_a_job_that_failed_is_told_once_though_the_others_still_run(self) -> None:
        self.start()
        for attempt, job in ((1, 71), (2, 72)):
            self.assert_told("Checks failing", commits=rollup("FAILURE", actions_check("test", 7, job=job, attempt=attempt, running=True)))
            self.assertEqual(self.bodies(commits=rollup("FAILURE", actions_check("test", 7, job=job, attempt=attempt))), [])

    def test_checks_that_fail_again_before_their_rerun_was_seen(self) -> None:
        self.start(commits=red())
        self.github.reads_before_rerun_shows, self.github.shows_old_failures = 100, True
        self.act("rerun", {})
        self.assertIn("lane-checks", self.get("/?view=mine")[1])
        self.assertEqual(self.bodies(), [])  # The old ones, still.
        self.github.reads_before_rerun_shows = 0
        self.assert_told("Checks failing", commits=rollup("FAILURE", actions_check("test", 7, job=71, attempt=2)))


class OldNewsTests(NotificationCase):
    """What you were told about isn't news again."""

    def test_deleting_the_last_comment(self) -> None:
        alice, bob, carol = (comment(login, at=f"2026-12-0{day}T12:00:00Z") for login, day in (("alice", 3), ("bob", 4), ("carol", 5)))
        in_a_thread = [{"reviewThreads": {"nodes": [thread(one)], "totalCount": 1}} for one in (alice, bob, carol)]
        for before, last, new in ([{"comments": {"nodes": [one]}} for one in (alice, bob, carol)], in_a_thread):
            with self.subTest(before):
                self.github.listed["author:@me"].clear()
                self.start_over()
                self.mine(commits=red(), **before)
                self.fetched()
                self.assertEqual(self.bodies(1, **last), ["Comment by @bob\nacme/app#1"])
                self.assertEqual(self.bodies(1, **before), [])
                self.assertEqual(self.bodies(1, **last), [])
                self.start_over()
                self.fetched()  # It only sees bob's.
                self.assertEqual(self.bodies(1, **before), [])
                self.assertEqual(self.bodies(1, **new), ["Comment by @carol\nacme/app#1"])

    def test_deleting_what_hid_a_comment_that_waits(self) -> None:
        """It didn't need you just before."""
        mention, carols, yours = comment("bob", at="2026-12-03T12:00:00Z", body=f"@{ME}?"), comment("carol", at="2026-12-04T12:00:00Z"), comment(ME, at="2026-12-04T12:00:00Z")
        for number, hides in ((1, yours), (2, carols), (2, yours)):
            with self.subTest(number, hides=hides):
                self.github.listed = {name: [] for name in self.github.listed}
                self.start_over()
                waiting: dict[str, Any] = {"comments": {"nodes": [mention]}}
                self.mine(**waiting) if number == 1 else self.theirs(2, "involves:@me", reviewRequests=asking(), **waiting)
                self.fetched()
                self.assertEqual(self.bodies(number, comments={"nodes": [mention, hides]}), [])
                self.assertEqual(self.bodies(number, **waiting), [])
                self.assertEqual(self.bodies(number, comments={"nodes": [mention, comment("dave", at="2026-12-05T12:00:00Z", body=f"@{ME}!")]}), [f"Comment by @dave\nacme/app#{number}"])

    def test_deleting_your_answer_before_a_fetch_saw_it(self) -> None:
        waiting: dict[str, Any] = {"comments": {"nodes": [comment("alice", at="2026-12-03T12:00:00Z")]}}
        self.mine(**deepcopy(waiting))
        self.fetched()
        self.assertEqual(self.post("/review/acme/app/1/comment", {"body": "Because", "was": [""]})[0], 200)
        self.assertEqual(self.bodies(1, **waiting), [])

    def test_a_conflict_that_comes_as_your_answer_is_deleted_is_news(self) -> None:
        waiting: dict[str, Any] = {"comments": {"nodes": [comment("alice", at="2026-12-03T12:00:00Z")]}}
        self.mine(**deepcopy(waiting))
        self.fetched()
        self.assertEqual(self.post("/review/acme/app/1/comment", {"body": "Because", "was": [""]})[0], 200)
        self.assertEqual(self.bodies(), [])
        self.assertEqual(self.bodies(1, **waiting, **CONFLICT), ["Needs rebase\nacme/app#1"])

    def test_a_thread_that_somebody_opens_again_is_news(self) -> None:
        self.mine(reviewThreads={"nodes": [thread(comment("alice"), resolved=True)], "totalCount": 1})
        self.fetched()
        self.assertEqual(self.bodies(reviewThreads={"nodes": [thread(comment("alice"))], "totalCount": 1}), ["Awaiting your reply\nacme/app#1"])

    def test_an_answer_written_before_yours_and_sent_after_it_is_news(self) -> None:
        """Yours is in another thread on that file."""
        asked, yours = comment("alice", at="2026-12-03T09:00:00Z"), comment(ME, at="2026-12-03T10:30:00Z")
        drafted = comment("alice", at="2026-12-03T10:00:00Z") | {"url": "https://example.com/late", "publishedAt": "2026-12-03T11:00:00Z"}
        self.mine(commits=red(), reviewThreads={"nodes": [thread(asked), thread(yours)], "totalCount": 2})
        self.fetched()
        self.assertEqual(self.bodies(reviewThreads={"nodes": [thread(drafted), thread(yours)], "totalCount": 2}), ["Comment by @alice\nacme/app#1"])

    def test_renaming_the_repository(self) -> None:
        address = "https://github.com/acme/app/pull/1"
        self.mine(commits=red(), comments={"nodes": [comment("alice") | {"url": f"{address}#issuecomment-1"}]}, reviews={"nodes": [review("carol", "COMMENTED") | {"url": f"{address}#pullrequestreview-1"}]})
        self.theirs(2, timelineItems={"nodes": [requested("2026-12-20T10:00:00Z", ME)]})
        self.mine(3, commits=red())
        self.fetched()
        self.assertEqual(self.press("snooze")[0], 200)
        self.assertEqual(self.press("snooze", 3)[0], 200)
        self.assertEqual(self.bodies(), [])
        for number, node in self.github.nodes.items():
            self.github.nodes[number] = json.loads(json.dumps(node).replace("acme/app", "acme/new"))
        self.assertEqual(self.bodies(), [])
        page = self.get("/?view=mine")[1]
        self.assertIn("acme/new", page)
        self.assertEqual(page.count("Unsnooze</button>"), 2)
        self.assertEqual(self.bodies(1, headRefOid="c9"), ["Checks failing\nacme/new#1"])

    def test_a_search_that_is_late(self) -> None:
        """It still finds one you just reviewed."""
        others: tuple[dict[str, Any], ...] = ({"login": "carol"}, {"slug": "core", "organization": {"login": "acme"}})
        teams: tuple[list[str] | None, ...] = (None, [], ["ios"])  # Not known, none, and not that one.
        for yours, left in product(teams, ((), others[:1], others)):
            with self.subTest(left, teams=yours):
                self.github.teams = yours
                self.github.listed["review-requested:@me"].clear()
                self.serve()
                self.theirs(reviewRequests=asking({"login": ME}, *left), timelineItems={"nodes": [requested("2026-11-20T10:00:00Z", ME), requested("2026-11-20T10:00:00Z", team="acme/core")]})
                self.fetched()
                self.assertIn('id="lane-review"', self.get("/?view=reviews")[1])
                self.assertEqual(self.post("/review/acme/app/1/send", {"base": self.origin.head, "commit": self.commit, "verdict": "APPROVE", "summary": "", "was": [""], "comments": {}})[0], 200)
                self.assertEqual(self.bodies(), [])
                self.assertNotIn('id="lane-review"', self.get("/?view=reviews")[1])
                self.assertEqual(self.bodies(1, reviewRequests=asking({"login": ME}, *left)), ["Review requested\nacme/app#1"])
                self.assertIn('id="lane-review"', self.get("/?view=reviews")[1])

    def test_a_request_among_more_than_are_read_is_still_one(self) -> None:
        self.mine()
        self.fetched()
        self.theirs(2, reviewRequests=asking(*({"login": f"user-{number}"} for number in range(20))))
        self.assertEqual(self.bodies(2), ["Review requested\nacme/app#2"])

    def test_a_team_that_is_not_known_to_be_yours_can_still_ask_you(self) -> None:
        self.github.teams = ["ios"]  # GitHub's search finds what a team above it is asked for.
        self.mine()
        self.fetched()
        self.theirs(2, reviewRequests=asking({"slug": "mobile", "organization": {"login": "acme"}}))
        self.assertEqual(self.bodies(2), ["Review requested\nacme/app#2"])


class QuietRequestTests(NotificationCase):
    """A review request on a pull request that nobody updated for 30 days."""

    def asked(self, days: int, **node: Any) -> list[str]:
        """What is sent once it was last updated so many days before TODAY."""
        return self.bodies(2, updatedAt=days_ago(days), **node)

    def section(self) -> str:
        found = re.findall(r'<details class="lane" data-lane="([^"]+)"', self.get("/?view=reviews")[1])
        self.assertEqual(len(found), 1)
        return str(found[0])

    def start(self, days: int) -> None:
        self.mine()
        self.fetched()
        self.theirs(2, updatedAt=days_ago(days), timelineItems={"nodes": [requested("2026-10-01T10:00:00Z", ME)]})

    def test_going_quiet_and_coming_back_notify_nothing(self) -> None:
        self.start(2)
        self.assertEqual(self.asked(2), ["Review requested\nacme/app#2"])
        for days, section in ((31, "review-quiet"), (1, "review"), (31, "review-quiet")):
            self.assertEqual(self.asked(days), [])
            self.assertEqual(self.section(), section)
        self.assertEqual(self.asked(1, comments={"nodes": [comment("bob", body=f"@{ME}?")]}), ["Comment by @bob\nacme/app#2"])

    def test_one_that_shows_up_quiet_is_silent_until_something_asks_for_you(self) -> None:
        self.start(40)
        self.assertEqual(self.asked(40), [])
        self.assertEqual(self.section(), "review-quiet")
        self.assertIn("<strong>You're all caught up.</strong>", self.get("/?view=reviews")[1])
        self.assertEqual(self.asked(1), [])
        self.assertEqual(self.section(), "review")
        asked_again = {"nodes": [requested("2026-10-01T10:00:00Z", ME), requested("2026-12-30T10:00:00Z", ME)]}
        self.assertEqual(self.asked(1, timelineItems=asked_again), ["Review requested\nacme/app#2"])

    def test_time_alone_moves_it_without_a_fetch_or_a_notification(self) -> None:
        self.start(29)
        self.asked(29)
        self.assertEqual(self.section(), "review")
        later = TODAY + timedelta(days=2)
        with mock.patch("ghtracker.server.set_quiet_aside", lambda items, _: set_quiet_aside(items, later)):
            self.assertEqual(self.section(), "review-quiet")
        with mock.patch("ghtracker.watch.is_gone_quiet", lambda item, _: is_gone_quiet(item, later)):
            self.assertEqual(self.asked(29), [])
        self.assertEqual(self.asked(29), [])

    def test_neither_going_quiet_nor_coming_back_ends_a_snooze(self) -> None:
        self.start(2)
        self.asked(2)
        self.assertEqual(self.press("snooze", 2), (200, {}))
        for days in (31, 1):
            self.assertEqual(self.asked(days), [])
            self.assertEqual(self.section(), "review-snoozed")
        again = {"nodes": [requested("2026-10-01T10:00:00Z", ME), requested("2026-12-30T10:00:00Z", ME)]}
        self.assertEqual(self.asked(1, timelineItems=again), ["Review requested\nacme/app#2"])


class SnoozedTests(NotificationCase):
    """What ends a snooze, and what doesn't."""

    def snoozed(self, number: int = 1) -> None:
        self.fetched()
        self.assertEqual(self.press("snooze", number), (200, {}))
        self.assertTrue(self.is_snoozed())

    def is_snoozed(self) -> bool:
        return any('id="lane-snoozed"' in page or 'id="lane-review-snoozed"' in page for page in (self.get("/?view=mine")[1], self.get("/?view=reviews")[1]))

    def assert_silent(self, number: int = 1, **node: Any) -> None:
        self.assertEqual(self.bodies(number, **node), [])
        self.assertTrue(self.is_snoozed())

    def assert_back(self, reason: str, number: int = 1, **node: Any) -> None:
        self.assertEqual(self.bodies(number, **node), [f"{reason}\nacme/app#{number}"])
        self.assertFalse(self.is_snoozed())
        self.assertEqual(self.bodies(number), [])

    def test_answers_in_threads_do_not_end_it(self) -> None:
        self.mine(commits=red(), reviewThreads={"nodes": [thread(comment("alice")), thread(comment("bob"), starter="bob")], "totalCount": 2})
        self.snoozed()
        self.assert_silent(reviews={"nodes": [review(ME, "COMMENTED", answers=1)]})
        self.assert_silent(reviewThreads={"nodes": [thread(comment("alice")), thread(comment(ME), starter="bob")], "totalCount": 2})
        self.assert_silent(reviewThreads={"nodes": [thread(comment("alice"), resolved=True), thread(comment(ME), starter="bob")], "totalCount": 2})

    def test_the_authors_answers_to_others_do_not_end_it(self) -> None:
        self.theirs()
        self.snoozed()
        self.assert_silent(reviews={"nodes": [review("bob", "COMMENTED", answers=1)]}, reviewThreads={"nodes": [thread(comment("bob"))], "totalCount": 1})
        self.assert_back("Review requested", reviewThreads={"nodes": [thread(comment("bob"), starter=ME)], "totalCount": 1})

    def test_bots_do_not_end_it(self) -> None:
        on_a_line = {"nodes": [thread(comment("lint", kind="Bot"), starter="lint")], "totalCount": 1}
        for search, node in (("author:@me", {"commits": red(), "comments": {"nodes": [comment("alice")]}}), ("author:@me", READY), ("review-requested:@me", {})):
            with self.subTest(search, **node):
                self.github.listed = {name: [] for name in self.github.listed}
                self.mine(**node) if search == "author:@me" else self.theirs()
                self.snoozed()
                self.assert_silent(reviewThreads=on_a_line, reviews={"nodes": [review("lint", "COMMENTED", kind="Bot")]})
                self.assert_silent(comments={"nodes": [comment("codecov", kind="Bot")] * 10})
                self.post("/wake", {"url": "https://github.com/acme/app/pull/1"})

    def test_mergeability_that_github_works_out_again_does_not_end_it(self) -> None:
        conflict: dict[str, Any] = {"mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY"}
        self.mine(comments={"nodes": [comment("alice")]}, **conflict)
        self.snoozed()
        for _ in range(2):
            self.assert_silent(**UNKNOWN)
            self.assert_silent(**conflict)
        self.assert_silent(**UNKNOWN)
        self.assert_back("Awaiting your reply", mergeable="MERGEABLE", mergeStateStatus="BLOCKED")

    def test_checks_that_fail_end_it_once_mergeability_is_known(self) -> None:
        self.mine(comments={"nodes": [comment("alice")]})
        self.snoozed()
        self.assert_silent(commits=red(), **UNKNOWN)
        self.assert_back("Checks failing", mergeable="MERGEABLE", mergeStateStatus="BLOCKED")

    def test_a_conflict_that_was_there_when_you_snoozed_does_not_end_it(self) -> None:
        """GitHub was working it out then."""
        talk: dict[str, Any] = {"comments": {"nodes": [comment("alice")]}}
        for fetched_before in (CONFLICT, UNKNOWN):
            with self.subTest(**fetched_before):
                self.github.listed["author:@me"].clear()
                self.start_over()
                self.mine(**talk | fetched_before)
                self.fetched()
                self.fetched(**UNKNOWN)
                self.snoozed()
                self.assert_silent(**CONFLICT)
                self.assert_silent(**UNKNOWN)
                self.assert_silent(**CONFLICT)
                self.assert_back("Awaiting your reply", **SETTLED)

    def test_checks_that_pass_before_mergeability_is_known_end_it(self) -> None:
        """They could have been optional ones when you snoozed. That it is ready is new all the same."""
        betweens: tuple[dict[str, Any], ...] = ({}, {"commits": running()})
        for between in betweens:
            with self.subTest(**between):
                self.github.listed["author:@me"].clear()
                self.start_over()
                self.mine(commits=red(), reviewDecision="APPROVED", **UNKNOWN)
                self.snoozed()
                if between:
                    self.assertEqual(self.bodies(**between), [])
                self.assert_back("Ready to merge", commits=green(), mergeable="MERGEABLE", **READY)

    def test_a_conflict_that_comes_after_ends_it(self) -> None:
        self.mine(comments={"nodes": [comment("alice")]}, **UNKNOWN)
        self.snoozed()
        self.assert_silent(**SETTLED)
        self.assert_back("Needs rebase", **CONFLICT)

    def test_once_over_it_stays_so(self) -> None:
        self.mine(commits=red())
        self.snoozed()
        self.assert_back("Checks failing", comments={"nodes": [comment("alice")]})
        self.assertEqual(self.bodies(comments={"nodes": [comment("alice"), comment(ME)]}), [])
        self.assertFalse(self.is_snoozed())
        self.snoozed()
        self.assert_back("Ready to merge", commits=green(), **READY)
        self.assert_back("Checks failing", commits=red(), mergeStateStatus="BLOCKED")

    def test_a_page_made_from_what_was_there_before_does_not_end_it(self) -> None:
        self.mine(commits=red())
        self.fetched()
        snapshot = self.store.snapshot
        others: list[threading.Thread] = []

        def pushed_and_snoozed() -> None:
            self.fetched(headRefOid="c9")
            shown = json.dumps(Snoozed.of(self.store.snapshot().items[0]).saved())
            self.post("/snooze", {"url": "https://github.com/acme/app/pull/1", "shown": shown})

        def slow() -> Snapshot:
            read = snapshot()
            if not others:
                others.append(threading.Thread(target=pushed_and_snoozed))
                others[0].start()
                others[0].join(0.5)
            return read

        with mock.patch.object(self.store, "snapshot", slow):
            self.get("/?view=mine")
            others[0].join()
        self.assertTrue(self.is_snoozed())

    def test_a_request_to_a_team_that_may_be_yours_ends_it(self) -> None:
        core = {"slug": "core", "organization": {"login": "acme"}}
        first, again = requested("2026-12-20T10:00:00Z", team="acme/core"), requested("2026-12-22T10:00:00Z", team="acme/core")
        teams: tuple[list[str] | None, ...] = (None, [], ["ios"])
        for yours in teams:
            with self.subTest(teams=yours):
                self.github.teams = yours
                self.github.listed["review-requested:@me"].clear()
                self.start_over()
                self.theirs(reviewRequests=asking(core), timelineItems={"nodes": [first]})
                self.snoozed()
                self.assert_back("Review requested", timelineItems={"nodes": [first, again]})
        self.theirs(2, reviewRequests=asking({"login": ME}, core), timelineItems={"nodes": [first]})  # It's you that GitHub's search found.
        self.snoozed(2)
        self.assert_silent(2, timelineItems={"nodes": [first, again]})

    def test_news_ends_it(self) -> None:
        self.mine(commits=red())
        for reason, news in (
            ("Checks failing", {"headRefOid": "c9"}),
            ("Checks failing", {"comments": {"nodes": [comment("alice")]}}),
            ("Checks failing", {"reviews": {"nodes": [review("alice", "COMMENTED")]}}),
            ("Changes requested", {"reviews": {"nodes": [review("alice", "CHANGES_REQUESTED", at="2026-12-03T11:00:00Z")]}}),
            ("Needs rebase", {"reviews": {"nodes": []}, "mergeable": "CONFLICTING"}),
        ):
            with self.subTest(news):
                self.snoozed()
                self.assert_back(reason, 1, **news)

    def test_a_thread_that_waits_again_ends_it(self) -> None:
        self.mine(commits=red(), reviewThreads={"nodes": [thread(comment("alice"), resolved=True)], "totalCount": 1})
        self.snoozed()
        self.assert_back("Checks failing", reviewThreads={"nodes": [thread(comment("alice"))], "totalCount": 1})

    def test_a_new_request_for_your_review_ends_it(self) -> None:
        asked = requested("2026-12-20T10:00:00Z", ME)
        self.theirs(timelineItems={"nodes": [asked]})
        self.snoozed()
        self.assert_silent(timelineItems={"nodes": [asked, requested("2026-12-21T10:00:00Z", "carol")]})
        self.assert_back("Review requested", timelineItems={"nodes": [asked, requested("2026-12-22T10:00:00Z", ME)]})

    def test_a_comment_that_a_deleted_one_uncovers_does_not_end_it(self) -> None:
        self.mine(commits=red(), comments={"nodes": [comment("bob", at="2026-12-03T12:00:00Z")]})
        self.snoozed()
        self.assert_silent(comments={"nodes": [comment("alice", at="2026-12-02T12:00:00Z")]})
        self.assert_back("Checks failing", comments={"nodes": [comment("carol", at="2026-12-04T12:00:00Z")]})
        self.mine(2, comments={"nodes": [comment("alice"), comment(ME, at="2026-12-03T12:00:00Z")]}, **READY)
        self.fetched(2)
        self.snoozed(2)
        self.assert_silent(2, comments={"nodes": [comment("alice")]})  # You deleted your answer.

    def test_what_the_page_did_not_show_yet_ends_it(self) -> None:
        self.mine(commits=red())
        for reason, news in (("a comment", {"comments": {"nodes": [comment("alice")]}}), ("a review", {"reviews": {"nodes": [review("alice", "COMMENTED")]}}), ("a push", {"headRefOid": "c9"}), ("a conflict", {"mergeable": "CONFLICTING"})):
            with self.subTest(reason):
                self.fetched()
                page = self.get("/?view=mine")[1]
                self.fetched(1, **news)
                self.assertEqual(self.press("snooze", 1, page), (200, {}))
                self.assertFalse(self.is_snoozed())
                self.assertEqual(self.bodies(), [])  # It was told already.
        self.assertEqual(self.press("snooze"), (200, {}))
        self.assertTrue(self.is_snoozed())

    def test_a_page_that_does_not_say_what_it_shows_is_out_of_date(self) -> None:
        self.mine(commits=red())
        self.fetched()
        shown = json.loads(shown_by("snooze", "https://github.com/acme/app/pull/1", self.get("/?view=mine")[1]))
        changes: tuple[dict[str, Any], ...] = ({"sections": ["none"]}, {"names": 1}, {"last": {"conversation": "soon"}}, {"last": []}, {"last": {"conversation": "2026-12-20"}}, {"unsure": None})
        for wrong in (None, "", "[]", "{}", "[" * 200_000, *(json.dumps(shown | change) for change in changes)):
            with self.subTest(wrong):
                self.assertEqual(self.post("/snooze", {"url": "https://github.com/acme/app/pull/1", "shown": wrong}), (400, {"error": "Stale page: reload it and try again."}))
        self.assertFalse(self.is_snoozed())


class ProblemTests(ReviewCase):
    """Why notifications can't be shown, in the page."""

    def problem(self) -> str:
        """What the page says once the notifier is done, as the status it asks for does."""
        _ = self.notified
        _, page = self.get("/?view=mine")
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
        run(self.server)
        self.store.refresh()
        self.assertEqual(self.problem(), "")


def labelled(*names: str) -> dict[str, Any]:
    return {"labels": {"nodes": [{"name": name, "color": "0e8a16"} for name in names]}}


def days_ago(days: int) -> str:
    """Before TODAY, as the windows count."""
    return f"{TODAY - timedelta(days=days):%Y-%m-%dT%H:%M:%SZ}"


class IssueNotificationCase(NotificationCase):
    def now(self, node: dict[str, Any] | None = None, **changes: Any) -> list[str]:
        """The bodies of what a fetch sends, once GitHub says that of the issue."""
        if node is not None:
            node |= changes
        return [notification.body for notification in self.told()]

    def told(self) -> list[Notification]:
        """What a fetch sends."""
        self.notified.clear()
        self.store.refresh()
        return list(self.notified)

    def said(self, author: str, body: str = "Why?", number: int = 1, repo: str = "acme/app") -> None:
        self.github.comment_on_issue(repo, number, author, body)


class IssueNotificationTests(IssueNotificationCase):
    def test_one_that_starts_to_need_you_is_notified_once(self) -> None:
        node = self.add_issue(1, "needs-info")
        self.assertEqual(self.told(), [])
        node |= labelled("ready-for-human")
        self.assertEqual(self.told(), [Notification("Issue 1", "Ready for you\nacme/app#1", "/issue/acme/app/1")])
        self.assertEqual(self.told(), [])

    def test_the_first_one_of_a_repository_that_had_none_is_news(self) -> None:
        self.github.repositories["acme/app"] = "ADMIN"
        self.assertEqual(self.told(), [])
        self.add_issue(1, "ready-for-human")  # Opened or labelled with your login, as that can be an agent.
        self.assertEqual(self.now(), ["Ready for you\nacme/app#1"])

    def test_ready_for_agents_is_silent(self) -> None:
        node = self.add_issue(1, "needs-info")
        self.told()
        self.assertEqual(self.now(node, **labelled("ready-for-agent")), [])
        self.add_issue(2, "ready-for-agent")
        self.assertEqual(self.now(), [])

    def test_a_comment_that_waits(self) -> None:
        self.add_issue(1, "needs-info")
        self.add_issue(2)
        self.told()
        self.said("alice")
        self.assertEqual(self.now(), ["Comment by @alice\nacme/app#1"])
        self.assertEqual(self.now(), [])
        self.said("carol")  # It already needed you.
        self.assertEqual(self.now(), ["Comment by @carol\nacme/app#1"])
        self.said("dave", number=2)  # So did this one, for another reason.
        self.assertEqual(self.now(), ["Comment by @dave\nacme/app#2"])

    def test_bots_comments_are_silent(self) -> None:
        node = self.add_issue(1, "needs-info")
        self.told()
        self.assertEqual(self.now(node, **comments(("ci[bot]", "Done."))), [])

    def test_moving_to_another_section_that_needs_you(self) -> None:
        node = self.add_issue(1)
        self.told()
        self.assertEqual(self.now(node, **labelled("ready-for-human")), ["Ready for you\nacme/app#1"])
        self.assertEqual(self.now(node, **labelled("needs-triage")), ["To triage\nacme/app#1"])
        self.assertEqual(self.now(node, **labelled(), **assigned(ME)), ["Assigned to you\nacme/app#1"])

    def test_a_blocked_one_that_is_ready_for_you_when_its_last_blocker_closes(self) -> None:
        both = blocked_by(linked(12), linked(13))
        one = blocked_by(linked(12, "CLOSED"), linked(13))
        none = blocked_by(linked(12, "CLOSED"), linked(13, "CLOSED"))
        node = self.add_issue(1, "ready-for-human", **both)
        agents = self.add_issue(2, "ready-for-agent", **both)
        self.told()
        self.assertEqual(self.now(node, **one), [])
        self.assertEqual(self.now(agents, **none), [])
        self.assertEqual(self.now(node, **none), ["No longer blocked\nacme/app#1"])
        self.assertEqual(self.now(node, **both), [])

    def test_a_description_that_starts_to_mention_you(self) -> None:
        node = self.add_involving_issue(1, updated=days_ago(1))
        self.told()
        self.assertEqual(self.now(node, bodyText=f"@{ME}?"), ["Awaiting your reply\nother/tool#1"])

    def test_a_comment_that_waits_because_it_was_given_to_you(self) -> None:
        node = self.add_involving_issue(1, updated=days_ago(1), **comments(("alice", "Why?")))
        self.told()
        self.assertEqual(self.now(node, **assigned(ME)), ["Awaiting your reply\nother/tool#1"])

    def test_a_comment_that_only_disappears_or_shows_again_is_silent(self) -> None:
        alices = comments(("alice", "Why?"), (ME, "Because."))["comments"]["nodes"]
        befores: tuple[tuple[str, ...], ...] = (("needs-info",), ("ready-for-human",))
        for number, labels in enumerate(befores, start=1):
            node = self.add_issue(number, *labels, comments={"nodes": alices[:1]})
            self.told()
            with self.subTest(labels):
                self.assertEqual(self.now(node, comments={"nodes": []}), [])  # Deleted.
                self.assertEqual(self.now(node, comments={"nodes": alices[:1]}), [])
                self.assertEqual(self.now(node, comments={"nodes": alices}), [])  # You answered on GitHub.
                self.assertEqual(self.now(node, comments={"nodes": alices[:1]}), [])  # And deleted your answer.

    def test_one_that_stops_waiting_and_is_back_in_a_section_it_had_is_silent(self) -> None:
        node = self.add_issue(1, "needs-info", **comments(("alice", "Why?")))
        self.told()
        self.assertEqual(self.now(node, **labelled("ready-for-human")), [])
        self.assertEqual(self.now(node, comments={"nodes": []}), [])

    def test_several_issues_and_pull_requests_are_in_one_notification(self) -> None:
        first, second = self.add_issue(1, "needs-info"), self.add_issue(2, "needs-info")
        self.mine()
        self.assertEqual(self.told(), [])
        first |= labelled("ready-for-human")
        second |= labelled("needs-triage")
        self.assertEqual(self.told(), [Notification("2 issues need you", "Issue 2: to triage\nIssue 1: ready for you", "/?view=issues")])
        first |= labelled("needs-triage")
        self.github.nodes[1] |= READY
        self.assertEqual(self.told(), [Notification("2 pull requests and issues need you", "Mine 1: ready to merge\nIssue 1: to triage", "/")])
        self.said("alice", number=1)
        self.said("alice", number=2)
        self.theirs(2)
        self.assertEqual([(one.title, one.path) for one in self.told()], [("3 pull requests and issues need you", "/")])

    def test_the_very_first_fetch_is_silent(self) -> None:
        self.add_issue(1, "ready-for-human")
        self.add_involving_issue(2, updated=days_ago(1), bodyText=f"@{ME}?")
        self.assertEqual(self.told(), [])

    def test_each_download_is_silent_the_first_time_it_answers(self) -> None:
        self.add_issue(1, "ready-for-human")
        self.add_involving_issue(2, updated=days_ago(1), bodyText=f"@{ME}?")
        self.github.failing_issue_search = "gh: Bad Gateway (HTTP 502)"
        self.assertEqual(self.told(), [])
        self.add_issue(3, "ready-for-human")
        self.assertEqual(self.now(), ["Ready for you\nacme/app#3"])
        self.github.failing_issue_search = None
        self.assertEqual(self.now(), [])
        self.add_involving_issue(4, updated=days_ago(1), bodyText=f"@{ME}?")
        self.assertEqual(self.now(), ["Awaiting your reply\nother/tool#4"])

    def test_yours_answering_after_those_elsewhere_is_silent(self) -> None:
        self.add_issue(1, "ready-for-human")
        self.add_involving_issue(1, "needs-info", repo="acme/app", updated=days_ago(1))  # Both downloads find it.
        self.github.unreadable = "repositories.graphql"
        self.assertEqual(self.told(), [])
        self.github.unreadable = None
        self.assertEqual(self.now(), [])

    def test_a_repository_that_was_refused_and_never_read_is_silent_when_first_read(self) -> None:
        self.add_issue(1, "needs-info")
        self.told()
        self.add_issue(2, "ready-for-human", repo="acme/lib")
        self.github.refused_repositories["acme/lib"] = SAML
        self.assertEqual(self.now(), [])
        self.assertEqual(self.now(), [])  # Still refused.
        del self.github.refused_repositories["acme/lib"]
        self.assertEqual(self.now(), [])
        self.add_issue(3, "ready-for-human", repo="acme/lib")
        self.assertEqual(self.now(), ["Ready for you\nacme/lib#3"])

    def test_a_refused_repository_that_is_the_only_one_with_issues(self) -> None:
        self.github.repositories["acme/app"] = "ADMIN"
        self.told()
        self.add_issue(1, "ready-for-human", repo="acme/lib")
        self.github.refused_repositories["acme/lib"] = SAML
        self.assertEqual(self.now(), [])
        self.assertEqual(self.now(), [])
        del self.github.refused_repositories["acme/lib"]
        self.assertEqual(self.now(), [])

    def test_a_repository_left_out_of_the_list_is_silent_when_first_read(self) -> None:
        self.add_issue(1, "needs-info")
        self.github.repositories["acme/quiet"] = "ADMIN"
        self.add_issue(2, "ready-for-human", repo="acme/lib")
        self.github.unlisted_repositories.add("acme/lib")
        self.told()
        self.add_issue(3, "ready-for-human", repo="acme/quiet")  # It was read, and had none.
        self.assertEqual(self.now(), ["Ready for you\nacme/quiet#3"])
        self.github.unlisted_repositories.clear()
        self.assertEqual(self.now(), [])

    def test_issues_elsewhere_that_were_refused_are_silent_once_they_are_not(self) -> None:
        self.add_involving_issue(1, "needs-info", updated=days_ago(1))
        self.add_involving_issue(2, repo="other/secret", updated=days_ago(1), bodyText=f"@{ME}?")
        self.github.unread_issues = {2}
        self.told()
        self.add_involving_issue(3, repo="other/new", updated=days_ago(1), bodyText=f"@{ME}?")  # While it goes on.
        self.assertEqual(self.now(), ["Awaiting your reply\nother/new#3"])
        self.github.unread_issues = set()
        self.assertEqual(self.now(), [])

    def test_issues_kept_from_a_refused_repository_are_not_news_later(self) -> None:
        node = self.add_issue(1, "ready-for-human")
        self.add_issue(2, repo="acme/lib")
        self.told()
        self.github.refused_repositories["acme/app"] = SAML
        self.assertEqual(self.now(), [])
        del self.github.refused_repositories["acme/app"]
        self.assertEqual(self.now(), [])
        self.assertEqual(self.now(node, **labelled("needs-triage")), ["To triage\nacme/app#1"])

    def test_one_that_is_gone_is_news_when_it_comes_back(self) -> None:
        node = self.add_issue(1, "ready-for-human")
        self.add_issue(2)
        self.told()
        self.github.issues["acme/app"].remove(node)
        self.assertEqual(self.now(), [])
        self.github.issues["acme/app"].append(node)
        self.assertEqual(self.now(), ["Ready for you\nacme/app#1"])

    def test_one_stays_known_while_its_download_has_no_data(self) -> None:
        self.add_involving_issue(1, updated=days_ago(1), bodyText=f"@{ME}?")
        self.told()
        self.github.failing_issue_search = "gh: Bad Gateway (HTTP 502)"
        self.change_queries()
        self.assertEqual(self.now(), [])
        self.github.failing_issue_search = None
        self.assertEqual(self.now(), [])

    def test_one_elsewhere_that_is_too_old_is_silent(self) -> None:
        node = self.add_involving_issue(1, "needs-info", updated=days_ago(40))
        self.told()
        self.assertEqual(self.now(node, bodyText=f"@{ME}?"), [])
        self.assertEqual(self.now(node, updatedAt=days_ago(2)), ["Awaiting your reply\nother/tool#1"])

    def test_a_parent_that_only_heads_its_sub_issues_is_silent(self) -> None:
        parent = self.add_issue(1, "needs-info", **split_into(1))
        self.add_issue(2, "needs-info", **part_of(1))
        self.told()
        self.assertEqual(self.now(parent, **split_into(1, done=1)), [])  # GitHub's count is ahead of the sub-issue.

    def test_the_labels_you_give_several_issues_are_silent(self) -> None:
        for number in (1, 2):
            self.add_issue(number, "needs-info")
            self.add_issue_page(number, labels={"nodes": [{"name": "needs-info", "color": "0e8a16"}]})
        self.told()
        for number in (1, 2):
            self.assertEqual(self.post(f"/issue/acme/app/{number}/triage", {"label": "ready-for-human"}), (200, {}))
        self.assertEqual(self.now(), [])


class IssueSnoozeNotificationTests(IssueNotificationCase):
    def press_on_issue(self, name: str, number: int = 1) -> None:
        url = f"https://github.com/acme/app/issues/{number}"
        shown = shown_by(name, url, self.get("/?view=issues")[1]) if name == "snooze" else None
        self.assertEqual(self.post(f"/{name}", {"url": url} | ({"shown": shown} if shown else {})), (200, {}))

    def is_snoozed(self) -> bool:
        return 'id="lane-issue-snoozed"' in self.get("/?view=issues")[1]

    def test_it_is_silent_until_it_comes_back(self) -> None:
        node = self.add_issue(1, "ready-for-human")
        self.told()
        self.press_on_issue("snooze")
        self.assertEqual(self.now(node, **labelled("needs-info")), [])
        self.assertEqual(self.now(node, **labelled("ready-for-human")), [])
        self.said("alice")
        self.assertEqual(self.now(), ["Comment by @alice\nacme/app#1"])

    def test_one_back_for_another_reason_gives_its_section(self) -> None:
        node = self.add_issue(1, "ready-for-human", **blocked_by(linked(12)))
        self.told()
        self.press_on_issue("snooze")
        self.assertEqual(self.now(node, **blocked_by(linked(12, "CLOSED"))), ["Ready for you\nacme/app#1"])

    def test_unsnoozing_is_silent(self) -> None:
        self.add_issue(1, "ready-for-human")
        self.told()
        self.press_on_issue("snooze")
        self.assertEqual(self.now(), [])
        self.press_on_issue("wake")
        self.assertEqual(self.now(), [])

    def test_what_others_did_before_you_unsnooze_is_told(self) -> None:
        node = self.add_issue(1, "ready-for-human")
        self.told()
        self.press_on_issue("snooze")
        self.assertEqual(self.now(), [])
        self.press_on_issue("wake")
        node |= labelled("needs-triage")
        self.assertEqual(self.now(), ["To triage\nacme/app#1"])

    def test_a_snooze_is_over_with_no_page_open(self) -> None:
        node = self.add_issue(1, "ready-for-human")
        self.told()
        self.press_on_issue("snooze")
        node |= labelled("needs-triage")
        self.assertEqual(self.now(), ["To triage\nacme/app#1"])
        node |= labelled("ready-for-human")
        self.store.refresh()
        self.assertIn(">Snooze</button>", self.get("/?view=issues")[1])

    def test_a_label_you_add_does_not_bring_it_back_though_github_shows_it_late(self) -> None:
        self.add_issue(1, "ready-for-human")
        self.add_issue_page(1, **labelled("ready-for-human"))
        self.told()
        self.press_on_issue("snooze")
        self.github.stale_reads = 1
        self.assertEqual(self.post("/issue/acme/app/1/labels", {"add": ["needs-triage"], "remove": []}), (200, {}))
        self.assertEqual((self.now(), self.is_snoozed()), ([], True))


class IssueNewsWhileYouActTests(IssueNotificationCase):
    """What you do to an issue is silent. What others did before or meanwhile isn't."""

    def setUp(self) -> None:
        super().setUp()
        self.node = self.add_issue(1, "ready-for-human")
        self.add_issue_page(1)
        self.told()

    def act(self, part: str, number: int = 1, **request: Any) -> None:
        self.assertEqual(self.post(f"/issue/acme/app/{number}/{part}", {"title": f"Issue {number}", "was": [""], "body": ""} | request), (200, {}))

    def act_elsewhere(self, part: str, **request: Any) -> None:
        self.assertEqual(self.post(f"/issue/other/tool/2/{part}", request), (200, {}))

    def comment(self, body: str = "Because.", number: int = 1) -> None:
        self.act("comment", number, body=body)

    def test_setting_a_triage_label_and_taking_it_are_silent(self) -> None:
        self.add_issue(2)  # To triage.
        self.add_issue(3, "needs-info")
        self.add_issue_page(2)
        self.add_issue_page(3, **labelled("needs-info"))
        self.now()
        self.act("triage", 3, label="ready-for-human")
        self.act("assign", 2, assigned=True)  # To Assigned to you.
        self.assertEqual(self.now(), [])
        self.act("assign", 2, assigned=False)
        self.act("triage", 3, label="needs-triage")
        self.assertEqual(self.now(), [])

    def test_taking_one_elsewhere_whose_comments_then_wait_is_silent(self) -> None:
        said = comments(("alice", "Why?"))
        self.add_involving_issue(2, updated=days_ago(1), **said)
        self.add_issue_page(2, "other/tool")
        self.now()
        self.act_elsewhere("assign", assigned=True)
        self.assertIn("Awaiting your reply", self.get("/?view=issues")[1])
        self.assertEqual(self.now(), [])

    def test_what_others_say_while_you_label_or_take_it_is_told(self) -> None:
        requests: tuple[tuple[str, dict[str, Any]], ...] = (("triage", {"label": "needs-triage"}), ("assign", {"assigned": True}))
        for number, (part, request) in enumerate(requests, start=2):
            with self.subTest(part):
                self.add_issue(number, "needs-info")
                self.add_issue_page(number, **labelled("needs-info"))
                self.now()
                self.github.on_write = partial(self.said, "alice", number=number)
                self.act(part, number, **request)
                self.github.on_write = lambda: None
                self.assertEqual(self.now(), [f"Comment by @alice\nacme/app#{number}"])

    def test_what_you_do_is_silent_though_it_is_not_read_again_at_the_first_try(self) -> None:
        hers = {"nodes": [{"login": "alice"}]}
        self.add_issue(2, assignees=hers)  # Waiting on others.
        self.add_issue_page(2, assignees=hers)
        self.now()
        self.github.on_write = lambda: setattr(self.github, "bad_gateways", 1)
        self.act("assign", 2, assigned=True)
        self.assertEqual(self.now(), [])

    def test_your_comment_is_silent(self) -> None:
        self.comment()
        self.assertEqual(self.now(), [])

    def test_your_answer_is_silent(self) -> None:
        self.said("alice")
        self.assertEqual(self.now(), ["Comment by @alice\nacme/app#1"])
        self.comment()
        self.assertEqual(self.now(), [])

    def test_closing_and_reopening_are_silent(self) -> None:
        self.act("close", reason="completed")
        self.assertEqual(self.now(), [])
        self.act("reopen")
        self.assertEqual(self.now(), [])

    def test_reopening_right_after_closing_is_silent(self) -> None:
        self.act("close", reason="completed")
        self.act("reopen")
        self.assertEqual(self.now(), [])

    def test_one_you_did_not_know_of_is_silent_once_you_reopen_it(self) -> None:
        self.act("close", reason="completed")
        self.serve()
        self.told()
        self.act("reopen")
        self.assertEqual(self.now(), [])

    def test_one_that_is_new_to_the_list_is_known_after_you_act(self) -> None:
        """As one you open here will be: its id isn't known when you start."""
        with self.app.watch.acting_on(["I_acme/app_2"]):
            self.add_issue(2)
            self.store.refresh()
        self.assertEqual(self.now(), [])
        self.said("alice", number=2)
        self.assertEqual(self.now(), ["Comment by @alice\nacme/app#2"])

    def test_what_others_said_before_you_close_and_reopen_it_is_told(self) -> None:
        self.said("alice")
        self.act("close", reason="completed")
        self.act("reopen")
        self.assertEqual(self.now(), ["Comment by @alice\nacme/app#1"])

    def test_what_changed_before_is_told(self) -> None:
        self.node |= labelled("needs-triage")
        self.comment()
        self.assertEqual(self.now(), ["To triage\nacme/app#1"])
        self.assertEqual(self.now(), [])

    def test_a_blocker_that_closed_before_is_told(self) -> None:
        self.node |= blocked_by(linked(12))
        self.now()
        self.node |= blocked_by(linked(12, "CLOSED"))
        self.comment()
        self.assertEqual(self.now(), ["No longer blocked\nacme/app#1"])

    def test_what_others_say_meanwhile_is_told(self) -> None:
        self.github.on_write = partial(self.said, "alice")
        self.comment()
        self.github.on_write = lambda: None
        self.assertEqual(self.now(), ["Comment by @alice\nacme/app#1"])
        self.assertEqual(self.now(), [])

    def test_what_others_say_meanwhile_is_told_of_one_that_a_fetch_just_brought(self) -> None:
        """Saved, and not compared yet."""
        self.add_issue(2)
        with mock.patch.object(self.store, "on_fetched", lambda: None):
            self.store.refresh()
        self.github.on_write = partial(self.said, "alice", number=2)
        self.comment(number=2)
        self.github.on_write = lambda: None
        self.assertEqual(self.now(), ["Comment by @alice\nacme/app#2"])

    def test_a_fetch_while_you_act_does_not_tell_it(self) -> None:
        self.github.on_write = self.store.refresh
        self.act("close", reason="completed")
        self.act("reopen")  # Without the guard, that fetch would see it back.
        self.assertEqual(self.notified, [])
        self.github.on_write = lambda: None
        self.assertEqual(self.now(), [])

    def test_a_fetch_while_you_act_tells_the_news_of_others_later(self) -> None:
        def meanwhile() -> None:
            self.said("alice")
            self.store.refresh()

        self.github.on_write = meanwhile
        self.comment()
        self.github.on_write = lambda: None
        self.assertEqual(self.notified, [])
        self.assertEqual(self.now(), ["Comment by @alice\nacme/app#1"])

    def test_a_fetch_that_was_running_does_not_undo_what_you_did(self) -> None:
        """It read the list while the issue was closed."""
        self.act("close", reason="completed")
        with mock.patch.object(type(self.store), "is_refreshing", True):
            self.act("reopen")
        running = self.github.issues["acme/app"].pop()
        self.assertEqual(self.now(), [])
        self.github.issues["acme/app"].append(running)
        self.assertEqual(self.now(), [])


class IssueOpenedHereNotificationTests(IssueNotificationCase):
    """An issue you create here is silent, though it needs you. What others do isn't."""

    def setUp(self) -> None:
        super().setUp()
        self.add_issue(1, "needs-info")
        self.told()

    def create(self) -> int:
        """acme/app#2, without a label: it is to triage. Returns the answer's status."""
        written = json.dumps({"repository": "acme/app", "title": "It breaks", "description": "", "labels": []})
        self.notified.clear()
        return self.post("/new-issue/create", {"body": written, "was": [""], "labels": []})[0]

    def fetch_meanwhile(self) -> None:
        self.github.on_write = lambda: None
        self.store.refresh()

    def test_it_is_silent(self) -> None:
        self.assertEqual(self.create(), 200)
        self.assertEqual(self.now(), [])

    def test_a_fetch_that_runs_before_github_answers_says_nothing_of_it(self) -> None:
        self.github.on_write = self.fetch_meanwhile
        self.assertEqual(self.create(), 200)
        self.assertEqual(self.notified, [])
        self.assertEqual(self.now(), [])

    def test_so_does_one_while_it_is_looked_for(self) -> None:
        self.github.lost_answer, self.github.lost, self.github.meanwhile = "gh: timeout", {"issues"}, self.fetch_meanwhile
        self.assertEqual(self.create(), 200)
        self.assertEqual(self.notified, [])
        self.assertEqual(self.now(), [])

    def test_it_is_silent_when_it_cannot_be_read_again(self) -> None:
        self.github.on_write = lambda: setattr(self.github, "unreadable", "issues.graphql")
        self.assertEqual(self.create(), 200)
        self.github.unreadable = None
        self.assertEqual(self.now(), [])

    def test_what_somebody_says_on_it_before_it_is_first_read_is_told(self) -> None:
        self.github.on_write = lambda: setattr(self.github, "unreadable", "issues.graphql")
        self.create()
        self.github.unreadable = None
        self.said("alice", number=2)
        self.assertEqual(self.now(), ["Comment by @alice\nacme/app#2"])

    def test_what_is_opened_meanwhile_is_still_told(self) -> None:
        def others_open() -> None:
            self.add_issue(3, "ready-for-human")  # By bob.
            self.github.open_issue("acme/app", "From an agent", "")  # With your login: acme/app#4.
            self.fetch_meanwhile()

        self.github.on_write = others_open
        self.create()
        self.assertEqual([notification.body for notification in self.notified], ["Ready for you\nacme/app#3"])
        self.assertEqual(self.now(), ["To triage\nacme/app#4"])  # Held back until yours had its number.


class RestartTests(IssueNotificationCase):
    """After a restart, the first fetch tells what newly needs you since the last one, when that was less than a day ago."""

    def refresh_ago(self, ago: timedelta) -> None:
        """A fetch from that long before now."""
        with fetched_at(time.time() - ago.total_seconds()):
            self.store.refresh()

    def restart(self) -> None:
        """As you do it: nothing is left but what was saved."""
        watch, store = self.app.watch, self.store
        self.stop()
        wait_for("fetch")
        wait_for("prefetch")
        self.database.close()
        self.start_with(self.database.path)
        self.assertIsNot(self.app.watch, watch)
        self.assertIsNot(self.store, store)

    def test_what_newly_needs_you_is_told_in_one_notification(self) -> None:
        node = self.add_issue(1, "needs-info")
        self.mine()
        self.assertEqual(self.told(), [])
        self.restart()
        node |= labelled("ready-for-human")
        self.github.nodes[1] |= READY
        self.assertEqual(self.told(), [Notification("2 pull requests and issues need you", "Mine 1: ready to merge\nIssue 1: ready for you", "/")])
        self.assertEqual(self.told(), [])

    def test_what_was_told_is_not_told_again(self) -> None:
        self.add_issue(1, "needs-info")
        self.mine(commits=red())
        self.told()
        self.said("alice")
        self.github.nodes[1]["comments"] = {"nodes": [comment("bob")]}
        self.assertEqual(len(self.told()), 1)
        self.notified.clear()
        self.restart()
        self.assertEqual(self.told(), [])

    def test_the_last_fetch_has_to_be_less_than_a_day_old(self) -> None:
        for ago, told in ((timedelta(hours=23), ["Ready for you\nacme/app#1"]), (timedelta(days=1), [])):
            with self.subTest(ago=ago):
                self.start_over()
                self.github.issues.clear()
                node = self.add_issue(1, "needs-info")
                self.refresh_ago(ago)
                self.restart()
                node |= labelled("ready-for-human")
                self.assertEqual(self.now(), told)

    def test_also_when_the_first_one_after_the_start_waited_for_a_connection(self) -> None:
        for later, told in ((timedelta(hours=22), ["Ready for you\nacme/app#1"]), (timedelta(days=3), [])):
            with self.subTest(later=later):
                self.start_over()
                self.github.issues.clear()
                node = self.add_issue(1, "needs-info")
                self.refresh_ago(timedelta(hours=1))
                with self.offline():
                    self.restart()
                    self.assertEqual(self.now(), [])
                node |= labelled("ready-for-human")
                self.notified.clear()
                self.refresh_ago(-later)
                self.assertEqual([notification.body for notification in self.notified], told)

    def test_what_you_did_since_does_not_make_the_last_fetch_younger(self) -> None:
        node = self.add_issue(1, "needs-info")
        self.add_issue(2, "ready-for-human")
        self.add_issue_page(2, **labelled("ready-for-human"))
        self.refresh_ago(timedelta(days=2))
        self.assertEqual(self.post("/issue/acme/app/2/triage", {"label": "needs-info"}), (200, {}))
        self.restart()
        node |= labelled("ready-for-human")
        self.assertEqual(self.now(), [])

    def test_a_fetch_that_reads_nothing_does_not_count_as_one(self) -> None:
        """Without a connection, say: after the restart, and before it."""
        node = self.add_issue(1, "needs-info")
        self.mine()
        for ago, told in ((timedelta(days=2), []), (timedelta(hours=1), ["2 pull requests and issues need you"])):
            with self.subTest(ago=ago):
                self.start_over()
                node |= labelled("needs-info")
                self.github.nodes[1] |= {"mergeStateStatus": "BLOCKED", "reviewDecision": "REVIEW_REQUIRED"}
                self.refresh_ago(ago)
                with self.offline():
                    self.store.refresh()  # It is the saved copy that is still there.
                    self.restart()
                    self.assertEqual(self.told(), [])
                node |= labelled("ready-for-human")
                self.github.nodes[1] |= READY
                self.assertEqual([notification.title for notification in self.told()], told)

    def offline(self) -> Any:
        """GitHub doesn't answer."""
        def unanswered(*args: object, **kwargs: object) -> bytes:
            raise FetchError("gh: could not resolve host")

        return mock.patch.object(self.github, "run", unanswered)

    def test_the_first_fetch_of_a_download_that_never_succeeded_is_silent(self) -> None:
        self.add_issue(1, "ready-for-human")
        self.github.failing_issue_search = "gh: Bad Gateway (HTTP 502)"
        self.told()
        self.restart()
        self.add_involving_issue(2, updated=days_ago(1), bodyText=f"@{ME}?")
        self.github.failing_issue_search = None
        self.assertEqual(self.now(), [])
        self.add_involving_issue(3, updated=days_ago(1), bodyText=f"@{ME}?")
        self.assertEqual(self.now(), ["Awaiting your reply\nother/tool#3"])

    def test_what_github_refused_is_still_known_not_to_be_news(self) -> None:
        self.add_issue(1, "needs-info")
        self.add_issue(2, "ready-for-human", repo="acme/lib")
        self.github.refused_repositories["acme/lib"] = SAML
        self.told()
        self.restart()
        del self.github.refused_repositories["acme/lib"]
        self.assertEqual(self.now(), [])

    def test_what_you_did_before_is_not_news(self) -> None:
        self.mine(commits=red())
        self.mine(2, mergeStateStatus="BLOCKED")
        self.github.discuss(2, 100, "alice", "Why?", isResolved=True)
        self.add_issue(1, "ready-for-human")
        self.add_issue_page(1, **labelled("ready-for-human"))
        self.told()
        self.assertEqual(self.post("/review/acme/app/1/rerun", {})[0], 200)
        self.assertEqual(self.post("/review/acme/app/2/resolve", {"thread": "PRRT_100", "resolved": False})[0], 200)
        self.assertEqual(self.post("/issue/acme/app/1/triage", {"label": "needs-triage"}), (200, {}))
        self.restart()
        self.assertEqual(self.told(), [])

    def test_a_snooze_you_ended_before_is_not_news(self) -> None:
        self.mine(commits=red())
        self.told()
        self.assertEqual(self.press("snooze")[0], 200)
        self.assertEqual(self.told(), [])
        self.assertEqual(self.post("/wake", {"url": "https://github.com/acme/app/pull/1"})[0], 200)
        self.restart()
        self.assertEqual(self.told(), [])

    def test_an_issue_you_created_is_not_news(self) -> None:
        """Also one that couldn't be read again."""
        written = json.dumps({"repository": "acme/app", "title": "It breaks", "description": "", "labels": []})
        for is_read in (True, False):
            with self.subTest(is_read=is_read):
                self.start_over()
                self.github.issues.clear()
                self.add_issue(1, "needs-info")
                self.told()
                self.github.on_write = lambda: setattr(self.github, "unreadable", None if is_read else "issues.graphql")
                self.assertEqual(self.post("/new-issue/create", {"body": written, "was": [""], "labels": []})[0], 200)
                self.github.on_write, self.github.unreadable = lambda: None, None
                self.restart()
                self.assertEqual(self.told(), [])

    def test_an_issue_you_created_is_not_news_when_the_server_is_killed_right_after(self) -> None:
        """While it reads it back."""
        self.add_issue(1, "needs-info")
        self.told()
        run, copy, created = self.github.run, self.tmp / "killed.db", threading.Event()

        def watched(command: tuple[str, ...], stdin: bytes | None = None) -> bytes:
            if created.is_set() and not copy.exists() and "operationName=One" in command:
                shutil.copy(self.database.path, copy)  # As it is left then.
            return run(command, stdin)

        self.github.on_write = created.set
        written = json.dumps({"repository": "acme/app", "title": "It breaks", "description": "", "labels": []})
        with mock.patch.object(self.github, "run", watched):
            self.assertEqual(self.post("/new-issue/create", {"body": written, "was": [""], "labels": []})[0], 200)
        self.github.on_write = lambda: None
        self.assertTrue(copy.exists())
        self.stop()
        self.start_with(copy)
        self.assertEqual(self.told(), [])

    def test_what_others_did_while_you_acted_is_still_told(self) -> None:
        self.mine(commits=red())
        self.add_issue(1, "ready-for-human")
        self.add_issue_page(1)
        self.told()
        self.github.nodes[1]["comments"] = {"nodes": [comment("alice")]}
        self.assertEqual(self.post("/review/acme/app/1/rerun", {})[0], 200)  # It reads the pull request again.
        self.github.on_write = partial(self.said, "carol")
        self.assertEqual(self.post("/issue/acme/app/1/comment", {"title": "Issue 1", "was": [""], "body": "Because."}), (200, {}))
        self.github.on_write = lambda: None
        self.restart()
        self.assertEqual([notification.body for notification in self.told()], ["Mine 1: comment by @alice\nIssue 1: comment by @carol"])

    def test_what_is_known_of_one_that_is_gone_is_deleted(self) -> None:
        node = self.add_issue(1, "ready-for-human")
        self.mine(commits=red())
        self.told()
        self.github.issues["acme/app"].remove(node)
        self.github.listed["author:@me"].remove(1)
        self.told()
        self.restart()
        self.github.issues["acme/app"].append(node)
        self.github.listed["author:@me"].append(1)
        self.assertEqual([notification.title for notification in self.told()], ["2 pull requests and issues need you"])

    def test_when_what_was_saved_cannot_be_used(self) -> None:
        """As after an update that changed its shape: the first fetch is silent, and nothing else is affected."""
        node = self.add_issue(1, "needs-info")
        self.mine()
        changes: tuple[Callable[[str], str | bytes], ...] = (
            lambda content: "{" + content,
            lambda _: b"{\xff}",
            lambda _: "[]",
            lambda _: "{}",
            lambda content: content.replace('"needs_you"', '"wanted"'),
            lambda content: content.replace('"issue-waiting"', '"issue-gone"'),
        )
        for number, change in enumerate(changes):
            with self.subTest(number):
                self.start_over()
                node |= labelled("needs-info")
                self.github.nodes[1] |= {"mergeStateStatus": "BLOCKED", "reviewDecision": "REVIEW_REQUIRED"}
                self.told()
                self.rewrite("notifications", change)
                self.restart()
                node |= labelled("ready-for-human")
                self.github.nodes[1] |= READY
                self.assertEqual(self.told(), [])
                self.assertNotIn('class="error"', self.get("/?view=mine")[1])
                node |= labelled("needs-triage")
                self.assertEqual(self.now(), ["To triage\nacme/app#1"])
