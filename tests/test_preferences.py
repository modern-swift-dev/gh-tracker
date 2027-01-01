"""The settings that the settings page changes in config.env, which is always one in a temporary folder here."""

from __future__ import annotations

import json
import os
import re
import stat
import threading
import time
import unittest
from html import unescape
from pathlib import Path
from typing import Any
from unittest import mock

from ghtracker.config import DEFAULTS, Config, Preference, env_values, load_config, with_value
from ghtracker.server import TOKEN_HEADER, keep_fetching
from ghtracker.watch import Notification

from .review_case import ReviewCase, user
from .test_server import fetched_at, wait_for
from .test_triage import ME

CHANGED = "config.env changed since this page was loaded, so nothing was saved. Reload the page, then try again."
ENV = Path("config.env")  # Only named in messages.


class LineTests(unittest.TestCase):
    """What becomes of the file's text."""

    def assert_becomes(self, before: bytes, after: bytes, preference: Preference = Preference.REVIEWS_PER_PR, value: str = "5") -> None:
        self.assertEqual(with_value(before, preference, value), after)
        self.assertEqual(env_values(after, ENV), env_values(before, ENV) | {preference.value: value})

    def test_only_the_value_changes_in_its_line(self) -> None:
        around = "# Mine: é, GHT_REVIEWS_PER_PR=9\n\n  GHT_PORT = 9000\t\n{}\n#GHT_REVIEWS_PER_PR=7\nOTHER='a  b'\n"
        for line, after in (
            ("GHT_REVIEWS_PER_PR=2", "GHT_REVIEWS_PER_PR=5"), ('GHT_REVIEWS_PER_PR="2"', 'GHT_REVIEWS_PER_PR="5"'), ("GHT_REVIEWS_PER_PR='2'", "GHT_REVIEWS_PER_PR='5'"),
            ("export GHT_REVIEWS_PER_PR=2", "export GHT_REVIEWS_PER_PR=5"), ("  export  GHT_REVIEWS_PER_PR = '2' \t", "  export  GHT_REVIEWS_PER_PR = '5' \t"),
            ("GHT_REVIEWS_PER_PR=", "GHT_REVIEWS_PER_PR=5"), ("GHT_REVIEWS_PER_PR=''", "GHT_REVIEWS_PER_PR='5'"), ("GHT_REVIEWS_PER_PR=  ", "GHT_REVIEWS_PER_PR=  5"),
        ):
            with self.subTest(line):
                self.assert_becomes(around.format(line).encode(), around.format(after).encode())

    def test_the_last_line_of_a_name_set_twice_is_the_one_that_counts(self) -> None:
        self.assert_becomes(b"GHT_REVIEWS_PER_PR=1\nGHT_PORT=9000\nexport GHT_REVIEWS_PER_PR=2\n# End\n", b"GHT_REVIEWS_PER_PR=1\nGHT_PORT=9000\nexport GHT_REVIEWS_PER_PR=5\n# End\n")

    def test_a_line_is_added_when_there_is_none(self) -> None:
        for before, after in (
            (b"", b"GHT_REVIEWS_PER_PR=5\n"), (b"# GHT_REVIEWS_PER_PR=2\n", b"# GHT_REVIEWS_PER_PR=2\nGHT_REVIEWS_PER_PR=5\n"),
            (b"GHT_PORT=9000", b"GHT_PORT=9000\nGHT_REVIEWS_PER_PR=5\n"), (b"GHT_REVIEWS_PER_PR_=1\n", b"GHT_REVIEWS_PER_PR_=1\nGHT_REVIEWS_PER_PR=5\n"),
        ):
            with self.subTest(before):
                self.assert_becomes(before, after)

    def test_line_breaks_stay_as_they_are(self) -> None:
        self.assert_becomes(b"GHT_PORT=9000\r\nGHT_REVIEWS_PER_PR=2\r\n\r\n# End", b"GHT_PORT=9000\r\nGHT_REVIEWS_PER_PR=5\r\n\r\n# End")
        self.assert_becomes(b"GHT_REVIEWS_PER_PR=2", b"GHT_REVIEWS_PER_PR=5")
        self.assert_becomes(b"GHT_REVIEWS_PER_PR=\n\nGHT_PORT=9000\n", b"GHT_REVIEWS_PER_PR=5\n\nGHT_PORT=9000\n")

    def test_a_goal_that_is_worked_out_is_empty(self) -> None:
        self.assert_becomes(b'GHT_DAILY_REVIEW_GOAL="3"\n', b'GHT_DAILY_REVIEW_GOAL=""\n', Preference.DAILY_GOAL, "")


