"""The repositories you follow: choosing them on the settings page, what is fetched and shown of them, and what is
notified, over HTTP, on the server review_case.py runs."""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Sequence
from html import unescape
from typing import Any
from unittest import mock

from ghtracker import database
from ghtracker.github import saved_issues
from ghtracker.watch import Notification

from .review_case import ME, SAML, user
from .test_database import LATER
from .test_issues import IssueCase
from .test_notifications import IssueNotificationCase, labelled
from .test_saved_issues import SavedIssueCase
from .test_server import wait_for
from .test_triage import assigned, comments

NO_NAME = "error connecting to api.github.com"


class FollowCase(IssueCase):
    def add_public_issue(self, number: int, *labels: str, repo: str = "pub/lib", permission: str = "READ", **node: Any) -> dict[str, Any]:
        """An open issue of a public repository that the list of yours doesn't have."""
        self.github.public.setdefault(repo, permission)
        found = self.add_involving_issue(number, *labels, repo=repo, **node)
        self.github.involving.remove(found)
        self.github.issues.setdefault(repo, []).append(found)
        return found

    def follow(self, repo: str, is_followed: bool = True) -> None:
        """As a tick on the settings page does, then waits for the fetch that it starts."""
        self.assertEqual(self.post("/settings/follow", {"id": self.github.repository_id(repo), "name": repo, "followed": is_followed}), (200, {}))
        wait_for("fetch")
        wait_for("saved-issues")

    def add(self, typed: str) -> tuple[int, dict[str, Any]]:
        answer = self.post("/settings/add", {"repository": typed})
        wait_for("fetch")
        wait_for("saved-issues")
        return answer

    def settings(self) -> str:
        status, page = self.get("/settings")
        self.assertEqual(status, 200, page)
        return page

    def listed(self) -> dict[str, tuple[bool, str]]:
        """Of each repository of the settings page: whether it is ticked, and what it says of it."""
        found = re.findall(r'<li data-repo="([^"]+)"><label><input type="checkbox" data-id="[^"]*"( checked)?>[^<]*</label>(.*?)<a class="out"', self.settings())
        return {repo: (bool(ticked), " ".join(part for part in re.split(r"<[^>]+>", says) if part)) for repo, ticked, says in found}

    def errors(self, page: str) -> str:
        return " ".join(unescape(re.sub(r"<[^>]+>", "", error)) for error in re.findall(r'<p class="error" role="alert">(.*?)</p>', page))

    def sections(self) -> dict[str, list[str]]:
        page = self.get("/?view=issues")[1]
        return {
            section.split("<h2>")[1].split("</h2>")[0]: re.findall(r'data-ref="([^"]+)"', section)
            for section in page.split('<details class="lane"')[1:]
        }

    def shown(self) -> list[str]:
        return sorted(ref for refs in self.sections().values() for ref in refs)


