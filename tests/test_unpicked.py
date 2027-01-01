"""Nobody is reviewing: the open pull requests of the repositories you follow that nobody has picked up, over HTTP, on the
server review_case.py runs."""

from __future__ import annotations

import json
import re
from html import unescape
from typing import Any

from ghtracker.github.issues import ISSUES_ELSEWHERE, YOUR_ISSUES
from ghtracker.github.unpicked import UNPICKED_PULLS

from .review_case import ME, SAML, user
from .test_followed import FollowCase
from .test_server import wait_for
from .test_triage import asking

NO_NAME = "error connecting to api.github.com"


def open_pull(number: int, repo: str = "acme/app", updated: str = "2026-12-20T10:00:00Z", **node: Any) -> dict[str, Any]:
    """An open pull request that nobody has picked up, by alice, as queries/unpicked.graphql reads it, with its line
    counts."""
    return {
        "id": f"PR_{repo}_{number}", "number": number, "title": f"Pull {number}", "url": f"https://github.com/{repo}/pull/{number}", "isDraft": False,
        "updatedAt": updated, "headRefName": f"topic-{number}", "viewerDidAuthor": False, "authorAssociation": "CONTRIBUTOR", "author": user("alice"),
        "labels": {"nodes": []}, "assignees": {"totalCount": 0}, "reviewRequests": {"nodes": []}, "latestReviews": {"nodes": []}, "additions": 10, "deletions": 2,
    } | node


def reviewed_by(*logins: dict[str, str] | None) -> dict[str, Any]:
    return {"nodes": [{"author": login} for login in logins]}


class UnpickedCase(FollowCase):
    others = (YOUR_ISSUES, ISSUES_ELSEWHERE, UNPICKED_PULLS)

    def add_open_pull(self, number: int, repo: str = "acme/app", **node: Any) -> dict[str, Any]:
        """Makes GitHub know an open pull request of one of your repositories."""
        self.github.repositories.setdefault(repo, "ADMIN")
        found = open_pull(number, repo, **node)
        self.github.open_pulls.setdefault(repo, []).append(found)
        return found

    def change(self, pull: dict[str, Any], updated: str = "2026-12-21T10:00:00Z", **node: Any) -> None:
        pull |= {"updatedAt": updated} | node

    def fetch_quietly(self) -> None:
        """As a page left open does: not a full read."""
        self.store.fetch_again()
        wait_for("fetch")
        wait_for("saved-issues")

    def reviews(self, query: str = "") -> str:
        status, page = self.get(f"/?view=reviews{query}")
        self.assertEqual(status, 200, page)
        return page

    def section(self, query: str = "") -> str:
        """Nobody is reviewing, empty when it isn't there."""
        found = re.search(r'<details class="lane" data-lane="nobody".*?</details>', self.reviews(query), re.DOTALL)
        return found[0] if found else ""

    def rows(self, query: str = "") -> list[str]:
        """The names of the section's rows."""
        return re.findall(r'data-ref="([^"]+)"', self.section(query))

    def numbers(self, query: str = "") -> list[int]:
        return [int(ref.rpartition("#")[2]) for ref in self.rows(query)]


