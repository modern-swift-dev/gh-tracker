"""Fetching your issues, and the Issues view, over HTTP, on the server review_case.py runs."""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from html import unescape
from typing import Any
from unittest import mock

from ghtracker.github.issues import ISSUES_ELSEWHERE, YOUR_ISSUES, parse_repositories
from ghtracker.github.store import Download
from ghtracker.issues import parse_issue

from .review_case import ME, SAML, ReviewCase, user
from .test_conversation import UNANSWERED as NOT_FOUND
from .test_drafts import BEING_SENT, OTHER_TAB
from .test_server import fetched_at, shown_by
from .test_triage import STATUSES, TODAY, assigned, blocked_by, check_run, closed_by, comments, connection, linked, part_of, planning_status, rollup, split_into
from .test_writes import UNANSWERED


class IssueCase(ReviewCase):
    def cached(self, download: Download = YOUR_ISSUES) -> list[tuple[str, int]]:
        """The issues saved, by repository and number."""
        saved = self.store.saved(download)
        assert saved is not None
        return sorted((node["repository"]["nameWithOwner"], node["number"]) for node in saved.nodes())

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


    def administered(self) -> list[str]:
        saved = self.store.saved(YOUR_ISSUES)
        assert saved is not None
        return sorted(parse_repositories(saved.content))

    def test_the_repositories_you_administer_are_saved_with_or_without_open_issues(self) -> None:
        self.add_issue(1)
        self.github.repositories |= {"acme/empty": "ADMIN", "acme/theirs": "WRITE"}
        self.refresh()
        self.assertEqual(self.administered(), ["acme/app", "acme/empty"])

    def test_one_left_out_of_the_list_stays_among_them(self) -> None:
        self.github.repositories |= {"acme/app": "ADMIN", "acme/empty": "ADMIN"}
        self.refresh()
        self.github.unlisted_repositories = {"acme/empty"}
        self.store.refresh()
        self.assertEqual(self.administered(), ["acme/app", "acme/empty"])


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
        self.assertEqual({issue.number: issue.you_commented for issue in map(parse_issue, saved.nodes())}, {1: True, 2: False})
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

    def test_it_is_the_last_view_and_counts_what_needs_you_in_all_of_them(self) -> None:
        self.add_issue(1)
        self.add_issue(2, "ready-for-human")
        self.add_issue(3, "ready-for-agent")
        self.add_issue(4, "needs-info")
        self.add_issue(5, "delayed")
        self.refresh()
        for address in ("/", "/?view=mine", "/?view=reviews", "/?view=issues"):
            with self.subTest(address):
                self.assertEqual(self.switch(self.page(address)), ["Needs you 2", "My PRs", "My Reviews", "Issues 2"])
        page = self.page()
        self.assertIn('<h1 class="visually-hidden">Issues</h1>', page)
        self.assertIn("<title>(2) Issues · gh-tracker</title>", page)
        self.assertIn("<strong>2</strong> issues need you.", page)
        self.assertEqual(self.rows(page), {
            "To triage (open)": ["acme/app#1"], "Ready for you (open)": ["acme/app#2"], "Ready for agents (open)": ["acme/app#3"], "Blocked": ["acme/app#5"], "Waiting on others": ["acme/app#4"],
        })

    def test_every_page_has_the_icon(self) -> None:
        self.add_issue(1)
        self.add_issue_page(1)
        self.add_pull(2, self.origin.head, "author:@me", author=user(ME))
        self.refresh()
        status, body, headers = self.fetch("GET", "/assets/icon.svg")
        self.assertEqual((status, headers["Content-Type"]), (200, "image/svg+xml; charset=utf-8"))
        self.assertIn(b"<svg", body)
        for address in ("/", "/?view=mine", "/?view=reviews", "/?view=issues", "/review/acme/app/2", "/issue/acme/app/1", "/new-issue", "/settings"):
            with self.subTest(address):
                status, body, headers = self.fetch("GET", address)
                self.assertEqual(status, 200)
                self.assertIn(b'<link rel="icon" href="/assets/icon.svg" type="image/svg+xml">', body)
                policy = headers["Content-Security-Policy"]  # Where it limits images, it allows this one.
                self.assertTrue("default-src" not in policy or "img-src 'self' " in policy, policy)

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
        self.assertIn('<a class="ref" href="/issue/acme/app/7" title="Read it here">acme/app#7</a><a class="out" href="https://github.com/acme/app/issues/7" target="_blank" rel="noopener" title="Open acme/app#7 on GitHub"', row)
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
        self.assertEqual(self.switch(page)[3], "Issues 1")
        self.assertIn(">#2</a>", page)
        self.assertEqual(self.switch(self.page("/?repo=acme%2Fapp"))[3], "Issues 1")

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
        with fetched_at(1_000_000):
            self.store.refresh()
        self.github.unreadable = "repositories.graphql"
        self.store.refresh()
        self.assertIn('datetime="1970-01-12T13:46:40+00:00" data-generated', self.page())
        self.assertNotIn("1970", self.page("/?view=mine"))

    def test_until_the_first_fetch_of_issues_it_says_that_it_fetches_them(self) -> None:
        self.add_issue(1)
        may_answer = threading.Event()
        self.addCleanup(may_answer.set)
        self.github.on_issues_read = lambda: may_answer.wait(30)
        page = self.page()  # The very first fetch: the page doesn't wait for the issues.
        self.assertIn("Fetching your issues…", page)
        self.assertEqual(self.switch(page), ["Needs you", "My PRs", "My Reviews", "Issues"])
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
        self.assertEqual(self.switch(page), ["Needs you", "My PRs", "My Reviews", "Issues"])

    def test_without_any_issue_it_says_so(self) -> None:
        self.refresh()
        page = self.page()
        self.assertIn("You have no open issues in the repositories you follow. Elsewhere, none that involves you was updated in the last 30 days.", page)
        self.assertEqual(self.switch(page)[3], "Issues")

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
        self.assertEqual(self.switch(page)[3], "Issues 3")

    def test_the_period_narrows_only_the_issues_elsewhere(self) -> None:
        def ago(days: int) -> str:
            return (TODAY - timedelta(days=days)).isoformat()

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
        with fetched_at(1_000_000):
            self.store.refresh()
        self.github.failing_issue_search = "gh: Bad Gateway (HTTP 502)"
        self.store.refresh()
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
        """Each group's header, as it reads, without the way to GitHub."""
        heads = re.findall(r'<summary class="family-head">(.*?)</summary>', page, re.DOTALL)
        return [" ".join(part.strip() for part in re.split(r"<[^>]+>", head) if part.strip() not in ("", "↗")) for head in heads]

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
        self.assertIn('<a class="ref" href="/issue/acme/app/1" title="Read it here">acme/app#1</a><a class="out" href="https://github.com/acme/app/issues/1" target="_blank" rel="noopener" title="Open acme/app#1 on GitHub"', page)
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
            return (TODAY - timedelta(days=days)).isoformat()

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
        self.assertEqual(self.switch(page)[3], "Issues")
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

    def linked_pull(self, repo: str) -> str:
        """Where a link to its #7 goes, which is the same for the address of an issue that turns out to be one."""
        self.github.issue_pages[(repo, 7)] = {"__typename": "PullRequest", "number": 7, "repository": {"nameWithOwner": repo}}
        found = {self.fetch("GET", f"/{kind}/{repo}/7")[2]["Location"] for kind in ("pull", "issue")}
        self.assertEqual(len(found), 1)
        return str(found.pop())

    def test_a_pull_request_opens_on_github_when_its_code_is_none_of_yours(self) -> None:
        self.assertEqual(self.linked_pull("acme/app"), "/review/acme/app/7")  # You have a clone.
        for repo in ("other/tool", "other/listed"):
            self.assertEqual(self.linked_pull(repo), f"https://github.com/{repo}/pull/7")
        self.add_involving_issue(1, repo="other/tool")
        self.add_pull(2, self.origin.head, repository={"nameWithOwner": "other/listed", "defaultBranchRef": {"name": "main"}})
        self.refresh()
        for repo in ("other/tool", "Other/Tool", "other/listed"):
            self.assertEqual(self.linked_pull(repo), f"/review/{repo}/7")
        self.assertEqual(self.linked_pull("other/library"), "https://github.com/other/library/pull/7")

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
        for address in ("/?view=mine", "/?view=reviews"):
            self.assertEqual(self.menu(address), ["babysit", "review-pr"])  # One without `for:` is for pull requests.
        self.assertEqual(self.menu("/"), ["babysit", "fix", "review-pr"])  # It has both: the menu offers those for the row.

    def test_a_file_for_something_else_is_left_out_and_says_why(self) -> None:
        self.prompt("typo", "---\nfor: issues\n---\nFix it")
        self.prompt("empty", "---\nfor:\n---\nFix it")
        self.add_issue(1)
        self.add_issue_page(1)
        self.refresh()
        for address in ("/", "/?view=mine", "/?view=issues", "/issue/acme/app/1"):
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
        self.assertEqual(self.menu("/?view=mine"), ["review-pr"])

    def test_a_new_action_from_a_pull_request_is_for_pull_requests(self) -> None:
        self.refresh()
        with mock.patch("ghtracker.server.open_in_editor"):
            self.assertEqual(self.post("/new-action", {"name": "Fix it", "for": "pull request"})[0], 200)
        self.assertNotIn("for:", (self.tmp / "prompts" / "fix-it.md").read_text())
        self.assertEqual(self.menu("/?view=mine"), ["fix-it", "review-pr"])
        self.assertEqual(self.post("/new-action", {"name": "Other", "for": "nothing"})[0], 400)


class SnoozeCase(IssueCase):
    def issues_page(self, query: str = "") -> str:
        status, page = self.get(f"/?view=issues{query}")
        self.assertEqual(status, 200, page)
        return page

    def section_of(self, number: int, repo: str = "acme/app", page: str | None = None) -> str:
        """The title of the section the issue's row is in."""
        lanes = (page or self.issues_page()).split('<details class="lane"')[1:]
        (title,) = [re.findall("<h2>(.*?)</h2>", lane)[0] for lane in lanes if f'data-url="https://github.com/{repo}/issues/{number}"' in lane]
        return str(title)

    def press_on_issue(self, name: str, number: int = 1, page: str | None = None, repo: str = "acme/app", **more: str) -> tuple[int, dict[str, Any]]:
        """As ReviewCase.press, of an issue."""
        url = f"https://github.com/{repo}/issues/{number}"
        shown = shown_by(name, url, page or self.issues_page()) if name == "snooze" else None
        return self.post(f"/{name}", {"url": url} | ({"shown": shown, "until": "something-new"} | more if shown else {}))

    def snooze(self, number: int = 1) -> None:
        self.assertEqual(self.press_on_issue("snooze", number), (200, {}))
        self.assertEqual(self.section_of(number), "Snoozed")

    def now(self, node: dict[str, Any], **changes: Any) -> str:
        """The section of the issue once GitHub says that of it, and it was fetched."""
        node |= changes
        self.store.refresh()
        self.assertIsNone(self.store.last_error)
        return self.section_of(node["number"])


class SnoozeIssueTests(SnoozeCase):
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
        self.github.failing_issue_search = "gh: Bad Gateway (HTTP 502)"
        self.change_queries()
        self.store.refresh()
        self.assertIsNone(self.store.saved(ISSUES_ELSEWHERE))
        self.snooze(1)
        self.github.failing_issue_search = None
        self.store.refresh()
        self.assertEqual(self.section_of(2, "other/tool"), "Snoozed")

    def test_only_what_the_page_shows_can_be_snoozed(self) -> None:
        self.add_issue(1)
        self.refresh()
        url = "https://github.com/acme/app/issues/1"
        for path in ("/snooze", "/wake"):
            with self.subTest(path):
                self.assertEqual(self.post(path, {"url": "https://github.com/acme/app/issues/404"}), (404, {"error": "Unknown issue: reload the page."}))
                self.assertEqual(self.post(path, {"url": "https://github.com/acme/app/pull/404"}), (404, {"error": "Unknown pull request: reload the page."}))
        for shown in (None, "nonsense", "{}", '{"sections": ["ready"], "names": [], "last": {}, "blocked": false}', '{"sections": [], "names": [], "last": {}, "blocked": "no"}'):
            with self.subTest(shown=shown):
                self.assertEqual(self.post("/snooze", {"url": url, "until": "something-new"} | ({"shown": shown} if shown else {})), (400, {"error": "Stale page: reload it and try again."}))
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


UNREAD_ISSUE = "GitHub didn’t answer, and the issue couldn’t be read again. Look there before you try again."
SENT_NOT_CLOSED = "Your comment was sent, but the issue isn’t closed: GitHub refused it: Forbidden"
SENT_NOT_ANSWERED = "Your comment was sent. GitHub didn’t answer about closing the issue. What you see now is what it has: try again if that isn’t what you asked for."


class AnswerCase(IssueCase):
    """One of your issues, on the list and with a page: acme/app#7, which you have to do."""

    def setUp(self) -> None:
        super().setUp()
        self.add_issue(7, "ready-for-human", title="Fix it")
        self.add_issue_page(7, title="Fix it")
        self.refresh()

    def act(self, part: str, number: int = 7, repo: str = "acme/app", **request: Any) -> tuple[int, dict[str, Any]]:
        return self.post(f"/issue/{repo}/{number}/{part}", request)

    def save(self, body: str, was: str = "", number: int = 7, repo: str = "acme/app") -> tuple[int, dict[str, Any]]:
        return self.act("text", number, repo, body=body, was=[was], title="Fix it")

    def comment(self, body: str, was: str = "") -> tuple[int, dict[str, Any]]:
        return self.act("comment", body=body, was=[was], title="Fix it")

    def close(self, reason: str = "completed", body: str = "", was: str = "") -> tuple[int, dict[str, Any]]:
        return self.act("close", reason=reason, body=body, was=[was], title="Fix it")

    def area(self, number: int = 7, repo: str = "acme/app") -> str:
        """What the page of the issue has in the text area under the conversation."""
        page = self.get(f"/issue/{repo}/{number}")[1].split('<form id="answer"')[1]
        return unescape(page.split("<textarea", 1)[1].split(">\n", 1)[1].split("</textarea>")[0])

    def sections(self) -> dict[str, list[str]]:
        page = self.get("/?view=issues")[1]
        return {
            part.split("<h2>")[1].split("</h2>")[0]: re.findall(r'<li class="issue"[^>]*data-ref="([^"]+)"', part)
            for part in page.split('<details class="lane"')[1:]
        }