class PreferenceCase(ReviewCase):
    def setUp(self) -> None:
        kept = mock.patch.dict(os.environ)
        kept.start()
        self.addCleanup(kept.stop)
        for name in [name for name in os.environ if name.startswith("GHT_")]:
            del os.environ[name]
        super().setUp()
        self.env = self.tmp / "config.env"
        self.start_from("")

    def start_from(self, text: str) -> None:
        """Starts the server again, with that in config.env after its port."""
        self.env.write_text(f"GHT_PORT={self.port}\n{text}")
        self.restart_from_file()

    def restart_from_file(self) -> None:
        self.config = load_config(self.env)
        self.store.fetch_every(self.config.cache_ttl_seconds)
        self.serve()

    def page(self) -> str:
        status, page = self.get("/settings")
        self.assertEqual(status, 200, page)
        return page

    def stamp(self) -> str:
        found = re.search(r'<ul class="preferences" data-stamp="([^"]*)"', self.page())
        assert found
        return found[1]

    def row(self, preference: Preference) -> str:
        return self.page().split(f'<li><label for="{preference.value}">')[1].split("</li>")[0]

    def send(self, preference: Preference, value: str, stamp: str | None = None) -> tuple[int, dict[str, Any]]:
        """As its field does, on a page loaded now or when the file had that stamp."""
        return self.post("/settings/preference", {"name": preference.value, "value": value, "stamp": self.stamp() if stamp is None else stamp})

    def change(self, preference: Preference, value: str) -> None:
        status, answer = self.send(preference, value)
        self.assertEqual(status, 200, answer)
        self.assertEqual(answer["stamp"], self.stamp())

    def assert_refused(self, why: str, preference: Preference, value: str, stamp: str | None = None) -> None:
        """And nothing is written, nor used."""
        before, config = self.env.read_bytes() if self.env.is_file() else None, self.app.config
        status, answer = self.send(preference, value, stamp)
        self.assertEqual(status, 409, answer)
        self.assertIn(why, answer["error"])
        self.assertEqual(self.env.read_bytes() if self.env.is_file() else None, before)
        self.assertEqual(self.app.config, config)
        self.assert_nothing_left()

    def assert_nothing_left(self) -> None:
        self.assertEqual([path.name for path in self.env.parent.iterdir() if path.name.startswith(".config.env")], [])


