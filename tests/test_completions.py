"""What typing `#` or `@` in a box asks gh-tracker: the issues, pull requests and people of a repository."""

from __future__ import annotations

import json
import unittest
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

from .review_case import ReviewCase, issue_reference, opened, person, pull_reference, said, user
from .test_offline import NO_NAME


class CompletionsCase(ReviewCase):
    def setUp(self) -> None:
        super().setUp()
        self.github.repositories["acme/app"] = "ADMIN"

    def ask(self, kind: str, text: str = "", repo: str = "acme/app", number: int | None = None) -> tuple[int, Any]:
        query = {"kind": kind, "repo": repo, "q": text} | ({} if number is None else {"number": str(number)})
        status, body, _ = self.fetch("GET", f"/completions?{urlencode(query)}")
        return status, json.loads(body)

    def found(self, kind: str, text: str = "", number: int | None = None) -> tuple[list[Any], bool]:
        status, answer = self.ask(kind, text, number=number)
        self.assertEqual(status, 200, answer)
        return answer["found"], answer["isAll"]

    def logins(self, text: str = "", number: int | None = None) -> list[str]:
        return [one["login"] for one in self.found("people", text, number)[0]]

    def numbers(self, text: str = "") -> list[int]:
        return [one["number"] for one in self.found("references", text)[0]]

    def asked(self) -> list[str]:
        return [asked["operationName"] for asked in self.github.completion_asks]


class PeopleTests(CompletionsCase):
    ALICE, BOB, CAROL, DAVE = person("alice", "Alice Example"), person("bob"), person("carol", "Carol Sample"), person("dave")

    def setUp(self) -> None:
        super().setUp()
        self.github.mentionable["acme/app"] = [self.ALICE, self.BOB, self.CAROL, self.DAVE, person("erin", "Erin Away")]

    def test_those_active_in_the_last_month_come_latest_first_and_each_once(self) -> None:
        self.github.active_issues["acme/app"] = [opened(self.ALICE, 20, [said(self.BOB, 9), said(self.ALICE, 8)])]
        self.github.active_pulls["acme/app"] = [opened(self.BOB, 25, [said(self.CAROL, 12)], [said(self.DAVE, 2)])]
        self.github.commits["acme/app"] = [(person("frank"), 5), (self.ALICE, 29)]
        found, is_all = self.found("people")
        self.assertEqual(found, [
            {"login": "dave", "name": ""}, {"login": "frank", "name": ""}, {"login": "alice", "name": "Alice Example"}, {"login": "bob", "name": ""},
            {"login": "carol", "name": "Carol Sample"},
        ])
        self.assertFalse(is_all)  # Erin can be mentioned too.

    def test_those_only_active_before_are_left_out(self) -> None:
        self.github.active_issues["acme/app"] = [opened(self.ALICE, 400, [said(self.BOB, 31), said(self.CAROL, 29)])]
        self.github.active_pulls["acme/app"] = [opened(self.ALICE, 90, [said(self.DAVE, 60)], [said(self.BOB, 45)])]
        self.assertEqual(self.logins(), ["carol"])

    def test_bots_and_those_no_longer_on_github_are_left_out(self) -> None:
        self.github.active_pulls["acme/app"] = [opened({}, 1, [said(None)], [said(self.BOB)])]
        self.github.commits["acme/app"] = [(None, 1)]
        self.assertEqual(self.logins(), ["bob"])

    def test_those_of_the_conversation_come_first_however_long_ago(self) -> None:
        self.github.active_issues["acme/app"] = [opened(self.ALICE, 1), opened(self.CAROL, 2)]
        self.github.conversations[("acme/app", 7)] = [person("erin", "Erin Away"), self.CAROL]
        self.assertEqual(self.logins(number=7), ["erin", "carol", "alice"])

    def test_a_number_that_github_does_not_know_leaves_the_others(self) -> None:
        self.github.active_issues["acme/app"] = [opened(self.ALICE)]
        self.assertEqual(self.logins(number=404), ["alice"])

    def test_a_repository_where_nothing_was_ever_done_has_nobody(self) -> None:
        self.assertEqual(self.found("people"), ([], False))

    def test_only_what_was_done_in_the_last_30_days_there_is_asked_for(self) -> None:
        self.found("people")
        asked = {one.pop("operationName"): one for one in self.github.completion_asks}
        self.assertEqual(asked.keys(), {"InIssues", "InPulls", "InCommits"})
        for operation in ("InIssues", "InCommits"):
            since = datetime.now(UTC) - datetime.fromisoformat(asked[operation].pop("since"))
            self.assertAlmostEqual(since / timedelta(days=1), 30, delta=0.01)
        self.assertEqual(list(asked.values()), [{"owner": "acme", "name": "app"}] * 3)

    def test_text_finds_all_who_can_be_mentioned_by_login_and_name(self) -> None:
        self.assertEqual(self.found("people", "away", number=7), ([{"login": "erin", "name": "Erin Away"}], True))
        self.assertEqual(self.github.completion_asks, [{"operationName": "Mentionable", "owner": "acme", "name": "app", "q": "away"}])

    def test_whether_that_is_all_that_text_finds(self) -> None:
        self.github.mentionable["acme/app"] = [person(f"user{number:03}") for number in range(101)]
        self.assertEqual(self.found("people", "user00"), ([{"login": f"user{number:03}", "name": ""} for number in range(10)], True))
        self.assertFalse(self.found("people", "user0")[1])


