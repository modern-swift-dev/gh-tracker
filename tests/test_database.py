"""The database that everything is saved in, over HTTP, on the server review_case.py runs: shared by what runs at the same
time, damaged in part, and made by an older version."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from unittest import mock

from ghtracker import database

from .review_case import ME, SAML, user
from .test_issues import SnoozeCase
from .test_offline import NO_NAME
from .test_start import StartCase


class SnoozedCase(SnoozeCase):
    """acme/app#1 to #3 ask for your review, and acme/app#11 to #13 are issues for you to do."""

    def setUp(self) -> None:
        super().setUp()
        for number in (1, 2, 3):
            self.add_pull(number, self.origin.head, title=f"Pull {number}")
            self.add_issue(10 + number, "ready-for-human", title=f"Issue {number}")
        self.refresh()

    def press_on(self, action: str, number: int) -> None:
        if number > 10:
            answer = self.press_on_issue(action, number)
        elif action == "wake":
            answer = self.post("/wake", {"url": f"https://github.com/acme/app/pull/{number}"})
        else:
            answer = self.press(action, number)
        self.assertEqual(answer, (200, {}))

    def snoozed(self) -> list[int]:
        """Those in the Snoozed sections."""
        found = [re.findall(r'data-ref="acme/app#(\d+)"', section.split('<details class="lane"')[0]) for address in ("/?view=reviews", "/?view=issues")
                 for section in re.split(r'<details class="lane" data-lane="(?:review|issue)-snoozed"', self.get(address)[1])[1:]]
        return sorted(int(number) for section in found for number in section)


class DamagedSnoozeTests(SnoozedCase):
    def test_it_is_named_and_hides_nothing_else(self) -> None:
        for number in (1, 2, 11, 12):
            self.press_on("snooze", number)
        self.assertEqual(self.snoozed(), [1, 2, 11, 12])
        for number in (1, 11):
            self.rewrite("snoozes", lambda content: "{" + content, number)
        for address in ("/", "/?view=mine", "/?view=reviews", "/?view=issues"):
            page = self.get(address)[1]
            for number in (1, 11):
                self.assertIn(f"Your snooze of acme/app#{number}, in {self.database.path}, can’t be read. It isn’t JSON", page)
        self.assertEqual(self.snoozed(), [2, 12])

        # What you do to the others leaves them as they are.
        self.press_on("snooze", 3)
        self.press_on("snooze", 13)
        self.press_on("wake", 2)
        self.press_on("wake", 12)
        self.refresh()
        for number in (1, 11):
            self.rewrite("snoozes", lambda content: content.removeprefix("{"), number)
        self.assertEqual(self.snoozed(), [1, 3, 11, 13])
        self.assertNotIn("can’t be read", self.get("/?view=mine")[1])

    def test_one_that_is_something_else(self) -> None:
        self.press_on("snooze", 1)
        for content in ("[]", "{}", '{"sections": ["none"]}'):
            with self.subTest(content):
                self.rewrite("snoozes", lambda _: content)
                self.assertIn(f"Your snooze of acme/app#1, in {self.database.path}, can’t be read. It isn’t what gh-tracker saves.", self.get("/?view=mine")[1])

    def test_one_that_is_not_text(self) -> None:
        self.press_on("snooze", 1)
        self.press_on("snooze", 2)
        self.rewrite("snoozes", lambda _: b"{\xff}", 1)
        self.assertIn(f"Your snooze of acme/app#1, in {self.database.path}, can’t be read. It isn’t UTF-8.", self.get("/?view=mine")[1])
        self.assertEqual(self.snoozed(), [2])

    def test_snoozing_it_again_replaces_it(self) -> None:
        self.press_on("snooze", 1)
        self.damage("snoozes")
        self.press_on("snooze", 1)
        self.assertEqual(self.snoozed(), [1])
        self.assertNotIn("can’t be read", self.get("/?view=mine")[1])


