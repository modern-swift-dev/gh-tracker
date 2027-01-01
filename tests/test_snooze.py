"""Snoozing until a time, on the server review_case.py runs: what each choice means, when what is snoozed comes back, and
what is then notified."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
import unittest
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest import mock

from ghtracker import database
from ghtracker.server import keep_fetching
from ghtracker.snooze import TooLate, Until, end_of
from ghtracker.watch import Notification

from .test_database import VERSION_1, SnoozedCase
from .test_merge import based_on
from .test_notifications import READY, IssueNotificationCase, labelled
from .test_server import fetched_at, shown_by, wait_for
from .test_triage import comment, part_of

PAST = (409, {"error": "9:00 on that day is past: pick a later one."})
STALE = (400, {"error": "Stale page: reload it and try again."})


@contextmanager
def clocks_of(zone: str) -> Iterator[None]:
    """This computer is in that time zone meanwhile."""
    with mock.patch.dict(os.environ, {"TZ": zone}):
        time.tzset()
        try:
            yield
        finally:
            os.environ.pop("TZ")
            time.tzset()
    time.tzset()


@contextmanager
def at(moment: datetime) -> Iterator[None]:
    """The snoozes' clock says so meanwhile, and nothing else's does."""
    with mock.patch("ghtracker.snooze._now", lambda: moment.astimezone(UTC)):
        yield


def in_days(days: int) -> datetime:
    """9:00 on that day from now."""
    return datetime.combine((datetime.now() + timedelta(days=days)).date(), datetime.min.time().replace(hour=9)).astimezone()


class ChoiceTests(unittest.TestCase):
    """What each choice means, in Montréal, where it is 5 hours earlier than UTC, and 4 in summer."""

    def setUp(self) -> None:
        self.enterContext(clocks_of("America/Toronto"))

    def end(self, now: str, until: Until, day: str = "") -> str | None:
        """Both in local time, the last with its offset."""
        with at(datetime.fromisoformat(now).astimezone()):
            found = end_of(until, day)
        return None if found is None else found.astimezone().isoformat(timespec="minutes")

    def test_each_choice(self) -> None:
        wednesday = "2027-01-06T13:20:45"
        for until, day, end in (
            (Until.SOMETHING_NEW, "", None),
            (Until.LATER_TODAY, "", "2027-01-06T16:20-05:00"),
            (Until.TOMORROW, "", "2027-01-07T09:00-05:00"),
            (Until.NEXT_WEEK, "", "2027-01-11T09:00-05:00"),
            (Until.DAY, "2027-02-02", "2027-02-02T09:00-05:00"),
            (Until.DAY, "2099-12-31", "2099-12-31T09:00-05:00"),
        ):
            with self.subTest(until):
                self.assertEqual(self.end(wednesday, until, day), end)

    def test_next_week_is_the_monday_that_comes(self) -> None:
        for today in ("2027-01-04T08:00", "2027-01-10T23:59"):  # A Monday, and the Sunday after it.
            with self.subTest(today):
                self.assertEqual(self.end(today, Until.NEXT_WEEK), "2027-01-11T09:00-05:00")

    def test_it_is_9_00_there_when_the_clocks_change_that_night(self) -> None:
        for now, until, day, end in (
            ("2027-03-13T20:00", Until.TOMORROW, "", "2027-03-14T09:00-04:00"),  # 12 hours later.
            ("2027-11-06T20:00", Until.TOMORROW, "", "2027-11-07T09:00-05:00"),  # 14 hours later.
            ("2027-03-12T10:00", Until.NEXT_WEEK, "", "2027-03-15T09:00-04:00"),
            ("2027-03-12T10:00", Until.DAY, "2027-07-01", "2027-07-01T09:00-04:00"),
        ):
            with self.subTest(now, until=until):
                self.assertEqual(self.end(now, until, day), end)

    def test_later_today_ends_with_the_workday(self) -> None:
        self.assertEqual(self.end("2027-01-06T14:00:59", Until.LATER_TODAY), "2027-01-06T17:00-05:00")
        for now in ("2027-01-06T14:01", "2027-01-06T22:30"):
            with self.subTest(now), self.assertRaises(TooLate):
                self.end(now, Until.LATER_TODAY)

    def test_a_day_has_to_be_one_whose_9_00_is_to_come(self) -> None:
        self.assertEqual(self.end("2027-01-06T08:59", Until.DAY, "2027-01-06"), "2027-01-06T09:00-05:00")
        for day in ("2027-01-06", "2027-01-05", "0001-01-01"):
            with self.subTest(day), self.assertRaises(TooLate):
                self.end("2027-01-06T09:00", Until.DAY, day)
        for day in ("", "None", "tomorrow", "2027-02-30", "9999-12-31", "1", "2027-01-07T12:00"):
            with self.subTest(day), self.assertRaises(ValueError):
                self.end("2027-01-06T09:00", Until.DAY, day)


class TimedSnoozeTests(SnoozedCase):
    """On the list: acme/app#1 to #3 ask for your review, and acme/app#11 to #13 are issues for you to do."""

    def snooze_until(self, number: int, until: Until, **more: str) -> None:
        press = self.press_on_issue if number > 10 else self.press
        self.assertEqual(press("snooze", number, until=until.value, **more), (200, {}))

    def stamp(self) -> str:
        """As a page left open asks for it."""
        found = re.search(r'"stamp": "(\w+)"', self.get("/status")[1])
        assert found
        return found[1]

    def rows(self, address: str) -> list[tuple[str, str | None]]:
        """Of its Snoozed section: each number, and when it comes back, as this computer's clock says it."""
        section = re.split(r'<details class="lane" data-lane="(?:review|issue)-snoozed"', self.get(address)[1])[1]
        return [
            (number, None if until is None else datetime.fromisoformat(until).astimezone().strftime("%Y-%m-%d %H:%M"))
            for number, until in re.findall(r'data-ref="acme/app#(\d+)".*?<span class="comes-back">Back (?:when something is new|<time class="back" datetime="([^"]+)">[^<]+</time>)</span>', section, re.DOTALL)
            for until in [until or None]
        ]

    def test_those_with_a_time_come_first_soonest_first(self) -> None:
        far, near = (in_days(days).date().isoformat() for days in (20, 10))
        for first, address in ((1, "/?view=reviews"), (11, "/?view=issues")):
            with self.subTest(address):
                self.snooze_until(first, Until.SOMETHING_NEW)
                self.snooze_until(first + 1, Until.DAY, day=far)
                self.snooze_until(first + 2, Until.DAY, day=near)
                self.assertEqual(self.rows(address), [(str(first + 2), f"{near} 09:00"), (str(first + 1), f"{far} 09:00"), (str(first), None)])

    def test_a_stack_and_the_sub_issues_of_a_parent_come_with_their_soonest(self) -> None:
        self.add_pull(4, self.origin.head, title="Pull 4", **based_on(3, "topic-3"))
        for number in (14, 15):
            self.add_issue(number, "ready-for-human", title=f"Issue {number}", **part_of(100))
        self.refresh()
        far, near = (in_days(days).date().isoformat() for days in (20, 10))
        for numbers, address in (((1, 2, 3, 4), "/?view=reviews"), ((11, 12, 14, 15), "/?view=issues")):
            with self.subTest(address):
                alone, soonest, member, other = numbers
                self.snooze_until(alone, Until.SOMETHING_NEW)
                self.snooze_until(soonest, Until.DAY, day=near)
                self.snooze_until(member, Until.SOMETHING_NEW)
                self.snooze_until(other, Until.DAY, day=far)
                found = [int(number) for number, _ in self.rows(address)]
                self.assertEqual((found[0], set(found[1:3]), found[3]), (soonest, {member, other}, alone))

    def test_it_comes_back_without_a_fetch_and_open_pages_learn_it_once(self) -> None:
        for number in (1, 11):
            self.snooze_until(number, Until.TOMORROW)
        before = self.stamp()
        with at(in_days(1) - timedelta(minutes=1)):
            self.assertEqual((self.snoozed(), self.stamp()), ([1, 11], before))
        with at(in_days(1)), mock.patch.object(self.store, "_start_locked", side_effect=AssertionError("It fetched")):
            after = self.stamp()
            self.assertNotEqual(after, before)
            self.assertEqual(self.snoozed(), [])
            self.app.watch.without_fetch()
            self.assertEqual(self.stamp(), after)

    def test_the_page_that_shows_it_first_is_not_behind(self) -> None:
        self.snooze_until(1, Until.TOMORROW)
        with at(in_days(1)):
            self.assertIn(f'data-stamp="{self.stamp()}"', page := self.get("/?view=reviews")[1])
            self.assertNotIn("review-snoozed", page.split("<main")[1].split("</main>")[0])

    def test_unsnoozing_ends_it_before_its_time(self) -> None:
        for number in (1, 11):
            self.snooze_until(number, Until.TOMORROW)
            self.press_on("wake", number)
        self.assertEqual(self.snoozed(), [])
        before = self.stamp()
        with at(in_days(1)):
            self.assertEqual(self.stamp(), before)

    def test_what_is_picked_last_counts(self) -> None:
        page = self.get("/?view=reviews")[1]
        self.snooze_until(1, Until.TOMORROW)
        self.assertEqual(self.press("snooze", 1, page, until=Until.SOMETHING_NEW.value), (200, {}))
        with at(in_days(1)):
            self.assertEqual(self.snoozed(), [1])

    def test_what_is_not_a_time_to_come_is_refused(self) -> None:
        yesterday = (datetime.now() - timedelta(days=1)).date().isoformat()
        for number, press in ((1, self.press), (11, self.press_on_issue)):
            for more, answer in (
                ({"until": "someday"}, STALE),
                ({"until": ""}, STALE),
                ({"until": "day"}, STALE),
                ({"until": "day", "day": "soon"}, STALE),
                ({"until": "day", "day": yesterday}, PAST),
            ):
                with self.subTest(number=number, **more):
                    self.assertEqual(press("snooze", number, None, **more), answer)
            with at(datetime.now().astimezone().replace(hour=14, minute=1)):
                self.assertEqual(press("snooze", number, None, until="later-today"), (409, {"error": "It’s too late for later today: pick another time."}))
        self.assertEqual(self.snoozed(), [])