class WhichTests(UnpickedCase):
    def test_those_that_nobody_has_picked_up(self) -> None:
        self.add_open_pull(1)
        self.add_open_pull(2, isDraft=True)
        self.add_open_pull(3, author=user(ME), viewerDidAuthor=True)
        self.add_open_pull(4, author=user("renovate", "Bot"))
        self.add_open_pull(5, reviewRequests=asking({"login": "bob"}))
        self.add_open_pull(6, reviewRequests=asking({"slug": "core"}))
        self.add_open_pull(7, reviewRequests={"nodes": [{"requestedReviewer": None}]})  # One you can't see.
        self.add_open_pull(8, assignees={"totalCount": 1})
        self.add_open_pull(9, latestReviews=reviewed_by(user("bob")))
        self.add_open_pull(10, latestReviews=reviewed_by(None))  # An account that was deleted since.
        self.add_open_pull(11, latestReviews=reviewed_by(user("alice"), user("coderabbitai", "Bot")))  # Its author answered.
        self.add_open_pull(12, reviewRequests={"nodes": [{"requestedReviewer": {"__typename": "Bot"}}]})
        self.add_open_pull(13, author=None)  # Somebody who deleted their account.
        self.refresh()
        self.assertCountEqual(self.numbers(), [1, 11, 12, 13])

    def test_only_those_updated_within_the_period(self) -> None:
        self.add_open_pull(1)
        self.add_open_pull(2, updated="2026-11-15T10:00:00Z")
        self.refresh()
        self.assertEqual(self.numbers(), [1])
        self.assertEqual(self.numbers("&days=60"), [1, 2])
        self.assertEqual(self.numbers("&days=7"), [])

    def test_one_in_another_section_is_not_there_too(self) -> None:
        self.add_pull(1, self.origin.head)
        self.add_open_pull(1)
        self.add_open_pull(2)
        self.refresh()
        self.assertEqual(self.numbers(), [2])
        self.assertEqual(self.reviews().count('data-ref="acme/app#1"'), 1)

    def test_only_of_the_repositories_you_follow(self) -> None:
        self.add_open_pull(1)
        self.add_open_pull(2, repo="acme/lib")
        self.add_open_pull(3, repo="acme/silent")
        self.add_open_pull(4, repo="acme/old")
        self.github.repositories["acme/lib"] = "WRITE"
        self.github.without_issues, self.github.archived = {"acme/silent"}, {"acme/old"}
        self.refresh()
        self.assertEqual(self.rows(), ["acme/app#1"])
        self.follow("acme/lib")
        self.assertCountEqual(self.rows(), ["acme/app#1", "acme/lib#2"])
        self.github.failing_issue_search = NO_NAME  # The next fetch can't bring anything.
        self.github.down = NO_NAME
        self.follow("acme/app", False)
        self.assertEqual(self.rows(), ["acme/lib#2"])  # At once.

    def test_one_where_you_can_only_read_is_followed_too(self) -> None:
        self.github.public["pub/lib"] = "READ"
        self.github.open_pulls["pub/lib"] = [open_pull(1, "pub/lib")]
        self.follow("pub/lib")
        self.assertEqual(self.rows(), ["pub/lib#1"])


