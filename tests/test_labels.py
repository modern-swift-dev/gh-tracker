"""What the labels of each repository mean: saying so on the settings page, and what follows of it in the sections, the
bar that labels several issues, the form of a new one, the snoozes and the notifications, over HTTP, on the server
review_case.py runs."""

from __future__ import annotations

import json
import re
from html import unescape
from typing import Any
from unittest import mock
from urllib.parse import urlencode

from ghtracker.watch import Notification

from .review_case import ME
from .test_followed import NO_NAME, FollowCase
from .test_notifications import IssueNotificationCase, labelled
from .test_server import shown_by
from .test_triage import assigned


class LabelCase(FollowCase):
    def mean(self, label: str, meaning: str, repo: str = "acme/app") -> None:
        """As a menu of the settings page does."""
        self.assertEqual(self.post("/settings/label", {"id": self.github.repository_id(repo), "name": repo, "label": label, "meaning": meaning}), (200, {}))

    def forget(self, label: str, repo: str = "acme/app") -> None:
        """As the button of a label that is gone does."""
        self.assertEqual(self.post("/settings/forget-label", {"id": self.github.repository_id(repo), "name": repo, "label": label}), (200, {}))

    def labels_of(self, repo: str = "acme/app") -> dict[str, Any]:
        """What the settings page asks when you unfold the labels of one."""
        status, body, _ = self.fetch("GET", "/settings/labels?" + urlencode({"id": self.github.repository_id(repo), "repo": repo}))
        self.assertEqual(status, 200, body)
        answer: dict[str, Any] = json.loads(body)
        return answer

    def meanings(self, repo: str = "acme/app") -> dict[str, str]:
        return {label["name"]: label["meaning"] for label in self.labels_of(repo)["labels"]}

    def where(self, number: int, repo: str = "acme/app") -> str:
        """The title of the section the issue's row is in."""
        (title,) = [title for title, refs in self.sections().items() if f"{repo}#{number}" in refs]
        return title

    def saved(self) -> dict[str, Any]:
        """What the database holds of each repository."""
        with self.database.transaction() as db:
            return {repo: json.loads(content) for repo, content in db.execute("SELECT repo, content FROM repositories")}


