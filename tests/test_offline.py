"""What the list says when GitHub can't be reached, and when it is asked again, over HTTP, on the server review_case.py
runs."""

from __future__ import annotations

import json
import re
import shutil
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest import mock

from .review_case import SAML, ReviewCase, file_part
from .test_drafts import NEW, OLD
from .test_issue_changes import ChangeCase
from .test_triage import user

# What gh 2.108 prints when it can't reach GitHub.
_ADDRESS = 'Post "https://api.github.com/graphql"'
NO_NAME = "error connecting to api.github.com\ncheck your internet connection or https://githubstatus.com"
UNREACHED = (
    NO_NAME,
    f"{_ADDRESS}: dial tcp 140.82.112.6:443: connect: connection refused",
    f"{_ADDRESS}: dial tcp 140.82.112.6:443: connect: network is unreachable",
    f"{_ADDRESS}: dial tcp 140.82.112.6:443: i/o timeout",
    f"{_ADDRESS}: proxyconnect tcp: dial tcp [2001:db8::1]:9: connect: no route to host",
    f"{_ADDRESS}: net/http: TLS handshake timeout",
)
_LINE = r'<strong>GitHub can’t be reached\.</strong> What you see was fetched <time class="rel" datetime="[^"]+">'


def _reviewed(repo: str) -> dict[str, Any]:
    """A pull request there that you reviewed, as queries/history.graphql reads it."""
    return {
        "url": f"https://github.com/{repo}/pull/90", "createdAt": "2026-12-20T00:00:00Z", "mergedAt": None,
        "author": user("bob"), "timelineItems": {"pageInfo": {"hasNextPage": False}, "nodes": []},
    }


class UnreachedCase(ChangeCase):
    def setUp(self) -> None:
        super().setUp()
        self.add_pull(1, self.origin.head)
        self.add_issue(1)
        self.add_issue_page(1)
        self.refresh()

    def alerts(self, address: str = "/") -> list[str]:
        return re.findall(r'<p class="error" role="alert">(.*?)</p>', self.get(address)[1], re.DOTALL)


class BannerTests(UnreachedCase):
    def test_one_line_says_so_and_from_when_the_data_is(self) -> None:
        for message in UNREACHED:
            with self.subTest(message):
                self.github.down = message
                self.press_refresh()
                for address in ("/", "/?view=reviews", "/?view=issues"):
                    (line,) = self.alerts(address)
                    self.assertRegex(line, _LINE)
                self.github.down = None
                self.press_refresh()
                self.assertEqual(self.alerts(), [])

    def test_with_nothing_saved_the_page_says_why(self) -> None:
        self.start_over()
        self.github.down = NO_NAME
        status, body = self.get("/")
        self.assertEqual(status, 502)
        self.assertIn("GitHub can’t be reached: error connecting to api.github.com", body)

    def test_errors_of_githubs_servers_and_refusals_are_named(self) -> None:
        for message in (
            "gh: Bad Gateway (HTTP 502)", "gh: Something went wrong while executing your query. This may be the result of a timeout.",
            f"gh: {SAML}", f'{_ADDRESS}: context deadline exceeded', f"{_ADDRESS}: EOF",
        ):
            with self.subTest(message):
                self.github.down = message
                self.press_refresh()
                (line,) = self.alerts()
                self.assertIn("Could not fetch your pull requests:", line)
                self.assertNotIn("can’t be reached", line)

    def test_a_refusal_is_not_hidden_by_what_could_not_be_reached(self) -> None:
        self.github.failing_issue_search = NO_NAME
        self.github.teams = None
        self.press_refresh()
        unreached, refused = self.alerts()
        self.assertRegex(unreached, _LINE)
        self.assertIn("Could not fetch your teams: gh: Bad Gateway", refused)
        self.assertNotIn("issues elsewhere", refused)


class SavedReviewTests(ReviewCase):
    """#7 asks for your review, with a thread on a line. It was fetched, and never opened."""

    def setUp(self) -> None:
        super().setUp()
        self.origin.commit({"app.py": OLD})
        self.add_pull(7, self.origin.open_pull(7, self.origin.commit_aside({"app.py": NEW})))
        self.github.discuss(7, 100, "bob", "Why new?")
        self.refresh()
        shutil.rmtree(self.tmp / "github")  # Nor can its code be fetched.

    def details(self) -> tuple[int, dict[str, str]]:
        status, body = self.get("/review/acme/app/7/details")
        return status, json.loads(body)

    def test_its_description_threads_and_diff_show_without_a_connection(self) -> None:
        self.github.down = NO_NAME
        self.serve()
        self.assertIn("<p>What it does</p>", self.get("/review/acme/app/7")[1])
        status, parts = self.details()
        self.assertEqual(status, 200, parts)
        self.assertRegex(parts["details"], r'Saved copy,</strong> read <time class="rel" datetime="[^"]+">[^<]*</time>\. error connecting to api\.github\.com')
        self.assertIn("<p>What it does</p>", parts["details"])
        self.assertIn("<p>Why new?</p>", parts["details"])
        self.assertIn("app.py", file_part(self.diff(7), "app.py"))

    def test_why_when_github_refuses_or_answers(self) -> None:
        self.assertNotIn("Saved copy", self.details()[1]["details"])
        for down in ("gh: Bad Gateway (HTTP 502)", f"gh: {SAML}"):
            with self.subTest(down):
                self.github.down = down
                self.assertEqual(self.details(), (502, {"error": f"Could not read it from GitHub: {down}"}))


