"""Fetching your issues, and the Issues view, over HTTP, on the server review_case.py runs."""

from __future__ import annotations

import os
import re
import threading

from ghtracker.github.issues import YOUR_ISSUES, parse

from .review_case import SAML, ReviewCase, user
from .test_triage import blocked_by, closed_by, linked


class IssueCase(ReviewCase):
    def cached(self) -> list[tuple[str, int]]:
        """The issues saved, by repository and number."""
        saved = self.store.saved(YOUR_ISSUES)
        assert saved is not None
        return sorted((issue.repo, issue.number) for issue in parse(saved.content))

    def banner(self) -> str:
        page = self.get("/?view=issues")[1]
        return page.split('<p class="error" role="alert">')[1].split("</p>")[0] if 'class="error"' in page else ""


class FetchIssueTests(IssueCase):
    def test_it_has_the_open_issues_of_the_repositories_you_administer(self) -> None:
        self.add_issue(1)
        self.add_issue(2, "bug")
        self.add_issue(3, repo="acme/lib")
        self.github.repositories["acme/lib"] = "MAINTAIN"
        self.github.repositories["acme/quiet"] = "ADMIN"  # Without an open issue.
        self.refresh()
        self.assertEqual(self.cached(), [("acme/app", 1), ("acme/app", 2)])
        self.assertEqual(self.github.issue_reads, [("acme/app", "ASC")])

    def test_every_page_of_repositories_is_read(self) -> None:
        for number in range(1, 102):
            self.add_issue(1, repo=f"acme/r{number:03}")
        self.refresh()
        self.assertEqual(len(self.cached()), 101)

    def test_more_than_a_page_is_read_from_both_ends_until_they_meet(self) -> None:
        for number in range(1, 251):
            self.add_issue(number, createdAt=f"2026-01-01T{number // 60:02}:{number % 60:02}:00Z")
        self.refresh()
        self.assertEqual(self.cached(), [("acme/app", number) for number in range(1, 251)])
        self.assertEqual(sorted(self.github.issue_reads), [("acme/app", "ASC"), ("acme/app", "ASC"), ("acme/app", "DESC"), ("acme/app", "DESC")])

    def test_more_than_a_search_can_find(self) -> None:
        for number in range(1, 1027):
            self.add_issue(number, createdAt=f"2026-01-01T{number // 60:02}:{number % 60:02}:00Z")
        self.refresh()
        self.assertEqual(self.cached(), [("acme/app", number) for number in range(1, 1027)])
        self.assertEqual(len(self.github.issue_reads), 12)

    def test_issues_opened_and_closed_while_they_are_read(self) -> None:
        for number in range(1, 351):
            self.add_issue(number, createdAt=f"2026-01-01T{number // 60:02}:{number % 60:02}:00Z")

        def meanwhile() -> None:
            """Once both ends were read a first time: some close on either side, and in the middle."""
            if len(self.github.issue_reads) == 2:
                self.github.issues["acme/app"] = [node for node in self.github.issues["acme/app"] if node["number"] not in (1, 99, 100, 180, 251, 350)]
                for number in range(351, 381):
                    self.add_issue(number, createdAt="2026-02-01T00:00:00Z")

        self.github.on_issues_read = meanwhile
        self.refresh()
        numbers = [number for _, number in self.cached()]
        self.assertEqual(len(numbers), len(set(numbers)))
        self.assertLessEqual(set(range(1, 351)) - {1, 99, 100, 180, 251, 350}, set(numbers))

    def test_a_refused_repository_keeps_its_issues_and_is_named(self) -> None:
        self.add_issue(1)
        self.add_issue(2, repo="acme/lib")
        self.refresh()
        self.add_issue(3)
        self.add_issue(4, repo="acme/lib")
        self.github.refused_repositories["acme/lib"] = SAML
        self.store.refresh()
        self.assertEqual(self.cached(), [("acme/app", 1), ("acme/app", 3), ("acme/lib", 2)])
        self.assertIn(f"Could not fetch all your issues: acme/lib: gh: {SAML}", self.banner())

    def test_several_refused_for_one_reason_are_named_together(self) -> None:
        for repo in ("acme/app", "acme/lib", "acme/web"):
            self.add_issue(1, repo=repo)
        self.github.refused_repositories |= {"acme/lib": SAML, "acme/web": SAML}
        self.store.refresh()
        self.assertIn(f"Could not fetch all your issues: acme/lib and acme/web: gh: {SAML}", self.banner())
        self.assertEqual(self.banner().count(SAML), 1)

    def test_when_every_repository_is_refused_what_was_fetched_stays(self) -> None:
        self.add_issue(1)
        self.refresh()
        saved = self.store.saved(YOUR_ISSUES)
        self.github.refused_repositories["acme/app"] = SAML
        self.store.refresh()
        self.assertEqual(self.store.saved(YOUR_ISSUES), saved)
        self.assertIn(f"Could not fetch your issues: acme/app: gh: {SAML}", self.banner())

    def test_some_issues_of_a_repository_refused_stay_as_last_fetched(self) -> None:
        self.add_issue(1)
        self.add_issue(2)
        self.refresh()
        self.add_issue(3)
        self.github.unread_issues = {2, 3}
        self.store.refresh()
        self.assertEqual(self.cached(), [("acme/app", 1), ("acme/app", 2)])
        self.assertIn(f"Could not fetch all your issues: acme/app: {SAML}", self.banner())

    def test_a_repository_that_is_no_longer_yours_or_has_no_open_issue_left_goes(self) -> None:
        self.add_issue(1)
        self.add_issue(2, repo="acme/lib")
        self.add_issue(3, repo="acme/web")
        self.refresh()
        self.github.repositories["acme/lib"] = "WRITE"
        self.github.issues["acme/web"] = []
        self.refresh()
        self.assertEqual(self.cached(), [("acme/app", 1)])

    def test_one_left_out_of_the_list_keeps_its_issues(self) -> None:
        self.add_issue(1)
        self.add_issue(2, repo="acme/lib")
        self.refresh()
        self.github.unlisted_repositories.add("acme/lib")
        self.store.refresh()
        self.assertEqual(self.cached(), [("acme/app", 1), ("acme/lib", 2)])
        self.assertIn(f"Could not fetch all your issues: {SAML}", self.banner())

    def test_without_the_list_of_repositories_nothing_changes(self) -> None:
        self.add_issue(1)
        self.refresh()
        self.github.unreadable = "repositories.graphql"
        self.store.refresh()
        self.assertEqual(self.cached(), [("acme/app", 1)])
        self.assertIn("Could not fetch your issues: gh: Bad Gateway", self.banner())