class WrittenTests(AnswerCase):
    """What you wrote on an issue and haven't sent."""

    def test_it_is_saved_and_shown_on_its_page_after_a_restart(self) -> None:
        self.assertEqual(self.save("\nWhy <b>?\nAnd & how"), (200, {}))
        self.serve()
        self.assertEqual(self.area(), "\nWhy <b>?\nAnd & how")

    def test_one_changed_in_another_tab_stays(self) -> None:
        self.save("One")
        self.assertEqual(self.save("Two"), (409, {"error": OTHER_TAB}))
        self.assertEqual(self.area(), "One")

    def test_an_empty_one_is_deleted(self) -> None:
        self.save("One")
        self.save("", was="One")
        self.assertNotIn("unsent", self.get("/?view=issues")[1])

    def test_a_damaged_one_is_said_and_left_as_it_is(self) -> None:
        self.save("One")
        self.damage("drafts")
        page = self.get("/issue/acme/app/7")[1]
        self.assertIn("What you wrote and haven’t sent can’t be read, and nothing you write here is saved.", page)
        status, answer = self.comment("Two")
        self.assertEqual((status, self.github.sent), (409, []))
        self.assertIn(f"Your draft on acme/app#7, in {self.database.path}, can’t be read", answer["error"])
        self.repair("drafts")
        self.assertEqual(self.area(), "One")

    def test_the_row_says_that_one_is_not_sent(self) -> None:
        self.save("One")
        row = self.get("/?view=issues")[1].split('<li class="issue"')[1].split("</li>")[0]
        self.assertIn('href="/issue/acme/app/7" title="Only you see what you wrote until you send it">', row)
        self.assertIn("1 unsent comment</a>", row)

    def test_the_title_over_its_sub_issues_says_so_when_it_has_no_row(self) -> None:
        self.github.issues["acme/app"][0] |= split_into(1)
        self.add_issue(8, "ready-for-agent", **part_of(7))
        self.refresh()
        self.save("One")
        header = self.get("/?view=issues")[1].split('<summary class="family-head">')[1].split("</summary>")[0]
        self.assertIn('href="/issue/acme/app/7" title="Only you see what you wrote until you send it">', header)

    def test_one_on_an_issue_that_left_the_list_is_named_at_the_bottom(self) -> None:
        self.save("One")
        self.github.issues["acme/app"].clear()
        self.refresh()
        page = self.get("/?view=issues")[1]
        left = page.split('<section class="left-with-drafts">')[1].split("</section>")[0]
        self.assertIn("Unsent, on issues that left this page", left)
        self.assertIn('<a class="title" href="/issue/acme/app/7">Fix it</a> <span class="ref">acme/app#7</span>', left)
        self.assertIn("1 unsent comment</a>", left)

    def test_each_view_shows_only_its_own(self) -> None:
        self.add_pull(3, self.origin.head)
        self.refresh()
        self.save("On the issue", number=9)  # Not on the list.
        self.post("/review/acme/app/8/text", {"about": "comment", "body": "On a pull request", "was": [""]})
        for address, shown, hidden in (("/?view=mine", "/review/acme/app/8", "/issue/acme/app/9"), ("/?view=reviews", "/review/acme/app/8", "/issue/acme/app/9"), ("/?view=issues", "/issue/acme/app/9", "/review/acme/app/8")):
            with self.subTest(address):
                page = self.get(address)[1]
                self.assertIn(f'href="{shown}"', page)
                self.assertNotIn(f'href="{hidden}"', page)

    def now_at(self, repo: str, number: int) -> None:
        """GitHub has acme/app#7 under that name, and says so at the old address too."""
        page = self.github.issue_pages[("acme/app", 7)]
        page |= {"number": number, "url": f"https://github.com/{repo}/issues/{number}", "repository": page["repository"] | {"nameWithOwner": repo}}
        self.github.issue_pages[(repo, number)] = page

    def redirect(self, address: str) -> tuple[int, str | None]:
        status, _, headers = self.fetch("GET", address)
        return status, headers.get("Location")

    def test_it_goes_with_an_issue_that_is_now_elsewhere(self) -> None:
        self.save("One")
        self.now_at("acme/new", 12)
        self.assertEqual(self.redirect("/issue/acme/app/7"), (302, "/issue/acme/new/12"))
        self.assertEqual(self.area(12, "acme/new"), "One")
        self.assertNotIn("acme/app#7", self.get("/?view=issues")[1].split('<section class="left-with-drafts">')[1].split("</section>")[0])

    def test_both_stay_when_there_is_something_written_at_the_new_address(self) -> None:
        self.save("One")
        self.save("Two", number=12, repo="acme/new")
        self.now_at("acme/new", 12)
        self.assertEqual(self.redirect("/issue/acme/app/7"), (302, "/issue/acme/new/12"))
        self.assertEqual(self.area(12, "acme/new"), "Two")
        self.now_at("acme/app", 7)
        self.assertEqual(self.area(), "One")

    def test_a_damaged_one_stays_where_it_is(self) -> None:
        self.save("One")
        self.damage("drafts")
        self.now_at("acme/new", 7)
        self.assertEqual(self.redirect("/issue/acme/app/7"), (302, "/issue/acme/new/7"))
        self.repair("drafts")
        self.assertEqual(self.area(7, "acme/new"), "")
        self.now_at("acme/app", 7)
        self.assertEqual(self.area(), "One")

    def test_other_capitals_in_the_address_are_the_same_issue(self) -> None:
        self.github.issue_pages[("Acme/App", 7)] = self.github.issue_pages[("acme/app", 7)]
        self.assertEqual(self.redirect("/issue/Acme/App/7"), (200, None))


class DraftsTests(AnswerCase):
    """What the list reads to reply there."""

    def test_they_are_given_as_a_review_s_are(self) -> None:
        self.assertEqual(self.get("/issue/acme/app/7/drafts"), (200, '{"texts": {}}'))
        self.assertEqual(self.post("/issue/acme/app/7/text", {"title": "Fix it", "body": "Half a thought", "was": [""]})[0], 200)
        self.assertEqual(json.loads(self.get("/issue/acme/app/7/drafts")[1]), {"texts": {"comment": "Half a thought"}})
        self.assertEqual(self.get("/issue/acme/app/7/text")[0], 404)

    def test_another_site_cannot_ask_for_them(self) -> None:
        self.assertEqual(self.get("/issue/acme/app/7/drafts", {"Sec-Fetch-Site": "cross-site"})[0], 403)

    def test_damaged_ones_are_said(self) -> None:
        self.post("/issue/acme/app/7/text", {"title": "Fix it", "body": "Half a thought", "was": [""]})
        self.rewrite("drafts", lambda content: "{", 7)
        status, body = self.get("/issue/acme/app/7/drafts")
        self.assertEqual(status, 502)
        self.assertTrue(json.loads(body)["error"])


class CommentTests(AnswerCase):
    def test_it_is_sent_and_forgotten_and_the_page_shows_it(self) -> None:
        self.save("On it")
        self.assertEqual(self.comment("On it", was="On it"), (200, {}))
        self.assertEqual(self.github.sent, [{"path": "repos/acme/app/issues/7/comments", "body": "On it"}])
        self.assertEqual(self.area(), "")
        self.assertIn('<div class="markdown"><p>On it</p></div>', self.get("/issue/acme/app/7")[1])

    def test_the_issue_moves_to_its_section_at_once(self) -> None:
        self.github.comment_on_issue("acme/app", 7, "alice", "Any news?")
        self.refresh()
        self.assertEqual(self.sections(), {"Awaiting your reply": ["acme/app#7"]})
        before = self.app.store.stamp
        self.comment("Soon")
        self.assertEqual(self.sections(), {"Ready for you": ["acme/app#7"]})
        self.assertNotEqual(self.app.store.stamp, before)  # Other tabs reload.

    def test_an_issue_elsewhere_says_that_you_commented(self) -> None:
        self.add_involving_issue(2, bodyText=f"@{ME} what do you think?")
        self.refresh()
        self.assertEqual(self.sections()["Awaiting your reply"], ["other/tool#2"])
        self.assertEqual(self.act("comment", 2, "other/tool", body="Fine", was=[""], title="")[0], 200)
        self.assertEqual(self.sections()["Waiting on others"], ["other/tool#2"])
        saved = self.store.saved(ISSUES_ELSEWHERE)
        assert saved is not None
        self.assertEqual([issue.you_commented for issue in map(parse_issue, saved.nodes())], [True])

    def test_nothing_is_sent_without_a_text(self) -> None:
        self.assertEqual(self.comment("  \n"), (409, {"error": "Write something first."}))
        self.assertEqual(self.github.sent, [])

    def test_a_refusal_says_why_and_keeps_it(self) -> None:
        self.github.refusal = "Issue is locked"
        status, answer = self.comment("On it")
        self.assertEqual(status, 409)
        self.assertIn("GitHub refused it: ", answer["error"])
        self.assertEqual((self.area(), self.github.sent), ("On it", []))

    def test_a_lost_answer_counts_as_sent_once_it_is_found(self) -> None:
        self.github.lost_answer, self.github.lost = "gh: timeout", {"comments"}
        self.github.reads_before_sent_shows = 2
        self.assertEqual(self.comment("On it"), (200, {}))
        self.assertEqual((len(self.github.sent), self.area()), (1, ""))

    def test_one_that_cannot_be_found_is_kept_and_never_sent_again_by_itself(self) -> None:
        self.github.comment_on_issue("acme/app", 7, ME, "On it")  # The same words, said before.
        self.github.lost_answer, self.github.lost, self.github.arrives = "gh: timeout", {"comments"}, False
        self.assertEqual(self.comment("On it"), (409, {"error": NOT_FOUND}))
        self.assertEqual(self.area(), "On it")

    def test_it_is_not_sent_when_the_issue_cannot_be_read(self) -> None:
        self.github.unreadable = "issues.graphql"
        status, answer = self.comment("On it")
        self.assertEqual(status, 409)
        self.assertIn("GitHub can’t be reached: ", answer["error"])
        self.assertEqual((self.github.sent, self.area()), ([], "On it"))

    def test_one_github_reads_in_part_takes_it_and_the_list_keeps_the_copy_it_had(self) -> None:
        self.github.hidden_parents = SAML
        self.assertEqual(self.comment("On it"), (200, {}))
        self.assertEqual(self.github.sent, [{"path": "repos/acme/app/issues/7/comments", "body": "On it"}])
        saved = self.store.saved(YOUR_ISSUES)
        assert saved is not None
        self.assertEqual([node["comments"]["nodes"] for node in saved.nodes()], [[]])

    def test_an_issue_that_cannot_be_read_again_is_not_a_failed_comment(self) -> None:
        self.github.on_write = lambda: setattr(self.github, "unreadable", "issues.graphql")
        self.assertEqual(self.comment("On it"), (200, {}))

    def test_it_is_not_sent_twice_at_the_same_time(self) -> None:
        sending, may_answer = threading.Event(), threading.Event()
        self.addCleanup(may_answer.set)

        def hold() -> None:
            sending.set()
            may_answer.wait(30)

        self.github.on_write = hold
        first: list[tuple[int, dict[str, Any]]] = []
        thread = threading.Thread(target=lambda: first.append(self.comment("On it")))
        thread.start()
        self.assertTrue(sending.wait(30))
        self.assertEqual(self.comment("On it", was="On it"), (409, {"error": BEING_SENT}))
        self.assertEqual(self.close(body="On it", was="On it"), (409, {"error": BEING_SENT}))
        may_answer.set()
        thread.join(30)
        self.assertEqual((first, len(self.github.sent)), ([(200, {})], 1))

    def test_it_is_refused_without_the_token(self) -> None:
        status, _, _ = self.fetch("POST", "/issue/acme/app/7/comment", body={"body": "On it", "was": [""], "title": ""})
        self.assertEqual((status, self.github.sent), (403, []))

    def test_a_malformed_request(self) -> None:
        for part, request in (("comment", {}), ("close", {"reason": "duplicate", "body": "", "was": [""], "title": ""}), ("text", {"body": "x"})):
            with self.subTest(part):
                self.assertEqual(self.act(part, **request)[0], 400)
        self.assertEqual(self.act("merge")[0], 404)
        self.assertEqual(self.get("/issue/acme/app/7/comment")[0], 404)


class CloseTests(AnswerCase):
    def test_closing_takes_it_off_the_list(self) -> None:
        for number, reason in ((7, "completed"), (8, "not_planned")):
            with self.subTest(reason):
                if number == 8:
                    self.add_issue(8)
                    self.add_issue_page(8)
                    self.refresh()
                self.assertEqual(self.act("close", number, reason=reason, body="", was=[""], title=""), (200, {}))
                self.assertEqual(self.github.sent[-1], {"path": f"repos/acme/app/issues/{number}", "state": "closed", "state_reason": reason})
                self.assertEqual(self.cached(), [])

    def test_reopening_puts_it_back(self) -> None:
        self.close()
        self.assertEqual(self.sections(), {})
        self.assertIn('value="reopen">Reopen</button>', self.get("/issue/acme/app/7")[1])
        self.assertEqual(self.act("reopen"), (200, {}))
        self.assertEqual(self.github.sent[-1], {"path": "repos/acme/app/issues/7", "state": "open", "state_reason": "reopened"})
        self.assertEqual(self.sections(), {"Ready for you": ["acme/app#7"]})

    def test_one_elsewhere_is_added_with_those_elsewhere(self) -> None:
        self.add_involving_issue(2)
        self.refresh()
        self.act("close", 2, "other/tool", reason="completed", body="", was=[""], title="")
        self.assertEqual(self.cached(ISSUES_ELSEWHERE), [])
        self.act("reopen", 2, "other/tool")
        self.assertEqual((self.cached(), self.cached(ISSUES_ELSEWHERE)), ([("acme/app", 7)], [("other/tool", 2)]))

    def test_the_cache_keeps_its_age_and_the_list_is_behind_only_when_something_changed(self) -> None:
        with fetched_at(1_000_000):
            self.refresh()
        before = self.app.store.stamp
        self.github.refused_state = "Forbidden"
        self.close()
        self.assertEqual(self.app.store.stamp, before)
        self.github.refused_state = None
        self.close()
        self.assertNotEqual(self.app.store.stamp, before)
        saved = self.store.saved(YOUR_ISSUES)
        assert saved is not None
        self.assertEqual(saved.fetched_at, datetime.fromtimestamp(1_000_000, UTC))

    def test_a_fetch_that_runs_meanwhile_does_not_bring_it_back(self) -> None:
        may_answer, reading = threading.Event(), threading.Event()
        self.addCleanup(may_answer.set)

        def hold() -> None:  # What this fetch read still has it, open.
            self.github.on_issues_read = lambda: None
            reading.set()
            may_answer.wait(30)

        self.github.on_issues_read = hold
        fetch = threading.Thread(target=self.store.refresh)
        fetch.start()
        self.assertTrue(reading.wait(30))
        self.assertEqual(self.close(), (200, {}))
        may_answer.set()
        fetch.join(30)
        self.assertEqual(self.cached(), [])

    def test_a_refusal_says_why(self) -> None:
        self.github.refused_state = "Forbidden"
        self.assertEqual(self.close(), (409, {"error": "GitHub refused it: Forbidden"}))
        self.assertEqual(self.sections(), {"Ready for you": ["acme/app#7"]})

    def test_a_lost_answer_counts_as_done_when_it_has_that_state_and_reason(self) -> None:
        self.github.lost_answer, self.github.lost = "gh: timeout", {"state"}
        self.assertEqual(self.close("not_planned"), (200, {}))
        self.assertEqual(self.act("reopen"), (200, {}))

    def test_one_that_did_not_arrive_is_not_called_done(self) -> None:
        self.github.lost_answer, self.github.lost, self.github.arrives = "gh: timeout", {"state"}, False
        self.assertEqual(self.close(), (409, {"error": UNANSWERED}))

    def test_one_closed_for_another_reason_is_not_what_you_asked(self) -> None:
        self.close("completed")
        self.github.lost_answer, self.github.lost, self.github.arrives = "gh: timeout", {"state"}, False
        self.assertEqual(self.close("not_planned"), (409, {"error": UNANSWERED}))

    def test_a_lost_answer_about_an_issue_that_cannot_be_read(self) -> None:
        self.github.lost_answer, self.github.lost = "gh: timeout", {"state"}
        self.github.on_write = lambda: setattr(self.github, "unreadable", "issues.graphql")
        self.assertEqual(self.close(), (409, {"error": UNREAD_ISSUE}))

    def test_with_a_comment_it_sends_the_comment_first(self) -> None:
        self.assertEqual(self.close(body="Done"), (200, {}))
        self.assertEqual([sent["path"] for sent in self.github.sent], ["repos/acme/app/issues/7/comments", "repos/acme/app/issues/7"])
        self.assertEqual(self.area(), "")

    def test_a_comment_that_is_refused_or_unanswered_does_not_close(self) -> None:
        self.github.refusal = "Locked"
        self.assertEqual(self.close(body="Done")[0], 409)
        self.github.refusal = None
        self.github.lost_answer, self.github.lost, self.github.arrives = "gh: timeout", {"comments"}, False
        self.assertEqual(self.close(body="Done", was="Done"), (409, {"error": NOT_FOUND}))
        self.assertEqual((self.github.sent, self.area()), ([], "Done"))

    def test_when_the_comment_was_sent_and_closing_failed_it_says_both(self) -> None:
        self.github.refused_state = "Forbidden"
        self.assertEqual(self.close(body="Done"), (409, {"error": SENT_NOT_CLOSED, "isCommentSent": True}))
        self.assertEqual(self.area(), "")
        self.assertEqual(self.close(body="Done", was="Done"), (409, {"error": OTHER_TAB}))  # A tab that still has it.
        self.github.refused_state = None
        self.assertEqual(self.close(), (200, {}))
        self.assertEqual([sent["path"] for sent in self.github.sent], ["repos/acme/app/issues/7/comments", "repos/acme/app/issues/7"])

    def test_when_the_comment_was_sent_and_closing_was_not_answered(self) -> None:
        def then_lose_the_state() -> None:  # Once the comment is there.
            self.github.lost_answer, self.github.lost, self.github.arrives = "gh: timeout", {"state"}, False

        self.github.on_write = then_lose_the_state
        self.assertEqual(self.close(body="Done"), (409, {"error": SENT_NOT_ANSWERED, "isCommentSent": True}))

    def test_it_is_not_closed_twice_at_the_same_time(self) -> None:
        sending, may_answer = threading.Event(), threading.Event()
        self.addCleanup(may_answer.set)

        def hold() -> None:
            sending.set()
            may_answer.wait(30)

        self.github.on_write = hold
        first: list[tuple[int, dict[str, Any]]] = []
        thread = threading.Thread(target=lambda: first.append(self.close()))
        thread.start()
        self.assertTrue(sending.wait(30))
        self.assertEqual(self.close("not_planned"), (409, {"error": BEING_SENT}))
        self.assertEqual(self.act("reopen"), (409, {"error": BEING_SENT}))
        may_answer.set()
        thread.join(30)
        self.assertEqual((first, len(self.github.sent)), ([(200, {})], 1))