class UpgradedSnoozeTests(SnoozedCase):
    def test_every_snooze_keeps_its_rule_and_can_get_a_time(self) -> None:
        """From the last version without times."""
        file = self.tmp / "version 5" / "ghtracker.db"
        file.parent.mkdir()
        with closing(sqlite3.connect(file)) as made:
            made.executescript(VERSION_1.replace("<head>", self.origin.head))
            for upgrade in database._UPGRADES[1:5]:
                made.executescript(upgrade)
            made.executescript("PRAGMA user_version = 5")
            before = made.execute("SELECT id, kind, repo, number, content FROM snoozes ORDER BY id").fetchall()
        self.assertEqual(len(before), 2)
        self.stop()
        self.start_with(file)
        with self.database.transaction() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (len(database._UPGRADES),))
            self.assertEqual(db.execute("SELECT id, kind, repo, number, content FROM snoozes ORDER BY id").fetchall(), before)
        self.refresh()
        with at(in_days(5000)):  # No time ends them.
            self.assertEqual(self.snoozed(), [1, 11])
        self.assertEqual(self.press("snooze", 2, until="tomorrow"), (200, {}))
        with at(in_days(1)):
            self.assertEqual(self.snoozed(), [1, 11])


BOTH = ["Mine 1: ready to merge\nIssue 11: ready for you"]


