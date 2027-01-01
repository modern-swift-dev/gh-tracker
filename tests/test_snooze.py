"""Snoozing until a time, on the server review_case.py runs: what each choice means, and when what is snoozed comes
back."""

from __future__ import annotations

import os
import re
import sqlite3
import time
import unittest
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from unittest import mock

from ghtracker import database
from ghtracker.snooze import TooLate, Until, end_of

from .test_database import VERSION_1, SnoozedCase
from .test_merge import based_on
from .test_triage import part_of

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