class SettingsPageTests(FollowCase):
    def test_the_list_links_to_it(self) -> None:
        self.add_issue(1)
        self.refresh()
        for address in ("/", "/?view=mine", "/?view=reviews", "/?view=issues"):
            self.assertIn('href="/settings"', self.get(address)[1])

    def test_it_lists_those_you_may_access_contributed_to_and_follow(self) -> None:
        self.add_issue(1)
        self.add_issue(2)
        self.github.repositories |= {"acme/lib": "WRITE", "acme/empty": "ADMIN", "acme/old": "ADMIN", "acme/silent": "ADMIN"}
        self.github.public |= {"pub/contributed": "READ", "pub/added": "TRIAGE", "pub/gone": "READ"}
        self.github.contributed = ["pub/contributed", "pub/gone", "acme/lib"]
        self.github.archived = {"acme/old", "pub/gone"}
        self.github.without_issues = {"acme/silent"}
        self.assertEqual(self.add("pub/added"), (200, {}))
        self.assertEqual(self.listed(), {
            "acme/app": (True, "Admin 2 open issues"), "acme/empty": (True, "Admin 0 open issues"), "acme/lib": (False, "Write 0 open issues"),
            "pub/added": (True, "Triage 0 open issues"), "pub/contributed": (False, "Read 0 open issues"),
        })
        self.assertIn('<input id="filter" type="search"', self.settings())

    def test_one_is_added_by_name_or_address(self) -> None:
        for number, typed in enumerate(("pub/one", "https://github.com/pub/two", "github.com/pub/three.git", "https://github.com/pub/four/issues/3", " PUB/Five "), 1):
            name = f"pub/{('one', 'two', 'three', 'four', 'five')[number - 1]}"
            self.add_public_issue(number, repo=name)
            with self.subTest(typed):
                self.assertEqual(self.add(typed), (200, {}))
                self.assertIn(f"{name}#{number}", self.shown())

    def test_one_that_cannot_be_read_says_so_and_is_not_added(self) -> None:
        self.assertEqual(self.add("pub/nowhere"), (502, {"error": "pub/nowhere can’t be read: gh: Could not resolve to a Repository with the name 'pub/nowhere'."}))
        self.assertEqual(self.add("nowhere"), (409, {"error": "“nowhere” isn’t a repository: write owner/name, or its address on GitHub."}))
        self.github.public |= {"pub/old": "READ", "pub/silent": "READ"}
        self.github.archived, self.github.without_issues = {"pub/old"}, {"pub/silent"}
        self.assertEqual(self.add("pub/old"), (409, {"error": "pub/old is archived, so it can’t be followed."}))
        self.assertEqual(self.add("pub/silent"), (409, {"error": "pub/silent has its issues turned off, so it can’t be followed."}))
        self.github.down = NO_NAME
        self.assertEqual(self.add("pub/old"), (502, {"error": f"GitHub can’t be reached: {NO_NAME}"}))
        self.assertEqual(self.app.store.followed.choices().by_id, {})

    def test_it_says_when_github_cannot_be_reached(self) -> None:
        self.github.down = NO_NAME
        page = self.settings()
        self.assertIn(f"The list of repositories couldn’t be read. GitHub can’t be reached: {NO_NAME}", self.errors(page))
        self.assertNotIn("<li data-repo", page)

    def test_what_github_leaves_out_is_said(self) -> None:
        self.github.repositories |= {"acme/app": "ADMIN", "acme/lib": "ADMIN"}
        self.github.unlisted_repositories = {"acme/lib"}
        self.github.failing_contributed = "gh: Bad Gateway (HTTP 502)"
        page = self.settings()
        self.assertIn(f"Some repositories couldn’t be read. {SAML}; gh: Bad Gateway (HTTP 502)", self.errors(page))
        self.assertEqual(list(self.listed()), ["acme/app"])

    def test_one_you_follow_that_cannot_be_read_can_still_be_stopped(self) -> None:
        self.add_public_issue(1)
        self.follow("pub/lib")
        del self.github.public["pub/lib"]
        self.assertEqual(self.listed(), {"pub/lib": (True, "Can’t be read")})
        self.follow("pub/lib", False)
        self.assertEqual(self.listed(), {})

    def test_a_damaged_choice_is_named_and_hides_nothing_else(self) -> None:
        self.add_issue(1)
        self.add_public_issue(2)
        self.add_public_issue(3, repo="pub/web")
        self.follow("pub/lib")
        self.follow("pub/web")
        self.rewrite_choice("pub/lib", "{")
        named = f"What you chose about pub/lib, in {self.database.path}, can’t be read. It isn’t JSON"
        for page in (self.settings(), self.get("/?view=mine")[1], self.get("/?view=issues")[1]):
            self.assertIn(named, self.errors(page))
        self.assertEqual(self.shown(), ["acme/app#1", "pub/web#3"])
        for content in ('{"followed": "yes"}', "{}", "[]"):
            with self.subTest(content):
                self.rewrite_choice("pub/lib", content)
                self.assertIn("What you chose about pub/lib", self.errors(self.settings()))
        self.follow("pub/lib")  # Choosing again replaces it.
        self.assertNotIn("can’t be read", self.get("/?view=issues")[1])
        self.assertEqual(self.shown(), ["acme/app#1", "pub/lib#2", "pub/web#3"])

    def rewrite_choice(self, repo: str, content: str) -> None:
        with self.database.transaction() as db:
            db.execute("UPDATE repositories SET content = ? WHERE repo = ?", (content, repo))

    def test_what_you_chose_comes_through_an_upgrade(self) -> None:
        self.add_issue(1)
        self.add_public_issue(2)
        self.follow("pub/lib")
        self.follow("acme/app", False)
        chosen = self.app.store.followed.choices()
        self.stop()
        with mock.patch.object(database, "_UPGRADES", (*database._UPGRADES, LATER)):
            self.start_with(self.database.path)
            self.assertEqual(self.app.store.followed.choices(), chosen)
            self.refresh()
            self.assertEqual(self.shown(), ["pub/lib#2"])

    def test_another_site_cannot_use_it(self) -> None:
        body = {"id": "R_pub/lib", "name": "pub/lib", "followed": True}
        for address in ("/settings/follow", "/settings/add"):
            self.assertEqual(self.fetch("POST", address, body=body)[0], 403)
        embedded = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Dest": "iframe"}
        self.assertEqual(self.get("/settings", embedded)[0], 403)
        self.assertEqual(self.github.repository_asks, [])
        self.assertEqual(self.app.store.followed.choices().by_id, {})

    def test_a_malformed_request(self) -> None:
        for body in ({}, {"id": "a b", "name": "pub/lib", "followed": True}, {"id": "R_1", "name": "pub", "followed": True}, {"id": "R_1", "name": "pub/lib", "followed": "true"}):
            with self.subTest(body):
                self.assertEqual(self.post("/settings/follow", body), (400, {"error": "Malformed request"}))
        self.assertEqual(self.post("/settings/add", {}), (400, {"error": "Malformed request"}))