class OfferedTests(AnswerCase):
    """What the page of an issue offers, as GitHub says."""

    def offered(self, **node: Any) -> tuple[bool, list[str], str]:
        """Whether there is a text area, the buttons, and what it says instead."""
        self.add_issue_page(7, **node)
        page = self.get("/issue/acme/app/7")[1]
        form = page.split('<form id="answer"')[1].split("</form>")[0] if '<form id="answer"' in page else ""
        why = re.search(r'<p class="none obstacle">([^<]+)</p>', page)
        return "<textarea" in form, [re.sub("<[^>]+>", "", name) for name in re.findall(r'<button type="submit"[^>]*>(.*?)</button>', form)], why[1] if why else ""

    def test_an_open_one(self) -> None:
        self.assertEqual(self.offered(), (True, ["Close as completed", "Close as not planned", "Comment"], ""))

    def test_a_closed_one(self) -> None:
        self.assertEqual(self.offered(state="CLOSED"), (True, ["Reopen", "Comment"], ""))

    def test_one_you_may_not_close_or_reopen(self) -> None:
        self.assertEqual(self.offered(viewerCanClose=False), (True, ["Comment"], ""))
        self.assertEqual(self.offered(state="CLOSED", viewerCanReopen=False), (True, ["Comment"], ""))

    def test_a_locked_one(self) -> None:
        reader = {"repository": {"nameWithOwner": "acme/app", "viewerPermission": "READ", "isArchived": False}}
        self.assertEqual(
            self.offered(locked=True, viewerCanClose=False, **reader), (False, [], "This conversation is locked: only people with triage or write access to the repository can comment."),
        )
        self.assertEqual(self.offered(locked=True, **reader), (False, ["Close as completed", "Close as not planned"], "This conversation is locked: only people with triage or write access to the repository can comment."))
        for permission in ("TRIAGE", "WRITE", "MAINTAIN", "ADMIN"):
            with self.subTest(permission):
                self.assertTrue(self.offered(locked=True, repository={"nameWithOwner": "acme/app", "viewerPermission": permission, "isArchived": False})[0])

    def test_an_archived_repository(self) -> None:
        archived = {"repository": {"nameWithOwner": "acme/app", "viewerPermission": "ADMIN", "isArchived": True}}
        self.assertEqual(self.offered(viewerCanClose=False, **archived), (False, [], "The repository is archived: nothing can be changed."))

    def test_what_was_written_before_it_was_locked_can_still_be_read_and_deleted(self) -> None:
        self.save("Kept")
        offered = self.offered(locked=True, repository={"nameWithOwner": "acme/app", "viewerPermission": "READ", "isArchived": False})
        self.assertEqual(offered[:2], (True, ["Close as completed", "Close as not planned"]))

    def test_the_token_is_on_the_page_as_on_a_review(self) -> None:
        self.add_issue_page(7)
        self.assertIn('<meta name="ght-token" content="secret">', self.get("/issue/acme/app/7")[1])


class LabelsOfferedTests(AnswerCase):
    """What the page of an issue offers to label and assign it."""

    def about(self, **node: Any) -> tuple[str | None, str | None]:
        """What the buttons under its labels and its assignees say."""
        self.add_issue_page(7, **node)
        page = self.get("/issue/acme/app/7")[1]
        labels = re.search(r'<button type="button" class="action labels-edit"[^>]*>([^<]*)</button>', page)
        assign = re.search(r'<button type="button" class="action assign"[^>]*>([^<]*)</button>', page)
        return labels[1] if labels else None, assign[1] if assign else None

    def test_its_labels_can_be_edited(self) -> None:
        self.assertEqual(self.about(), ("Edit labels", "Assign to me"))

    def test_also_in_a_repository_without_any_triage_label(self) -> None:
        self.github.repository_labels["acme/app"] = ["bug"]
        self.assertEqual(self.about(**assigned(ME, "alice")), ("Edit labels", "Unassign me"))

    def test_nothing_that_github_says_you_cannot_do(self) -> None:
        self.assertEqual(self.about(viewerCanLabel=False, viewerCanAssign=False), (None, None))


class LabelListTests(IssueCase):
    """What the picker asks, to offer every label of a repository."""

    def labels(self, repo: str = "acme/app") -> tuple[int, Any]:
        status, body, _ = self.fetch("GET", f"/labels?repo={repo}")
        return status, json.loads(body)

    def test_each_by_name_with_its_colour_and_description(self) -> None:
        self.github.repositories["acme/app"] = "TRIAGE"
        self.github.repository_labels["acme/app"] = ["needs-info", "Bug", "area: sync"]
        self.github.label_looks = {"Bug": ("d73a4a", "Something isn't working"), "area: sync": ("bfd4f2", "")}
        self.assertEqual(self.labels(), (200, {"labels": [
            {"name": "area: sync", "color": "bfd4f2", "description": ""},
            {"name": "Bug", "color": "d73a4a", "description": "Something isn't working"},
            {"name": "needs-info", "color": "0e8a16", "description": ""},
        ], "mayLabel": True}))

    def test_all_of_them_however_many(self) -> None:
        self.github.repositories["acme/app"] = "ADMIN"
        self.github.repository_labels["acme/app"] = [f"label {number:03}" for number in range(230)]
        status, answer = self.labels()
        names = [label["name"] for label in answer["labels"]]
        self.assertEqual((status, len(names), names[0], names[100], names[229]), (200, 230, "label 000", "label 100", "label 229"))
        self.assertEqual(self.github.label_lists, ["acme/app"] * 3)

    def test_none_when_you_may_not_label_issues_there(self) -> None:
        self.github.repositories["acme/app"] = "READ"
        self.assertEqual(self.labels(), (200, {"labels": [], "mayLabel": False}))

    def test_you_may_also_where_there_are_none(self) -> None:
        self.github.repository_labels["acme/app"] = []
        self.github.repositories["acme/app"] = "TRIAGE"
        self.assertEqual(self.labels(), (200, {"labels": [], "mayLabel": True}))

    def test_why_when_they_cannot_be_read(self) -> None:
        status, answer = self.labels("acme/gone")
        self.assertEqual(status, 502)
        self.assertIn("Could not resolve to a Repository with the name 'acme/gone'.", answer["error"])

    def test_only_a_repository_can_be_asked_about(self) -> None:
        for repo in ("", "acme", "acme/..", "acme/app/1"):
            with self.subTest(repo):
                self.assertEqual(self.labels(repo), (400, {"error": "Malformed request"}))

    def test_another_site_cannot_make_it_ask_github(self) -> None:
        self.assertEqual(self.fetch("GET", "/labels?repo=acme/app", {"Sec-Fetch-Site": "cross-site"})[0], 403)


class TriageLabelsTests(IssueCase):
    """What the list asks, to offer the labels for the issues you ticked."""

    def labels(self, repo: str = "acme/app") -> tuple[int, Any]:
        status, body, _ = self.fetch("GET", f"/triage-labels?repo={repo}")
        return status, json.loads(body)

    def test_those_the_repository_has_as_it_writes_them_in_the_order_of_the_triage_labels(self) -> None:
        self.github.repositories["acme/app"] = "TRIAGE"
        self.github.repository_labels["acme/app"] = ["Ready-For-Agent", "bug", "needs-info", "not-wontfix"]
        self.assertEqual(self.labels(), (200, {"labels": [
            {"value": "needs-info", "title": "Needs information", "name": "needs-info"}, {"value": "ready-for-agent", "title": "Ready for an agent", "name": "Ready-For-Agent"},
        ]}))

    def test_none_when_you_may_not_label_issues_there(self) -> None:
        self.github.repositories["acme/app"] = "READ"
        self.assertEqual(self.labels(), (200, {"labels": []}))

    def test_why_when_they_cannot_be_read(self) -> None:
        status, answer = self.labels("acme/gone")
        self.assertEqual(status, 502)
        self.assertIn("Could not resolve to a Repository with the name 'acme/gone'.", answer["error"])

    def test_only_a_repository_can_be_asked_about(self) -> None:
        for repo in ("", "acme", "acme/..", "acme/app/1"):
            with self.subTest(repo):
                self.assertEqual(self.labels(repo), (400, {"error": "Malformed request"}))

    def test_another_site_cannot_make_it_ask_github(self) -> None:
        self.assertEqual(self.fetch("GET", "/triage-labels?repo=acme/app", {"Sec-Fetch-Site": "cross-site"})[0], 403)


class TriageCase(AnswerCase):
    """acme/app#7 is for you to do, and has a label of another kind."""

    def setUp(self) -> None:
        super().setUp()
        for name in ("ready-for-human", "bug"):
            self.github.label_issue("acme/app", 7, name)
        self.refresh()

    def triage(self, label: str, number: int = 7) -> tuple[int, dict[str, Any]]:
        return self.act("triage", number, label=label)

    def labels(self) -> list[str]:
        """Those GitHub has on it."""
        return [label["name"] for label in self.github.issue_pages[("acme/app", 7)]["labels"]["nodes"]]

    def sent(self) -> list[str]:
        """What was asked of GitHub: the method when it isn't POST, and what of the issue."""
        return [f"{sent.get('method', '')} {sent['path'].removeprefix('repos/acme/app/issues/7/')}".strip() for sent in self.github.sent]


class TriageTests(TriageCase):
    def test_it_takes_the_place_of_every_triage_label_and_leaves_the_others(self) -> None:
        self.github.label_issue("acme/app", 7, "delayed")
        self.assertEqual(self.triage("needs-info"), (200, {}))
        self.assertEqual(self.labels(), ["bug", "needs-info"])
        self.assertEqual(self.sent(), ["labels", "DELETE labels/ready-for-human", "DELETE labels/delayed"])
        self.assertEqual(self.sections(), {"Waiting on others": ["acme/app#7"]})

    def test_the_labels_are_written_as_the_repository_and_the_issue_do(self) -> None:
        self.github.repository_labels["acme/app"] = ["Needs-Info"]
        self.github.unlabel_issue("acme/app", 7, "ready-for-human")
        self.github.label_issue("acme/app", 7, "Ready-For-Agent")
        self.assertEqual(self.triage("needs-info"), (200, {}))
        self.assertEqual(self.labels(), ["bug", "Needs-Info"])

    def test_no_label_is_created(self) -> None:
        self.github.repository_labels["acme/app"] = ["ready-for-human"]
        self.assertEqual(self.triage("needs-info"), (409, {"error": "This repository has no label that means “Needs information”."}))
        self.assertEqual(self.sent(), [])

    def test_a_refusal_says_why_and_removes_nothing(self) -> None:
        self.github.refusal = "Forbidden"
        self.assertEqual(self.triage("needs-info"), (409, {"error": "GitHub refused it: Forbidden"}))
        self.assertEqual(self.labels(), ["ready-for-human", "bug"])

    def test_a_lost_answer_counts_as_done_when_the_issue_has_it(self) -> None:
        self.github.lost_answer, self.github.lost = "gh: timeout", {"labels", "ready-for-human"}
        self.assertEqual(self.triage("needs-info"), (200, {}))
        self.assertEqual(self.labels(), ["bug", "needs-info"])

    def test_one_that_did_not_arrive_is_not_called_done_nor_sent_again(self) -> None:
        self.github.lost_answer, self.github.lost, self.github.arrives = "gh: timeout", {"labels"}, False
        self.assertEqual(self.triage("needs-info"), (409, {"error": UNANSWERED}))
        self.assertEqual((self.sent(), self.labels()), ([], ["ready-for-human", "bug"]))

    def test_a_lost_answer_about_an_issue_that_cannot_be_read(self) -> None:
        self.github.lost_answer, self.github.lost = "gh: timeout", {"labels"}
        self.github.on_write = lambda: setattr(self.github, "unreadable", ".graphql")
        self.assertEqual(self.triage("needs-info"), (409, {"error": UNREAD_ISSUE}))

    def test_it_says_which_labels_github_refused_to_remove(self) -> None:
        self.github.label_issue("acme/app", 7, "delayed")
        self.github.label_issue("acme/app", 7, "wontfix")
        self.github.kept_labels = {"ready-for-human": "Forbidden", "wontfix": "Forbidden"}
        self.assertEqual(self.triage("needs-info"), (409, {"error": "needs-info was added. GitHub refused to remove ready-for-human and wontfix: Forbidden"}))
        self.assertEqual(self.labels(), ["ready-for-human", "bug", "wontfix", "needs-info"])
        self.assertEqual(self.sections(), {"Waiting on others": ["acme/app#7"]})

    def test_it_says_which_labels_github_did_not_answer_about(self) -> None:
        self.github.label_issue("acme/app", 7, "delayed")
        self.github.lost_answer, self.github.lost, self.github.arrives = "gh: timeout", {"ready-for-human"}, False
        self.assertEqual(self.triage("needs-info"), (409, {"error": "needs-info was added. GitHub didn’t answer about removing ready-for-human: look there before you try again."}))
        self.assertEqual(self.labels(), ["ready-for-human", "bug", "needs-info"])

    def test_one_that_is_gone_already_is_not_a_failure(self) -> None:
        def take_it_off() -> None:  # Somebody does, right after the new one is added.
            self.github.on_write = lambda: None
            self.github.unlabel_issue("acme/app", 7, "ready-for-human")

        self.github.on_write = take_it_off
        self.assertEqual(self.triage("needs-info"), (200, {}))

    def test_it_is_not_set_twice_at_the_same_time(self) -> None:
        sending, may_answer = threading.Event(), threading.Event()
        self.addCleanup(may_answer.set)

        def hold() -> None:
            self.github.on_write = lambda: None
            sending.set()
            may_answer.wait(30)

        self.github.on_write = hold
        first: list[tuple[int, dict[str, Any]]] = []
        thread = threading.Thread(target=lambda: first.append(self.triage("needs-info")))
        thread.start()
        self.assertTrue(sending.wait(30))
        self.assertEqual(self.triage("delayed"), (409, {"error": BEING_SENT}))
        may_answer.set()
        thread.join(30)
        self.assertEqual(first, [(200, {})])

    def test_only_a_triage_label_can_be_set(self) -> None:
        self.assertEqual(self.triage("bug"), (400, {"error": "Malformed request"}))