class SavedLabelTests(ReviewCase):
    def setUp(self) -> None:
        super().setUp()
        self.github.repositories |= {"acme/app": "ADMIN", "acme/lib": "READ"}
        self.github.repository_labels["acme/app"] = ["bug", "needs-triage"]

    def labels(self, repo: str = "acme/app", part: str = "labels") -> tuple[int, Any]:
        status, body = self.get(f"/{part}?repo={repo}")
        return status, json.loads(body)

    def test_those_read_are_offered_with_when_they_were(self) -> None:
        read = self.labels()[1]
        self.assertEqual(([label["name"] for label in read["labels"]], "savedAt" in read), (["bug", "needs-triage"], False))
        self.assertEqual(self.labels("acme/lib")[1]["mayLabel"], False)
        self.github.down = NO_NAME
        self.serve()  # Also after a restart.
        status, saved = self.labels("ACME/App")
        self.assertEqual(status, 200, saved)
        self.assertLess(datetime.now(UTC) - datetime.fromisoformat(saved.pop("savedAt")), timedelta(minutes=1))
        self.assertEqual(saved, read)
        self.assertEqual(self.labels("acme/lib")[1]["mayLabel"], False)

    def test_those_github_says_come_first(self) -> None:
        self.labels()
        self.github.repository_labels["acme/app"] = ["feature"]
        read = self.labels()[1]
        self.assertEqual(([label["name"] for label in read["labels"]], "savedAt" in read), (["feature"], False))
        self.github.down = NO_NAME
        self.assertEqual([label["name"] for label in self.labels()[1]["labels"]], ["feature"])

    def test_those_read_for_the_list_are_saved_which_offers_none_without_a_connection(self) -> None:
        self.assertEqual(self.labels(part="triage-labels")[0], 200)
        self.github.down = NO_NAME
        self.assertEqual(self.labels()[0], 200)
        self.assertEqual(self.labels(part="triage-labels"), (502, {"error": NO_NAME}))

    def test_why_when_none_were_read_or_github_can_be_reached(self) -> None:
        self.labels()
        for down, repo in ((NO_NAME, "acme/lib"), ("gh: Bad Gateway (HTTP 502)", "acme/app"), (f"gh: {SAML}", "acme/app")):
            with self.subTest(down):
                self.github.down = down
                self.assertEqual(self.labels(repo), (502, {"error": down}))


class RetryTests(UnreachedCase):
    def asks_for_itself(self) -> bool:
        """Whether the server starts a fetch when a page left open asks for the status."""
        refreshing: bool = json.loads(self.get("/status")[1])["refreshing"]
        return refreshing

    def stamp(self) -> str:
        stamp: str = json.loads(self.get("/status")[1])["stamp"]
        return stamp

    def test_the_next_fetch_starts_about_a_minute_later(self) -> None:
        self.github.down = NO_NAME
        self.press_refresh()  # The data is still fresh.
        self.clock += 40
        self.assertFalse(self.asks_for_itself())
        self.fetch_later(20, refused="GitHub can’t be reached")
        self.github.down = None
        self.fetch_later(60)
        self.clock += 60
        self.assertFalse(self.asks_for_itself())  # The TTL passes again.

    def test_after_a_refusal_the_ttl_passes(self) -> None:
        self.github.down = f"gh: {SAML}"
        self.press_refresh()
        self.clock += 14 * 60
        self.assertFalse(self.asks_for_itself())
        self.fetch_later(2 * 60, refused=SAML)

    def test_a_page_left_open_has_nothing_new_to_show_each_time(self) -> None:
        self.github.down = NO_NAME
        self.press_refresh()
        stamp = self.stamp()
        for message in UNREACHED:  # In other words each time, which the page doesn't say.
            self.github.down = message
            self.fetch_later(60, refused="GitHub can’t be reached")
            self.assertEqual(self.stamp(), stamp)

    def test_fetching_again_stays_cheap_and_silent(self) -> None:
        self.github.history["reviewed-by:@me"] = [_reviewed(repo) for repo in ("acme/app", "acme/lib", "acme/web")]
        self.press_refresh()
        self.github.down = NO_NAME
        asked: list[tuple[str, ...]] = []
        run = self.github.run

        def counted(command: tuple[str, ...], *arguments: Any) -> bytes:
            asked.append(command)
            return run(command, *arguments)

        with mock.patch.object(self.github, "run", counted):
            self.press_refresh()
            for _ in range(3):
                asked.clear()
                self.fetch_later(60, refused="GitHub can’t be reached")
                # The 3 searches, the 2 of the statistics, the teams, one for the goals and the 2 of the issues.
                self.assertEqual(len(asked), 9, asked)
        self.assertEqual(self.notified, [])
