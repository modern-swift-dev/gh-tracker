"""Fetching your issues, and the Issues view, over HTTP, on the server review_case.py runs."""

from __future__ import annotations

import os
import re
import threading
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest import mock

from ghtracker.github.issues import ISSUES_ELSEWHERE, YOUR_ISSUES, parse
from ghtracker.github.store import Download

from .review_case import ME, SAML, ReviewCase, user
from .test_server import shown_by
from .test_triage import assigned, blocked_by, closed_by, comments, connection, linked, part_of, split_into


class IssueCase(ReviewCase):
    def cached(self, download: Download = YOUR_ISSUES) -> list[tuple[str, int]]:
        """The issues saved, by repository and number."""
        saved = self.store.saved(download)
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


class FetchElsewhereTests(IssueCase):
    def test_it_has_the_open_issues_elsewhere_that_involve_you(self) -> None:
        self.add_involving_issue(1)
        self.refresh()
        self.assertEqual(self.cached(ISSUES_ELSEWHERE), [("other/tool", 1)])
        since = (datetime.now(UTC) - timedelta(days=90)).date().isoformat()
        self.assertIn(f"is:open is:issue archived:false involves:@me -user:@me updated:>={since}", self.github.issue_searches)

    def test_every_page_is_read(self) -> None:
        for number in range(1, 102):
            self.add_involving_issue(number)
        self.refresh()
        self.assertEqual(len(self.cached(ISSUES_ELSEWHERE)), 101)

    def test_those_refused_stay_as_last_fetched(self) -> None:
        self.add_involving_issue(1)
        self.add_involving_issue(2)
        self.refresh()
        self.add_involving_issue(3)
        self.github.unread_issues = {2}
        self.store.refresh()
        self.assertEqual(self.cached(ISSUES_ELSEWHERE), [("other/tool", 1), ("other/tool", 2), ("other/tool", 3)])
        self.assertIn(f"Could not fetch all issues elsewhere that involve you: {SAML}", self.banner())

    def test_it_fails_on_its_own(self) -> None:
        self.add_issue(1)
        self.add_involving_issue(2)
        self.refresh()
        self.add_issue(3)
        self.github.failing_issue_search = "gh: Bad Gateway (HTTP 502)"
        self.store.refresh()
        self.assertEqual(self.cached(), [("acme/app", 1), ("acme/app", 3)])
        self.assertEqual(self.cached(ISSUES_ELSEWHERE), [("other/tool", 2)])
        self.assertIn("Could not fetch issues elsewhere that involve you: gh: Bad Gateway", self.banner())

    def test_it_knows_that_you_commented_before_the_comments_read(self) -> None:
        said = comments((ME, "Yes"), *(("alice", f"Still {number}") for number in range(5)))
        asked = {"bodyText": f"Could @{ME} say?"}
        self.add_involving_issue(1, **said, **asked)
        self.add_involving_issue(2, **asked)
        self.refresh()
        saved = self.store.saved(ISSUES_ELSEWHERE)
        assert saved is not None
        self.assertEqual({issue.number: issue.you_commented for issue in parse(saved.content)}, {1: True, 2: False})
        self.assertIn("is:open is:issue archived:false commenter:@me mentions:@me", self.github.issue_searches)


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
        self.assertIn('href="/issue/acme/app/7" title="Read it here">Fix &lt;b&gt;</a>', row)
        self.assertIn('href="https://github.com/acme/app/issues/7" target="_blank" rel="noopener" title="Open acme/app#7 on GitHub">acme/app#7</a>', row)
        self.assertIn(">@alice</span>", row)
        self.assertIn('datetime="2026-12-02T10:00:00+00:00"', row)
        self.assertIn(">ready-for-human</span>", row)
        self.assertIn('title="Work 34" href="/review/acme/app/34">#34 will close it</a>', row)
        self.assertIn('title="acme/lib#12 Work 12" href="/issue/acme/lib/12">Blocked by acme/lib#12</a>', row)
        for absent in ("merge-button", 'class="size', "snooze", "status-pending"):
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

    def test_the_period_is_offered_but_the_statistics_are_not(self) -> None:
        self.add_issue(1)
        self.refresh()
        page = self.page("/?view=issues&days=7")
        self.assertIn('<option value="7" selected>last 7 days</option>', page)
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
        self.assertIn("You have no open issues in the repositories you administer. Elsewhere, none that involves you was updated in the last 30 days.", page)
        self.assertEqual(self.switch(page)[2], "Issues")

    def test_a_repository_without_issues_picked(self) -> None:
        self.add_issue(1)
        self.refresh()
        page = self.page("/?view=issues&repo=acme%2Flib")
        self.assertIn('<p class="empty">No issues match this filter.</p>', page)
        self.assertNotIn("You have no open issues", page)

    def test_it_has_the_issues_elsewhere_that_involve_you_too(self) -> None:
        self.add_issue(1)
        self.add_involving_issue(2, "ready-for-human")
        self.add_involving_issue(3)
        self.add_involving_issue(4, **comments(("alice", f"@{ME} why?")))
        self.refresh()
        page = self.page()
        self.assertEqual(self.rows(page), {
            "Awaiting your reply (open)": ["other/tool#4"], "To triage (open)": ["acme/app#1"], "Ready for you (open)": ["other/tool#2"], "Waiting on others": ["other/tool#3"],
        })
        self.assertEqual(self.switch(page)[2], "Issues 3")

    def test_the_period_narrows_only_the_issues_elsewhere(self) -> None:
        def ago(days: int) -> str:
            return (datetime.now(UTC) - timedelta(days=days)).isoformat()

        self.add_issue(1, updated=ago(200))
        self.add_involving_issue(2, updated=ago(20))
        self.add_involving_issue(3, updated=ago(2))
        self.refresh()
        self.assertEqual(self.rows(self.page()), {"To triage (open)": ["acme/app#1"], "Waiting on others": ["other/tool#3", "other/tool#2"]})
        page = self.page("/?view=issues&days=7")
        self.assertEqual(self.rows(page), {"To triage (open)": ["acme/app#1"], "Waiting on others": ["other/tool#3"]})
        self.assertIn('<span class="n">1</span></label>', page.split('value="other/tool"')[1].split("</label>")[0] + "</label>")

    def test_an_issue_that_both_downloads_bring_is_shown_once(self) -> None:
        self.add_issue(1)
        self.add_involving_issue(1, repo="acme/app")
        self.refresh()
        self.assertEqual(self.rows(self.page()), {"To triage (open)": ["acme/app#1"]})

    def test_the_issues_of_the_download_that_succeeds_are_shown(self) -> None:
        self.add_issue(1)
        self.add_involving_issue(2)
        self.github.failing_issue_search = "gh: Bad Gateway (HTTP 502)"
        self.store.refresh()
        self.assertEqual(self.rows(self.page()), {"To triage (open)": ["acme/app#1"]})
        self.assertIn("Could not fetch issues elsewhere that involve you", self.banner())

    def test_the_issues_elsewhere_are_shown_without_yours(self) -> None:
        self.add_issue(1)
        self.add_involving_issue(2)
        self.github.unreadable = "repositories.graphql"
        self.store.refresh()
        self.assertEqual(self.rows(self.page()), {"Waiting on others": ["other/tool#2"]})

    def test_its_age_is_that_of_the_oldest_issues(self) -> None:
        self.add_involving_issue(1)
        self.refresh()
        os.utime(self.build / "involving-issues.json", (1_000_000, 1_000_000))
        self.assertIn('datetime="1970-01-12T13:46:40+00:00" data-generated', self.page())

    def test_a_row_opens_to_show_the_comments_that_wait(self) -> None:
        self.add_issue(7, **comments(("alice", "Why <b>?"), ("bob", "Any news?")))
        self.refresh()
        row = self.page().split('<li class="issue"')[1].split("</details>")[0]
        self.assertIn('aria-controls="issue-acme/app-7-comments"', row)
        self.assertIn("2 comments wait for you</button>", row)
        self.assertIn('<div class="panel" id="issue-acme/app-7-comments" hidden><h3>Waiting for you</h3>', row)
        self.assertIn('href="/issue/acme/app/7#issuecomment-0" title="Read it here">', row)
        self.assertIn('<strong>@alice</strong><span class="sep">·</span>', row)
        self.assertIn('<span class="comment-body">Why &lt;b&gt;?</span>', row)

    def test_a_row_shows_the_description_that_mentions_you(self) -> None:
        self.add_involving_issue(7, bodyText=f"Could @{ME} say?")
        self.add_involving_issue(8)
        self.refresh()
        first, second = self.page().split('<li class="issue"')[1:]
        self.assertIn("Its description mentions you</button>", first)
        self.assertIn('<strong>@bob</strong> in the description<span class="sep">·</span>', first)
        self.assertIn('href="/issue/other/tool/7" title="Read it here"><span class="comment-head">', first)
        self.assertNotIn("toggle", second.split("</li>")[0])

    def groups(self, page: str) -> list[str]:
        """Each group's header, as it reads."""
        heads = re.findall(r'<summary class="family-head">(.*?)</summary>', page, re.DOTALL)
        return [" ".join(part.strip() for part in re.split(r"<[^>]+>", head) if part.strip()) for head in heads]

    def test_sub_issues_are_under_their_parent(self) -> None:
        plan = {"title": "Ship <it>"}
        self.add_issue(1, "ready-for-agent", **split_into(90, done=12), **plan)
        self.add_issue(2, "ready-for-agent", **part_of(1, total=90, done=12, **plan))
        self.add_issue(3, "ready-for-human", **part_of(1, total=90, done=12, **plan))
        self.add_issue(4, "ready-for-agent")
        self.refresh()
        page = self.page()
        self.assertEqual(self.rows(page), {"Ready for you (open)": ["acme/app#3"], "Ready for agents (open)": ["acme/app#2", "acme/app#4"]})
        self.assertEqual(self.groups(page), ["Ship &lt;it&gt; acme/app#1 12 of 90 done"] * 2)
        self.assertIn('<li class="family" data-parent="acme/app#1" data-search="ship &lt;it&gt;"><details open>', page)
        self.assertIn('<a class="title" href="/issue/acme/app/1" title="Read it here">Ship &lt;it&gt;</a>', page)
        self.assertIn('<a class="ref" href="https://github.com/acme/app/issues/1" target="_blank" rel="noopener" title="Open acme/app#1 on GitHub">acme/app#1</a>', page)
        self.assertIn("<strong>1</strong> issue needs you.", page)  # The header isn't counted.
        self.assertEqual(re.findall(r'<span class="count">(\d+)</span><span class="name">([^<]+)', page)[3:5], [("1", "Ready for you"), ("2", "Ready for agents")])

    def test_a_parent_keeps_its_row_when_a_comment_waits_there(self) -> None:
        self.add_issue(1, "ready-for-agent", **split_into(2, done=1), **comments(("alice", "Why?")))
        self.add_issue(2, "ready-for-agent", **part_of(1, total=2, done=1))
        self.refresh()
        page = self.page()
        self.assertEqual(self.rows(page), {"Awaiting your reply (open)": ["acme/app#1"], "Ready for agents (open)": ["acme/app#2"]})
        self.assertEqual(self.groups(page), ["Work 1 acme/app#1 1 of 2 done"])
        self.assertIn(">1 of 2 sub-issues done</span>", page)

    def test_a_sub_issue_older_than_the_period_is_not_on_the_page(self) -> None:
        def ago(days: int) -> str:
            return (datetime.now(UTC) - timedelta(days=days)).isoformat()

        self.add_involving_issue(1, "ready-for-human", updated=ago(2), **split_into(1))
        self.add_involving_issue(2, "ready-for-human", updated=ago(20), **part_of(1, repo="other/tool"))
        self.refresh()
        self.assertEqual(self.rows(self.page()), {"Ready for you (open)": ["other/tool#2"]})
        self.assertEqual(self.rows(self.page("/?view=issues&days=7")), {"Waiting on others": ["other/tool#1"]})

    def test_blocked_groups_start_folded(self) -> None:
        self.add_issue(2, "delayed", **part_of(1))
        self.refresh()
        self.assertIn('<li class="family folds" data-parent="acme/app#1" data-search="work 1"><details>', self.page())

    def test_a_parent_elsewhere_is_named_with_its_repository(self) -> None:
        self.add_issue(2, **part_of(7, total=2, repo="acme/plans"))
        self.refresh()
        for address in ("/?view=issues", "/?view=issues&repo=acme%2Fapp"):
            with self.subTest(address):
                page = self.page(address)
                self.assertEqual(self.groups(page), ["Work 7 acme/plans#7 0 of 2 done"])
                self.assertIn('href="https://github.com/acme/plans/issues/7"', page)

    def test_a_parent_in_the_picked_repository_is_named_by_its_number(self) -> None:
        self.add_issue(2, **part_of(1))
        self.refresh()
        self.assertEqual(self.groups(self.page("/?view=issues&repo=acme%2Fapp")), ["Work 1 #1 0 of 1 done"])

    def test_a_parent_waits_on_others_when_no_sub_issue_of_its_is_picked(self) -> None:
        self.add_issue(1, "ready-for-human", **split_into(1))
        self.add_issue(2, "ready-for-human", repo="acme/lib", **part_of(1))
        self.refresh()
        self.assertEqual(self.rows(self.page()), {"Ready for you (open)": ["acme/lib#2"]})
        page = self.page("/?view=issues&repo=acme%2Fapp")
        self.assertEqual(self.rows(page), {"Waiting on others": ["acme/app#1"]})
        self.assertNotIn("need you.</strong>", page)
        self.assertEqual(self.switch(page)[2], "Issues")
        self.assertEqual(self.groups(page), [])