class ChangeLabelsTests(TriageCase):
    """What Apply sends from an issue's page."""

    def setUp(self) -> None:
        super().setUp()
        self.github.repository_labels["acme/app"] = ["Docs", "Needs-Info", "area: sync", "bug", "needs-triage", "ready-for-human"]

    def change(self, add: Sequence[str] = (), remove: Sequence[str] = ()) -> tuple[int, dict[str, Any]]:
        return self.act("labels", 7, add=list(add), remove=list(remove))

    def test_those_added_go_at_once_and_those_removed_one_by_one(self) -> None:
        self.assertEqual(self.change(["Docs", "area: sync"], ["bug", "ready-for-human"]), (200, {}))
        self.assertEqual(self.labels(), ["Docs", "area: sync"])
        self.assertEqual(self.sent(), ["labels", "DELETE labels/bug", "DELETE labels/ready-for-human"])
        self.assertEqual(self.github.sent[0]["labels"], ["Docs", "area: sync"])

    def test_what_somebody_else_changes_meanwhile_stays(self) -> None:
        self.github.label_issue("acme/app", 7, "Docs")  # Added there since the page was read.
        self.github.unlabel_issue("acme/app", 7, "bug")
        self.assertEqual(self.change(["area: sync"]), (200, {}))
        self.assertEqual(self.labels(), ["ready-for-human", "Docs", "area: sync"])

    def test_names_are_sent_as_the_repository_writes_them(self) -> None:
        self.assertEqual(self.change(["docs", "needs-info"], ["BUG"]), (200, {}))
        self.assertEqual(self.github.sent[0]["labels"], ["Docs", "Needs-Info"])
        self.assertEqual(self.labels(), ["ready-for-human", "Docs", "Needs-Info"])

    def test_nothing_changes_when_the_repository_has_not_one_to_remove(self) -> None:
        self.assertEqual(self.change(["Docs"], ["renamed", "bug"]), (409, {"error": "This repository has no renamed label."}))
        self.assertEqual((self.sent(), self.labels()), ([], ["ready-for-human", "bug"]))

    def test_one_taken_off_meanwhile_is_removed_all_the_same(self) -> None:
        self.github.unlabel_issue("acme/app", 7, "bug")
        self.assertEqual(self.change(remove=["bug"]), (200, {}))

    def test_no_label_is_created(self) -> None:
        self.assertEqual(self.change(["Docs", "gone", "old"], ["bug"]), (409, {"error": "This repository has no gone and old labels."}))
        self.assertEqual((self.sent(), self.labels()), ([], ["ready-for-human", "bug"]))

    def test_several_triage_labels_and_the_first_of_them_counts(self) -> None:
        self.assertEqual(self.change(["needs-triage"]), (200, {}))
        self.assertEqual(self.labels(), ["ready-for-human", "bug", "needs-triage"])
        self.assertEqual(self.sections(), {"To triage": ["acme/app#7"]})

    def test_it_says_which_labels_github_refused_and_why(self) -> None:
        self.github.refusal = "Not allowed"
        self.assertEqual(self.change(["Docs", "area: sync"]), (409, {"error": "GitHub refused to add Docs and area: sync: Not allowed"}))
        self.assertEqual(self.labels(), ["ready-for-human", "bug"])

    def test_what_github_takes_is_done_though_it_refuses_the_rest(self) -> None:
        self.github.label_issue("acme/app", 7, "area: sync")
        self.github.kept_labels = {"bug": "Not yours", "ready-for-human": "Forbidden"}
        self.assertEqual(self.change(["Docs"], ["bug", "area: sync", "ready-for-human"]), (409, {"error": "GitHub refused to remove bug: Not yours GitHub refused to remove ready-for-human: Forbidden"}))
        self.assertEqual(self.labels(), ["ready-for-human", "bug", "Docs"])

    def test_a_lost_answer_counts_as_done_once_it_is_there(self) -> None:
        self.github.lost_answer, self.github.lost = "gh: timeout", {"labels", "bug"}
        self.assertEqual(self.change(["Docs", "area: sync"], ["bug"]), (200, {}))
        self.assertEqual(self.labels(), ["ready-for-human", "Docs", "area: sync"])
        self.assertEqual(self.sent(), ["labels", "DELETE labels/bug"])

    def test_one_that_cannot_be_found_there_is_named_and_not_sent_again(self) -> None:
        self.github.lost_answer, self.github.lost, self.github.arrives = "gh: timeout", {"labels", "bug"}, False
        self.assertEqual(self.change(["Docs"], ["bug", "ready-for-human"]), (409, {"error": "GitHub didn’t answer about adding Docs: look there before you try again. GitHub didn’t answer about removing bug: look there before you try again."}))
        self.assertEqual((self.sent(), self.labels()), (["DELETE labels/ready-for-human"], ["bug"]))

    def test_nothing_is_sent_when_the_labels_cannot_be_read(self) -> None:
        self.github.unreadable = "/labels.graphql"
        self.github.repositories.pop("acme/app")
        status, answer = self.change(["Docs"])
        self.assertEqual((status, self.sent()), (409, []))
        self.assertIn("GitHub can’t be reached", answer["error"])

    def test_they_are_not_changed_twice_at_the_same_time(self) -> None:
        sending, may_answer = threading.Event(), threading.Event()
        self.addCleanup(may_answer.set)

        def hold() -> None:
            self.github.on_write = lambda: None
            sending.set()
            may_answer.wait(30)

        self.github.on_write = hold
        first: list[tuple[int, dict[str, Any]]] = []
        thread = threading.Thread(target=lambda: first.append(self.change(["Docs"])))
        thread.start()
        self.assertTrue(sending.wait(30))
        self.assertEqual(self.change(["area: sync"]), (409, {"error": BEING_SENT}))
        may_answer.set()
        thread.join(30)
        self.assertEqual(first, [(200, {})])

    def test_a_malformed_request(self) -> None:
        requests: list[dict[str, Any]] = [{"add": "Docs", "remove": []}, {"add": [1], "remove": []}, {"add": [], "remove": [""]}, {"add": []}]
        for request in requests:
            with self.subTest(request=request):
                self.assertEqual(self.act("labels", 7, **request), (400, {"error": "Malformed request"}))
        self.assertEqual(self.sent(), [])


class ChangeAssigneesTests(TriageCase):
    def setUp(self) -> None:
        super().setUp()
        for node in (self.github.find_issue("acme/app", 7), self.github.issue_pages[("acme/app", 7)]):
            assert node is not None
            node |= assigned("alice", "bob")
        self.refresh()

    def assignees(self) -> list[str]:
        return [assignee["login"] for assignee in self.github.issue_pages[("acme/app", 7)]["assignees"]["nodes"]]

    def change(self, add: Sequence[str] = (), remove: Sequence[str] = ()) -> tuple[int, dict[str, Any]]:
        return self.act("assignees", add=list(add), remove=list(remove))

    def test_only_those_changed_are_sent_those_removed_first(self) -> None:
        self.github._assign("meanwhile", "acme/app", 7, "POST", ["dave"])  # Somebody else does.
        self.github.sent.clear()
        self.assertEqual(self.change(["carol", ME], ["alice"]), (200, {}))
        self.assertEqual(self.assignees(), ["bob", "dave", "carol", ME])
        self.assertEqual([(sent["method"], sent["assignees"]) for sent in self.github.sent], [("DELETE", ["alice"]), ("POST", ["carol", ME])])
        self.assertEqual(self.sections(), {"Ready for you": ["acme/app#7"]})

    def test_the_page_shows_them_with_their_names_for_the_picker(self) -> None:
        self.github.issue_pages[("acme/app", 7)] |= {"assignees": {"nodes": [{"login": "alice", "name": "Alice <Example>"}]}}
        page = self.get("/issue/acme/app/7")[1]
        self.assertIn('<span class="author" data-login="alice" data-name="Alice &lt;Example&gt;">@alice</span>', page)
        self.assertIn('popovertarget="assignee-menu">Edit assignees</button>', page)

    def test_those_github_ignores_are_said_and_the_rest_is_done(self) -> None:
        self.github.unassignable = {"dave", "erin", "alice"}
        self.assertEqual(self.change(["carol", "dave", "erin"], ["alice", "bob"]), (409, {"error": (
            "GitHub didn’t assign @dave and @erin. You or they may not be allowed to in this repository. "
            "GitHub didn’t unassign @alice. You or they may not be allowed to in this repository.")}))
        self.assertEqual(self.assignees(), ["alice", "carol"])

    def test_a_refusal_says_why_and_whom(self) -> None:
        self.github.refusal = "Forbidden"
        self.assertEqual(self.change(["carol"], ["bob"]), (409, {"error": "GitHub refused to assign @carol: Forbidden GitHub refused to unassign @bob: Forbidden"}))
        self.assertEqual(self.assignees(), ["alice", "bob"])

    def test_a_lost_answer_counts_as_done_when_the_issue_has_it(self) -> None:
        self.github.lost_answer, self.github.lost = "gh: timeout", {"assignees"}
        self.assertEqual(self.change(["carol"], ["bob"]), (200, {}))
        self.assertEqual(self.assignees(), ["alice", "carol"])

    def test_one_that_did_not_arrive_is_not_called_done(self) -> None:
        self.github.lost_answer, self.github.lost, self.github.arrives = "gh: timeout", {"assignees"}, False
        self.assertEqual(self.change(["carol"]), (409, {"error": "GitHub didn’t answer about assigning @carol: look there before you try again."}))

    def test_nothing_changed_sends_nothing(self) -> None:
        self.assertEqual(self.change(), (200, {}))
        self.assertEqual(self.github.sent, [])

    def test_a_malformed_request(self) -> None:
        requests: tuple[dict[str, Any], ...] = ({"add": "carol", "remove": []}, {"add": [""], "remove": []}, {"add": []})
        for request in requests:
            with self.subTest(request=request):
                self.assertEqual(self.act("assignees", 7, **request), (400, {"error": "Malformed request"}))
        self.assertEqual(self.github.sent, [])


class AssignTests(TriageCase):
    def assignees(self) -> list[str]:
        return [assignee["login"] for assignee in self.github.issue_pages[("acme/app", 7)]["assignees"]["nodes"]]

    def assign(self, assigned: bool = True) -> tuple[int, dict[str, Any]]:
        return self.act("assign", assigned=assigned)

    def test_you_are_added_and_removed_and_the_others_stay(self) -> None:
        for node in (self.github.find_issue("acme/app", 7), self.github.issue_pages[("acme/app", 7)]):
            assert node is not None
            node |= assigned("alice")
        self.refresh()
        self.assertEqual(self.sections(), {"Waiting on others": ["acme/app#7"]})
        self.assertEqual(self.assign(), (200, {}))
        self.assertEqual(self.assignees(), ["alice", ME])
        self.assertEqual(self.sections(), {"Ready for you": ["acme/app#7"]})
        self.assertEqual(self.assign(False), (200, {}))
        self.assertEqual(self.assignees(), ["alice"])
        self.assertEqual(self.sections(), {"Waiting on others": ["acme/app#7"]})
        self.assertEqual([(sent["method"], sent["assignees"]) for sent in self.github.sent], [("POST", [ME]), ("DELETE", [ME])])

    def test_one_you_had_already_changes_nothing_that_could_be_waited_for(self) -> None:
        for node in (self.github.find_issue("acme/app", 7), self.github.issue_pages[("acme/app", 7)]):
            assert node is not None
            node |= assigned(ME)
        self.assertEqual(self.assign(), (200, {}))
        self.assertEqual(self.github.waits, [1.0, 1.0])

    def test_one_that_github_ignores_is_said(self) -> None:
        self.github.ignores_assignees = True
        self.assertEqual(self.assign(), (409, {"error": "GitHub didn’t assign you. You may not be allowed to in this repository."}))

    def test_a_refusal_says_why(self) -> None:
        self.github.refusal = "Forbidden"
        self.assertEqual(self.assign(), (409, {"error": "GitHub refused it: Forbidden"}))

    def test_a_lost_answer_counts_as_done_when_the_issue_has_it(self) -> None:
        self.github.lost_answer, self.github.lost = "gh: timeout", {"assignees"}
        self.assertEqual(self.assign(), (200, {}))
        self.assertEqual(self.assign(False), (200, {}))

    def test_one_that_did_not_arrive_is_not_called_done(self) -> None:
        self.github.lost_answer, self.github.lost, self.github.arrives = "gh: timeout", {"assignees"}, False
        self.assertEqual(self.assign(), (409, {"error": UNANSWERED}))
        self.assertEqual(self.github.sent, [])


