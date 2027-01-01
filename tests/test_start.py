"""Starting and stopping the server as you do: a process of its own, on a copy of gh-tracker in a temporary folder, with
fake gh and git commands. They only write down that they were started, and take their time."""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing, suppress
from http.client import HTTPConnection
from pathlib import Path

from ghtracker.config import ROOT
from ghtracker.database import Database
from ghtracker.github.store import Store

from .test_server import _free_port, _ManyPullRequests, fetched_at

# The one it starts is git's own git-remote-https, say.
SLOW = """#!/bin/sh
sleep {seconds} &
echo "$$ $! ${{0##*/}} $1" >> {log}
wait
exit 1
"""


class StartCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.app = self.tmp / "app"
        self.file = self.app / "data" / "ghtracker.db"
        for name in ("ghtracker", "queries"):
            shutil.copytree(ROOT / name, self.app / name, ignore=shutil.ignore_patterns("__pycache__"))
        self.log = self.tmp / "commands"
        self.log.touch()
        self.port = _free_port()
        self.commands_take(60)
        self.addCleanup(self.end_commands)
        # Tests that run in the background of a script ignore Ctrl-C, and what they start would too.
        self.addCleanup(signal.signal, signal.SIGINT, signal.signal(signal.SIGINT, signal.default_int_handler))

    def commands_take(self, seconds: float) -> None:
        (self.tmp / "bin").mkdir(exist_ok=True)
        for name in ("gh", "git"):
            path = self.tmp / "bin" / name
            path.write_text(SLOW.format(seconds=seconds, log=self.log))
            path.chmod(0o755)

    def start(self, **settings: str) -> subprocess.Popen[str]:
        """In a session of its own, as in a terminal."""
        environment = {name: value for name, value in os.environ.items() if not name.startswith("GHT_")}
        environment |= {"HOME": str(self.tmp / "home"), "PATH": f"{self.tmp / 'bin'}:/usr/bin:/bin", "GHT_PORT": str(self.port), "GHT_NOTIFICATIONS": "off", "GHT_WORKDIR": f"{self.tmp}/none/{{owner}}/{{name}}"}
        process = subprocess.Popen([sys.executable, "-m", "ghtracker"], cwd=self.app, env=environment | settings, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, start_new_session=True)
        self.addCleanup(process.communicate)
        self.addCleanup(process.kill)
        return process

    def serving(self, **settings: str) -> subprocess.Popen[str]:
        process = self.start(**settings)
        assert process.stderr is not None
        self.assertIn("Serving on", process.stderr.readline())
        return process

    def refusal(self, **settings: str) -> str:
        """What it says instead of starting."""
        process = self.start(**settings)
        _, said = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 1, said)
        self.assertEqual(len(said.splitlines()), 1, said)
        return said

    def end_commands(self) -> None:
        for pid in self.pids():
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)

    def pids(self) -> list[int]:
        return [int(pid) for line in self.started() for pid in line.split()[:2]]

    def ask(self) -> HTTPConnection:
        """For the list, without waiting for it."""
        connection = HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(connection.close)
        connection.request("GET", "/")
        return connection

    def started(self) -> list[str]:
        return self.log.read_text().splitlines()

    def wait_for_commands(self, count: int) -> None:
        deadline = time.monotonic() + 10
        while len(self.started()) < count:
            self.assertLess(time.monotonic(), deadline, self.started())
            time.sleep(0.02)

    def assert_stops(self, process: subprocess.Popen[str], how: signal.Signals = signal.SIGINT) -> None:
        """Within 2 seconds, with every command, and without starting another."""
        os.killpg(process.pid, how)
        began = time.monotonic()
        time.sleep(0.2)
        before = self.started()
        _, said = process.communicate(timeout=10)
        self.assertLess(time.monotonic() - began, 2)
        self.assertEqual((process.returncode, [line for line in said.splitlines() if '"GET / ' not in line]), (0, []))
        self.assertEqual(self.started(), before)
        self.assertEqual([pid for pid in self.pids() if _is_running(pid)], [])
        Database(self.file).close()  # It can be opened, and isn't damaged.


class StopTests(StartCase):
    def test_ctrl_c_during_the_first_fetch(self) -> None:
        for how in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            self.log.write_text("")
            process = self.serving()
            self.ask()
            self.wait_for_commands(6)
            self.assert_stops(process, how)

    def test_ctrl_c_while_pull_requests_are_fetched_ahead(self) -> None:
        with closing(Database(self.file)) as database, fetched_at(0):
            Store(_ManyPullRequests(self.app / "queries"), database, ttl_seconds=60).refresh()
        self.commands_take(0.1)
        process = self.serving()
        self.assertEqual(self.ask().getresponse().status, 200)
        self.wait_for_commands(12)  # Of the 6 downloads, then about 60 to come.
        self.assert_stops(process)
        self.assertLess(len(self.started()), 30)

    def test_ctrl_c_when_nothing_runs(self) -> None:
        self.assert_stops(self.serving())


class OneServerTests(StartCase):
    def test_another_on_the_same_folder_is_refused_until_the_first_one_ends(self) -> None:
        first = self.serving()
        said = self.refusal(GHT_PORT=str(_free_port()))
        self.assertIn("already running", said)
        self.assertIn(str(self.app), said)

        # Killed while it fetches: what it started goes on, and doesn't count.
        self.ask()
        self.wait_for_commands(6)
        first.kill()
        first.wait()
        self.assertTrue(all(map(_is_running, self.pids())))
        self.port = _free_port()
        self.serving()