class AssignableTests(CompletionsCase):
    ALICE, BOB, CAROL = person("alice", "Alice Example"), person("bob"), person("carol", "Carol Sample")

    def setUp(self) -> None:
        super().setUp()
        self.github.assignable["acme/app"] = [self.ALICE, self.CAROL, person("erin", "Erin Away")]

    def test_those_active_lately_who_can_be_assigned_come_latest_first(self) -> None:
        self.github.active_issues["acme/app"] = [opened(self.ALICE, 9, [said(self.BOB, 2), said(self.CAROL, 5)])]
        self.assertEqual(self.found("assignable"), ([{"login": "carol", "name": "Carol Sample"}, {"login": "alice", "name": "Alice Example"}], False))
        self.assertEqual(self.asked()[-1], "CanBeAssigned")
        asked = self.github.completion_asks[-1]
        self.assertEqual([asked[f"l{at}"] for at in range(10)], ["bob,carol,alice", *[""] * 9])  # An empty one finds anybody: only those asked count.

    def test_ten_logins_are_asked_about_at_a_time_and_the_100_active_last_at_most(self) -> None:
        people = [person(f"user{number:03}") for number in range(120)]
        self.github.active_issues["acme/app"] = [opened(who, 1 + number / 100) for number, who in enumerate(people)]
        self.github.assignable["acme/app"] = people
        found, _ = self.found("assignable")
        self.assertEqual([one["login"] for one in found], [f"user{number:03}" for number in range(100)])
        asked = self.github.completion_asks[-1]
        self.assertEqual([len(asked[f"l{at}"].split(",")) for at in range(10)], [10] * 10)
        self.assertEqual(self.asked().count("CanBeAssigned"), 1)

    def test_nobody_is_asked_about_when_nobody_was_active(self) -> None:
        self.assertEqual(self.found("assignable"), ([], False))
        self.assertNotIn("CanBeAssigned", self.asked())

    def test_text_finds_all_who_can_be_assigned_by_login_and_name(self) -> None:
        self.assertEqual(self.found("assignable", "away"), ([{"login": "erin", "name": "Erin Away"}], True))
        self.assertEqual(self.github.completion_asks, [{"operationName": "Assignable", "owner": "acme", "name": "app", "q": "away"}])

    def test_it_says_why_when_github_cannot_be_asked(self) -> None:
        self.github.failing_completions = "Bad Gateway (HTTP 502)"
        self.assertEqual(self.ask("assignable"), (502, {"error": "gh: Bad Gateway (HTTP 502)"}))