class SnoozedChangeTests(AnswerCase, SnoozeCase):
    """What you do to a snoozed issue doesn't bring it back. What others do still does."""

    def mine(self, number: int = 8, *labels: str, **node: Any) -> None:
        """A snoozed issue of yours, the same on its page."""
        self.add_issue(number, *labels, **node)
        self.add_issue_page(number, labels={"nodes": [{"name": name, "color": "0e8a16"} for name in labels]})
        self.refresh()
        self.snooze(number)

    def elsewhere(self, number: int = 2, **node: Any) -> None:
        """A snoozed issue of another repository that you have to do, the same on its page."""
        self.add_involving_issue(number, "ready-for-human", **node)
        self.add_issue_page(number, "other/tool", labels={"nodes": [{"name": "ready-for-human", "color": "0e8a16"}]}, assignees=node.get("assignees", {"nodes": []}))
        self.refresh()
        self.assertEqual(self.press_on_issue("snooze", number, repo="other/tool"), (200, {}))

    def later(self, number: int = 8, repo: str = "acme/app") -> str:
        """The section it is in after another fetch."""
        self.store.refresh()
        self.assertIsNone(self.store.last_error)
        return self.section_of(number, repo)

    def test_a_label_that_moves_it_to_another_section_that_needs_you(self) -> None:
        self.mine()
        self.assertEqual(self.act("triage", 8, label="ready-for-human"), (200, {}))
        self.assertEqual(self.later(), "Snoozed")
        self.assertEqual(self.act("triage", 8, label="needs-triage"), (200, {}))
        self.assertEqual(self.later(), "Snoozed")

    def test_editing_it(self) -> None:
        self.mine()
        self.github.issue_pages[("acme/app", 8)]["viewerCanUpdate"] = True
        since = {"title": "Issue 8", "body": "What is wrong"}
        edit = json.dumps({"title": "Issue 8", "body": f"@{ME} look", "since": since})
        self.assertEqual(self.act("save", 8, comment=None, body=edit, was=[""], title="Issue 8"), (200, {}))
        self.assertEqual(self.later(), "Snoozed")

    def test_labels_changed_at_once(self) -> None:
        self.mine(8, "needs-triage")
        self.assertEqual(self.act("labels", 8, add=["ready-for-human"], remove=["needs-triage"]), (200, {}))
        self.assertEqual(self.later(), "Snoozed")

    def test_assigning_it_to_you(self) -> None:
        self.mine()
        self.assertEqual(self.act("assign", 8, assigned=True), (200, {}))
        self.assertEqual(self.later(), "Snoozed")

    def test_comments_that_wait_only_once_it_is_yours(self) -> None:
        self.elsewhere(**comments(("alice", "Why?")))
        self.assertEqual(self.act("assign", 2, "other/tool", assigned=True), (200, {}))
        self.assertEqual(self.later(2, "other/tool"), "Snoozed")
        self.github.comment_on_issue("other/tool", 2, "alice", "Well?")
        self.assertEqual(self.later(2, "other/tool"), "Awaiting your reply")

    def test_a_description_that_waits_only_once_it_is_not_yours(self) -> None:
        self.elsewhere(bodyText=f"@{ME} yours", **assigned(ME))
        self.assertEqual(self.act("assign", 2, "other/tool", assigned=False), (200, {}))
        self.assertEqual(self.later(2, "other/tool"), "Snoozed")

    def test_commenting_closing_and_reopening(self) -> None:
        self.mine(8, "ready-for-human")
        self.assertEqual(self.act("comment", 8, body="Soon", was=[""], title=""), (200, {}))
        self.assertEqual(self.later(), "Snoozed")
        self.assertEqual(self.act("close", 8, reason="completed", body="Done", was=[""], title=""), (200, {}))
        self.assertEqual(self.act("reopen", 8), (200, {}))
        self.assertEqual(self.later(), "Snoozed")

    def test_a_label_set_while_it_is_closed(self) -> None:
        self.mine()
        self.act("close", 8, reason="completed", body="", was=[""], title="")
        self.assertEqual(self.act("triage", 8, label="ready-for-human"), (200, {}))
        self.act("reopen", 8)
        self.assertEqual(self.later(), "Snoozed")

    def test_the_blocker_it_has_by_then_counts_from_now_on(self) -> None:
        self.mine()
        node = self.github.find_issue("acme/app", 8)
        assert node is not None
        node |= blocked_by(linked(12))  # Somebody else does, since the last fetch.
        self.act("triage", 8, label="ready-for-human")
        self.assertEqual(self.later(), "Snoozed")
        node |= blocked_by(linked(12, "CLOSED"))
        self.assertEqual(self.later(), "Ready for you")

    def test_a_label_that_stayed(self) -> None:
        self.mine(8, "ready-for-agent", "ready-for-human")  # Ready for you.
        self.github.kept_labels = {"ready-for-human": "Forbidden"}
        self.assertEqual(self.act("triage", 8, label="needs-triage")[0], 409)
        self.assertEqual(self.later(), "Snoozed")

    def test_what_somebody_did_before_still_brings_it_back(self) -> None:
        self.mine(8, "ready-for-human")
        self.github.label_issue("acme/app", 8, "needs-triage")  # Since the last fetch: To triage is new.
        self.assertEqual(self.act("triage", 8, label="ready-for-human"), (200, {}))
        self.assertEqual(self.section_of(8), "Ready for you")
        self.assertEqual(self.later(), "Ready for you")

    def test_a_comment_somebody_wrote_before_or_meanwhile_still_brings_it_back(self) -> None:
        for number, when in ((8, "before"), (9, "meanwhile")):
            with self.subTest(when):
                self.mine(number)

                def alice(number: int = number) -> None:
                    self.github.on_write = lambda: None
                    self.github.comment_on_issue("acme/app", number, "alice", "Why?")

                if when == "before":
                    alice()
                else:
                    self.github.on_write = alice
                self.assertEqual(self.act("triage", number, label="ready-for-human"), (200, {}))
                self.assertEqual(self.later(number), "Awaiting your reply")

    def test_the_list_does_not_forget_the_snooze_while_you_change_it(self) -> None:
        self.mine()
        seen: list[str] = []

        def look_at_the_list() -> None:  # With the new label there, and known already.
            self.github.on_write = lambda: None
            self.store.refresh()
            seen.append(self.section_of(8))

        self.github.on_write = look_at_the_list
        self.assertEqual(self.act("triage", 8, label="ready-for-human"), (200, {}))
        self.assertEqual((seen, self.later()), (["Snoozed"], "Snoozed"))


UNEDITED = "GitHub didn’t answer, and your edit can’t be found there. It may still show: look there before you save it again."
CHANGED = "This changed on GitHub since you started, so nothing was sent. Replace it, or cancel."


class EditCase(AnswerCase):
    """acme/app#7 is yours to edit: its title and description, and the first of its comments."""

    def setUp(self) -> None:
        super().setUp()
        self.github.issue_pages[("acme/app", 7)]["viewerCanUpdate"] = True
        self.github.comment_on_issue("acme/app", 7, ME, "Mine")  # 700
        self.github.comment_on_issue("acme/app", 7, "alice", "Hers")  # 701
        self.refresh()

    def edit(self, part: str, edit: dict[str, Any] | None, was: tuple[dict[str, Any] | None, ...] = (None,), comment: int | None = None) -> tuple[int, dict[str, Any]]:
        """What the page sends of an edit: `edit` saves it, or `save` puts it on GitHub."""
        texts = [json.dumps(one) if one else "" for one in (edit, *was)]
        return self.act(part, comment=comment, body=texts[0], was=texts[1:], title="Fix it")

    def of_issue(self, title: str = "Fix it", body: str = "What is wrong", since_title: str = "Fix it", since_body: str = "What is wrong") -> dict[str, Any]:
        return {"title": title, "body": body, "since": {"title": since_title, "body": since_body}}

    def of_comment(self, body: str, since: str = "Mine") -> dict[str, Any]:
        return {"title": None, "body": body, "since": {"title": None, "body": since}}

    def page(self) -> str:
        return self.get("/issue/acme/app/7")[1]

    def is_kept(self) -> bool:
        return "unsent" in self.get("/?view=issues")[1]

    def row(self) -> str:
        return self.get("/?view=issues")[1].split('<li class="issue"')[1].split("</li>")[0]

    def forms(self) -> dict[str, str]:
        """The page's edit forms, by what they edit."""
        return {match[1]: match[0] for match in re.finditer(r'<form class="edit-form" data-of="([^"]+)".*?</form>', self.page(), re.DOTALL)}


class EditOfferedTests(EditCase):
    def test_what_github_lets_you_edit_and_wrote_yourself(self) -> None:
        self.assertEqual(list(self.forms()), ["issue", "700"])
        page = self.page()
        self.assertIn('aria-label="Edit the title and description">Edit</button>', page)
        self.assertEqual(page.count('class="link edit-button"'), 2)

    def test_not_the_issue_when_github_says_no(self) -> None:
        self.github.issue_pages[("acme/app", 7)]["viewerCanUpdate"] = False
        self.assertEqual(list(self.forms()), ["700"])

    def test_not_your_comment_when_github_says_no(self) -> None:
        self.github.issue_pages[("acme/app", 7)]["comments"]["nodes"][0]["viewerCanUpdate"] = False
        self.assertEqual(list(self.forms()), ["issue"])

    def test_the_forms_are_closed_and_have_the_markdown(self) -> None:
        self.github.issue_pages[("acme/app", 7)] |= {"title": 'Say "no" to <b>', "body": "\nOne\r\n**two** </textarea>"}
        form = self.forms()["issue"]
        self.assertIn(" hidden>", form.split("\n")[0])
        self.assertIn('value="Say &quot;no&quot; to &lt;b&gt;"', form)
        self.assertIn(">\n\nOne\n**two** &lt;/textarea&gt;</textarea>", form)


class EditSavedTests(EditCase):
    def test_it_is_kept_and_the_form_is_open_after_a_restart(self) -> None:
        self.assertEqual(self.edit("edit", self.of_issue(title="Fix <it>")), (200, {}))
        self.assertEqual(self.edit("edit", self.of_comment("Mine, longer"), comment=700), (200, {}))
        self.serve()
        forms = self.forms()
        self.assertNotIn(" hidden>", forms["issue"].split("\n")[0])
        self.assertIn('value="Fix &lt;it&gt;"', forms["issue"])
        self.assertIn(">\nMine, longer</textarea>", forms["700"])

    def test_one_that_says_what_it_said_is_not_kept(self) -> None:
        self.edit("edit", self.of_issue(title="Other"))
        self.assertEqual(self.edit("edit", self.of_issue(body="What is wrong\r\n\n"), was=(self.of_issue(title="Other"),)), (200, {}))
        self.assertFalse(self.is_kept())

    def test_spaces_inside_are_a_change(self) -> None:
        self.edit("edit", self.of_issue(body="What  is wrong"))
        self.assertTrue(self.is_kept())

    def test_one_changed_in_another_tab_stays(self) -> None:
        self.edit("edit", self.of_issue(title="One"))
        self.assertEqual(self.edit("edit", self.of_issue(title="Two")), (409, {"error": OTHER_TAB}))
        self.assertEqual(self.edit("save", self.of_issue(title="Two")), (409, {"error": OTHER_TAB}))
        self.assertIn('value="One"', self.forms()["issue"])
        self.assertEqual(self.github.sent, [])

    def test_the_row_and_the_bottom_of_the_list_name_it(self) -> None:
        self.edit("edit", self.of_issue(title="Other"))
        self.assertIn('href="/issue/acme/app/7" title="Only you see your edit until you save it">', self.row())
        self.assertIn("1 unsent edit</a>", self.row())
        self.assertNotIn("unsent comment", self.row())
        self.edit("edit", self.of_comment("Changed"), comment=700)
        self.save("And a comment")
        self.assertIn("2 unsent edits</a>", self.row())
        self.assertIn("1 unsent comment</a>", self.row())
        self.github.issues["acme/app"].clear()
        self.refresh()
        left = self.get("/?view=issues")[1].split('<section class="left-with-drafts">')[1].split("</section>")[0]
        self.assertIn("1 unsent comment</a>", left)
        self.assertIn("2 unsent edits</a>", left)

    def test_one_whose_comment_is_gone_is_shown_with_why(self) -> None:
        self.edit("edit", self.of_comment("Do <not> lose"), comment=700)
        del self.github.issue_pages[("acme/app", 7)]["comments"]["nodes"][0]
        page = self.page()
        self.assertIn("This comment isn’t here anymore: it was deleted, or is older than the last 100.", page)
        self.assertIn("<pre>Do &lt;not&gt; lose</pre>", page)
        self.assertEqual(self.edit("edit", None, was=(self.of_comment("Do <not> lose"),), comment=700), (200, {}))
        self.assertNotIn("Do &lt;not&gt; lose", self.page())

    def test_one_you_may_not_save_anymore_is_shown_with_why(self) -> None:
        self.edit("edit", self.of_issue(title="Mine now"))
        self.edit("edit", self.of_comment("Still mine"), comment=700)
        page = self.github.issue_pages[("acme/app", 7)]
        page["viewerCanUpdate"] = page["comments"]["nodes"][0]["viewerCanUpdate"] = False
        shown = self.page()
        self.assertIn("GitHub doesn’t let you edit this issue anymore.", shown)
        self.assertIn("GitHub doesn’t let you edit this comment anymore.", shown)
        self.assertIn("<pre>Still mine</pre>", shown)
        self.assertIn("Mine now", shown)


class EditSentTests(EditCase):
    def test_only_what_you_changed_is_sent(self) -> None:
        self.assertEqual(self.edit("save", self.of_issue(title="Fix the crash")), (200, {}))
        self.assertEqual(self.edit("save", self.of_issue(title="Fix the crash", since_title="Fix the crash", body="It <crashes>")), (200, {}))
        self.assertEqual(self.github.sent[-2:], [
            {"path": "repos/acme/app/issues/7", "title": "Fix the crash"}, {"path": "repos/acme/app/issues/7", "body": "It <crashes>"},
        ])
        self.assertFalse(self.is_kept())
        self.assertIn("Fix the crash", self.row())
        self.assertIn("<p>It <crashes></p>", self.page())

    def test_an_edit_github_has_already_posts_nothing_and_waits_for_nothing(self) -> None:
        before = len(self.github.sent)
        self.assertEqual(self.edit("save", self.of_issue(since_title="Old")), (200, {}))
        self.assertEqual((len(self.github.sent) - before, self.github.waits), (0, []))

    def test_spaces_at_the_start_of_a_text_are_a_change_and_around_a_title_are_not(self) -> None:
        before = len(self.github.sent)
        self.assertEqual(self.edit("save", self.of_issue(title=" Fix it ", body="    What is wrong")), (200, {}))
        self.assertEqual(self.edit("save", self.of_comment("    Mine"), comment=700), (200, {}))
        self.assertEqual(self.github.sent[before:], [
            {"path": "repos/acme/app/issues/7", "body": "    What is wrong"}, {"path": "repos/acme/app/issues/comments/700", "body": "    Mine"},
        ])

    def test_a_comment_is_saved_in_its_place(self) -> None:
        self.assertEqual(self.edit("save", self.of_comment("Mine, fixed"), comment=700), (200, {}))
        self.assertEqual(self.github.sent[-1], {"path": "repos/acme/app/issues/comments/700", "body": "Mine, fixed"})
        self.assertIn("<p>Mine, fixed</p>", self.page())
        self.assertFalse(self.is_kept())

    def test_a_description_can_be_emptied_and_the_others_cannot(self) -> None:
        before = len(self.github.sent)
        self.assertEqual(self.edit("save", self.of_issue(title=" ")), (409, {"error": "A title can’t be emptied."}))
        self.assertEqual(self.edit("save", self.of_comment(""), comment=700, was=(None,)), (409, {"error": "A comment can’t be emptied."}))
        self.assertEqual(len(self.github.sent), before)
        self.assertIn(' value=" "', self.forms()["issue"])  # Kept, to fix.
        self.assertEqual(self.edit("save", self.of_issue(body=""), was=(self.of_issue(title=" "),)), (200, {}))
        self.assertEqual(self.github.sent[-1], {"path": "repos/acme/app/issues/7", "body": ""})

    def test_a_comment_that_is_not_yours_to_edit_is_never_written(self) -> None:
        before = len(self.github.sent)
        for comment, since in ((701, "Hers"), (999, "Mine")):
            with self.subTest(comment):
                self.assertEqual(self.edit("save", self.of_comment("Taken", since), comment=comment),
                                 (409, {"error": "This comment can’t be edited anymore: it was deleted, or GitHub doesn’t let you."}))
        self.github.issue_pages[("acme/app", 7)]["viewerCanUpdate"] = False
        self.assertEqual(self.edit("save", self.of_issue(title="Taken")), (409, {"error": "GitHub doesn’t let you edit this issue."}))
        self.assertEqual(len(self.github.sent), before)

    def test_nothing_is_sent_over_what_changed_on_github(self) -> None:
        self.github.issue_pages[("acme/app", 7)]["title"] = "Somebody's"
        before = len(self.github.sent)
        self.assertEqual(self.edit("save", self.of_issue(title="Mine now")),
                         (409, {"error": CHANGED, "now": {"title": "Somebody's", "body": "What is wrong"}}))
        self.assertEqual(len(self.github.sent), before)
        self.assertIn('value="Mine now"', self.forms()["issue"])
        self.assertEqual(self.edit("save", self.of_issue(title="Mine now", since_title="Somebody's"), was=(self.of_issue(title="Mine now"),)), (200, {}))
        self.assertEqual(self.github.sent[-1], {"path": "repos/acme/app/issues/7", "title": "Mine now"})

    def test_a_change_elsewhere_in_the_issue_does_not_stop_it(self) -> None:
        self.github.issue_pages[("acme/app", 7)]["body"] = "Somebody's"
        self.assertEqual(self.edit("save", self.of_issue(title="Mine now")), (200, {}))
        self.assertEqual(self.github.sent[-1], {"path": "repos/acme/app/issues/7", "title": "Mine now"})

    def test_line_ends_and_what_is_blank_at_the_end_are_no_change(self) -> None:
        self.github.issue_pages[("acme/app", 7)]["body"] = "One\r\ntwo \r\n"
        self.assertEqual(self.edit("save", self.of_issue(body="Three", since_body="One\ntwo")), (200, {}))
        self.assertEqual(self.github.sent[-1], {"path": "repos/acme/app/issues/7", "body": "Three"})

    def test_what_github_says_already_is_not_sent_again(self) -> None:
        self.github.issue_pages[("acme/app", 7)]["title"] = "Mine now"
        before = len(self.github.sent)
        self.assertEqual(self.edit("save", self.of_issue(title="Mine now")), (200, {}))
        self.assertEqual(len(self.github.sent), before)
        self.assertFalse(self.is_kept())

    def test_a_refusal_keeps_it(self) -> None:
        self.github.refusal = "Body is too long"
        self.assertEqual(self.edit("save", self.of_issue(title="Mine now")), (409, {"error": "GitHub refused it: Body is too long"}))
        self.assertIn('value="Mine now"', self.forms()["issue"])

    def test_a_lost_answer_is_looked_for(self) -> None:
        for comment, edit in ((None, self.of_issue(title="Mine now")), (700, self.of_comment("Mine, fixed"))):
            with self.subTest(comment):
                self.github.lost_answer, self.github.lost = "gh: Bad Gateway (HTTP 502)", {"edit", "700"}
                self.assertEqual(self.edit("save", edit, comment=comment), (200, {}))
                self.assertFalse(self.is_kept())

    def test_one_that_never_arrived_is_kept_and_not_sent_again(self) -> None:
        self.github.lost_answer, self.github.lost, self.github.arrives = "gh: Bad Gateway (HTTP 502)", {"edit"}, False
        before = len(self.github.sent)
        self.assertEqual(self.edit("save", self.of_issue(title="Mine now")), (409, {"error": UNEDITED}))
        self.assertEqual(len(self.github.sent), before)
        self.assertIn('value="Mine now"', self.forms()["issue"])

    def test_without_github_nothing_is_sent(self) -> None:
        self.github.down = "no route to host"
        status, answer = self.edit("save", self.of_issue(title="Mine now"))
        self.assertEqual((status, answer), (409, {"error": "GitHub can’t be reached: no route to host"}))
        self.assertTrue(self.is_kept())

    def test_it_is_not_news(self) -> None:
        self.notified.clear()  # alice's comment was.
        self.assertEqual(self.edit("save", self.of_issue(body=f"@{ME} look")), (200, {}))
        self.assertEqual(self.edit("save", self.of_comment("Fixed"), comment=700), (200, {}))
        self.store.refresh()
        self.assertEqual(self.notified, [])

    def test_a_malformed_request_is_refused(self) -> None:
        for request in ({"comment": "700"}, {"comment": True}, {"comment": None, "body": '{"title": null, "body": "x", "since": {"title": null, "body": "y"}}'}):
            with self.subTest(request):
                self.assertEqual(self.act("save", **({"body": "", "was": [""], "title": "Fix it"} | request)), (400, {"error": "Malformed request"}))