def said(login: str, body: str, id: int = 1, kind: str = "User") -> dict[str, Any]:
    """A comment on #7, as GitHub renders it."""
    return {"author": user(login, kind), "bodyHTML": f"<p>{body}</p>", "createdAt": f"2026-12-20T10:{id:02}:00Z", "url": f"https://github.com/acme/app/issues/7#issuecomment-{id}"}


class OneIssueTests(IssueCase):
    def issue_page(self, address: str = "/issue/acme/app/7") -> str:
        status, body = self.get(address)
        self.assertEqual(status, 200, body)
        return body

    def test_it_shows_the_issue(self) -> None:
        self.add_issue_page(
            7, title="Fix <b>", author=user("alice"), labels={"nodes": [{"name": "bug <i>", "color": "d73a4a"}]}, assignees={"nodes": [{"login": "carol"}]},
            bodyHTML="<h2>Steps</h2>", comments=connection(said("dan", "Same here")),
        )
        page = self.issue_page()
        self.assertIn("<title>Fix &lt;b&gt; · acme/app#7</title>", page)
        self.assertIn("<span>Fix &lt;b&gt;</span></h1>", page)
        self.assertIn('<span class="state state-open">Open</span><span class="ref">acme/app#7</span>', page)
        self.assertIn("@alice", page)
        self.assertIn(">bug &lt;i&gt;</span>", page)
        self.assertIn("@carol", page)
        self.assertIn('<h2>Description</h2><div class="markdown"><h2>Steps</h2></div>', page)
        self.assertIn('<li id="issuecomment-1"><p class="by"><strong>@dan</strong>', page)
        self.assertIn('<div class="markdown"><p>Same here</p></div>', page)
        self.assertIn('<a class="on-github" href="https://github.com/acme/app/issues/7" target="_blank" rel="noopener">On GitHub ↗</a>', page)

    def test_an_empty_one_says_so(self) -> None:
        self.add_issue_page(7, bodyHTML="", author=None)
        page = self.issue_page()
        for text in ("@ghost", "No description.", "Nobody said anything yet.", "No labels.", "Nobody is assigned."):
            self.assertIn(text, page)
        for heading in ("Parent", "Sub-issues", "Blocked by", "Pull requests"):
            self.assertNotIn(f"<h2>{heading}</h2>", page)

    def test_only_its_own_scripts_run_as_on_a_review(self) -> None:
        self.add_issue_page(7)
        status, body, headers = self.fetch("GET", "/issue/acme/app/7")
        policy = headers["Content-Security-Policy"]
        self.assertIn(f"script-src http://localhost:{self.port}/assets/;", policy)
        self.assertIn("default-src 'none'", policy)
        self.assertEqual(policy, self.fetch("GET", "/review/acme/app/7")[2]["Content-Security-Policy"])
        self.assertNotIn(b"<script>", body)
        for script in re.findall(rb'src="(/assets/[^"]+)"', body):
            self.assertEqual(self.fetch("GET", script.decode())[0], 200)

    def test_it_links_what_it_names_and_says_which_are_closed(self) -> None:
        self.add_issue_page(
            7, parent=linked(1), subIssues=connection(linked(8), linked(9, "CLOSED")), blockedBy=connection(linked(12, repo="acme/lib")),
            closedByPullRequestsReferences=connection(linked(34, kind="pull"), linked(35, "MERGED", kind="pull"), linked(36, "CLOSED", repo="acme/lib", kind="pull")),
        )
        page = self.issue_page()
        self.assertEqual(self.links(page), {
            "Parent": [("Open issue", "/issue/acme/app/1", "#1 Work 1")],
            "Sub-issues": [("Open issue", "/issue/acme/app/8", "#8 Work 8"), ("Closed issue", "/issue/acme/app/9", "#9 Work 9")],
            "Blocked by": [("Open issue", "/issue/acme/lib/12", "acme/lib#12 Work 12")],
            "Pull requests": [("Open pull request", "/review/acme/app/34", "#34 Work 34"), ("Merged pull request", "/review/acme/app/35", "#35 Work 35"), ("Closed pull request", "/review/acme/lib/36", "acme/lib#36 Work 36")],
        })
        self.assertNotIn("more on GitHub", page)

    def test_it_says_when_github_has_more_than_were_read(self) -> None:
        self.add_issue_page(
            7, comments=connection(said("dan", "Last"), total=38), subIssues=connection(linked(8), total=5), closedByPullRequestsReferences=connection(total=2),
        )
        page = self.issue_page()
        github = 'href="https://github.com/acme/app/issues/7" target="_blank" rel="noopener">'
        self.assertIn(f"37 older comments aren’t shown: <a {github}see them all on GitHub ↗</a>", page)
        self.assertIn(f"<a {github}4 more on GitHub ↗</a>", page)
        self.assertIn(f"<a {github}2 more on GitHub ↗</a>", page)

    def test_one_that_only_heads_a_group_is_still_on_your_list(self) -> None:
        self.add_issue(7, **split_into(1))
        self.add_issue(8, **part_of(7))
        self.add_issue_page(7)
        self.refresh()
        self.assertNotIn('data-ref="acme/app#7"', self.get("/?view=issues")[1])
        self.assertNotIn("on your list", self.issue_page())

    def test_bots_comments_are_marked_and_can_be_hidden(self) -> None:
        self.add_issue_page(7, comments=connection(said("dan", "Hi"), said("ci", "Built", 2, kind="Bot")))
        page = self.issue_page()
        self.assertIn('<span class="when-hidden">Show</span> 1 from a bot</button>', page)
        self.assertIn('<li id="issuecomment-2" class="by-bot">', page)
        self.assertIn('<span class="tag">Bot</span>', page)

    def test_a_closed_one_and_one_that_is_not_on_the_list(self) -> None:
        self.add_issue(1)
        self.add_issue_page(1)
        self.add_issue_page(7, state="CLOSED")
        self.assertNotIn("on your list", self.issue_page())  # Nothing to tell it by yet.
        self.refresh()
        self.assertNotIn("on your list", self.issue_page("/issue/acme/app/1"))
        page = self.issue_page()
        self.assertIn('<span class="state state-closed">Closed</span>', page)
        self.assertIn("This issue isn’t on your list.", page)

    def test_each_visit_reads_it_again(self) -> None:
        self.add_issue_page(7, title="Before")
        self.issue_page()
        self.add_issue_page(7, title="After")
        self.assertIn("After", self.issue_page())

    def test_the_address_of_a_pull_request_goes_to_its_review(self) -> None:
        self.github.issue_pages[("acme/app", 7)] = {"__typename": "PullRequest", "number": 7, "repository": {"nameWithOwner": "acme/app"}}
        status, _, headers = self.fetch("GET", "/issue/acme/app/7")
        self.assertEqual((status, headers["Location"]), (302, "/review/acme/app/7"))

    def test_one_that_cannot_be_read_says_why(self) -> None:
        for status, reason, down in (
            (404, "Could not resolve to an issue or pull request with the number of 7.", None),
            (502, "gh: Bad Gateway &lt;x&gt; (HTTP 502)", "gh: Bad Gateway <x> (HTTP 502)"),
        ):
            with self.subTest(status):
                self.github.down = down
                found, page = self.get("/issue/acme/app/7")
                self.assertEqual(found, status)
                self.assertIn("The issue can’t be shown.", page)
                self.assertIn(reason, page)
                self.assertIn('<a href="/issue/acme/app/7">Try again</a>', page)
                self.assertIn('href="https://github.com/acme/app/issues/7" target="_blank" rel="noopener">Read it on GitHub ↗</a>', page)
                self.assertIn('href="/?view=issues"', page)

    def test_another_site_cannot_make_it_ask_github_by_embedding_it(self) -> None:
        self.add_issue_page(7)
        embedded = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Dest": "image"}
        self.assertEqual(self.get("/issue/acme/app/7", embedded)[0], 403)
        self.assertEqual(self.get("/issue/acme/app/7", embedded | {"Sec-Fetch-Dest": "document"})[0], 200)

    def links(self, page: str) -> dict[str, list[tuple[str, str, str]]]:
        """Under each heading of what the issue names: the state, address and name of each link."""
        found: dict[str, list[tuple[str, str, str]]] = {}
        for heading, items in re.findall(r'<h2>([^<]+)</h2><ul class="links">(.*?)</ul>', page):
            found[heading] = [
                (state, address, re.sub("<[^>]+>", "", name))
                for state, address, name in re.findall(r'aria-label="([^"]+)".*?<a href="([^"]+)">(.*?)</a></li>', items)
            ]
        return found