class IssuePageTests(IssueCase):
    def page(self, address: str = "/?view=issues") -> str:
        status, page = self.get(address)
        self.assertEqual(status, 200, page)
        return page

    def switch(self, page: str) -> list[str]:
        """Each view's name, with how many need you there when the switch says."""
        links = re.findall(r'<a class="view"[^>]*>(.*?)</a>', page)
        return [" ".join(part for part in re.split(r"<[^>]+>", link) if part) for link in links]

    def rows(self, page: str) -> dict[str, list[str]]:
        """The issues of each section, as the page names them, and whether it is unfolded."""
        return {
            f"{title}{' (open)' if is_open else ''}": re.findall(r'data-ref="([^"]+)"', section)
            for section, is_open, title in ((section, section.split(">")[0].endswith(" open"), section.split("<h2>")[1].split("</h2>")[0]) for section in page.split('<details class="lane"')[1:])
        }

    def test_it_is_the_third_view_and_counts_what_needs_you_in_all_three(self) -> None:
        self.add_issue(1)
        self.add_issue(2, "ready-for-human")
        self.add_issue(3, "ready-for-agent")
        self.add_issue(4, "needs-info")
        self.add_issue(5, "delayed")
        self.refresh()
        for address in ("/", "/?view=reviews", "/?view=issues"):
            with self.subTest(address):
                self.assertEqual(self.switch(self.page(address)), ["My PRs", "My Reviews", "Issues 2"])
        page = self.page()
        self.assertIn("<h1>Issues</h1>", page)
        self.assertIn("<title>PR tracker</title>", page)
        self.assertIn("<strong>2</strong> issues need you.", page)
        self.assertEqual(self.rows(page), {
            "To triage (open)": ["acme/app#1"], "Ready for you (open)": ["acme/app#2"], "Ready for agents (open)": ["acme/app#3"], "Blocked": ["acme/app#5"], "Waiting on others": ["acme/app#4"],
        })

    def test_a_row(self) -> None:
        self.add_issue(12, repo="acme/lib")
        self.add_issue(
            7, "ready-for-human", title="Fix <b>", author=user("alice"),
            **blocked_by(linked(12, repo="acme/lib")), **closed_by(linked(34, kind="pull")),
        )
        self.refresh()
        (row,) = [part.split("</li>")[0] for part in self.page().split('<li class="issue"')[1:] if 'data-ref="acme/app#7"' in part]
        self.assertIn('data-url="https://github.com/acme/app/issues/7"', row)
        self.assertIn('data-search="fix &lt;b&gt; acme/app#7 @alice ready-for-human"', row)
        self.assertIn('href="https://github.com/acme/app/issues/7" target="_blank" rel="noopener" title="Open it on GitHub">Fix &lt;b&gt;</a>', row)
        self.assertIn(">acme/app#7</a>", row)
        self.assertIn(">@alice</span>", row)
        self.assertIn('datetime="2026-12-02T10:00:00+00:00"', row)
        self.assertIn(">ready-for-human</span>", row)
        self.assertIn('title="Work 34" href="/review/acme/app/34">#34 will close it</a>', row)
        self.assertIn('title="acme/lib#12 Work 12" href="https://github.com/acme/lib/issues/12" target="_blank" rel="noopener">Blocked by acme/lib#12</a>', row)
        for absent in ("merge-button", 'class="size', "snooze", 'class="action run"', "status-pending"):
            self.assertNotIn(absent, row)

    def test_the_repositories_menu_narrows_it(self) -> None:
        self.add_issue(1)
        self.add_issue(2, repo="acme/lib")
        self.add_issue(3, "ready-for-agent", repo="acme/lib")
        self.refresh()
        page = self.page("/?view=issues&repo=acme%2Flib")
        self.assertEqual(self.rows(page), {"To triage (open)": ["acme/lib#2"], "Ready for agents (open)": ["acme/lib#3"]})
        self.assertEqual(re.findall(r'name="repo" value="([^"]+)"[^>]*><span>[^<]+</span><span class="n">(\d+)', page), [("acme/app", "1"), ("acme/lib", "2")])
        self.assertEqual(self.switch(page)[2], "Issues 1")
        self.assertIn(">#2</a>", page)
        self.assertEqual(self.switch(self.page("/?repo=acme%2Fapp"))[2], "Issues 1")

    def test_the_period_is_kept_but_not_offered(self) -> None:
        self.add_issue(1)
        self.refresh()
        page = self.page("/?view=issues&days=7")
        self.assertNotIn('id="days"', page)
        self.assertNotIn('<details class="stats"', page)
        self.assertIn('href="?days=7"', page)
        self.assertIn('id="days"', self.page("/?days=7"))

    def test_its_age_is_that_of_the_issues(self) -> None:
        self.add_issue(1)
        self.refresh()
        os.utime(self.build / "your-issues.json", (1_000_000, 1_000_000))
        self.assertIn('datetime="1970-01-12T13:46:40+00:00" data-generated', self.page())
        self.assertNotIn("1970", self.page("/"))

    def test_until_the_first_fetch_of_issues_it_says_that_it_fetches_them(self) -> None:
        self.add_issue(1)
        may_answer = threading.Event()
        self.addCleanup(may_answer.set)
        self.github.on_issues_read = lambda: may_answer.wait(30)
        page = self.page()  # The very first fetch: the page doesn't wait for the issues.
        self.assertIn("Fetching your issues…", page)
        self.assertEqual(self.switch(page), ["My PRs", "My Reviews", "Issues"])
        self.assertNotIn('<details class="lane"', page)
        self.assertNotIn("caught up", page)
        may_answer.set()
        self.store.refresh()
        self.assertIn("acme/app#1", self.page())

    def test_when_the_first_fetch_of_issues_fails_it_says_so(self) -> None:
        self.add_issue(1)
        self.github.unreadable = "repositories.graphql"
        self.store.refresh()
        page = self.page()
        self.assertIn("Your issues could not be fetched.", page)
        self.assertIn("Could not fetch your issues", page)
        self.assertEqual(self.switch(page), ["My PRs", "My Reviews", "Issues"])

    def test_without_any_issue_it_says_so(self) -> None:
        self.refresh()
        page = self.page()
        self.assertIn("You have no open issues in the repositories you administer.", page)
        self.assertEqual(self.switch(page)[2], "Issues")

    def test_a_repository_without_issues_picked(self) -> None:
        self.add_issue(1)
        self.refresh()
        page = self.page("/?view=issues&repo=acme%2Flib")
        self.assertIn('<p class="empty">No issues match this filter.</p>', page)
        self.assertNotIn("You have no open issues", page)