class SettingsLabelTests(LabelCase):
    def test_every_label_is_listed_with_its_meaning_also_where_you_can_only_read(self) -> None:
        self.add_public_issue(1)
        self.follow("pub/lib")
        self.github.repository_labels["pub/lib"] = ["Needs-Info", "bug", "triaged"]
        self.github.label_looks = {"bug": ("d73a4a", "Something isn't working")}
        self.assertEqual(self.labels_of("pub/lib"), {"gone": [], "labels": [
            {"name": "bug", "color": "d73a4a", "description": "Something isn't working", "meaning": ""},
            {"name": "Needs-Info", "color": "0e8a16", "description": "", "meaning": "needs-info"},
            {"name": "triaged", "color": "0e8a16", "description": "", "meaning": ""},  # No name means that by itself.
        ]})

    def test_the_page_has_each_meaning_to_choose_from(self) -> None:
        self.add_issue(1)
        self.refresh()
        menu = self.settings().split('<template id="meanings">')[1].split("</template>")[0]
        self.assertEqual(
            [part.split(">")[1].split("<")[0] for part in menu.split("<option")[1:]],
            ["No meaning", "Needs triage", "Delayed", "Needs information", "Won’t be done", "Ready for a person", "Ready for an agent", "Triaged"],
        )

    def test_an_issue_moves_at_once_without_a_fetch(self) -> None:
        self.add_issue(1, "Info-Needed")
        self.github.repository_labels["acme/app"] = ["Info-Needed"]
        self.refresh()
        self.assertEqual(self.where(1), "To triage")
        reads, before = len(self.github.issue_reads), self.app.store.stamp
        for meaning, section in (
            ("needs-info", "Waiting on others"), ("delayed", "Blocked"), ("wontfix", "Waiting on others"), ("ready-for-human", "Ready for you"),
            ("ready-for-agent", "Ready for agents"), ("needs-triage", "To triage"), ("triaged", "Waiting on others"), ("", "To triage"),
        ):
            with self.subTest(meaning):
                self.mean("info-needed", meaning)  # Whatever the capitals.
                self.assertEqual(self.where(1), section)
        self.assertEqual(len(self.github.issue_reads), reads)
        self.assertNotEqual(self.app.store.stamp, before)  # Open pages reload.

    def test_a_page_from_before_gets_no_rows_of_a_folded_section(self) -> None:
        self.add_issue(1, "needs-info")
        self.add_issue(2, "go")
        self.refresh()
        with mock.patch("ghtracker.render_list._MOST_ROWS_FOLDED", 0):
            def address() -> str:
                """Where the rows are that the page left out of Waiting on others."""
                lane = self.get("/?view=issues")[1].split('<details class="lane" data-lane="issue-waiting"', 1)[1].split(">")[0]
                return unescape(re.findall(r'data-rows="([^"]*)"', lane)[0])

            before = address()
            self.mean("go", "needs-info")
            self.assertEqual(json.loads(self.get(before)[1]), {"isStale": True})
            self.assertEqual(re.findall(r'data-ref="([^"]+)"', json.loads(self.get(address())[1])["rows"]), ["acme/app#1", "acme/app#2"])

    def test_a_default_name_can_be_given_another_meaning_or_none(self) -> None:
        self.add_issue(1, "needs-info")
        self.add_issue(2, "needs-info", repo="acme/lib")
        self.github.repositories["acme/lib"] = "ADMIN"
        self.refresh()
        self.mean("needs-info", "ready-for-human")
        self.assertEqual((self.where(1), self.where(2, "acme/lib")), ("Ready for you", "Waiting on others"))
        self.mean("needs-info", "")
        self.assertEqual(self.where(1), "To triage")
        self.assertEqual(self.saved(), {"acme/app": {"labels": {"needs-info": None}}})
        self.mean("Needs-Info", "needs-info")  # What it means anyway isn't kept.
        self.assertEqual((self.where(1), self.saved()), ("Waiting on others", {}))

    def test_several_labels_can_mean_the_same_and_triaged_comes_last(self) -> None:
        self.add_issue(1, "info-needed")
        self.add_issue(2, "waiting-for-reply")
        self.add_issue(3, "seen", "info-needed")
        self.add_issue(4, "seen")
        self.add_issue(5, "seen", **assigned(ME))
        self.add_issue(6, "seen", "ready-for-agent")
        self.refresh()
        for label, meaning in (("info-needed", "needs-info"), ("waiting-for-reply", "needs-info"), ("seen", "triaged")):
            self.mean(label, meaning)
        self.assertEqual(
            [self.where(number) for number in range(1, 7)],
            ["Waiting on others", "Waiting on others", "Waiting on others", "Waiting on others", "Assigned to you", "Ready for agents"],
        )

    def test_one_that_needs_triage_is_to_triage_only_where_you_can(self) -> None:
        for number, permission in enumerate(("TRIAGE", "READ"), 1):
            repo = f"pub/{permission.lower()}"
            self.add_public_issue(number, "new", repo=repo, permission=permission)
            self.add_public_issue(number + 2, "needs-triage", repo=repo, permission=permission, **assigned(ME))
            self.follow(repo)
            self.mean("new", "needs-triage", repo)
        self.assertEqual((self.where(1, "pub/triage"), self.where(3, "pub/triage")), ("To triage", "To triage"))
        self.assertEqual((self.where(2, "pub/read"), self.where(4, "pub/read")), ("Waiting on others", "Assigned to you"))

    def test_saying_of_a_label_says_nothing_of_following(self) -> None:
        self.add_issue(1)
        self.add_public_issue(2, permission="WRITE")
        self.refresh()
        self.mean("seen", "triaged")
        self.mean("seen", "triaged", "pub/lib")
        choices = self.app.store.followed.choices()
        self.assertEqual(choices.said(), {})
        self.assertEqual({repo: ticked for repo, (ticked, _) in self.listed().items()}, {"acme/app": True})
        self.refresh()
        self.assertEqual(self.cached(), [("acme/app", 1)])

    def test_following_keeps_what_the_labels_mean_also_once_you_stop(self) -> None:
        self.add_issue(1, "seen", "ready-for-agent", **assigned(ME))
        self.add_issue(2, "go", **assigned(ME))
        self.refresh()
        self.mean("go", "ready-for-human")
        self.follow("acme/app", False)
        self.assertEqual(self.saved(), {"acme/app": {"labels": {"go": "ready-for-human"}, "followed": False}})
        self.assertEqual((self.where(1), self.where(2)), ("Ready for agents", "Ready for you"))  # The names keep theirs.
        self.follow("acme/app")
        self.assertEqual(self.where(2), "Ready for you")

    def test_one_renamed_or_deleted_is_shown_as_gone_and_can_be_removed(self) -> None:
        self.add_issue(1)
        self.refresh()
        self.github.repository_labels["acme/app"] = ["Info-Needed", "needs-info", "old"]
        self.mean("Info-Needed", "needs-info")
        self.mean("old", "delayed")
        self.mean("needs-info", "")
        self.github.repository_labels["acme/app"] = ["info-needed", "waiting"]  # Only its capitals changed.
        answer = self.labels_of()
        self.assertEqual(answer["gone"], [{"name": "old", "meaning": "delayed"}, {"name": "needs-info", "meaning": ""}])
        self.assertEqual(self.meanings(), {"info-needed": "needs-info", "waiting": ""})
        for name in ("old", "needs-info"):
            self.forget(name)
        self.assertEqual(self.labels_of()["gone"], [])
        self.assertEqual(self.saved(), {"acme/app": {"labels": {"Info-Needed": "needs-info"}}})
        self.forget("info-needed")
        self.assertEqual(self.saved(), {})

    def test_without_a_connection_the_labels_last_read_are_offered(self) -> None:
        self.add_public_issue(1, "seen")
        self.add_public_issue(2, repo="pub/web")
        self.follow("pub/lib")
        self.follow("pub/web")
        self.github.repository_labels["pub/lib"] = ["seen"]
        self.assertNotIn("savedAt", self.labels_of("pub/lib"))
        self.github.down = NO_NAME
        page = self.settings()
        self.assertEqual(list(self.listed()), ["pub/lib"])  # Those of pub/web were never read.
        self.assertIn("GitHub’s list can’t be read, so only the repositories you follow whose labels were read before are listed.", page)
        answer = self.labels_of("pub/lib")
        self.assertEqual([label["name"] for label in answer["labels"]], ["seen"])
        self.assertIn("savedAt", answer)
        self.mean("seen", "ready-for-human", "pub/lib")
        self.assertEqual(self.where(1, "pub/lib"), "Ready for you")
        status, body, _ = self.fetch("GET", "/settings/labels?" + urlencode({"id": "R_pub/web", "repo": "pub/web"}))
        self.assertEqual((status, json.loads(body)), (502, {"error": NO_NAME}))

    def test_a_damaged_meaning_is_named_and_hides_nothing_else(self) -> None:
        self.add_issue(1, "go")
        self.add_issue(2, "odd")
        self.refresh()
        self.mean("go", "ready-for-human")
        with self.database.transaction() as db:
            db.execute("UPDATE repositories SET content = ?", (json.dumps({"followed": True, "labels": {"odd": "soon", "go": "ready-for-human"}}),))
        named = f"What you said labels of acme/app mean, in {self.database.path}, can’t be read."
        self.assertIn(named, self.errors(self.get("/?view=issues")[1]))
        self.assertEqual((self.where(1), self.where(2)), ("Ready for you", "To triage"))
        with self.database.transaction() as db:
            db.execute("UPDATE repositories SET content = ?", (json.dumps({"followed": "yes", "labels": {"go": "ready-for-human"}}),))
        self.assertIn("What you chose about acme/app", self.errors(self.get("/?view=issues")[1]))
        self.assertEqual(self.where(1), "Ready for you")
        with self.database.transaction() as db:
            db.execute("UPDATE repositories SET content = ?", (json.dumps({"followed": False, "labels": []}),))
        self.mean("go", "delayed")  # Saying one again replaces what can't be read.
        self.assertEqual(self.saved(), {"acme/app": {"followed": False, "labels": {"go": "delayed"}}})

    def test_a_malformed_request(self) -> None:
        body = {"id": "R_1", "name": "pub/lib", "label": "bug", "meaning": "delayed"}
        for change in ({"id": "a b"}, {"name": "pub"}, {"label": ""}, {"label": 1}, {"meaning": "soon"}, {"meaning": None}):
            with self.subTest(change):
                self.assertEqual(self.post("/settings/label", body | change), (400, {"error": "Malformed request"}))
        self.assertEqual(self.post("/settings/label", {"id": "R_1", "name": "pub/lib", "label": "bug"}), (400, {"error": "Malformed request"}))
        self.assertEqual(self.post("/settings/forget-label", {"id": "R_1", "name": "pub/lib"}), (400, {"error": "Malformed request"}))

    def test_another_site_cannot_use_it(self) -> None:
        body = {"id": "R_pub/lib", "name": "pub/lib", "label": "bug", "meaning": "delayed"}
        for address in ("/settings/label", "/settings/forget-label"):
            self.assertEqual(self.fetch("POST", address, body=body)[0], 403)
        self.assertEqual(self.fetch("GET", "/settings/labels?id=R_acme/app&repo=acme/app", {"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.github.label_lists, [])
        self.assertEqual(self.saved(), {})


class LabellingByMeaningTests(LabelCase):
    """The bar of the ticked issues, and the label a new issue starts with."""

    def setUp(self) -> None:
        super().setUp()
        self.add_issue(7, "first-look", "on-hold", "bug")
        self.add_issue_page(7)
        for name in ("first-look", "on-hold", "bug"):
            self.github.label_issue("acme/app", 7, name)
        self.github.repository_labels["acme/app"] = ["bug", "first-look", "Info-Needed", "needs-info", "on-hold", "seen"]
        self.refresh()
        for label, meaning in (("first-look", "needs-triage"), ("Info-Needed", "needs-info"), ("on-hold", "delayed"), ("seen", "triaged")):
            self.mean(label, meaning)

    def offered(self, address: str) -> dict[str, Any]:
        status, body, _ = self.fetch("GET", f"{address}?repo=acme/app")
        self.assertEqual(status, 200, body)
        answer: dict[str, Any] = json.loads(body)
        return answer

    def test_the_bar_offers_each_meaning_with_the_first_label_that_has_it(self) -> None:
        self.assertEqual([(label["value"], label["name"]) for label in self.offered("/triage-labels")["labels"]], [
            ("needs-triage", "first-look"), ("delayed", "on-hold"), ("needs-info", "Info-Needed"), ("triaged", "seen"),
        ])

    def test_it_sets_the_first_and_takes_off_every_other_triage_label(self) -> None:
        self.github.label_issue("acme/app", 7, "needs-info")  # It means the same as the one that is set.
        self.assertEqual(self.post("/issue/acme/app/7/triage", {"label": "needs-info"}), (200, {}))
        self.assertEqual([label["name"] for label in self.github.issue_pages[("acme/app", 7)]["labels"]["nodes"]], ["bug", "Info-Needed"])
        self.assertEqual(self.where(7), "Waiting on others")

    def test_no_label_is_created(self) -> None:
        answer = self.post("/issue/acme/app/7/triage", {"label": "wontfix"})
        self.assertEqual(answer, (409, {"error": "This repository has no label that means “Won’t be done”."}))
        self.assertEqual(self.github.sent, [])

    def test_a_new_issue_starts_with_the_label_that_means_needs_triage(self) -> None:
        self.assertEqual(self.offered("/labels")["start"], "first-look")
        self.mean("first-look", "")
        self.assertNotIn("start", self.offered("/labels"))
        self.github.repository_labels["acme/app"] = ["Needs-Triage"]
        self.assertEqual(self.offered("/labels")["start"], "Needs-Triage")


class QuietLabelTests(LabelCase, IssueNotificationCase):
    def snooze(self, number: int) -> None:
        """As the button of its row does."""
        url = f"https://github.com/acme/app/issues/{number}"
        self.assertEqual(self.post("/snooze", {"url": url, "shown": shown_by("snooze", url, self.get("/?view=issues")[1]), "until": "something-new"}), (200, {}))
        self.assertEqual(self.where(number), "Snoozed")

    def test_saying_of_a_label_notifies_nothing(self) -> None:
        node = self.add_issue(1, "go")
        self.add_issue(2, "needs-info")
        self.assertEqual(self.told(), [])
        self.mean("go", "needs-info")
        self.assertEqual(self.told(), [])
        self.mean("go", "ready-for-human")
        self.mean("needs-info", "ready-for-human")
        self.assertEqual(self.notified, [])
        self.assertEqual(self.told(), [])
        self.assertEqual((self.where(1), self.where(2)), ("Ready for you", "Ready for you"))
        node |= labelled("delayed")  # What changes on GitHub is still told.
        self.assertEqual(self.told(), [])
        node |= labelled("go")
        self.assertEqual(self.told(), [Notification("Issue 1", "Ready for you\nacme/app#1", "/issue/acme/app/1")])

    def test_saying_of_a_label_wakes_no_snoozed_issue(self) -> None:
        self.add_issue(1, "go", "bug")
        self.assertEqual(self.told(), [])
        self.mean("go", "needs-triage")
        self.snooze(1)
        for meaning in ("ready-for-human", "needs-info", "triaged", "needs-triage"):
            with self.subTest(meaning):
                self.mean("go", meaning)
                self.assertEqual(self.told(), [])
                self.assertEqual(self.where(1), "Snoozed" if meaning in ("ready-for-human", "needs-triage") else "Waiting on others")
        self.mean("go", "ready-for-human")  # Another section that needs you, which a change on GitHub would bring it back for.
        self.assertEqual(self.told(), [])
        self.assertEqual(self.where(1), "Snoozed")