class ReadAgainTests(AnswerCase):
    """What is read again after something was done, and put in the list."""

    def test_the_repositories_you_administer_stay_saved(self) -> None:
        self.comment("On it")
        saved = self.store.saved(YOUR_ISSUES)
        assert saved is not None
        self.assertEqual(parse_repositories(saved.content), ("acme/app",))

    def test_an_open_one_elsewhere_that_was_not_saved_is_added_once_you_commented(self) -> None:
        self.add_involving_issue(2)
        found = self.github.involving.pop()
        self.refresh()
        self.github.involving.append(found)
        self.assertEqual(self.act("comment", 2, "other/tool", body="Me too", was=[""], title="")[0], 200)
        self.assertEqual(self.cached(ISSUES_ELSEWHERE), [("other/tool", 2)])

    def test_the_file_still_says_what_was_refused(self) -> None:
        self.add_issue(1, repo="acme/lib")
        self.github.refused_repositories["acme/lib"] = SAML
        self.store.refresh()
        self.act("comment", body="Me too", was=[""], title="")
        saved = self.store.saved(YOUR_ISSUES)
        assert saved is not None
        said = json.loads(saved.content)
        self.assertEqual((said["read"], said["unread"], said["unnamed"]), (["acme/app"], ["acme/lib"], 0))

    def test_one_is_not_added_when_nothing_was_done(self) -> None:
        self.add_involving_issue(2)
        found = self.github.involving.pop()
        self.refresh()
        self.github.involving.append(found)
        self.github.refusal = "Locked"
        self.act("comment", 2, "other/tool", body="Me too", was=[""], title="")
        self.assertEqual(self.cached(ISSUES_ELSEWHERE), [])

    def test_what_happened_there_since_the_last_fetch_is_shown_after_a_refusal(self) -> None:
        self.github.comment_on_issue("acme/app", 7, "alice", "Any news?")
        self.github.refused_state = "Forbidden"
        self.close()
        self.assertEqual(self.sections(), {"Awaiting your reply": ["acme/app#7"]})

    def test_your_comment_still_counts_after_a_fetch_that_was_running(self) -> None:
        self.add_involving_issue(2, bodyText=f"@{ME}?")
        self.refresh()
        may_answer, reading = threading.Event(), threading.Event()
        self.addCleanup(may_answer.set)

        def hold() -> None:
            self.github.on_issues_read = lambda: None
            reading.set()
            may_answer.wait(30)

        self.github.on_issues_read = hold
        fetch = threading.Thread(target=self.store.refresh)
        fetch.start()
        self.assertTrue(reading.wait(30))
        self.act("comment", 2, "other/tool", body="Fine", was=[""], title="")
        may_answer.set()
        fetch.join(30)
        self.assertEqual(self.sections()["Waiting on others"], ["other/tool#2"])


UNFOUND_ISSUE = "GitHub didn’t answer, and the issue can’t be found there. It may be there all the same: look there before you create it again."


def status(name: str) -> dict[str, Any]:
    """One that every repository of the fake GitHub has."""
    return next(found for found in STATUSES if found["name"] == name)


class StatusRowTests(SnoozeCase):
    """What a row of the list says of an issue's status."""

    def row(self) -> str:
        return self.issues_page().split('<li class="issue"')[1].split("</li>")[0]

    def test_it_says_the_status_in_the_colour_of_its_category(self) -> None:
        node = self.add_issue(7)
        for found, tone in (
            (status("Draft"), "neutral"), (status("Todo"), "info"), (status("In progress"), "success"), (status("In review"), "success"),
            (planning_status("Waiting <on> QA", "testing"), "success"),  # A category GitHub added since.
        ):
            with self.subTest(found["name"]):
                node["status"] = found
                self.refresh()
                name = found["name"].replace("<", "&lt;").replace(">", "&gt;")
                self.assertIn(f'<span class="badge tone-{tone}" title="Its status on GitHub">{name}</span>', self.row())
                self.assertIn(f'data-search="issue 7 acme/app#7 @bob {name.lower()}"', self.row())

    def test_it_says_none_for_the_backlog_or_without_one(self) -> None:
        node = self.add_issue(7)
        for name, found in (("Backlog", {"status": status("Backlog")}), ("null", {"status": None}), ("saved before they were read", {})):
            with self.subTest(name):
                node.pop("status", None)
                node |= found
                self.refresh()
                self.assertNotIn("Its status", self.row())
                self.assertIn('data-search="issue 7 acme/app#7 @bob"', self.row())

    def test_a_status_decides_no_section_wakes_no_snooze_and_is_not_news(self) -> None:
        node = self.add_issue(7, "ready-for-human", status=status("Todo"))
        self.refresh()
        self.snooze(7)
        self.notified.clear()
        for name in ("In review", "Backlog", "Draft"):
            with self.subTest(name):
                self.assertEqual(self.now(node, status=status(name)), "Snoozed")
        self.assertEqual(self.press_on_issue("wake", 7), (200, {}))
        self.assertEqual(self.now(node, status=status("In review")), "Ready for you")
        self.assertEqual(self.notified, [])


class StatusPageTests(AnswerCase):
    """What the page of an issue says of its status, and where the work is."""

    def badge(self, **node: Any) -> tuple[str, str]:
        """The class and the text of the one by the title."""
        self.add_issue_page(7, **node)
        ((colour, text),) = re.findall(r'<span class="state (state-[a-z]+)">([^<]*)</span>', self.get("/issue/acme/app/7")[1])
        return str(colour), str(text)

    def test_without_a_status_it_says_whether_it_is_open_and_why_not(self) -> None:
        for state, reason, colour, text in (
            ("OPEN", None, "open", "Open"), ("OPEN", "REOPENED", "open", "Open"), ("CLOSED", "COMPLETED", "closed", "Done"), ("CLOSED", "NOT_PLANNED", "neutral", "Not planned"),
            ("CLOSED", "DUPLICATE", "neutral", "Duplicate"), ("CLOSED", None, "closed", "Closed"), ("CLOSED", "SOMETHING_NEW", "closed", "Closed"),
        ):
            with self.subTest(state=state, reason=reason):
                self.assertEqual(self.badge(state=state, stateReason=reason), (f"state-{colour}", text))

    def test_with_one_it_says_its_name_in_the_colour_of_its_category(self) -> None:
        for found, colour in (
            (status("Draft"), "neutral"), (status("Backlog"), "neutral"), (status("Todo"), "planned"), (status("In progress"), "open"), (status("Done"), "closed"),
            (status("Not planned"), "neutral"), (status("Duplicate"), "neutral"), (planning_status("Testing", "testing"), "open"), (planning_status("Shipped", "shipping", "CLOSED"), "closed"),
        ):
            with self.subTest(found["name"]):
                self.assertEqual(self.badge(status=found, state=found["category"]["state"]), (f"state-{colour}", found["name"]))

    def test_a_missing_or_null_status_does_not_break_it(self) -> None:
        self.add_issue_page(7)
        page = self.github.issue_pages[("acme/app", 7)]
        del page["status"]
        self.assertIn('<span class="state state-open">Open</span>', self.get("/issue/acme/app/7")[1])

    def test_a_duplicate_links_to_the_other_issue(self) -> None:
        for repo, name in (("acme/app", "#12"), ("other/tool", "other/tool#12")):
            with self.subTest(repo):
                original = {"id": "I_1", "number": 12, "title": "The <first>", "url": f"https://github.com/{repo}/issues/12", "repository": {"nameWithOwner": repo}}
                self.add_issue_page(7, state="CLOSED", stateReason="DUPLICATE", duplicateOf=original)
                self.assertIn(f'<span class="duplicate-of">of <a href="/issue/{repo}/12" title="The &lt;first&gt;">{name}</a></span>', self.get("/issue/acme/app/7")[1])
        self.add_issue_page(7, duplicateOf=original)  # Open again.
        self.assertNotIn("duplicate-of", self.get("/issue/acme/app/7")[1])

    def test_the_menu_has_the_open_ones_then_the_closed_ones_and_marks_the_current(self) -> None:
        self.add_issue_page(7, viewerCanSetStatus=True, status=status("In progress"))
        page = self.get("/issue/acme/app/7")[1]
        self.assertIn('<button type="button" class="state state-open status-button" popovertarget="status-menu" aria-haspopup="dialog" title="Change its status"><span>In progress</span>', page)
        menu = page.split('id="status-menu"')[1].split('<div class="refusal"')[0]
        groups = menu.split('<div role="group" ')[1:]
        self.assertEqual([re.findall(r"</svg>([^<]*)</button>", group) for group in groups], [["Draft", "Backlog", "Todo", "In progress", "In review"], ["Done", "Not planned", "Duplicate"]])
        self.assertEqual([group.split('"')[1] for group in groups], ["Open", "Closed"])
        self.assertEqual(re.findall(r'data-status="([^"]+)" aria-current="true"', menu), ["IS_In_progress"])
        self.assertEqual(re.findall(r'<form class="duplicate-form" data-status="([^"]+)"', menu), ["IS_Duplicate"])

    def test_the_duplicate_one_asks_for_nothing_when_it_is_the_current_one(self) -> None:
        self.add_issue_page(7, viewerCanSetStatus=True, status=status("Duplicate"), state="CLOSED")
        self.assertNotIn("duplicate-form", self.get("/issue/acme/app/7")[1])

    def test_without_the_right_or_any_status_it_is_a_plain_badge(self) -> None:
        for can, statuses in ((False, list(STATUSES)), (True, [])):
            with self.subTest(can=can):
                self.github.statuses = statuses
                self.add_issue_page(7, viewerCanSetStatus=can, status=status("Todo"))
                page = self.get("/issue/acme/app/7")[1]
                self.assertIn('<span class="state state-planned">Todo</span>', page)
                self.assertNotIn("status-menu", page)

    def test_it_says_what_blocks_it_and_what_will_close_it_as_its_row_does(self) -> None:
        work: dict[str, Any] = {
            "blockedBy": connection(linked(12), linked(13, "CLOSED"), linked(14)), "issueDependenciesSummary": {"blockedBy": 2},
            "closedByPullRequestsReferences": connection(linked(34, kind="pull"), linked(35, "MERGED", kind="pull")),
        }
        self.add_issue_page(7, **work)
        header = self.get("/issue/acme/app/7")[1].split("</header>")[0]
        self.assertIn('<a class="badge tone-info" title="Work 34" href="/review/acme/app/34">#34 will close it</a>', header)
        self.assertIn('<a class="badge tone-warning" title="#12 Work 12, #14 Work 14" href="/issue/acme/app/12">Blocked by #12 and 1 more</a>', header)
        self.assertNotIn("#35", header)
        self.add_issue_page(7, state="CLOSED", **work)
        self.assertNotIn('class="badge', self.get("/issue/acme/app/7")[1].split("</header>")[0])


class SetStatusCase(AnswerCase):
    """acme/app#7 is one whose status you may set, and acme/app#12 another issue."""

    def setUp(self) -> None:
        super().setUp()
        self.page()["viewerCanSetStatus"] = True
        self.add_issue_page(12, title="The first")

    def page(self) -> dict[str, Any]:
        return self.github.issue_pages[("acme/app", 7)]

    def set(self, name: str, duplicate: str = "") -> tuple[int, dict[str, Any]]:
        return self.act("status", status=status(name)["id"], duplicate=duplicate)

    def sent(self, name: str, **more: str) -> dict[str, str]:
        return {"operation": "SetStatus", "issue": "I_acme/app_7", "status": status(name)["id"]} | more

    def shown(self) -> str:
        return str(re.findall(r'title="Change its status"><span>([^<]*)</span>', self.get("/issue/acme/app/7")[1])[0])