class SettingTests(StartCase):
    def test_a_wrong_one_is_named(self) -> None:
        for name, value in (("GHT_PORT", ""), ("GHT_PORT", "70000"), ("GHT_CACHE_TTL", "15m"), ("GHT_CACHE_TTL", "59"), ("GHT_CACHE_TTL", "0"), ("GHT_REVIEWS_PER_PR", "two"),
                            ("GHT_DAILY_REVIEW_GOAL", "-1"), ("GHT_REVIEW_TARGET_HOURS", "8h"), ("GHT_NOTIFICATIONS", "maybe"), ("GHT_AGENT", "nope")):
            self.assertIn(f"{name}={value}", self.refusal(**{name: value}))


class PreferenceTests(StartCase):
    def test_one_changed_on_the_page_is_in_your_config_env_and_used_after_a_restart(self) -> None:
        self.commands_take(0)  # GitHub's list of repositories isn't read, and the page comes all the same.
        process = self.serving()
        page = self.asked("GET", "/settings")
        token, stamp = (found[1] for name in ('name="ght-token" content', "data-stamp") if (found := re.search(f'{name}="([^"]+)"', page)))
        self.asked("POST", "/settings/preference", {"X-GHT-Token": token}, json.dumps({"name": "GHT_REVIEWS_PER_PR", "value": "4", "stamp": stamp}))
        self.assertEqual((self.tmp / "home" / ".config" / "ghtracker" / "config.env").read_text(), "GHT_REVIEWS_PER_PR=4\n")
        process.kill()
        process.wait()
        self.serving()
        self.assertRegex(self.asked("GET", "/settings"), r'value="4" id="GHT_REVIEWS_PER_PR"')

    def asked(self, method: str, path: str, headers: dict[str, str] | None = None, body: str | None = None) -> str:
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=30)) as connection:
            connection.request(method, path, body, headers or {})
            response = connection.getresponse()
            answer = response.read().decode()
        self.assertEqual(response.status, 200, answer)
        return answer


class DatabaseTests(StartCase):
    """What you wrote may be in it: the server neither starts without it nor changes it."""

    def made(self) -> bytes:
        """One that the server made."""
        self.assert_stops(self.serving())
        self.assertEqual([path.name for path in self.file.parent.iterdir()], [self.file.name])
        return self.file.read_bytes()

    def assert_refused(self, why: str) -> None:
        before = self.file.read_bytes()
        said = self.refusal()
        self.assertIn(str(self.file), said)
        self.assertIn(why, said)
        self.assertEqual(self.file.read_bytes(), before)
        self.assertEqual([path.name for path in self.file.parent.iterdir()], [self.file.name])

    def test_a_damaged_one(self) -> None:
        good = self.made()
        for content in (b"Not a database, but longer than the header of one is.\n" * 100, good[: len(good) // 2], good[:4096] + b"\xff" * 4096 + good[8192:],
                        good.replace(b"tabledrafts", b"tabledraf\xffs")):
            with self.subTest(content[:20]):
                self.file.write_bytes(content)
                self.assert_refused("damaged")
        self.file.write_bytes(good)
        self.assert_stops(self.serving())

    def test_one_of_a_newer_version(self) -> None:
        self.made()
        with closing(sqlite3.connect(self.file)) as database:
            database.execute("PRAGMA user_version = 1000")
        self.assert_refused("newer version of gh-tracker")

    def test_one_that_cannot_be_opened_or_written_to(self) -> None:
        self.made()
        for path, mode in ((self.file, 0o200), (self.file, 0o400), (self.file.parent, 0o500)):
            with self.subTest(path=path.name, mode=oct(mode)):
                before = path.stat().st_mode
                content = self.file.read_bytes()
                path.chmod(mode)
                try:
                    said = self.refusal()
                finally:
                    path.chmod(before)
                self.assertIn(str(self.file), said)
                self.assertIn("can’t be opened", said)
                self.assertEqual(self.file.read_bytes(), content)

    def test_a_folder_in_its_place(self) -> None:
        self.file.mkdir(parents=True)
        said = self.refusal()
        self.assertIn(str(self.file), said)
        self.assertIn("can’t be opened", said)
        self.assertEqual(list(self.file.iterdir()), [])

    def test_one_whose_last_change_was_cut_short(self) -> None:
        """The computer stopped once the first page was written, which says that the file is longer than it is."""
        with closing(Database(self.file)) as database, database.transaction() as db:
            db.executemany("INSERT INTO drafts VALUES ('acme/app', ?, ?)", [(number, "before" * 500) for number in range(1, 100)])
        cut_short = self.tmp / "cut-short.db"
        with closing(sqlite3.connect(self.file, autocommit=True)) as connection:
            connection.executescript("PRAGMA cache_size = 5; BEGIN IMMEDIATE; UPDATE drafts SET content = 'after';")  # So little memory that it writes before the end.
            connection.executemany("INSERT INTO drafts VALUES ('acme/web', ?, ?)", [(number, "after" * 500) for number in range(1, 1000)])
            shutil.copy(self.file, cut_short)
            shutil.copy(f"{self.file}-journal", f"{cut_short}-journal")
            connection.execute("ROLLBACK")
        content = bytearray(cut_short.read_bytes())
        content[28:32] = (len(content) // 4096 + 100).to_bytes(4)  # Its length in pages,
        content[92:96] = content[24:28]  # as of the last change.
        self.file.write_bytes(content)
        Path(f"{cut_short}-journal").rename(f"{self.file}-journal")
        self.assert_stops(self.serving())
        with closing(Database(self.file)) as database, database.transaction() as db:
            self.assertEqual(db.execute("SELECT DISTINCT content FROM drafts").fetchall(), [("before" * 500,)])


def _is_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True