class IssueActionTests(IssueCase):
    def prompt(self, name: str, text: str) -> None:
        (self.tmp / "prompts" / f"{name}.md").write_text(text)

    def menu(self, address: str) -> list[str]:
        """The actions that the page's Run menu has."""
        status, page = self.get(address)
        self.assertEqual(status, 200, page)
        return re.findall(r'data-action="([^"]+)"', page)

    def test_each_view_has_the_actions_for_what_it_lists(self) -> None:
        self.prompt("fix", "---\nfor: issue\n---\nFix {{url}}")
        self.prompt("babysit", '---\nfor: "pull request"\n---\nBabysit {{url}}')
        self.add_issue(1)
        self.add_issue_page(1)
        self.refresh()
        self.assertEqual(self.menu("/?view=issues"), ["fix"])
        self.assertEqual(self.menu("/issue/acme/app/1"), ["fix"])
        for address in ("/", "/?view=reviews"):
            self.assertEqual(self.menu(address), ["babysit", "review-pr"])  # One without `for:` is for pull requests.

    def test_a_file_for_something_else_is_left_out_and_says_why(self) -> None:
        self.prompt("typo", "---\nfor: issues\n---\nFix it")
        self.prompt("empty", "---\nfor:\n---\nFix it")
        self.add_issue(1)
        self.add_issue_page(1)
        self.refresh()
        for address in ("/", "/?view=issues", "/issue/acme/app/1"):
            with self.subTest(address):
                page = self.get(address)[1]
                for name, said in (("typo", "issues"), ("empty", "")):
                    self.assertIn(f"{self.tmp / 'prompts' / name}.md can’t be read. Its “for:” line says “{said}”: write “for: issue” or “for: pull request”.", page)
                    self.assertNotIn(f'data-action="{name}"', page)

    def test_a_new_action_from_an_issue_is_for_issues(self) -> None:
        self.refresh()
        with mock.patch("ghtracker.server.open_in_editor"):
            status, answer = self.post("/new-action", {"name": "Fix it", "for": "issue"})
        self.assertEqual((status, answer["id"]), (200, "fix-it"))
        self.assertEqual((self.tmp / "prompts" / "fix-it.md").read_text(), """---
name: Fix it
description:
for: issue
# Write the prompt under this header, which agents don't get. These are filled in:
# {{url}} {{repo}} {{number}} {{title}} {{lane}} {{workdir}}
---

The issue is {{url}}, and you are in {{workdir}}.
""")
        self.assertEqual(self.menu("/?view=issues"), ["fix-it"])
        self.assertEqual(self.menu("/"), ["review-pr"])

    def test_a_new_action_from_a_pull_request_is_for_pull_requests(self) -> None:
        self.refresh()
        with mock.patch("ghtracker.server.open_in_editor"):
            self.assertEqual(self.post("/new-action", {"name": "Fix it", "for": "pull request"})[0], 200)
        self.assertNotIn("for:", (self.tmp / "prompts" / "fix-it.md").read_text())
        self.assertEqual(self.menu("/"), ["fix-it", "review-pr"])
        self.assertEqual(self.post("/new-action", {"name": "Other", "for": "nothing"})[0], 400)