class ChangedQueriesTests(SnoozedCase):
    def test_a_snooze_outlives_what_could_not_be_fetched_again(self) -> None:
        """Snoozing something forgets the snoozes of what isn't open anymore, which only a whole fetch can tell."""
        self.add_pull(5, self.origin.head, "author:@me", author=user(ME), title="Mine", mergeStateStatus="CLEAN", reviewDecision="APPROVED")
        self.add_issue(21, "ready-for-human", repo="acme/lib", title="Issue 21")
        self.refresh()
        self.press_on("snooze", 1)
        self.assertEqual(self.press_on_issue("snooze", 21, repo="acme/lib"), (200, {}))
        self.change_queries()
        self.github.failing_search = "review-requested:@me"
        self.github.refused_repositories["acme/lib"] = SAML
        self.store.refresh()
        self.assertIsNotNone(self.store.last_error)
        self.press_on("snooze", 5)
        self.press_on("snooze", 11)
        self.github.failing_search = None
        del self.github.refused_repositories["acme/lib"]
        self.refresh()
        self.assertEqual(self.snoozed(), [1, 11])
        self.assertIn('data-ref="acme/lib#21"', self.get("/?view=issues")[1].split('<details class="lane" data-lane="issue-snoozed"')[1])

    def test_a_snooze_outlives_what_could_not_be_reached(self) -> None:
        """What one search lists no more can be what another would have, had GitHub been reached for it."""
        self.add_pull(5, self.origin.head, "author:@me", author=user(ME), title="Mine", mergeStateStatus="CLEAN", reviewDecision="APPROVED")
        issue = self.add_issue(21, "ready-for-human", repo="acme/lib", title="Issue 21")
        self.refresh()
        self.press_on("snooze", 1)
        self.assertEqual(self.press_on_issue("snooze", 21, repo="acme/lib"), (200, {}))
        self.github.listed["review-requested:@me"].remove(1)  # You aren't asked anymore,
        self.github.listed["involves:@me"].append(1)
        self.github.issues["acme/lib"] = []  # and the repository isn't yours anymore.
        del self.github.repositories["acme/lib"]
        self.github.involving.append(issue)
        self.github.failing_search, self.github.search_failure = "involves:@me", NO_NAME
        self.github.failing_issue_search = NO_NAME
        self.store.refresh()
        self.assertEqual((self.store.last_error, self.store.unreached), (None, NO_NAME))
        self.press_on("snooze", 5)
        self.press_on("snooze", 11)
        self.github.failing_search = self.github.failing_issue_search = None
        self.github.listed["involves:@me"].remove(1)  # You are asked again.
        self.github.listed["review-requested:@me"].append(1)
        self.refresh()
        self.assertEqual(self.snoozed(), [1, 11])
        self.assertIn('data-ref="acme/lib#21"', self.get("/?view=issues")[1].split('<details class="lane" data-lane="issue-snoozed"')[1])

    def test_what_you_wrote_and_snoozed_stays(self) -> None:
        self.press_on("snooze", 1)
        self.press_on("snooze", 11)
        self.post("/review/acme/app/2/text", {"about": "summary", "body": "So far so good", "was": [""]})
        self.change_queries()
        self.refresh()
        self.assertEqual(self.snoozed(), [1, 11])
        self.assertIn("Unsent summary</a>", self.get("/?view=reviews")[1])


class SharedTests(SnoozedCase):
    def test_nothing_fails_because_something_else_writes(self) -> None:
        """Requests, fetches, and the descriptions that they fetch ahead."""
        problems: list[str] = []
        is_over = threading.Event()

        def often(act: Callable[[int], object]) -> threading.Thread:
            def run() -> None:
                turn = 0
                while not is_over.is_set():
                    try:
                        act(turn := turn + 1)
                    except Exception as error:
                        problems.append(repr(error))
                        return

            return threading.Thread(target=run)

        def fetch(turn: int) -> None:
            for node in self.github.nodes.values():  # So that its description is read again.
                node["updatedAt"] = f"2026-12-20T{turn // 3600:02}:{turn // 60 % 60:02}:{turn % 60:02}Z"
            self.refresh()

        def write(number: int) -> Callable[[int], object]:
            def act(turn: int) -> None:
                was = f"Turn {turn - 1}" if turn > 1 else ""
                answer = self.post(f"/review/acme/app/{number}/text", {"about": "summary", "body": f"Turn {turn}", "was": [was]})
                self.assertEqual(answer, (200, {}))
                written[number] = f"Turn {turn}"

            return act

        def look(turn: int) -> None:
            for address in ("/?view=reviews", "/?view=issues", "/review/acme/app/1"):
                status, page = self.get(address)
                self.assertEqual(status, 200)
                self.assertNotIn('class="error"', page)

        written: dict[int, str] = {}
        threads = [often(act) for act in (fetch, write(1), write(2), look, look, lambda turn: self.press_on("snooze" if turn % 2 else "wake", 13))]
        for thread in threads:
            thread.start()
        is_over.wait(3)
        is_over.set()
        for thread in threads:
            thread.join(30)
        self.assertEqual(problems, [])
        self.assertEqual({number: json.loads(self.get(f"/review/acme/app/{number}/drafts")[1])["texts"]["summary"] for number in written}, written)
        self.assertEqual(written.keys(), {1, 2})