class FetchFollowedTests(FollowCase):
    def test_you_follow_what_you_administer_until_you_say_otherwise(self) -> None:
        self.add_issue(1)
        self.add_issue(2, repo="acme/lib")
        self.github.repositories["acme/lib"] = "MAINTAIN"
        self.refresh()
        self.assertEqual(self.cached(), [("acme/app", 1)])
        self.add_issue(3, repo="acme/new")  # Made later.
        self.refresh()
        self.assertEqual(self.cached(), [("acme/app", 1), ("acme/new", 3)])
        self.follow("acme/new", False)
        self.follow("acme/lib")
        self.assertEqual(self.cached(), [("acme/app", 1), ("acme/lib", 2)])

    def test_those_the_list_of_yours_does_not_have_are_asked_for_by_id_together(self) -> None:
        self.add_public_issue(1)
        self.add_public_issue(2, repo="pub/web")
        self.follow("pub/lib")
        self.follow("pub/web")
        self.github.repository_asks.clear()
        self.refresh()
        self.assertEqual(self.github.repository_asks, [("Accessible", []), ("ById", ["R_pub/lib", "R_pub/web"])])
        self.assertEqual(self.cached(), [("pub/lib", 1), ("pub/web", 2)])

    def test_they_are_read_by_the_same_rules(self) -> None:
        node = self.add_public_issue(1)
        self.follow("pub/lib")
        self.github.issue_reads.clear()
        self.github.change_reads.clear()
        self.refresh()  # Whole, as Refresh asks.
        self.assertEqual(self.github.issue_reads, [("pub/lib", "ASC")])
        self.github.issue_reads.clear()
        node["title"] = "Renamed"
        self.github.change_issue("pub/lib", 1)
        self.store.refresh_page_first()
        wait_for("fetch")
        self.assertEqual((self.github.issue_reads, self.github.change_reads), ([], ["pub/lib"]))
        self.assertIn("Renamed", self.get("/?view=issues")[1])

    def test_a_change_of_your_permission_shows_at_once(self) -> None:
        self.add_public_issue(1)
        self.follow("pub/lib")
        self.assertEqual(self.sections()["Waiting on others"], ["pub/lib#1"])
        self.github.public["pub/lib"] = "TRIAGE"
        self.store.refresh_page_first()  # A fetch that only reads what changed.
        wait_for("fetch")
        self.assertEqual(self.sections()["To triage"], ["pub/lib#1"])

    def test_one_that_github_refuses_keeps_what_was_fetched(self) -> None:
        self.add_public_issue(1)
        self.follow("pub/lib")
        for refusal in ("refused_by_id", "refused_repositories"):
            with self.subTest(refusal):
                getattr(self.github, refusal)["pub/lib"] = SAML
                self.store.refresh()
                self.assertEqual(self.cached(), [("pub/lib", 1)])
                self.assertIn("pub/lib", self.banner())
                getattr(self.github, refusal).clear()

    def test_one_that_is_gone_or_archived_goes(self) -> None:
        self.add_public_issue(1)
        self.add_public_issue(2, repo="pub/web")
        self.follow("pub/lib")
        self.follow("pub/web")
        del self.github.public["pub/lib"]
        self.github.archived.add("pub/web")
        self.refresh()
        self.assertEqual(self.cached(), [])

    def test_a_rename_keeps_it_followed(self) -> None:
        self.add_public_issue(1)
        self.follow("pub/lib")
        self.github.repository_ids["pub/new"] = "R_pub/lib"
        self.github.public["pub/new"] = self.github.public.pop("pub/lib")
        node = self.github.issues.pop("pub/lib")[0]
        node["repository"] = node["repository"] | {"nameWithOwner": "pub/new"}
        self.github.issues["pub/new"] = [node]
        self.refresh()
        self.assertEqual(self.cached(), [("pub/new", 1)])
        self.assertEqual([choice.repo for choice in self.app.store.followed.choices().by_id.values()], ["pub/new"])

    def test_one_you_stop_following_leaves_the_list_at_once_but_for_what_involves_you(self) -> None:
        self.add_issue(1)
        self.add_issue(2, **assigned(ME))
        self.add_issue(3, bodyText=f"Ask @{ME}")
        self.add_issue(4, author=user(ME))
        self.refresh()
        may_fetch = threading.Event()
        self.github.on_list_read = lambda: may_fetch.wait(30)
        self.addCleanup(may_fetch.set)
        self.assertEqual(self.post("/settings/follow", {"id": "R_acme/app", "name": "acme/app", "followed": False}), (200, {}))
        self.assertEqual(self.shown(), ["acme/app#2", "acme/app#3", "acme/app#4"])
        may_fetch.set()
        wait_for("fetch")
        # They are in a repository of yours, which the search for those elsewhere leaves out: they are asked for by name.
        self.assertEqual(self.shown(), ["acme/app#2", "acme/app#3", "acme/app#4"])
        self.assertEqual(self.cached(), [])
        self.assertTrue(any(search.endswith(" repo:acme/app") for search in self.github.issue_searches))

    def test_following_one_while_a_fetch_runs_fetches_it_after(self) -> None:
        self.add_issue(1)
        self.add_public_issue(2)
        may_fetch = threading.Event()
        listing = threading.Event()

        def wait() -> None:
            listing.set()
            may_fetch.wait(30)

        self.github.on_list_read = wait
        self.addCleanup(may_fetch.set)
        running = threading.Thread(target=self.store.refresh)
        running.start()
        self.assertTrue(listing.wait(30))
        self.assertEqual(self.post("/settings/follow", {"id": "R_pub/lib", "name": "pub/lib", "followed": True}), (200, {}))
        may_fetch.set()
        running.join(30)
        wait_for("fetch")
        self.assertEqual(self.cached(), [("acme/app", 1), ("pub/lib", 2)])

    def test_an_untriaged_issue_needs_you_only_where_you_can_triage(self) -> None:
        permissions = ("ADMIN", "MAINTAIN", "WRITE", "TRIAGE", "READ")
        for number, permission in enumerate(permissions, 1):
            self.add_public_issue(number, repo=f"pub/{permission.lower()}", permission=permission)
        for permission in permissions:
            self.follow(f"pub/{permission.lower()}")
        self.assertEqual(sorted(self.sections()["To triage"]), ["pub/admin#1", "pub/maintain#2", "pub/triage#4", "pub/write#3"])
        self.assertEqual(self.sections()["Waiting on others"], ["pub/read#5"])

    def test_every_comment_waits_only_where_you_administer(self) -> None:
        said = comments(("alice", "Any news?"))
        for number, permission in enumerate(("ADMIN", "MAINTAIN", "READ"), 1):
            self.add_public_issue(number, "needs-info", repo=f"pub/{permission.lower()}", permission=permission, **said)
            self.follow(f"pub/{permission.lower()}")
        self.assertEqual(self.sections()["Awaiting your reply"], ["pub/admin#1"])
        self.add_public_issue(4, "needs-info", repo="pub/read", **comments(("alice", f"@{ME}?")))
        self.add_public_issue(5, "needs-info", repo="pub/read", author=user(ME), **said)
        self.refresh()
        self.assertEqual(sorted(self.sections()["Awaiting your reply"]), ["pub/admin#1", "pub/read#4", "pub/read#5"])

    def test_a_new_issue_is_offered_for_those_you_follow(self) -> None:
        self.github.repositories |= {"acme/app": "ADMIN", "acme/empty": "ADMIN"}
        self.github.public["pub/lib"] = "READ"
        self.follow("pub/lib")
        self.follow("acme/empty", False)
        menu = self.get("/new-issue")[1].split('<select name="repository"', 1)[1].split("</select>")[0]
        self.assertEqual(re.findall(r">([^<]+)</option>", menu), ["Choose a repository", "acme/app", "pub/lib"])