class PreferenceTests(PreferenceCase):
    def test_each_says_what_it_does_and_its_default(self) -> None:
        defaults = {Preference.NOTIFICATIONS: "on", Preference.DAILY_GOAL: "worked out", Preference.WEEKLY_GOAL: "worked out", Preference.REVIEWS_PER_PR: "2",
                    Preference.REVIEW_TARGET: "8", Preference.AGENT: "claude", Preference.CACHE_TTL: "15"}
        self.assertEqual(list(defaults), list(Preference))
        for preference, default in defaults.items():
            with self.subTest(preference):
                row = self.row(preference)
                self.assertRegex(row, rf'^[A-Z][^<]+</label><(input|select)[^>]* id="{preference.value}" aria-describedby="about-{preference.value} said-{preference.value}"')
                self.assertRegex(row, rf'<p class="none" id="about-{preference.value}">[A-Z][^<]+\. Default: {default}\.</p>')

    def test_each_is_written_and_used_at_once(self) -> None:
        self.start_from("# Mine\nGHT_AGENT_MYTOOL='my-tool \"$GHT_PROMPT\"'\n")
        for preference, typed, line, used in (
            (Preference.NOTIFICATIONS, "off", "GHT_NOTIFICATIONS=off", lambda config: config.notifications is False),
            (Preference.DAILY_GOAL, "3", "GHT_DAILY_REVIEW_GOAL=3", lambda config: config.daily_review_goal == 3),
            (Preference.WEEKLY_GOAL, " 012 ", "GHT_WEEKLY_REVIEW_GOAL=12", lambda config: config.weekly_review_goal == 12),
            (Preference.WEEKLY_GOAL, "", "GHT_WEEKLY_REVIEW_GOAL=", lambda config: config.weekly_review_goal is None),
            (Preference.REVIEWS_PER_PR, "1", "GHT_REVIEWS_PER_PR=1", lambda config: config.reviews_per_pr == 1),
            (Preference.REVIEW_TARGET, "9999", "GHT_REVIEW_TARGET_HOURS=9999", lambda config: config.review_target_hours == 9999),
            (Preference.AGENT, "mytool", "GHT_AGENT=mytool", lambda config: config.default_agent == "mytool"),
            (Preference.CACHE_TTL, "20", "GHT_CACHE_TTL=1200", lambda config: config.cache_ttl_seconds == 1200),
        ):
            with self.subTest(preference, typed=typed):
                self.change(preference, typed)
                self.assertIn(line, self.env.read_text().splitlines())
                self.assertTrue(used(self.app.config))
                self.assertEqual(load_config(self.env), self.app.config)  # As after a restart.
                self.assertEqual(self.get("/")[0], 200)
        self.assertEqual(self.env.read_text().splitlines()[:3], [f"GHT_PORT={self.port}", "# Mine", "GHT_AGENT_MYTOOL='my-tool \"$GHT_PROMPT\"'"])
        self.assert_nothing_left()

    def test_the_list_shows_what_changed_and_pages_left_open_reload(self) -> None:
        self.add_pull(1, self.origin.commit_aside({"a.txt": "a\n"}))
        self.refresh()
        stamp = json.loads(self.get("/status")[1])["stamp"]
        self.change(Preference.CACHE_TTL, "20")
        self.change(Preference.AGENT, "codex")
        self.assertNotEqual(json.loads(self.get("/status")[1])["stamp"], stamp)
        page = self.get("/")[1]
        self.assertIn('data-ttl="1200"', page)
        self.assertIn('<option value="codex" selected>', page)

    def test_a_wrong_value_is_refused(self) -> None:
        whole = "Write a whole number from 0 to 9999"
        for preference, value, why in (
            (Preference.NOTIFICATIONS, "maybe", "Notifications are on or off."), (Preference.NOTIFICATIONS, "", "Notifications are on or off."),
            (Preference.DAILY_GOAL, "-1", f"{whole}, or nothing to have it worked out."), (Preference.WEEKLY_GOAL, "1.5", whole), (Preference.WEEKLY_GOAL, "10000", whole),
            (Preference.REVIEWS_PER_PR, "", whole), (Preference.REVIEWS_PER_PR, "two", whole), (Preference.REVIEWS_PER_PR, "٣", whole), (Preference.REVIEW_TARGET, "8h", whole),
            (Preference.REVIEW_TARGET, "9" * 5000, whole), (Preference.CACHE_TTL, "0", "Write a whole number from 1 to 9999."), (Preference.CACHE_TTL, "", "Write a whole number from 1 to 9999."),
            (Preference.AGENT, "nope", "No such agent."), (Preference.AGENT, "", "No such agent."), (Preference.AGENT, "rm -rf ~", "No such agent."),
        ):
            with self.subTest(preference, value=value[:10]):
                self.assert_refused(why, preference, value)

    def test_no_value_can_add_a_line_or_another_setting(self) -> None:
        for value in ("5\nGHT_AGENT_CLAUDE=evil", "5\rGHT_WORKDIR=/", "5\u2028GHT_PORT=1", '5" GHT_PORT=1', "claude\nGHT_AGENT_CLAUDE=evil", "on\n#", "5 # five"):
            for preference in Preference:
                with self.subTest(preference, value=value):
                    self.assert_refused("", preference, value)

    def test_an_agent_whose_name_cannot_be_written_is_refused(self) -> None:
        os.environ["GHT_AGENT_X\n#"] = "x"  # Only the environment can have such a name.
        self.restart_from_file()
        self.assertIsNotNone(self.app.config.agent("x\n#"))
        self.assert_refused("can’t be written in config.env", Preference.AGENT, "x\n#")

    def test_only_these_settings_can_be_changed(self) -> None:
        before, stamp = self.env.read_bytes(), self.stamp()
        for name in ("GHT_PORT", "GHT_WORKDIR", "GHT_LONG_LIVED_BRANCHES", "GHT_AGENT_CLAUDE", "GHT_AGENT_NEW", "PATH", "", "NOTIFICATIONS", "ght_agent", "GHT_AGENT\n", None, 1, ["GHT_AGENT"]):
            with self.subTest(name):
                self.assertEqual(self.post("/settings/preference", {"name": name, "value": "1", "stamp": stamp}), (400, {"error": "Malformed request"}))
        good: dict[str, Any] = {"name": "GHT_REVIEWS_PER_PR", "value": "1", "stamp": stamp}
        for wrong in ({"value": 1}, {"value": None}, {"stamp": None}):
            self.assertEqual(self.post("/settings/preference", good | wrong), (400, {"error": "Malformed request"}))
        self.assertEqual(self.post("/settings/preference", {"name": "GHT_REVIEWS_PER_PR", "value": "1"}), (400, {"error": "Malformed request"}))
        self.assertEqual(self.env.read_bytes(), before)

    def test_only_the_page_itself_can_change_one(self) -> None:
        before, body = self.env.read_bytes(), {"name": "GHT_REVIEWS_PER_PR", "value": "1", "stamp": self.stamp()}
        headers: tuple[dict[str, str], ...] = ({}, {TOKEN_HEADER: "wrong"}, {TOKEN_HEADER: ""})
        for header in headers:
            self.assertEqual(self.fetch("POST", "/settings/preference", header, body)[0], 403)
        self.assertEqual(self.fetch("POST", "/settings/preference", {TOKEN_HEADER: self.token, "Host": "evil.example"}, body)[0], 421)
        self.assertEqual(self.fetch("GET", "/settings/preference?name=GHT_REVIEWS_PER_PR&value=1")[0], 404)
        self.assertEqual(self.env.read_bytes(), before)

    def test_an_environment_variable_wins(self) -> None:
        os.environ["GHT_REVIEWS_PER_PR"] = "4"
        self.restart_from_file()
        row = self.row(Preference.REVIEWS_PER_PR)
        self.assertRegex(row, r'<input type="text"[^>]* value="4"[^>]* disabled>')
        self.assertIn("The environment variable <code>GHT_REVIEWS_PER_PR</code> sets it", row)
        self.assert_refused("The environment variable GHT_REVIEWS_PER_PR sets it", Preference.REVIEWS_PER_PR, "1")
        self.assertNotIn(" disabled", self.row(Preference.REVIEW_TARGET))

    def test_it_names_the_file_and_what_is_only_there(self) -> None:
        said = re.sub(r"<[^>]+>", "", self.page().split("<h2>Preferences</h2>")[1].split("</p>")[0])
        for what in (str(self.env), "The port", "GHT_WORKDIR", "long-lived branches", "agents’ commands", "restart"):
            self.assertIn(what, said)
        self.assertLess(self.page().index("<h2>Preferences</h2>"), self.page().index("<h2>Followed repositories</h2>"))

    def test_minutes_that_are_not_whole_are_shown_as_they_are(self) -> None:
        for seconds, shown in ((60, "1"), (90, "1.50"), (86400, "1440")):
            self.start_from(f"GHT_CACHE_TTL={seconds}\n")
            self.assertIn(f'value="{shown}"', self.row(Preference.CACHE_TTL))