# As version 1 makes it. It never changes, whatever becomes of the tables: each version has to bring this along.
VERSION_1 = """
CREATE TABLE downloads (name TEXT PRIMARY KEY, digest TEXT NOT NULL, fetched_at REAL NOT NULL, content BLOB NOT NULL) STRICT;
CREATE TABLE nodes (download TEXT NOT NULL, id TEXT NOT NULL, content TEXT NOT NULL, PRIMARY KEY (download, id)) STRICT;
CREATE INDEX nodes_in_order ON nodes (download);
CREATE TABLE details (repo TEXT NOT NULL COLLATE NOCASE, number INTEGER NOT NULL, digest TEXT NOT NULL, read_at REAL NOT NULL, content TEXT NOT NULL, PRIMARY KEY (repo, number)) STRICT;
CREATE TABLE drafts (repo TEXT NOT NULL COLLATE NOCASE, number INTEGER NOT NULL, content TEXT NOT NULL, PRIMARY KEY (repo, number)) STRICT;
CREATE TABLE new_issue (only INTEGER PRIMARY KEY CHECK (only = 1), content TEXT NOT NULL) STRICT;
CREATE TABLE snoozes (id TEXT PRIMARY KEY, kind TEXT NOT NULL, repo TEXT NOT NULL, number INTEGER NOT NULL, content TEXT NOT NULL) STRICT;
PRAGMA user_version = 1;
INSERT INTO drafts VALUES ('acme/app', 2, '{"kind": "pull", "title": "Pull 2", "texts": {"summary": "So far so good"}, "comments": [], "edits": {}}');
INSERT INTO drafts VALUES ('acme/app', 12, '{"kind": "issue", "title": "Issue 2", "texts": {"comment": "On it"}, "comments": [], "edits": {}}');
INSERT INTO new_issue VALUES (1, '{"repository": "acme/app", "title": "It breaks", "description": "Often", "labels": [], "assignees": []}');
INSERT INTO snoozes VALUES ('PR_1', 'pull', 'acme/app', 1, '{"sections": ["review"], "unsure": [], "commit": "<head>", "checks": null, "names": [], "last": {}, "answered": []}');
INSERT INTO snoozes VALUES ('I_acme/app_11', 'issue', 'acme/app', 11, '{"sections": ["issue-you"], "names": [], "last": {}, "blocked": false}');
"""
# What a later version could do: what you wrote goes in other tables, and what GitHub says is dropped.
LATER = """
CREATE TABLE moved (repo TEXT NOT NULL COLLATE NOCASE, number INTEGER NOT NULL, content TEXT NOT NULL, saved_at REAL, PRIMARY KEY (repo, number)) STRICT;
INSERT INTO moved (repo, number, content) SELECT repo, number, content FROM drafts;
DROP TABLE drafts;
ALTER TABLE moved RENAME TO drafts;
ALTER TABLE snoozes ADD COLUMN snoozed_at REAL;
DELETE FROM downloads;
DELETE FROM nodes;
"""


def make_version_1(path: Path, head: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as made:
        made.executescript(VERSION_1.replace("<head>", head))


class UpgradeTests(SnoozedCase):
    def test_what_you_wrote_and_snoozed_comes_through(self) -> None:
        for name, upgrades in (("this version", database._UPGRADES), ("a later one", (*database._UPGRADES, LATER))):
            with self.subTest(name), mock.patch.object(database, "_UPGRADES", upgrades):
                file = self.tmp / name / "ghtracker.db"
                make_version_1(file, self.origin.head)
                self.stop()
                self.start_with(file)
                self.add_issue_page(11)
                self.refresh()
                self.assertEqual(self.get("/labels?repo=acme/app")[0], 200)
                self.github.down = "error connecting to api.github.com"
                self.assertIn("Saved copy", self.get("/issue/acme/app/11")[1])
                self.assertIn('"savedAt"', self.get("/labels?repo=acme/app")[1])
                self.github.down = None
                self.assertEqual(self.snoozed(), [1, 11])
                self.assertIn("Unsent summary</a>", self.get("/?view=reviews")[1])
                issues = self.get("/?view=issues")[1]
                self.assertIn("1 unsent comment</a>", issues)
                self.assertIn(">Continue your new issue</a>", issues)
                self.assertIn('value="It breaks"', self.get("/new-issue")[1])
                self.assertEqual(json.loads(self.get("/review/acme/app/2/drafts")[1])["texts"], {"summary": "So far so good"})
                self.assertNotIn("can’t be read", issues)


class FailedUpgradeTests(StartCase):
    def test_it_is_all_or_nothing(self) -> None:
        make_version_1(self.file, "c1")
        before = self.file.read_bytes()
        source = self.app / "ghtracker" / "database.py"
        good = source.read_text()
        source.write_text(f'{good}\n\n_UPGRADES += ("""{LATER} INSERT INTO nowhere VALUES (1);""",)\n')
        said = self.refusal()
        self.assertIn(str(self.file), said)
        self.assertIn("nowhere", said)
        self.assertEqual(self.file.read_bytes(), before)
        source.write_text(good)
        self.assert_stops(self.serving())