class SetStatusTests(SetStatusCase):
    def test_it_is_set_and_the_list_and_the_page_show_it(self) -> None:
        for name in ("Todo", "In progress", "Draft"):
            with self.subTest(name):
                self.assertEqual(self.set(name), (200, {}))
                self.assertEqual(self.github.sent[-1], self.sent(name))
                self.assertEqual(self.shown(), name)
                self.assertIn(f">{name}</span>", self.get("/?view=issues")[1])

    def test_a_closed_one_takes_it_off_the_list_and_an_open_one_puts_it_back(self) -> None:
        self.save("Half a thought")
        for name, reason in (("Done", "COMPLETED"), ("Not planned", "NOT_PLANNED")):
            with self.subTest(name):
                self.assertEqual(self.set(name), (200, {}))
                self.assertEqual((self.cached(), self.page()["stateReason"]), ([], reason))
                self.assertEqual(self.set("In review"), (200, {}))
                self.assertEqual(self.sections(), {"Ready for you": ["acme/app#7"]})
        self.assertEqual(self.area(), "Half a thought")  # The comment isn't sent.
        self.assertEqual([sent["operation"] for sent in self.github.sent], ["SetStatus"] * 4)

    def test_closing_and_reopening_under_the_box_move_it(self) -> None:
        self.set("In progress")
        for reason, name in (("completed", "Done"), ("not_planned", "Not planned")):
            with self.subTest(reason):
                self.assertEqual(self.close(reason), (200, {}))
                self.assertEqual(self.shown(), name)
                self.assertEqual(self.act("reopen"), (200, {}))
                self.assertEqual(self.shown(), "Backlog")

    def test_a_duplicate_of_an_issue_named_by_its_number_name_or_address(self) -> None:
        self.add_issue_page(3, "other/tool")
        for typed, other in (
            ("12", "I_acme/app_12"), (" #12 ", "I_acme/app_12"), ("acme/app#12", "I_acme/app_12"), ("other/tool#3", "I_other/tool_3"),
            ("https://github.com/other/tool/issues/3", "I_other/tool_3"), ("https://github.com/acme/app/issues/12/#issuecomment-1", "I_acme/app_12"),
        ):
            with self.subTest(typed):
                self.assertEqual(self.set("In progress"), (200, {}))
                self.assertEqual(self.set("Duplicate", typed), (200, {}))
                self.assertEqual(self.github.sent[-1], self.sent("Duplicate", duplicate=other))
                self.assertEqual((self.shown(), self.cached()), ("Duplicate", []))
        self.assertIn('of <a href="/issue/acme/app/12" title="The first">#12</a>', self.get("/issue/acme/app/7")[1])

    def test_what_cannot_be_the_issue_it_duplicates_is_refused(self) -> None:
        self.github.issue_pages[("acme/app", 30)] = {"__typename": "PullRequest", "number": 30, "repository": {"nameWithOwner": "acme/app"}}
        self.github.issue_pages[("acme/app", 31)] = {"__typename": "Issue"}  # Nothing of it can be read.
        not_one = "“{}” isn’t an issue: write its number, owner/name#12, or its address on GitHub."
        for typed, why in (
            ("", "Say which issue this one duplicates."),
            ("the first one", not_one.format("the first one")),
            ("0", not_one.format("0")),
            ("https://example.com/acme/app/issues/12", not_one.format("https://example.com/acme/app/issues/12")),
            ("acme/..#12", not_one.format("acme/..#12")),
            ("99", "acme/app#99 isn’t an issue on GitHub, or you can’t see it."),
            ("30", "acme/app#30 is a pull request, not an issue."),
            ("https://github.com/acme/app/pull/30", "acme/app#30 is a pull request, not an issue."),
            ("7", "An issue can’t be a duplicate of itself."),
        ):
            with self.subTest(typed):
                self.assertEqual(self.set("Duplicate", typed), (409, {"error": why}))
        status_, answer = self.set("Duplicate", "31")
        self.assertEqual(status_, 409)
        self.assertTrue(answer["error"].startswith("acme/app#31 can’t be read: "), answer)
        self.assertEqual(self.github.sent, [])

    def test_the_other_statuses_take_no_other_issue(self) -> None:
        self.assertEqual(self.set("Done", "12"), (200, {}))
        self.assertEqual(self.github.sent, [self.sent("Done")])

    def test_a_status_the_repository_has_not_anymore(self) -> None:
        self.assertEqual(self.act("status", status="IS_Gone", duplicate=""), (409, {"error": "This repository doesn’t have that status anymore."}))
        self.assertEqual(self.github.sent, [])

    def test_a_refusal_says_why(self) -> None:
        self.github.refusal = "Resource not accessible"
        self.assertEqual(self.set("Done"), (409, {"error": "GitHub refused it: Resource not accessible"}))
        self.assertEqual((self.shown_in_list(), self.github.sent), (True, []))

    def shown_in_list(self) -> bool:
        return self.cached() == [("acme/app", 7)]

    def test_a_lost_answer_counts_as_done_when_the_issue_has_that_status(self) -> None:
        self.github.lost, self.github.lost_answer = {"SetStatus"}, "gh: Bad Gateway (HTTP 502)"
        for name, duplicate in (("In progress", ""), ("Duplicate", "12")):
            with self.subTest(name):
                self.assertEqual(self.set(name, duplicate), (200, {}))
                self.assertEqual(self.shown(), name)
        self.assertEqual((len(self.github.sent), self.cached()), (2, []))

    def test_one_that_did_not_arrive_is_not_called_done_nor_sent_again(self) -> None:
        self.github.lost, self.github.lost_answer, self.github.arrives = {"SetStatus"}, "gh: Bad Gateway (HTTP 502)", False
        self.assertEqual(self.set("In progress"), (409, {"error": UNANSWERED}))
        self.assertEqual((self.github.sent, self.shown_in_list()), ([], True))

    def test_a_duplicate_of_another_issue_is_not_what_you_asked(self) -> None:
        self.add_issue_page(13)
        self.assertEqual(self.set("Duplicate", "13"), (200, {}))
        self.github.lost, self.github.lost_answer, self.github.arrives = {"SetStatus"}, "gh: Bad Gateway (HTTP 502)", False
        self.assertEqual(self.set("Duplicate", "12"), (409, {"error": UNANSWERED}))

    def test_it_is_not_set_twice_at_the_same_time(self) -> None:
        sending, may_answer = threading.Event(), threading.Event()
        self.addCleanup(may_answer.set)

        def hold() -> None:
            sending.set()
            may_answer.wait(30)

        self.github.on_write = hold
        first: list[tuple[int, dict[str, Any]]] = []
        thread = threading.Thread(target=lambda: first.append(self.set("Done")))
        thread.start()
        self.assertTrue(sending.wait(30))
        self.assertEqual(self.set("Todo"), (409, {"error": BEING_SENT}))
        self.assertEqual(self.close(), (409, {"error": BEING_SENT}))
        may_answer.set()
        thread.join(30)
        self.assertEqual((first, len(self.github.sent)), ([(200, {})], 1))

    def test_a_malformed_request(self) -> None:
        requests: tuple[dict[str, Any], ...] = ({}, {"status": "IS_Done"}, {"status": "no such id!", "duplicate": ""}, {"duplicate": ""})
        for request in requests:
            with self.subTest(request):
                self.assertEqual(self.act("status", **request), (400, {"error": "Malformed request"}))


class SnoozedStatusTests(SetStatusCase, SnoozeCase):
    def test_it_is_not_news_and_wakes_no_snoozed_issue(self) -> None:
        self.snooze(7)
        self.notified.clear()
        for name in ("In progress", "Done", "Todo"):
            with self.subTest(name):
                self.assertEqual(self.set(name), (200, {}))
        self.store.refresh()
        self.assertEqual((self.section_of(7), self.notified), ("Snoozed", []))


def written(repository: str = "acme/app", title: str = "It breaks", description: str = "When I click.", labels: Sequence[str] = (), assignees: Sequence[str] = ()) -> str:
    """A new issue, as its form saves it."""
    return json.dumps({"repository": repository, "title": title, "description": description, "labels": list(labels), "assignees": list(assignees)})


class NewIssueCase(IssueCase):
    """acme/app has one issue, acme/empty none, and other/tool has one that involves you."""

    def setUp(self) -> None:
        super().setUp()
        self.add_issue(1, title="Old")
        self.github.repositories["acme/empty"] = "ADMIN"
        self.add_involving_issue(2)
        self.refresh()

    def is_kept(self) -> bool:
        return ">Continue your new issue</a>" in self.get("/?view=issues")[1]

    def form(self, query: str = "") -> str:
        status, page = self.get(f"/new-issue{query}")
        self.assertEqual(status, 200, page)
        return page

    def filled(self, query: str = "") -> tuple[list[str], str, str, list[str] | None]:
        """What the form offers, the picked repository marked, then its title, description and the labels it wants."""
        page = self.form(query)
        menu = page.split('<select name="repository"', 1)[1].split("</select>")[0]
        offered = [("*" if "selected" in more else "") + name for more, name in re.findall(r'<option value="[^"]+"([^>]*)>([^<]*)</option>', menu)]
        title = re.findall(r'<input name="title"[^>]*value="([^"]*)"', page)[0]
        description = page.split('<textarea name="description"', 1)[1].split(">\n", 1)[1].split("</textarea>")[0]
        labels = re.findall(r'<form id="new-issue"[^>]*data-labels="([^"]*)"', page)[0]
        return offered, unescape(title), unescape(description), json.loads(unescape(labels))

    def save(self, text: str, was: str = "") -> tuple[int, dict[str, Any]]:
        return self.post("/new-issue/text", {"body": text, "was": [was]})

    def create(self, text: str | None = None, was: str = "", labels: Sequence[str] = ()) -> tuple[int, dict[str, Any]]:
        return self.post("/new-issue/create", {"body": written() if text is None else text, "was": [was], "labels": list(labels)})


class NewIssueFormTests(NewIssueCase):
    def test_it_offers_your_repositories_and_those_with_an_issue_on_the_page(self) -> None:
        self.assertEqual(self.filled(), (["acme/app", "acme/empty", "other/tool"], "", "", None))

    def test_the_one_in_the_address_is_picked(self) -> None:
        self.assertEqual(self.filled("?repo=Acme%2FEmpty")[0], ["acme/app", "*acme/empty", "other/tool"])
        self.assertEqual(self.filled("?repo=not%2Foffered")[0], ["acme/app", "acme/empty", "other/tool"])

    def test_the_list_links_to_it_with_the_one_repository_picked(self) -> None:
        for query, address in (("", "/new-issue"), ("&repo=acme%2Fapp", "/new-issue?repo=acme%2Fapp"), ("&repo=acme%2Fapp&repo=other%2Ftool", "/new-issue")):
            with self.subTest(query):
                self.assertIn(f'<a class="button" href="{address}">New issue</a>', self.get(f"/?view=issues{query}")[1])
        self.assertNotIn("/new-issue", self.get("/?view=mine")[1])

    def test_what_you_wrote_is_kept_after_a_restart_and_the_list_offers_to_go_on(self) -> None:
        before = self.app.store.stamp
        self.assertEqual(self.save(written("other/tool", 'A "quoted" <title>', "\nLines & more", ["delayed", 'a <b> "c"'])), (200, {}))
        self.assertNotEqual(self.app.store.stamp, before)  # Other tabs reload.
        self.serve()
        self.assertEqual(
            self.filled("?repo=acme%2Fapp"),
            (["acme/app", "acme/empty", "*other/tool"], 'A "quoted" <title>', "\nLines & more", ["delayed", 'a <b> "c"']),
        )
        self.assertIn(">Continue your new issue</a>", self.get("/?view=issues")[1])

    def test_no_label_picked_stays_so(self) -> None:
        self.save(written())
        self.assertEqual(self.filled()[3], [])

    def test_one_saved_with_a_single_label_is_still_read(self) -> None:
        for label, labels in (("delayed", ["delayed"]), (None, [])):
            with self.subTest(label):
                self.start_over()
                self.refresh()
                self.assertEqual(self.save(json.dumps({"repository": "acme/app", "title": "Old", "description": "", "label": label}))[0], 200)
                self.assertEqual(self.filled()[1:], ("Old", "", labels))

    def test_the_address_picks_the_repository_when_none_is_kept(self) -> None:
        self.save(written(""))
        self.assertEqual(self.filled("?repo=acme%2Fapp")[0], ["*acme/app", "acme/empty", "other/tool"])

    def test_the_repository_kept_is_offered_even_without_being_yours_anymore(self) -> None:
        self.save(written("gone/repo"))
        self.assertIn("*gone/repo", self.filled()[0])

    def test_the_repository_kept_stays_as_it_was_saved(self) -> None:
        self.save(written("Acme/App"))  # Its capitals changed on GitHub since.
        self.assertEqual(self.filled()[0], ["*Acme/App", "acme/empty", "other/tool"])

    def test_an_empty_one_is_not_kept(self) -> None:
        self.save(written())
        self.assertEqual(self.save("", was=written()), (200, {}))
        self.assertIn(">New issue</a>", self.get("/?view=issues")[1])
        self.save(written(title=" ", description="\n"))
        self.assertIn(">New issue</a>", self.get("/?view=issues")[1])

    def test_one_changed_in_another_tab_stays(self) -> None:
        self.save(written(title="One"))
        self.assertEqual(self.save(written(title="Two")), (409, {"error": OTHER_TAB}))
        self.assertEqual(self.create(written(title="Two")), (409, {"error": OTHER_TAB}))
        self.assertEqual((self.filled()[1], self.github.sent), ("One", []))

    def test_a_damaged_one_is_said_and_left_as_it_is(self) -> None:
        self.save(written())
        self.damage("new_issue")
        self.assertIn("can’t be read, and nothing you write here is saved.", self.form())
        status, answer = self.create()
        self.assertEqual((status, self.github.sent), (409, []))
        why = f"The issue you haven’t created yet, in {self.database.path}, can’t be read. It isn’t JSON"
        self.assertIn(why, answer["error"])
        page = self.get("/?view=issues")[1]
        self.assertIn(why, page.split('<strong>Some things are left out.</strong>')[1].split("</p>")[0])
        self.assertIn(">New issue</a>", page)
        self.repair("new_issue")
        self.assertEqual(self.filled()[1], json.loads(written())["title"])

    def test_a_malformed_request(self) -> None:
        for text in ("x", written("acme/app/../x"), json.dumps({"repository": "acme/app", "title": "T", "description": "", "labels": "bug"}), "[]"):
            with self.subTest(text):
                self.assertEqual(self.save(text), (400, {"error": "Malformed request"}))
        self.assertEqual(self.post("/new-issue/create", {"body": written(), "was": [""], "labels": "bug"})[0], 400)
        self.assertEqual(self.fetch("POST", "/new-issue/create", body={"body": written(), "was": [""], "labels": []})[0], 403)
        self.assertEqual(self.github.sent, [])


class NewIssueAssigneeTests(NewIssueCase):
    def kept(self, query: str = "") -> list[str]:
        """The assignees the form wants."""
        return json.loads(unescape(re.findall(r'<form id="new-issue"[^>]*data-assignees="([^"]*)"', self.form(query))[0]))  # type: ignore[no-any-return]

    def assignees(self, number: int = 2) -> list[str]:
        return [one["login"] for one in self.github.issue_pages[("acme/app", number)]["assignees"]["nodes"]]

    def test_they_are_kept_with_what_you_wrote(self) -> None:
        self.assertEqual(self.save(written(assignees=["alice", "bob"])), (200, {}))
        self.serve()
        self.assertEqual(self.kept(), ["alice", "bob"])

    def test_one_saved_before_they_could_be_picked_still_loads(self) -> None:
        self.assertEqual(self.save(json.dumps({"repository": "acme/app", "title": "Old", "description": "", "labels": []}))[0], 200)
        self.assertEqual((self.kept(), self.filled()[1]), ([], "Old"))
        self.assertEqual(self.create(written(assignees=["alice"]), was=json.dumps({"repository": "acme/app", "title": "Old", "description": "", "labels": []}))[0], 200)

    def test_it_is_created_with_them(self) -> None:
        self.assertEqual(self.create(written(assignees=["alice", "bob"])), (200, {"address": "/issue/acme/app/2"}))
        self.assertEqual(self.github.sent[0]["assignees"], ["alice", "bob"])
        self.assertEqual(self.assignees(), ["alice", "bob"])

    def test_those_github_did_not_assign_are_said(self) -> None:
        self.github.unassignable = {"bob"}
        self.assertEqual(self.create(written(assignees=["alice", "bob"])), (200, {
            "address": "/issue/acme/app/2", "problem": "GitHub didn’t assign @bob. You or they may not be allowed to in this repository.",
        }))
        self.assertFalse(self.is_kept())

    def test_after_a_lost_answer_they_are_read_from_the_issue(self) -> None:
        self.github.lost_answer, self.github.lost = "gh: timeout", {"issues"}
        self.github.unassignable = {"bob"}
        status, answer = self.create(written(assignees=["alice", "bob"]))
        self.assertEqual((status, answer["problem"]), (200, "GitHub didn’t assign @bob. You or they may not be allowed to in this repository."))

    def test_and_said_to_be_unknown_when_it_cannot_be_read(self) -> None:
        self.github.lost_answer, self.github.lost = "gh: timeout", {"issues"}
        self.github.on_write = lambda: setattr(self.github, "unreadable", "issue.graphql")
        status, answer = self.create(written(assignees=["alice"]))
        self.assertEqual((status, answer["problem"]), (200, "GitHub didn’t answer about assigning @alice: look there before you try again."))

    def test_assignees_that_are_not_names_are_malformed(self) -> None:
        self.assertEqual(self.save(json.dumps({"repository": "acme/app", "title": "T", "description": "", "labels": [], "assignees": "alice"})), (400, {"error": "Malformed request"}))
        self.assertEqual(self.save(json.dumps({"repository": "acme/app", "title": "T", "description": "", "labels": [], "assignees": [1]})), (400, {"error": "Malformed request"}))