class BackTests(IssueNotificationCase):
    """What is notified of those whose time comes. Yours #1 is ready to merge, and issue #11 is for you to do."""

    def setUp(self) -> None:
        super().setUp()
        self.mine(**READY)
        self.issue = self.add_issue(11, "ready-for-human")
        self.told()

    def press_on_issue(self, name: str, **more: str) -> None:
        url = "https://github.com/acme/app/issues/11"
        shown = {"shown": shown_by(name, url, self.get("/?view=issues")[1])} if name == "snooze" else {}
        self.assertEqual(self.post(f"/{name}", {"url": url, **shown, **more}), (200, {}))

    def snooze(self) -> None:
        self.assertEqual(self.press("snooze", until="tomorrow"), (200, {}))
        self.press_on_issue("snooze", until="tomorrow")
        self.assertEqual(self.told(), [])

    def minute(self) -> list[str]:
        """What the check of every minute sends."""
        self.notified.clear()
        self.app.watch.without_fetch()
        return [notification.body for notification in self.notified]

    def restart(self) -> None:
        """As you do it: nothing is left but what was saved."""
        self.stop()
        wait_for("fetch")
        wait_for("prefetch")
        self.database.close()
        self.start_with(self.database.path)

    def test_the_check_of_every_minute_tells_it_once(self) -> None:
        self.snooze()
        self.assertEqual(self.minute(), [])
        with at(in_days(1)):
            self.assertEqual(self.minute(), BOTH)
            self.assertEqual((self.minute(), self.now(), self.minute()), ([], [], []))
        self.restart()
        with at(in_days(2)):
            self.assertEqual((self.now(), self.minute()), ([], []))

    def test_an_open_page_learns_it_when_the_check_of_every_minute_told_it_first(self) -> None:
        self.snooze()
        before = json.loads(self.get("/status")[1])["stamp"]
        with at(in_days(1)):
            self.assertEqual(self.minute(), BOTH)
            self.assertNotEqual(json.loads(self.get("/status")[1])["stamp"], before)

    def test_one_alone_opens_its_page(self) -> None:
        self.press_on_issue("snooze", until="tomorrow")
        self.notified.clear()
        with at(in_days(1)):
            self.app.watch.without_fetch()
        self.assertEqual(self.notified, [Notification("Issue 11", "Ready for you\nacme/app#11", "/issue/acme/app/11")])

    def test_a_page_that_shows_it_first_changes_nothing(self) -> None:
        self.snooze()
        with at(in_days(1)):
            for address in ("/", "/?view=mine", "/?view=issues", "/status"):
                self.get(address)
            self.assertEqual(self.minute(), BOTH)

    def test_something_new_first_ends_it_for_good(self) -> None:
        self.snooze()
        self.github.nodes[1]["comments"] = {"nodes": [comment("alice")]}
        self.said("alice", number=11)
        self.assertEqual(len(self.told()), 1)
        with at(in_days(1)):
            self.assertEqual((self.minute(), self.now()), ([], []))

    def test_something_new_read_after_its_time_is_told_with_it(self) -> None:
        self.snooze()
        self.github.nodes[1]["comments"] = {"nodes": [comment("alice")]}
        self.said("alice", number=11)
        with at(in_days(1)):
            self.assertEqual(len(self.told()), 1)
            self.assertEqual((self.minute(), self.now()), ([], []))

    def test_unsnoozed_before_is_silent(self) -> None:
        self.snooze()
        self.post("/wake", {"url": "https://github.com/acme/app/pull/1"})
        self.press_on_issue("wake")
        with at(in_days(1)):
            self.assertEqual((self.minute(), self.now()), ([], []))

    def test_snoozed_again_before_it_was_told_waits_for_the_new_time(self) -> None:
        self.snooze()
        with at(in_days(1)):
            self.assertEqual(self.press("snooze", until="tomorrow"), (200, {}))
            self.press_on_issue("snooze", until="tomorrow")
            self.assertEqual(self.minute(), [])
        with at(in_days(2)):
            self.assertEqual(self.minute(), BOTH)

    def test_one_that_needs_you_no_more_is_silent(self) -> None:
        self.snooze()
        self.github.nodes[1]["isDraft"] = True
        self.issue |= labelled("needs-info")
        self.assertEqual(self.now(), [])
        with at(in_days(1)):
            self.assertEqual((self.minute(), self.now()), ([], []))

    def test_a_fetch_that_runs_then_tells_it_once_with_what_it_reads(self) -> None:
        self.snooze()
        runs, ends, run = threading.Event(), threading.Event(), self.github.run
        self.addCleanup(ends.set)

        self.github.issues["acme/app"].remove(self.issue)  # Closed meanwhile.
        self.notified.clear()

        def slow(command: tuple[str, ...], stdin: bytes | None = None, timeout: float = 120) -> bytes:
            runs.set()
            ends.wait(20)
            return run(command, stdin, timeout)

        with at(in_days(1)), mock.patch.object(self.github, "run", slow):
            fetch = threading.Thread(target=self.store.refresh)
            fetch.start()
            self.assertTrue(runs.wait(20))
            self.app.watch.without_fetch()
            self.assertEqual(self.notified, [])
            ends.set()
            fetch.join(20)
            self.assertEqual([notification.body for notification in self.notified], ["Ready to merge\nacme/app#1"])
            self.assertEqual(self.minute(), [])

    def test_a_fetch_that_fails_then_tells_it_from_what_is_saved(self) -> None:
        self.snooze()
        self.github.down = "error connecting to api.github.com"
        with at(in_days(1)):
            self.assertEqual(self.now(), BOTH)
            self.assertEqual(self.minute(), [])

    def test_while_you_act_on_it_it_waits_for_the_next_minute(self) -> None:
        self.snooze()
        with at(in_days(1)):
            with self.app.watch.acting_on(["PR_1"]):
                self.assertEqual(self.minute(), ["Ready for you\nacme/app#11"])
            self.assertEqual(self.minute(), ["Ready to merge\nacme/app#1"])
            self.assertEqual(self.minute(), [])

    def test_when_the_server_was_stopped_the_first_fetch_tells_it_once(self) -> None:
        """Also after more than a day, when that fetch is silent about everything else."""
        for ago in (timedelta(hours=1), timedelta(days=4)):
            with self.subTest(ago=ago):
                self.snooze()
                with fetched_at(time.time() - ago.total_seconds()):
                    self.store.refresh()
                self.restart()
                with at(in_days(1)):
                    self.assertEqual(self.minute(), [])  # What is saved can be from days ago.
                    self.assertIn(">Snooze</button>", self.get("/?view=mine")[1])
                    self.assertEqual(self.now(), BOTH)
                    self.assertEqual((self.minute(), self.now()), ([], []))

    def test_stopped_before_it_was_told_it_still_is(self) -> None:
        self.snooze()
        with at(in_days(1)):
            self.assertIn(">Snooze</button>", self.get("/?view=mine")[1])
            self.restart()
            self.assertEqual(self.now(), BOTH)

    def test_the_server_checks_only_while_notifications_are_on(self) -> None:
        self.snooze()
        checked = threading.Event()
        check = self.app.watch.without_fetch

        def noticed() -> None:
            check()
            checked.set()

        with at(in_days(1)), mock.patch.object(self.app.watch, "without_fetch", noticed):
            self.app.preferences.config = replace(self.config, notifications=False)
            stop = keep_fetching(self.app, every=0.01)
            self.addCleanup(stop.set)
            self.assertFalse(checked.wait(0.2))
            self.app.preferences.config = self.config
            self.assertTrue(checked.wait(10))
            stop.set()
            self.assertEqual([notification.body for notification in self.notified], BOTH)
        wait_for("fetch")