class SnoozeIssueTests(IssueCase):
    def issues_page(self, query: str = "") -> str:
        status, page = self.get(f"/?view=issues{query}")
        self.assertEqual(status, 200, page)
        return page

    def section_of(self, number: int, repo: str = "acme/app", page: str | None = None) -> str:
        """The title of the section the issue's row is in."""
        lanes = (page or self.issues_page()).split('<details class="lane"')[1:]
        (title,) = [re.findall("<h2>(.*?)</h2>", lane)[0] for lane in lanes if f'data-url="https://github.com/{repo}/issues/{number}"' in lane]
        return str(title)

    def press_on_issue(self, name: str, number: int = 1, page: str | None = None, repo: str = "acme/app") -> tuple[int, dict[str, Any]]:
        """What a button of the issue's row sends, on that page or on the list as it is now."""
        url = f"https://github.com/{repo}/issues/{number}"
        shown = shown_by(name, url, page or self.issues_page()) if name == "snooze" else None
        return self.post(f"/{name}", {"url": url} | ({"shown": shown} if shown else {}))

    def snooze(self, number: int = 1) -> None:
        self.assertEqual(self.press_on_issue("snooze", number), (200, {}))
        self.assertEqual(self.section_of(number), "Snoozed")

    def now(self, node: dict[str, Any], **changes: Any) -> str:
        """The section of the issue once GitHub says that of it, and it was fetched."""
        node |= changes
        self.store.refresh()
        self.assertIsNone(self.store.last_error)
        return self.section_of(node["number"])

    def test_snoozing_sets_an_issue_aside_until_unsnoozed(self) -> None:
        self.add_issue(1)
        self.add_issue(2, "needs-info")
        self.refresh()
        page = self.issues_page()
        self.assertEqual(page.count('class="action snooze"'), 1)  # One that waits on others has nothing to set aside.
        self.assertIn("<strong>1</strong> issue needs you", page)
        self.snooze(1)
        page = self.issues_page()
        self.assertIn("Nothing needs you right now", page)
        self.assertIn('<a class="view" href="?view=issues" aria-current="page">Issues</a>', page)
        self.assertIn('<details class="lane" data-lane="issue-snoozed" id="lane-issue-snoozed">', page)  # Folded.
        self.assertIn('class="action wake"', page)
        self.assertNotIn('class="action snooze"', page)
        self.assertEqual(self.press_on_issue("wake"), (200, {}))
        self.assertEqual(self.section_of(1), "To triage")

    def test_it_comes_back_for_a_new_comment_and_stays_back(self) -> None:
        said = comments(("alice", "Why?"), ("alice", "And?"))["comments"]["nodes"]
        befores: tuple[list[dict[str, Any]], ...] = ([], said[:1])  # Nothing waited, or something did already.
        for before in befores:
            with self.subTest(before=len(before)):
                node = self.add_issue(len(before) + 1, "ready-for-human", comments={"nodes": before})
                self.refresh()
                self.snooze(node["number"])
                self.assertEqual(self.now(node, comments={"nodes": said}), "Awaiting your reply")
                self.assertEqual(self.now(node, comments={"nodes": before}), "Awaiting your reply" if before else "Ready for you")

    def test_old_comments_bots_and_what_you_did_leave_it_snoozed(self) -> None:
        said = comments(("alice", "Why?"), ("alice", "And?"), (ME, "Because."), ("ci[bot]", "Done."))["comments"]["nodes"]
        why, and_, answer, bot = said
        node = self.add_issue(1, "ready-for-human", comments={"nodes": [why, and_]})
        self.refresh()
        self.snooze()
        for what, there in (
            ("nothing new", [why, and_]),
            ("a bot's", [why, and_, bot]),
            ("yours", [why, and_, answer]),
            ("the last one deleted", [why]),
            ("the first one deleted", [and_]),
        ):
            with self.subTest(what):
                self.assertEqual(self.now(node, comments={"nodes": there}), "Snoozed")

    def test_a_comment_that_comes_into_view_when_a_bot_s_is_deleted_was_there(self) -> None:
        said = comments(("alice", "Why?"), *(("ci[bot]", "Done."),) * 5)["comments"]["nodes"]  # Only the last 5 are read.
        node = self.add_issue(1, "ready-for-human", comments={"nodes": said})
        self.refresh()
        self.snooze()
        self.assertEqual(self.now(node, comments={"nodes": said[:-1]}), "Snoozed")

    def test_it_comes_back_with_a_reason_to_be_in_another_section(self) -> None:
        node = self.add_issue(1, "ready-for-human")
        self.refresh()
        self.snooze()

        def labelled(name: str) -> dict[str, Any]:
            return {"nodes": [{"name": name, "color": "0e8a16"}]}

        self.assertEqual(self.now(node, labels=labelled("needs-info")), "Waiting on others")  # One that doesn't need you.
        self.assertEqual(self.now(node, labels=labelled("ready-for-human")), "Snoozed")
        self.assertEqual(self.now(node, labels=labelled("needs-triage")), "To triage")
        self.assertEqual(self.now(node, labels=labelled("ready-for-human")), "Ready for you")  # Once back, it stays.

    def test_a_comment_you_answered_does_not_bring_it_back(self) -> None:
        said = comments(("alice", "Why?"), (ME, "Because."))["comments"]["nodes"]
        node = self.add_issue(1, "ready-for-human", comments={"nodes": said[:1]})
        self.refresh()
        self.assertEqual(self.section_of(1), "Awaiting your reply")
        self.snooze()
        self.assertEqual(self.now(node, comments={"nodes": said}), "Snoozed")

    def test_a_comment_that_was_there_and_waits_only_now_brings_it_back(self) -> None:
        node = self.add_involving_issue(1, "ready-for-human", **comments(("alice", "Why?")))
        self.refresh()
        self.assertEqual(self.press_on_issue("snooze", 1, repo="other/tool"), (200, {}))
        node |= assigned(ME)
        self.store.refresh()
        self.assertEqual(self.section_of(1, "other/tool"), "Awaiting your reply")

    def test_it_comes_back_when_its_last_open_blocker_closes(self) -> None:
        both = blocked_by(linked(12), linked(13))
        one = blocked_by(linked(12, "CLOSED"), linked(13))
        none = blocked_by(linked(12, "CLOSED"), linked(13, "CLOSED"))
        for number, at_first in ((1, both), (2, blocked_by())):  # Blocked when you snooze it, or only later.
            with self.subTest(number=number):
                node = self.add_issue(number, "ready-for-human", **at_first)
                self.refresh()
                self.snooze(number)
                self.assertEqual(self.now(node, **both), "Snoozed")
                self.assertEqual(self.now(node, **one), "Snoozed")
                self.assertEqual(self.now(node, **none), "Ready for you")

    def test_a_description_that_starts_to_mention_you_brings_it_back(self) -> None:
        node = self.add_involving_issue(1, "ready-for-human")
        self.refresh()
        self.assertEqual(self.press_on_issue("snooze", 1, repo="other/tool"), (200, {}))
        node["bodyText"] = f"@{ME} what do you think?"
        self.store.refresh()
        self.assertEqual(self.section_of(1, "other/tool"), "Awaiting your reply")

    def test_what_came_since_the_page_was_loaded_is_new(self) -> None:
        node = self.add_issue(1, "ready-for-human")
        self.refresh()
        page = self.issues_page()
        node |= comments(("alice", "Wait."))
        self.store.refresh()
        self.assertEqual(self.press_on_issue("snooze", page=page), (200, {}))
        self.assertEqual(self.section_of(1), "Awaiting your reply")

    def test_snoozes_are_kept_until_their_issue_is_not_open_anymore(self) -> None:
        self.add_issue(1)
        self.add_issue(2)
        self.add_issue(3)
        self.refresh()
        self.snooze(1)
        self.serve()  # A restart.
        self.assertEqual(self.section_of(1), "Snoozed")
        closed = self.github.issues["acme/app"].pop(0)
        self.store.refresh()
        self.snooze(2)
        self.github.issues["acme/app"].append(closed)  # Opened again.
        self.store.refresh()
        self.assertEqual(self.section_of(1), "To triage")
        self.assertEqual(self.section_of(2), "Snoozed")

    def test_none_is_forgotten_without_the_data_of_both_downloads(self) -> None:
        self.add_issue(1)
        self.add_involving_issue(2, "ready-for-human")
        self.refresh()
        self.assertEqual(self.press_on_issue("snooze", 2, repo="other/tool"), (200, {}))
        self.github.failing_issue_search = "gh: Bad Gateway (HTTP 502)"  # A page would fetch it again.
        cached = self.build / ISSUES_ELSEWHERE.file
        data = cached.read_bytes()
        cached.unlink()
        self.snooze(1)
        cached.write_bytes(data)
        self.assertEqual(self.section_of(2, "other/tool"), "Snoozed")

    def test_only_what_the_page_shows_can_be_snoozed(self) -> None:
        self.add_issue(1)
        self.refresh()
        url = "https://github.com/acme/app/issues/1"
        for path in ("/snooze", "/wake"):
            with self.subTest(path):
                self.assertEqual(self.post(path, {"url": "https://github.com/acme/app/issues/404"}), (404, {"error": "Unknown pull request: reload the page."}))
        for shown in (None, "nonsense", "{}", '{"sections": ["ready"], "names": [], "last": {}, "blocked": false}', '{"sections": [], "names": [], "last": {}, "blocked": "no"}'):
            with self.subTest(shown=shown):
                self.assertEqual(self.post("/snooze", {"url": url} | ({"shown": shown} if shown else {})), (400, {"error": "Stale page: reload it and try again."}))
        self.assertEqual(self.section_of(1), "To triage")

    def test_a_snoozed_parent_has_a_row_only_when_it_would_have_one(self) -> None:
        said = comments(("alice", "Why?"), (ME, "Because."))["comments"]["nodes"]
        parent = self.add_issue(1, comments={"nodes": said[:1]}, **split_into(1))
        self.add_issue(2, "ready-for-agent", **part_of(1))
        self.refresh()
        self.snooze(1)
        parent["comments"] = {"nodes": said}
        self.store.refresh()
        self.assertNotIn('data-url="https://github.com/acme/app/issues/1"', self.issues_page())