class ReferenceTests(CompletionsCase):
    def setUp(self) -> None:
        super().setUp()
        self.github.references["acme/app"] = [
            issue_reference(1, "Crash when saving", updated="2026-12-05T00:00:00Z"),
            pull_reference(2, "Save in the background", updated="2026-12-09T00:00:00Z"),
            issue_reference(3, "Dark mode", "CLOSED", "COMPLETED", updated="2026-12-07T00:00:00Z"),
            pull_reference(4, "Draft of the docs", is_draft=True, updated="2026-12-06T00:00:00Z"),
            issue_reference(12, "Old request", "CLOSED", "NOT_PLANNED", updated="2026-01-01T00:00:00Z"),
            issue_reference(13, "Crash again", "CLOSED", "DUPLICATE", updated="2026-01-02T00:00:00Z"),
            issue_reference(14, "Before reasons", "CLOSED", updated="2026-01-03T00:00:00Z"),
            pull_reference(15, "Extension support", "MERGED", updated="2026-01-04T00:00:00Z"),
            pull_reference(16, "Abandoned", "CLOSED", updated="2026-01-05T00:00:00Z"),
        ]

    def test_those_changed_last_come_first_with_their_kind_and_state(self) -> None:
        found, is_all = self.found("references")
        self.assertTrue(is_all)
        self.assertEqual([(one["number"], one["kind"], one["state"]) for one in found], [
            (2, "pull", "open"), (3, "issue", "completed"), (4, "pull", "draft"), (1, "issue", "open"), (16, "pull", "closed"),
            (15, "pull", "merged"), (14, "issue", "completed"), (13, "issue", "not_planned"), (12, "issue", "not_planned"),
        ])
        self.assertEqual(found[0], {"number": 2, "title": "Save in the background", "kind": "pull", "state": "open"})

    def test_whether_that_is_all_of_them(self) -> None:
        for kind in (issue_reference, pull_reference):
            with self.subTest(kind.__name__):
                self.github.references["acme/app"] = [kind(number, "One") for number in range(1, 102)]
                found, is_all = self.found("references")
                self.assertEqual((len(found), is_all), (100, False))

    def test_digits_give_the_one_of_that_number(self) -> None:
        self.assertEqual(self.found("references", "12"), ([{"number": 12, "title": "Old request", "kind": "issue", "state": "not_planned"}], True))
        self.assertEqual(self.github.completion_asks, [{"operationName": "Numbered", "owner": "acme", "name": "app", "number": "12"}])

    def test_a_number_that_github_does_not_know_finds_nothing(self) -> None:
        self.assertEqual(self.found("references", "404"), ([], True))

    def test_words_are_looked_up_in_titles(self) -> None:
        self.assertEqual(self.numbers("Crash SAV"), [])  # GitHub takes whole words only.
        self.assertEqual(self.numbers("Saving CRASH"), [1])
        self.assertEqual(self.github.completion_asks[-1], {"operationName": "Titled", "q": "repo:acme/app in:title saving crash"})

    def test_what_is_typed_is_never_a_qualifier_or_an_operator(self) -> None:
        self.numbers('repo:other/x is:open -label:"a" OR (dark)')
        self.assertEqual(self.github.completion_asks[-1]["q"], "repo:acme/app in:title repo other x is open label a or dark")

    def test_no_words_find_nothing_without_asking_github(self) -> None:
        self.assertEqual(self.found("references", '-:"()'), ([], True))
        self.assertEqual(self.asked(), [])


def _comment(login: str, kind: str = "User") -> dict[str, Any]:
    """As the list of issues reads one."""
    return {"author": {"__typename": kind, "login": login}, "bodyText": "Same here", "createdAt": "2026-12-03T10:00:00Z", "url": "https://github.com/acme/app/issues/1#issuecomment-1"}


