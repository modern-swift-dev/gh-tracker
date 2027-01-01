"""What typing `#` or `@` in a box asks gh-tracker: the issues, pull requests and people of a repository."""

from __future__ import annotations

import json
import unittest
from typing import Any
from urllib.parse import urlencode

from .review_case import ReviewCase, issue_reference, person, pull_reference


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
    def setUp(self) -> None:
        super().setUp()
        self.github.mentionable["acme/app"] = [person("alice", "Alice Example"), person("bob"), person("carol", "Carol Sample")]

    def test_those_of_the_conversation_come_first_and_each_once(self) -> None:
        self.github.conversations[("acme/app", 7)] = [person("carol", "Carol Sample"), person("dependabot")]
        found, is_all = self.found("people", number=7)
        self.assertEqual(found, [
            {"login": "carol", "name": "Carol Sample"}, {"login": "dependabot", "name": ""},
            {"login": "alice", "name": "Alice Example"}, {"login": "bob", "name": ""},
        ])
        self.assertTrue(is_all)

    def test_all_who_can_be_mentioned_without_a_number(self) -> None:
        self.assertEqual(self.logins(), ["alice", "bob", "carol"])
        self.assertEqual(self.github.completion_asks, [{"operationName": "People", "owner": "acme", "name": "app", "first": "100", "number": "0", "isNumbered": "false"}])

    def test_a_number_that_github_does_not_know_leaves_the_others(self) -> None:
        self.assertEqual(self.logins(number=404), ["alice", "bob", "carol"])

    def test_text_is_looked_up_by_login_and_name_without_the_conversation(self) -> None:
        self.github.conversations[("acme/app", 7)] = [person("bob")]
        self.assertEqual(self.logins("sample", number=7), ["carol"])
        self.assertEqual(self.github.completion_asks[-1], {"operationName": "People", "owner": "acme", "name": "app", "first": "10", "number": "0", "isNumbered": "false", "q": "sample"})

    def test_whether_that_is_all_of_them(self) -> None:
        self.github.mentionable["acme/app"] = [person(f"user{number:03}") for number in range(101)]
        found, is_all = self.found("people")
        self.assertEqual((len(found), is_all), (100, False))
        self.assertEqual(self.found("people", "user00"), ([{"login": f"user{number:03}", "name": ""} for number in range(10)], True))
        self.assertFalse(self.found("people", "user0")[1])

    def test_more_in_the_conversation_than_were_read_is_not_all(self) -> None:
        self.github.conversations[("acme/app", 7)] = [person(f"user{number:03}") for number in range(101)]
        self.assertFalse(self.found("people", number=7)[1])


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