class FollowNotificationTests(IssueNotificationCase, FollowCase):
    def test_following_one_notifies_nothing_that_was_there(self) -> None:
        self.add_issue(1, "needs-info")
        self.add_public_issue(2, "ready-for-human")
        node = self.add_public_issue(3, "needs-info", bodyText=f"Ask @{ME}")
        self.assertEqual(self.told(), [])
        self.follow("pub/lib")
        self.assertEqual(self.notified, [])
        self.assertEqual(self.told(), [])
        self.assertEqual(node["number"], 3)
        self.add_public_issue(4, "ready-for-human")
        self.assertEqual(self.told(), [Notification("Issue 4", "Ready for you\npub/lib#4", "/issue/pub/lib/4")])

    def test_one_that_was_on_the_page_already_is_not_news_once_followed(self) -> None:
        self.add_issue(1, "needs-info")
        node = self.add_public_issue(2, permission="WRITE", author=user(ME))
        self.github.involving.append(node)
        self.assertEqual(self.told(), [])
        self.follow("pub/lib")
        self.assertEqual(self.sections()["To triage"], ["pub/lib#2"])
        self.assertEqual(self.notified, [])
        self.assertEqual(self.told(), [])

    def test_stopping_and_following_again_notify_nothing(self) -> None:
        self.add_issue(1, "ready-for-human")
        self.add_issue(2, "needs-info", bodyText=f"Ask @{ME}")  # Waits for you once it is elsewhere.
        self.assertEqual(self.told(), [])
        self.notified.clear()
        self.follow("acme/app", False)
        self.assertEqual(self.sections()["Awaiting your reply"], ["acme/app#2"])
        self.assertEqual(self.told(), [])
        self.follow("acme/app")
        self.assertEqual(self.notified, [])
        self.assertEqual(self.told(), [])
        self.add_issue(3, "ready-for-human")
        self.assertEqual(self.now(), ["Ready for you\nacme/app#3"])

    def test_one_that_cannot_be_read_at_first_notifies_nothing_once_it_is(self) -> None:
        self.add_issue(1, "needs-info")
        self.add_public_issue(2, "ready-for-human")
        self.assertEqual(self.told(), [])
        for refusal in ("refused_by_id", "refused_repositories"):
            with self.subTest(refusal):
                self.follow("pub/lib", False)
                getattr(self.github, refusal)["pub/lib"] = SAML
                self.notified.clear()
                self.follow("pub/lib")
                self.assertEqual(self.told(), [])
                getattr(self.github, refusal).clear()
                self.assertEqual(self.told(), [])
                self.assertEqual(self.sections()["Ready for you"], ["pub/lib#2"])

    def test_a_fetch_that_ran_when_you_chose_notifies_nothing(self) -> None:
        self.add_issue(1, "needs-info", bodyText=f"Ask @{ME}")
        self.assertEqual(self.told(), [])
        may_fetch, listing = threading.Event(), threading.Event()

        def wait() -> None:
            listing.set()
            may_fetch.wait(30)

        self.github.on_list_read = wait
        self.addCleanup(may_fetch.set)
        running = threading.Thread(target=self.store.refresh)
        running.start()
        self.assertTrue(listing.wait(30))
        self.assertEqual(self.post("/settings/follow", {"id": "R_acme/app", "name": "acme/app", "followed": False}), (200, {}))
        may_fetch.set()
        running.join(30)
        wait_for("fetch")
        self.assertEqual(self.notified, [])

    def test_the_other_repositories_are_still_told(self) -> None:
        node = self.add_issue(1, "needs-info")
        self.add_public_issue(2)
        self.assertEqual(self.told(), [])
        self.follow("pub/lib")
        node |= labelled("ready-for-human")
        self.assertEqual(self.now(), ["Ready for you\nacme/app#1"])


class LargeRepositoryTests(SavedIssueCase):
    def read_in_background(self, *labelled_as: str, large: int) -> Sequence[int]:
        """The numbers whose pages were read, when a repository with more than `large` open issues is large."""
        for number, label in enumerate(labelled_as, 1):
            self.add_issue(number, label)
            self.add_issue_page(number)
        with mock.patch.object(saved_issues, "_LARGE", large):
            self.refresh()
        return sorted(number for numbers in self.github.page_reads for number in numbers)

    def test_only_those_that_need_you_are_read_in_the_background(self) -> None:
        self.add_involving_issue(9)
        self.add_issue_page(9, repo="other/tool")
        self.assertEqual(self.read_in_background("ready-for-human", "needs-info", "needs-triage", "delayed", large=3), [1, 3, 9])
        self.page(2)  # Any that you open is still saved.
        self.assertIn("Saved copy", self.offline_page(2))

    def test_all_are_read_in_one_that_is_not_large(self) -> None:
        self.assertEqual(self.read_in_background("ready-for-human", "needs-info", "needs-triage", "delayed", large=4), [1, 2, 3, 4])

    def test_large_is_more_than_a_thousand(self) -> None:
        self.assertEqual(saved_issues._LARGE, 1000)