class SavedTests(CompletionsCase):
    """Without a connection. Saved: #1 on the list of issues, pull request #2 with what its review page needs, closed issue
    #3 that you opened, and an issue of another repository."""

    def setUp(self) -> None:
        super().setUp()
        self.add_issue(
            1, title="Crash when saving", updated="2026-12-05T00:00:00Z", author=user("alice"),
            assignees={"nodes": [{"login": "bob"}]}, comments={"nodes": [_comment("carol"), _comment("ci", "Bot")]},
        )
        self.add_pull(
            2, self.origin.head, title="Save in the background", isDraft=True, updatedAt="2026-12-09T00:00:00Z", author=user("dave"),
            details={"assignees": {"nodes": [{"login": "erin", "name": "Erin Away"}]}},
        )
        self.add_issue_page(3, title="Old idea", state="CLOSED", stateReason="NOT_PLANNED", updatedAt="2026-11-01T00:00:00Z", author=user("frank"))
        self.add_involving_issue(1, title="Elsewhere", author=user("zoe"))
        self.refresh()
        self.get("/issue/acme/app/3")
        self.github.down = NO_NAME

    def test_hash_suggests_the_saved_issues_and_pull_requests_of_the_repository(self) -> None:
        self.serve()  # Also after a restart.
        status, answer = self.ask("references")
        self.assertEqual(status, 200, answer)
        self.assertEqual(answer, {"isAll": True, "isSaved": True, "found": [
            {"number": 2, "title": "Save in the background", "kind": "pull", "state": "draft"},
            {"number": 1, "title": "Crash when saving", "kind": "issue", "state": "open"},
            {"number": 3, "title": "Old idea", "kind": "issue", "state": "not_planned"},
        ]})
        self.assertEqual(self.ask("references", "crash"), (200, answer))  # The page narrows them.

    def test_at_suggests_who_wrote_or_is_assigned_in_them(self) -> None:
        found, is_all = self.found("people")
        self.assertTrue(is_all)
        self.assertEqual([one["login"] for one in found][-4:], ["alice", "carol", "bob", "frank"])  # The latest first, no bot.
        self.assertEqual(sorted(one["login"] for one in found[:-4]), ["dave", "erin"])
        self.assertIn({"login": "erin", "name": "Erin Away"}, found)

    def test_those_of_the_conversation_lead(self) -> None:
        self.assertEqual(self.logins(number=3)[0], "frank")

    def test_github_answers_when_it_can_be_reached(self) -> None:
        self.github.down = None
        self.assertNotIn("isSaved", self.ask("references")[1])

    def test_what_cannot_be_read_of_what_is_saved_is_left_out(self) -> None:
        """Pull request #2 is on the list too, which doesn't name erin, and issue #3 is nowhere else."""
        for damaged in (b"{\xff}", "{", "{}"):
            with self.subTest(damaged):
                for table, number in (("issue_pages", 3), ("details", 2)):
                    self.rewrite(table, lambda _: damaged, number)
                self.assertEqual(self.numbers(), [2, 1])
                self.assertEqual(self.logins(), ["dave", "alice", "carol", "bob"])

    def test_why_when_nothing_is_saved_or_github_can_be_reached(self) -> None:
        for down, repo in ((NO_NAME, "acme/lib"), ("gh: Bad Gateway (HTTP 502)", "acme/app")):
            for kind in ("people", "references"):
                with self.subTest(down, kind=kind):
                    self.github.down = down
                    self.assertEqual(self.ask(kind, repo=repo), (502, {"error": down}))
        self.github.down = NO_NAME
        self.assertEqual(self.ask("assignable"), (502, {"error": NO_NAME}))


class CompletionRequestTests(CompletionsCase):
    def test_why_when_github_cannot_be_asked(self) -> None:
        self.github.failing_completions = "Bad Gateway (HTTP 502)"
        for kind, text in (("people", ""), ("references", ""), ("references", "12"), ("references", "word")):
            with self.subTest(kind, text=text):
                status, answer = self.ask(kind, text)
                self.assertEqual(status, 502)
                self.assertIn("Bad Gateway", answer["error"])

    def test_why_when_the_repository_is_not_there(self) -> None:
        for kind, text in (("people", ""), ("references", ""), ("references", "12")):
            with self.subTest(kind, text=text):
                status, answer = self.ask(kind, text, repo="acme/gone")
                self.assertEqual(status, 502)
                self.assertIn("Could not resolve to a Repository", answer["error"])

    def test_only_this_is_a_request(self) -> None:
        for query in (
            "", "repo=acme/app", "kind=people", "kind=teams&repo=acme/app", "kind=people&repo=acme", "kind=people&repo=acme/..", "kind=people&repo=acme/app/1",
            "kind=people&repo=acme/app&number=0", "kind=people&repo=acme/app&number=x", "kind=people&repo=acme/app&number=", "kind=people&repo=acme/app&number=1234567890",
            f"kind=people&repo=acme/app&q={'x' * 101}", "kind=people&repo=acme/app&q=%00", "kind=people&repo=acme/app&repo=acme/app", "kind=people&repo=acme/app&more=1",
        ):
            with self.subTest(query):
                status, body, _ = self.fetch("GET", f"/completions?{query}")
                self.assertEqual((status, json.loads(body)), (400, {"error": "Malformed request"}))
        self.assertEqual(self.asked(), [])

    def test_the_longest_text_is_taken_and_none_is_as_empty(self) -> None:
        self.assertEqual(self.ask("references", "x" * 100)[0], 200)
        self.assertEqual(self.fetch("GET", "/completions?kind=people&repo=acme/app")[0], 200)

    def test_another_site_cannot_make_it_ask_github(self) -> None:
        self.assertEqual(self.fetch("GET", "/completions?kind=people&repo=acme/app", {"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.asked(), [])


if __name__ == "__main__":
    unittest.main()