class CreateIssueTests(NewIssueCase):
    def sections(self) -> dict[str, list[str]]:
        page = self.get("/?view=issues")[1]
        return {
            part.split("<h2>")[1].split("</h2>")[0]: re.findall(r'<li class="issue"[^>]*data-ref="([^"]+)"', part)
            for part in page.split('<details class="lane"')[1:]
        }

    def test_it_is_created_forgotten_and_on_the_list(self) -> None:
        self.github.repository_labels["acme/empty"] = ["Ready-For-Agent"]
        text = written("acme/empty", "It breaks", "When I **click**.", ["needs-triage"])
        self.save(text)
        self.assertEqual(self.create(text, was=text, labels=["ready-for-agent"]), (200, {"address": "/issue/acme/empty/1"}))
        self.assertEqual(self.github.sent, [{"path": "repos/acme/empty/issues", "title": "It breaks", "body": "When I **click**.", "labels": ["Ready-For-Agent"]}])
        self.assertFalse(self.is_kept())
        self.assertEqual(self.sections()["Ready for agents"], ["acme/empty#1"])
        self.assertIn("It breaks", self.get("/issue/acme/empty/1")[1])

    def test_with_several_labels_as_the_repository_writes_them(self) -> None:
        self.github.repository_labels["acme/app"] = ["Bug", "area: sync", "Needs-Triage"]
        self.assertEqual(self.create(labels=["needs-triage", "bug", "area: sync"])[0], 200)
        self.assertEqual(self.github.sent[0]["labels"], ["Needs-Triage", "Bug", "area: sync"])

    def test_it_is_on_the_list_though_it_is_not_read_at_the_first_try(self) -> None:
        self.github.on_write = lambda: setattr(self.github, "bad_gateways", 1)
        self.assertEqual(self.create()[0], 200)
        self.assertIn("acme/app#2", self.sections()["To triage"])

    def test_without_a_label(self) -> None:
        self.assertEqual(self.create()[0], 200)
        self.assertEqual(self.github.sent[0]["labels"], [])

    def test_one_elsewhere_is_listed_with_those_elsewhere(self) -> None:
        self.assertEqual(self.create(written("other/tool"))[0], 200)
        self.assertEqual(self.cached(ISSUES_ELSEWHERE), [("other/tool", 2), ("other/tool", 3)])

    def test_nothing_is_created_without_a_title_or_a_repository(self) -> None:
        self.assertEqual(self.create(written(title=" ")), (409, {"error": "Write a title first."}))
        self.assertEqual(self.create("", was=written(title=" ")), (409, {"error": "Write a title first."}))
        self.assertEqual(self.create(written("")), (409, {"error": "Choose a repository."}))
        self.assertEqual(self.github.sent, [])
        self.assertEqual(self.filled()[1], "It breaks")  # What you wrote is kept.

    def test_no_label_is_created(self) -> None:
        self.github.repository_labels["acme/app"] = ["bug"]
        self.assertEqual(self.create(labels=["needs-triage"]), (409, {"error": "This repository has no needs-triage label."}))
        self.assertEqual(self.create(labels=["needs-triage", "BUG", "gone"]), (409, {"error": "This repository has no needs-triage and gone labels."}))
        self.assertEqual(self.github.sent, [])

    def test_a_refusal_says_why_and_keeps_everything(self) -> None:
        self.github.refusal = "title is too long (maximum is 256 characters)"
        self.assertEqual(self.create(), (409, {"error": "GitHub refused it: title is too long (maximum is 256 characters)"}))
        self.assertEqual((self.filled()[1], self.github.sent), ("It breaks", []))

    def test_a_lost_answer_counts_as_created_once_it_is_found(self) -> None:
        self.github.lost_answer, self.github.lost = "gh: timeout", {"issues"}
        self.github.reads_before_sent_shows = 2
        self.assertEqual(self.create(), (200, {"address": "/issue/acme/app/2"}))
        self.assertEqual((len(self.github.sent), self.is_kept()), (1, False))
        self.assertIn("acme/app#2", self.sections()["To triage"])

    def test_one_that_cannot_be_found_is_kept_and_never_sent_again_by_itself(self) -> None:
        self.github.open_issue("acme/app", "It breaks", "When I click.")  # The same, from before.
        self.github.lost_answer, self.github.lost, self.github.arrives = "gh: timeout", {"issues"}, False
        self.assertEqual(self.create(), (409, {"error": UNFOUND_ISSUE}))
        self.assertEqual((self.filled()[1], self.github.sent), ("It breaks", []))

    def test_one_with_other_words_is_not_it(self) -> None:
        self.github.lost_answer, self.github.lost, self.github.arrives = "gh: timeout", {"issues"}, False
        self.github.meanwhile = lambda: self.github.open_issue("acme/app", "It breaks", "Something else.")
        self.assertEqual(self.create()[0], 409)

    def test_nothing_is_posted_when_what_was_there_cannot_be_read(self) -> None:
        self.github.unreadable = "opened.graphql"
        status, answer = self.create()
        self.assertEqual(status, 409)
        self.assertIn("GitHub can’t be reached: ", answer["error"])
        self.assertEqual((self.github.sent, self.filled()[1]), ([], "It breaks"))

    def test_one_that_cannot_be_read_again_is_created_all_the_same(self) -> None:
        self.github.on_write = lambda: setattr(self.github, "unreadable", "issues.graphql")
        self.assertEqual(self.create(), (200, {"address": "/issue/acme/app/2"}))
        self.assertFalse(self.is_kept())

    def test_it_is_not_created_twice_at_the_same_time(self) -> None:
        sending, may_answer = threading.Event(), threading.Event()
        self.addCleanup(may_answer.set)

        def hold() -> None:
            sending.set()
            may_answer.wait(30)

        self.github.on_write = hold
        first: list[tuple[int, dict[str, Any]]] = []
        thread = threading.Thread(target=lambda: first.append(self.create()))
        thread.start()
        self.assertTrue(sending.wait(30))
        self.assertEqual(self.create(was=written()), (409, {"error": BEING_SENT}))
        may_answer.set()
        thread.join(30)
        self.assertEqual((first, len(self.github.sent)), ([(200, {"address": "/issue/acme/app/2"})], 1))

    def test_one_created_cannot_be_created_again_from_another_tab(self) -> None:
        self.save(written())
        self.create(was=written())
        self.assertEqual(self.create(was=written()), (409, {"error": OTHER_TAB}))
        self.assertEqual(len(self.github.sent), 1)


class LongSectionCase(IssueCase):
    def sections(self, page: str) -> dict[str, tuple[int, int, str]]:
        """Of each section of the page, by title: the count it says, how many rows it came with, and the address of those
        it left out, if it did."""
        found = {}
        for lane in page.split('<details class="lane"')[1:]:
            lane = lane.split("\n  </main>")[0]
            address = re.search(r' data-rows="([^"]*)"', lane.split(">")[0])
            count = int(lane.split('<span class="pill">')[1].split("<")[0])
            found[lane.split("<h2>")[1].split("</h2>")[0]] = (count, len(re.findall(r'<li class="(?:issue|pr)"', lane)), unescape(address[1]) if address else "")
        return found

    def address(self, title: str, page: str = "/?view=issues") -> str:
        """Where the rows are that the page left out of that section."""
        return self.sections(self.get(page)[1])[title][2]

    def rows(self, address: str) -> dict[str, Any]:
        status, answer = self.get(address)
        self.assertEqual(status, 200, answer)
        return dict(json.loads(answer))

    def named(self, address: str) -> list[str]:
        return re.findall(r'data-ref="([^"]+)"', self.rows(address)["rows"])

    def short(self, most: int = 0) -> None:
        """From here on, a section that starts folded leaves out its rows when it has more than so many."""
        fewer = mock.patch("ghtracker.render_list._MOST_ROWS_FOLDED", most)
        fewer.start()
        self.addCleanup(fewer.stop)


class LongSectionTests(LongSectionCase):
    def test_a_long_page_leaves_out_what_is_folded(self) -> None:
        for number in range(1, 10_001):
            self.add_issue(number, "needs-info" if number > 500 else "ready-for-human")
        self.refresh()
        page = self.get("/?view=issues")[1]
        self.assertLess(len(page.encode()), 3_000_000)
        sections = self.sections(page)
        self.assertEqual({title: (count, sent) for title, (count, sent, _) in sections.items()}, {"Ready for you": (500, 500), "Waiting on others": (9500, 0)})
        self.assertIn('<span class="count">9500</span><span class="name">Waiting on others</span>', page)
        self.assertEqual(len(self.named(sections["Waiting on others"][2])), 9500)

    def test_only_a_folded_section_of_more_than_100_leaves_its_rows_out(self) -> None:
        for number in range(1, 101):
            self.add_issue(number, "needs-info")
        for number in range(101, 202):
            self.add_issue(number, "ready-for-agent")  # Unfolded.
        self.refresh()
        page = self.get("/?view=issues")[1]
        self.assertEqual({title: sent for title, (_, sent, _) in self.sections(page).items()}, {"Ready for agents": 101, "Waiting on others": 100})
        self.assertNotIn("data-rows=", page.split("<script>")[0])
        self.assertNotIn('<div class="left-out">', page)
        self.add_issue(202, "needs-info")
        self.refresh()
        count, sent, address = self.sections(self.get("/?view=issues")[1])["Waiting on others"]
        self.assertEqual((count, sent), (101, 0))
        self.assertEqual(len(self.named(address)), 101)

    def test_the_rows_are_those_the_page_would_have_had(self) -> None:
        plan = part_of(100, total=2, title="The plan")
        self.add_issue(1, "delayed", **plan)
        self.add_issue(2, "delayed", comments={"nodes": comments(("alice", "Why?"))["comments"]["nodes"]}, **plan)
        self.add_issue(3, "delayed", repo="acme/lib")
        self.add_issue(4, "needs-info")
        self.refresh()
        whole = self.get("/?view=issues")[1]
        self.short()
        for title in ("Blocked", "Waiting on others"):
            with self.subTest(title):
                rows = self.rows(self.address(title))["rows"]
                self.assertIn(f"<ul>{rows}</ul>", whole)

    def test_the_rows_are_of_what_the_filters_pick(self) -> None:
        self.add_issue(1, "needs-info")
        self.add_issue(2, "needs-info", repo="acme/lib")
        self.add_involving_issue(3, updated=(TODAY - timedelta(days=20)).isoformat())
        self.refresh()
        self.short()
        for filters, found in {
            "": ["acme/app#1", "acme/lib#2", "other/tool#3"], "&days=7": ["acme/app#1", "acme/lib#2"],
            "&repo=acme%2Flib": ["acme/lib#2"], "&repo=acme%2Flib&repo=acme%2Fapp": ["acme/app#1", "acme/lib#2"],
        }.items():
            with self.subTest(filters):
                address = self.address("Waiting on others", f"/?view=issues{filters}")
                self.assertCountEqual(self.named(address), found)

    def test_the_rows_of_pull_requests_are_of_what_the_filters_pick(self) -> None:
        head = self.origin.commit_aside({"a.txt": "a\n"})
        for number, author in ((1, "alice"), (2, "bob"), (3, "carol")):
            failing = rollup("FAILURE", check_run("build", "FAILURE")) if number == 3 else rollup("SUCCESS")
            self.add_pull(number, self.origin.open_pull(number, head), "involves:@me", author=user(author), commits=failing)
        self.refresh()
        self.short()
        self.assertEqual(self.named(self.address("Following", "/?view=reviews")), ["acme/app#1", "acme/app#2"])
        self.assertEqual(self.named(self.address("Following", "/?view=reviews&hide-author=alice")), ["acme/app#2"])
        self.assertEqual(self.named(self.address("Checks failing", "/?view=reviews")), ["acme/app#3"])
        self.assertNotIn("Checks failing", [title for title, (count, _, _) in self.sections(self.get("/?view=reviews&failing=hide")[1]).items() if count])

    def test_rows_of_data_that_changed_since_are_not_given(self) -> None:
        self.add_issue(1, "needs-info")
        self.add_issue(2, "ready-for-human")
        self.refresh()
        self.short()
        address = self.address("Waiting on others")
        self.assertEqual(list(self.rows(address)), ["rows"])
        page = self.get("/?view=issues")[1]
        url = "https://github.com/acme/app/issues/2"
        self.assertEqual(self.post("/snooze", {"url": url, "shown": shown_by("snooze", url, page), "until": "something-new"}), (200, {}))
        self.assertEqual(self.rows(address), {"isStale": True})
        address = self.address("Waiting on others")
        self.add_issue(3, "needs-info")
        self.refresh()
        self.assertEqual(self.rows(address), {"isStale": True})
        self.assertEqual(len(self.named(self.address("Waiting on others"))), 2)
        address = self.address("Waiting on others")
        self.store.mark_changed()
        self.assertEqual(self.rows(address), {"isStale": True})

    def test_rows_are_not_given_once_a_running_fetch_saved_something_else(self) -> None:
        self.add_issue(1, "needs-info")
        self.refresh()
        self.short()
        for changed in (False, True):
            with self.subTest(changed=changed):
                address = self.address("Waiting on others")
                stamp = self.store.stamp
                if changed:
                    self.add_issue(2, "needs-info")
                is_saved, release = threading.Event(), threading.Event()
                self.addCleanup(release.set)
                self.store.on_fetched = lambda: (is_saved.set(), release.wait(30))  # type: ignore[func-returns-value,assignment]
                fetch = threading.Thread(target=self.store.refresh)
                fetch.start()
                self.assertTrue(is_saved.wait(30))
                self.assertEqual(self.store.stamp, stamp)  # The fetch hasn't ended.
                self.assertEqual(self.rows(address).get("isStale", False), changed)
                release.set()
                fetch.join(30)

    def test_rows_are_not_given_once_a_running_fetch_read_mergeability_again(self) -> None:
        head = self.origin.commit_aside({"a.txt": "a\n"})
        self.add_pull(1, self.origin.open_pull(1, head), "author:@me", author=user(ME), isDraft=True)
        self.refresh()
        self.short()
        self.github.nodes[1]["mergeable"] = "UNKNOWN"
        addresses: list[str] = []
        answers: list[dict[str, Any]] = []

        def works_it_out(seconds: float) -> None:
            addresses.append(self.address("Drafts", "/?view=mine"))  # What the fetch saved, before it reads it again.
            self.github.nodes[1]["mergeable"] = "CONFLICTING"

        self.store.on_fetched = lambda: answers.append(self.rows(addresses[0]))
        with mock.patch.object(self.github, "wait", works_it_out):
            self.store.refresh()
        self.assertEqual(answers, [{"isStale": True}])

    def test_rows_are_asked_for_as_the_page_does(self) -> None:
        self.add_issue(1, "needs-info")
        self.refresh()
        self.short()
        address = self.address("Waiting on others")
        for wrong in (address.replace("section=issue-waiting", "section=waiting"), re.sub(r"&at=\d+", "&at=now", address), "/rows"):
            with self.subTest(wrong):
                self.assertEqual(self.get(wrong)[0], 400)