class SectionTests(UnpickedCase):
    def test_it_is_last_but_for_snoozed_folded_and_does_not_need_you(self) -> None:
        self.add_pull(1, self.origin.head)
        self.add_pull(2, self.origin.head)
        self.add_open_pull(3, updated="2026-12-19T10:00:00Z")
        self.add_open_pull(4)
        self.refresh()
        self.assertEqual(self.press("snooze", 2)[0], 200)
        page = self.reviews()
        self.assertEqual(re.findall(r'<details class="lane" data-lane="([^"]+)"', page), ["review", "nobody", "review-snoozed"])
        self.assertIn('<details class="lane" data-lane="nobody" id="lane-nobody">', page)
        self.assertIn('<button class="tile quiet" data-lane="nobody" aria-pressed="false"><span class="count">2</span><span class="name">Nobody is reviewing</span></button>', page)
        self.assertIn("<strong>1</strong> pull request needs you", page)
        self.assertEqual(self.numbers(), [4, 3])  # Newest first.

    def test_it_never_notifies(self) -> None:
        self.add_open_pull(1)
        self.refresh()
        self.assertEqual(self.notified, [])
        self.add_open_pull(2)
        self.refresh()
        self.assertEqual(self.notified, [])

    def test_a_row_has_what_is_read_and_nothing_else(self) -> None:
        self.add_open_pull(1, title="Fix <it>", additions=300, deletions=1, authorAssociation="FIRST_TIME_CONTRIBUTOR", labels={"nodes": [{"name": "bug", "color": "d73a4a"}]})
        self.add_open_pull(2, updated="2026-12-19T10:00:00Z", authorAssociation="NONE")
        self.add_open_pull(3, updated="2026-12-18T10:00:00Z", authorAssociation="MEMBER")
        self.refresh()
        row, newcomer, member = re.findall(r'<li class="pr".*?</li>', self.section(), re.DOTALL)
        text = " ".join(unescape(re.sub(r"<[^>]+>", " ", row)).split())
        self.assertEqual(text, "Fix <it> acme/app#1 ↗ L · @alice · updated 2026-12-20 10:00 bug New to the project")
        self.assertIn('title="Large: +300 −1 lines"', row)
        self.assertIn('data-search="fix &lt;it&gt; acme/app#1 @alice topic-1 bug"', row)
        self.assertIn("New to the project", newcomer)
        self.assertNotIn("New to the project", member)
        for absent in ("status", "<button", "data-review"):
            self.assertNotIn(absent, self.section().split("</summary>")[1])

    def test_the_title_goes_where_a_link_does(self) -> None:
        self.add_open_pull(1)
        self.add_open_pull(2, repo="pub/lib")
        self.github.repositories["pub/lib"] = "ADMIN"
        self.refresh()
        self.assertIn('<a class="title" href="/pull/pub/lib/2">', self.section())
        status, _, headers = self.fetch("GET", "/pull/pub/lib/2")
        self.assertEqual((status, headers["Location"]), (302, "https://github.com/pub/lib/pull/2"))  # No clone, on no list.
        status, _, headers = self.fetch("GET", "/pull/acme/app/1")
        self.assertEqual((status, headers["Location"]), (302, "/review/acme/app/1"))  # There is a clone.

    def test_their_code_is_not_fetched_ahead(self) -> None:
        self.add_open_pull(1)
        self.refresh()
        self.assertEqual(self.github.reads, [])

    def test_the_menus_work_on_it(self) -> None:
        self.add_open_pull(1)
        self.add_open_pull(2, repo="acme/lib", author=user("bob"))
        self.refresh()
        page = self.reviews()
        self.assertIn('value="acme/lib"><span>acme/lib</span><span class="n">1</span>', page)
        self.assertIn('value="bob" checked><span>@bob</span><span class="n">1</span>', page)
        self.assertEqual(self.rows("&repo=acme/lib"), ["acme/lib#2"])
        self.assertEqual(self.rows("&hide-author=bob"), ["acme/app#1"])
        self.assertCountEqual(self.rows("&failing=hide"), ["acme/app#1", "acme/lib#2"])  # Checks aren't read.

    def test_it_says_when_a_repository_has_more(self) -> None:
        for number in range(1, 101):
            self.add_open_pull(number, updated=f"2026-12-20T10:{number % 60:02}:00Z")
        self.refresh()
        self.assertEqual(len(self.rows()), 100)
        self.assertNotIn("there are more", self.section())
        self.add_open_pull(101, updated="2026-12-22T10:00:00Z")
        self.add_open_pull(1, repo="acme/lib")
        self.refresh()
        self.assertEqual(self.numbers("&repo=acme/app")[0], 101)
        self.assertEqual(len(self.numbers("&repo=acme/app")), 100)
        self.assertIn("Only the 100 updated last of each repository are read: there are more in acme/app.", self.section())
        self.assertNotIn("there are more", self.section("&repo=acme/lib"))

    def test_its_rows_are_left_out_of_a_long_page_until_asked_for(self) -> None:
        for repo in ("acme/app", "acme/lib"):
            for number in range(1, 61):
                self.add_open_pull(number, repo=repo)
        self.refresh()
        section = self.section()
        self.assertIn('<span class="pill">120</span>', section)
        self.assertNotIn("data-ref", section)
        address = unescape(re.findall(r'data-rows="([^"]+)"', section)[0])
        status, body = self.get(address)
        self.assertEqual(status, 200)
        self.assertEqual(len(re.findall("data-ref", json.loads(body)["rows"])), 120)
        stamp = self.store.stamp
        with self.database.transaction() as db:
            db.execute("UPDATE downloads SET fetched_at = fetched_at - 60")
        self.fetch_quietly()  # Nothing changed there but the age of the data: they are still the same rows.
        self.assertNotEqual(self.store.stamp, stamp)
        self.assertIn("rows", json.loads(self.get(address)[1]))
        self.change(self.github.open_pulls["acme/app"][0])
        self.fetch_quietly()
        self.assertEqual(json.loads(self.get(address)[1]), {"isStale": True})

    def test_the_age_is_that_of_the_oldest_shown(self) -> None:
        self.add_open_pull(1)
        self.refresh()
        with self.database.transaction() as db:
            db.execute("UPDATE downloads SET fetched_at = 1000000000 WHERE name = ?", (UNPICKED_PULLS.name,))
        self.assertIn('datetime="2001-09-09', self.reviews().split("</p>")[0])
        self.assertNotIn('datetime="2001-09-09', self.get("/?view=mine")[1].split("</p>")[0])

    def test_what_you_have_not_sent_there_is_on_its_row(self) -> None:
        self.add_open_pull(1)
        self.add_pull(1, self.origin.head, search=None)
        self.refresh()
        self.assertEqual(self.post("/review/acme/app/1/text", {"about": "comment", "body": "Nice", "was": [""]})[0], 200)
        self.assertIn("1 unsent comment", self.section())
        for address in ("/?view=mine", "/?view=reviews"):
            self.assertNotIn("left this page", self.get(address)[1])