class FileTests(PreferenceCase):
    """What may be wrong with it, and what becomes of it."""

    def test_it_is_made_when_there_is_none(self) -> None:
        self.env = self.tmp / "none" / "config.env"
        self.app.preferences._path = self.env
        self.change(Preference.REVIEWS_PER_PR, "1")
        self.assertEqual(self.env.read_text(), "GHT_REVIEWS_PER_PR=1\n")
        self.assertEqual(stat.S_IMODE(self.env.stat().st_mode), 0o600)

    def test_it_keeps_its_permissions(self) -> None:
        for mode in (0o644, 0o600, 0o640):
            self.env.chmod(mode)
            self.change(Preference.REVIEWS_PER_PR, str(mode % 7))
            self.assertEqual(stat.S_IMODE(self.env.stat().st_mode), mode)

    def test_a_symbolic_link_is_followed(self) -> None:
        dotfiles = self.tmp / "dotfiles"
        dotfiles.mkdir()
        kept = dotfiles / "ghtracker.env"
        self.env.rename(kept)
        (dotfiles / "link").symlink_to("ghtracker.env")
        self.env.symlink_to(dotfiles / "link")
        self.change(Preference.REVIEWS_PER_PR, "1")
        self.assertTrue(self.env.is_symlink())
        self.assertEqual(os.readlink(self.env), str(dotfiles / "link"))
        self.assertFalse(kept.is_symlink())
        self.assertEqual(kept.read_text(), f"GHT_PORT={self.port}\nGHT_REVIEWS_PER_PR=1\n")
        self.assertEqual(sorted(path.name for path in dotfiles.iterdir()), ["ghtracker.env", "link"])

    def test_a_change_made_by_hand_is_not_overwritten(self) -> None:
        stamp = self.stamp()
        by_hand = self.env.read_text() + "GHT_REVIEWS_PER_PR=3\n"
        self.env.write_text(by_hand)
        self.assert_refused(CHANGED, Preference.REVIEWS_PER_PR, "1", stamp)
        self.env.unlink()
        self.assert_refused(CHANGED, Preference.REVIEWS_PER_PR, "1", stamp)

    def test_one_made_since_is_not_overwritten(self) -> None:
        self.env.unlink()
        stamp = self.stamp()
        self.env.write_text("# Mine\n")
        self.assert_refused(CHANGED, Preference.REVIEWS_PER_PR, "1", stamp)

    def test_one_that_changes_while_it_is_written_is_not_overwritten(self) -> None:
        flush = os.fsync

        def and_an_editor_saves(descriptor: int) -> None:
            flush(descriptor)
            self.env.write_text("# By hand\n")

        stamp = self.stamp()
        with mock.patch("ghtracker.preferences.os.fsync", and_an_editor_saves):
            self.assertEqual(self.send(Preference.REVIEWS_PER_PR, "1", stamp), (409, {"error": CHANGED}))
        self.assertEqual(self.env.read_text(), "# By hand\n")
        self.assert_nothing_left()

    def test_of_two_tabs_the_second_has_to_reload(self) -> None:
        stamp = self.stamp()
        self.assertEqual(self.send(Preference.REVIEWS_PER_PR, "1", stamp)[0], 200)
        self.assert_refused(CHANGED, Preference.REVIEW_TARGET, "4", stamp)
        self.change(Preference.REVIEW_TARGET, "4")
        self.assertEqual(self.env.read_text(), f"GHT_PORT={self.port}\nGHT_REVIEWS_PER_PR=1\nGHT_REVIEW_TARGET_HOURS=4\n")

    def test_of_two_changes_at_once_one_is_refused(self) -> None:
        stamp, found = self.stamp(), []
        tabs = [threading.Thread(target=lambda value=value: found.append(self.send(Preference.REVIEWS_PER_PR, value, stamp)[0])) for value in "1346"]
        for tab in tabs:
            tab.start()
        for tab in tabs:
            tab.join()
        self.assertEqual(sorted(found), [200, 409, 409, 409])
        self.assertEqual(load_config(self.env), self.app.config)

    def test_what_changed_by_hand_waits_for_a_restart(self) -> None:
        self.assertNotIn("aren’t used yet", self.page())
        self.env.write_text(self.env.read_text() + "GHT_REVIEW_TARGET_HOURS=3\nGHT_AGENT_NEW=new\n")
        self.assertIn("config.env has changes that aren’t used yet.</strong> Restart gh-tracker to use them.", self.page())
        self.change(Preference.REVIEWS_PER_PR, "1")
        config = self.app.config
        self.assertEqual((config.reviews_per_pr, config.review_target_hours, config.agent("new")), (1, 8, None))
        self.assertIn("aren’t used yet", self.page())
        self.assert_refused("No such agent", Preference.AGENT, "new")
        self.restart_from_file()
        self.assertNotIn("aren’t used yet", self.page())

    def test_one_that_cannot_be_read(self) -> None:
        for content, why in ((b"GHT_AGENT=\xff\n", "It isn’t UTF-8."), (b"what\n", "cannot parse line: &#x27;what&#x27;"), (b"GHT_PORT=none\n", "GHT_PORT=none, instead of a whole number")):
            with self.subTest(content):
                self.env.write_bytes(content)
                self.assertIn("config.env can’t be used as it is.", self.page())
                self.assertIn(why, self.page())
                self.assert_refused("Nothing was saved. ", Preference.REVIEWS_PER_PR, "1")
                self.assert_refused(unescape(why), Preference.REVIEWS_PER_PR, "1")
        self.env.unlink()
        self.env.symlink_to(self.env)
        self.assertIn("Too many levels of symbolic links", self.page())
        self.assertEqual(self.send(Preference.REVIEWS_PER_PR, "1")[0], 409)
        self.assertTrue(self.env.is_symlink())

    def test_a_wrong_setting_can_be_corrected(self) -> None:
        self.env.write_text("GHT_REVIEWS_PER_PR=two\n")
        self.change(Preference.REVIEWS_PER_PR, "1")
        self.assertEqual(self.env.read_text(), "GHT_REVIEWS_PER_PR=1\n")

    @unittest.skipIf(os.geteuid() == 0, "root may write anywhere")
    def test_one_that_cannot_be_written(self) -> None:
        self.env.chmod(0o400)
        self.assert_refused(f"{self.env} can’t be written. Permission denied.", Preference.REVIEWS_PER_PR, "1")
        self.env.chmod(0o000)
        self.assertIn("Permission denied.", self.page())
        self.assertEqual(self.send(Preference.REVIEWS_PER_PR, "1")[0], 409)
        self.env.chmod(0o600)
        folder = self.tmp / "closed"
        folder.mkdir()
        self.env = self.env.rename(folder / "config.env")
        self.app.preferences._path = self.env
        folder.chmod(0o500)
        self.addCleanup(folder.chmod, 0o700)
        self.assert_refused("can’t be written. Permission denied.", Preference.REVIEWS_PER_PR, "1")


class LiveTests(PreferenceCase):
    """What the server does of it without a restart."""

    def setUp(self) -> None:
        super().setUp()
        self.commit = self.origin.commit_aside({"a.txt": "a\n"})
        self.add_pull(1, self.commit, "author:@me", author=user(ME), title="Mine")
        self.refresh()

    def news(self, number: int) -> list[Notification]:
        """What a fetch that finds another pull request to review sends."""
        self.add_pull(number, self.commit)
        self.store.refresh()
        shown = list(self.notified)
        self.mac.shown.clear()
        return shown

    def test_notifications_are_turned_off_and_on(self) -> None:
        self.assertEqual(len(self.news(2)), 1)
        self.change(Preference.NOTIFICATIONS, "off")
        self.assertEqual(self.news(3), [])
        self.change(Preference.NOTIFICATIONS, "on")
        self.assertEqual([one.path for one in self.news(4)], ["/review/acme/app/4"])  # And nothing of #3, which came before.

    def test_their_problem_is_only_said_while_they_are_on(self) -> None:
        def problem() -> str:
            return str(json.loads(self.get("/status")[1])["problem"])

        self.change(Preference.NOTIFICATIONS, "off")
        self.mac.answer = "denied"
        self.change(Preference.NOTIFICATIONS, "on")  # macOS is asked at once.
        wait_for("notifier")
        self.assertIn("turn them off in Settings", problem())
        self.change(Preference.NOTIFICATIONS, "off")
        self.assertEqual(problem(), "")

    def test_the_server_only_fetches_by_itself_while_they_are_on(self) -> None:
        self.change(Preference.NOTIFICATIONS, "off")
        asked = threading.Event()
        with mock.patch.object(self.store, "refresh_in_background_if_stale", asked.set):
            stop = keep_fetching(self.app, every=0.01)
            self.addCleanup(stop.set)
            self.assertFalse(asked.wait(0.2))
            self.app.preferences.save(Preference.NOTIFICATIONS, "on", self.stamp())
            self.assertTrue(asked.wait(10))
            stop.set()

    def test_the_time_between_fetches_counts_from_the_last_one(self) -> None:
        with fetched_at(time.time() - 10 * 60):
            self.store.refresh()
        wait_for("prefetch")
        self.assertFalse(self.store.refresh_in_background_if_stale())  # 15 minutes.
        self.change(Preference.CACHE_TTL, "11")
        self.assertFalse(self.store.refresh_in_background_if_stale())
        self.change(Preference.CACHE_TTL, "9")
        self.assertTrue(self.store.refresh_in_background_if_stale())
        wait_for("fetch")
        self.assertFalse(self.store.refresh_in_background_if_stale())

    def test_a_page_has_the_settings_from_before_or_after_a_change(self) -> None:
        """Never some of each: here both change while the page is made."""
        seen: list[Config] = []
        apply = self.app.snoozes.apply

        def and_settings_change(read: Any) -> Any:
            if not seen:
                seen.append(self.app.config)
                self.change(Preference.AGENT, "codex")
                self.change(Preference.CACHE_TTL, "20")
            return apply(read)

        with mock.patch.object(self.app.snoozes, "apply", and_settings_change):
            page = self.get("/")[1]
        self.assertIn('data-ttl="900"', page)
        self.assertIn('<option value="claude" selected>', page)
        self.assertEqual((self.app.config.default_agent, self.app.config.cache_ttl_seconds), ("codex", 1200))

    def test_the_defaults_do_not_come_from_the_environment(self) -> None:
        self.assertEqual((DEFAULTS.notifications, DEFAULTS.daily_review_goal, DEFAULTS.reviews_per_pr, DEFAULTS.cache_ttl_seconds), (True, None, 2, 900))