class ReadingTests(UnpickedCase):
    def test_only_what_changed_is_read_again(self) -> None:
        pull = self.add_open_pull(1)
        self.add_open_pull(2, repo="acme/lib")
        self.add_open_pull(3, repo="acme/lib", isDraft=True)
        self.refresh()
        self.assertCountEqual(self.github.open_pull_reads, ["acme/app", "acme/lib"])
        self.assertCountEqual(sum(self.github.size_reads, []), [1, 2])  # Only of those listed.
        self.github.open_pull_reads.clear()
        self.github.size_reads.clear()
        self.fetch_quietly()  # Looks once more, to be sure.
        self.assertCountEqual(self.github.open_pull_reads, ["acme/app", "acme/lib"])
        self.github.open_pull_reads.clear()
        self.fetch_quietly()
        self.assertEqual(self.github.open_pull_reads, [])
        self.assertEqual(self.github.size_reads, [])
        self.change(pull, additions=999)
        self.fetch_quietly()
        self.assertEqual(self.github.open_pull_reads, ["acme/app"])
        self.assertEqual(self.github.size_reads, [[1]])
        self.assertIn("+999", self.section())
        self.assertCountEqual(self.numbers(), [1, 2])
        self.github.open_pull_reads.clear()
        self.refresh()  # Reads them all again.
        self.assertCountEqual(self.github.open_pull_reads, ["acme/app", "acme/lib"])

    def test_one_that_was_picked_up_or_closed_goes(self) -> None:
        first, second = self.add_open_pull(1), self.add_open_pull(2)
        self.add_open_pull(3)
        self.refresh()
        self.change(first, assignees={"totalCount": 1})
        self.github.open_pulls["acme/app"].remove(second)
        self.fetch_quietly()
        self.assertEqual(self.numbers(), [3])

    def test_a_refused_repository_keeps_what_it_had_and_is_named(self) -> None:
        self.add_open_pull(1)
        pull = self.add_open_pull(2, repo="acme/lib")
        self.add_issue(5)
        self.refresh()
        self.github.refused_open_pulls["acme/lib"] = "Resource not accessible"
        self.change(pull, title="Renamed")
        self.add_open_pull(3)
        self.add_issue(6)
        self.store.refresh()
        self.assertEqual(self.store.last_error, "Could not fetch all the pull requests nobody is reviewing: acme/lib: gh: Resource not accessible.")
        self.assertCountEqual(self.numbers(), [1, 2, 3])
        self.assertNotIn("Renamed", self.section())
        self.assertIn("could not be refreshed", self.reviews())
        self.assertIn("#6", self.get("/?view=issues")[1])  # The others are updated.
        del self.github.refused_open_pulls["acme/lib"]
        self.fetch_quietly()
        self.assertIsNone(self.store.last_error)
        self.assertIn("Renamed", self.section())

    def test_one_that_is_refused_is_kept_as_last_read(self) -> None:
        pull = self.add_open_pull(1)
        self.add_open_pull(2)
        self.refresh()
        self.github.unread_open_pulls = {1}
        self.change(pull, title="Renamed")
        self.store.refresh()
        self.assertIn(f"Could not fetch all the pull requests nobody is reviewing: acme/app: {SAML}", self.store.last_error or "")
        self.assertCountEqual(self.numbers(), [1, 2])
        self.assertNotIn("Renamed", self.section())

    def test_one_without_its_line_counts_waits_for_them(self) -> None:
        self.add_open_pull(1)
        self.github.unsized = {1}
        self.store.refresh()
        self.assertIsNotNone(self.store.last_error)
        self.assertEqual(self.numbers(), [])
        self.github.unsized = set()
        self.fetch_quietly()
        self.assertEqual(self.numbers(), [1])

    def test_without_the_list_of_repositories_everything_stays(self) -> None:
        self.add_open_pull(1)
        self.add_open_pull(2, repo="acme/lib")
        self.refresh()
        self.github.unlisted_repositories = {"acme/lib"}
        self.store.refresh()
        self.assertCountEqual(self.numbers(), [1, 2])
        self.github.unlisted_repositories = set()
        self.github.unreadable = "unpicked.graphql"
        self.store.refresh()
        self.assertCountEqual(self.numbers(), [1, 2])

    def test_nothing_is_forgotten_when_github_cannot_be_reached(self) -> None:
        self.add_open_pull(1)
        self.refresh()
        self.github.down = NO_NAME
        self.store.refresh()
        self.assertEqual(self.numbers(), [1])
        self.assertIn("GitHub can’t be reached", self.reviews())

    def test_it_reads_the_list_of_those_you_follow_by_id(self) -> None:
        self.github.public["pub/lib"] = "READ"
        self.github.open_pulls["pub/lib"] = [open_pull(1, "pub/lib")]
        self.follow("pub/lib")
        self.github.open_pull_reads.clear()
        self.github.refused_by_id["pub/lib"] = "Not now"
        self.store.refresh()
        self.assertEqual(self.rows(), ["pub/lib#1"])
        self.assertIn("pub/lib: Not now", unescape(self.reviews()))
