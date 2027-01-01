"""The Needs you view: what needs you in the other views, once each, what others wait for first."""

from __future__ import annotations

import re
import threading
import unittest
from datetime import UTC, datetime
from typing import Any

from ghtracker.issues import IssueSection, Meanings, TriagedIssue, parse_issue, triage_issues
from ghtracker.needs import NeedsSection, gather_needs, needs_section, waiting_since
from ghtracker.triage import Lane, Role, TriagedPR, View, triage_all

from .review_case import ME, ReviewCase, days_ago, user
from .test_merge import MergeCase, based_on
from .test_triage import actions_check, asking, assigned, comment, commit, issue_node, make_pr, part_of, requested, review, rollup, split_into, thread

_RED = rollup("FAILURE", actions_check("test", 7))


def _by_bob(number: int, **node: Any) -> dict[str, Any]:
    """One of bob's, as make_pr takes it."""
    return {"id": f"PR_{number}", "number": number, "url": f"https://github.com/acme/app/pull/{number}", "author": user("bob")} | node


def _mine(number: int, **node: Any) -> dict[str, Any]:
    return _by_bob(number, author=user(ME), **node)


def _issues(*nodes: dict[str, Any]) -> list[TriagedIssue]:
    return triage_issues([parse_issue(node) for node in nodes], ME, meanings=lambda repo_id: Meanings())


def _said(login: str, at: str) -> dict[str, Any]:
    return {"comments": {"nodes": [comment(login, at)]}}


def _names(items: tuple[TriagedPR | TriagedIssue, ...]) -> list[str]:
    return [f"pr {item.pr.number}" if isinstance(item, TriagedPR) else f"issue {item.issue.number}" for item in items]


class SectionTests(unittest.TestCase):
    def test_every_section_that_needs_you_has_its_place_and_no_other_has_one(self) -> None:
        others, yours = NeedsSection.OTHERS_WAIT, NeedsSection.YOURS
        places: dict[Lane | IssueSection, NeedsSection] = {
            Lane.REVIEW_REQUESTED: others, Lane.REPLIES: others, Lane.NEW_COMMITS: others, Lane.AWAITING_REPLY: others, IssueSection.AWAITING_REPLY: others,
            Lane.READY_TO_MERGE: yours, Lane.CHANGES_REQUESTED: yours, Lane.NEEDS_REBASE: yours, Lane.CHECKS_FAILING: yours,
            IssueSection.ASSIGNED_TO_YOU: yours, IssueSection.READY_FOR_YOU: yours,
            IssueSection.TO_TRIAGE: NeedsSection.TO_TRIAGE,
        }
        statuses: list[Lane | IssueSection] = [*Lane, *IssueSection]
        for status in statuses:
            with self.subTest(status):
                self.assertEqual(needs_section(status), places.get(status))
        self.assertEqual({status for status in statuses if status.needs_you}, set(places))

    def test_others_wait_longest_first_and_those_of_an_unknown_wait_last(self) -> None:
        yours = review(ME, "COMMENTED", on="c1", at="2026-12-04T00:00:00Z")
        pulls = triage_all([
            (Role.AUTHOR, [make_pr(**_mine(1, reviewThreads={"nodes": [thread(comment("alice", "2026-12-02T00:00:00Z"))]}))]),
            (Role.REVIEWER, [
                make_pr(**_by_bob(2, isDraft=True, reviewRequests=asking({"login": ME}))),
                make_pr(**_by_bob(3, reviewRequests=asking({"login": ME}), timelineItems={"nodes": [requested("2026-12-05T00:00:00Z", ME)]})),
            ]),
            (Role.PARTICIPANT, [
                make_pr(**_by_bob(4, reviewThreads={"nodes": [thread(comment("alice", "2026-12-04T00:00:00Z"), starter=ME)]})),
                make_pr(**_by_bob(5, reviews={"nodes": [yours]},
                                  allCommits={"totalCount": 3, "nodes": [commit("c1", "bob", "2026-12-01T00:00:00Z"), commit("c2", "bob", "2026-12-06T00:00:00Z"), commit("c3", "bob", "2026-12-07T00:00:00Z")]})),
                # Committed before your review, though pushed after it: when isn't known.
                make_pr(**_by_bob(6, reviews={"nodes": [yours]},
                                  allCommits={"totalCount": 2, "nodes": [commit("c1", "bob", "2026-12-01T00:00:00Z"), commit("c2", "bob", "2026-12-03T00:00:00Z")]})),
            ]),
        ], ME)
        needs = gather_needs(pulls, _issues(issue_node(7, **_said("alice", "2026-12-03T00:00:00Z"))))
        self.assertEqual(_names(needs.others_wait), ["pr 1", "issue 7", "pr 4", "pr 3", "pr 5", "pr 2", "pr 6"])
        self.assertEqual([waiting_since(item) for item in needs.others_wait], [*(datetime(2026, 12, day, tzinfo=UTC) for day in (2, 3, 4, 5, 6)), None, None])

    def test_yours_are_in_the_order_of_the_views_and_their_sections_then_as_there(self) -> None:
        ready: dict[str, Any] = {"mergeStateStatus": "CLEAN", "reviewDecision": "APPROVED"}
        pulls = triage_all([(Role.AUTHOR, [
            make_pr(**_mine(1, commits={"nodes": [{"commit": {"statusCheckRollup": _RED["nodes"][0]["commit"]["statusCheckRollup"]}}]})),
            make_pr(**_mine(2, mergeable="CONFLICTING")),
            make_pr(**_mine(3, latestOpinionatedReviews={"nodes": [review("alice", "CHANGES_REQUESTED")]}, reviews={"nodes": [review("alice", "CHANGES_REQUESTED")]})),
            make_pr(**_mine(4, updatedAt="2026-12-09T00:00:00Z", **ready)),
            make_pr(**_mine(5, updatedAt="2026-12-05T00:00:00Z", **ready)),
        ])], ME)
        blocked: dict[str, Any] = {"issueDependenciesSummary": {"blockedBy": 1}}
        issues = _issues(
            issue_node(6, "ready-for-human", updated="2026-12-09T00:00:00Z", **blocked),
            issue_node(7, "ready-for-human", updated="2026-12-02T00:00:00Z"),
            issue_node(8, updated="2026-12-02T00:00:00Z", **assigned(ME)),
            issue_node(9, "ready-for-human", updated="2026-12-03T00:00:00Z"),
        )
        self.assertEqual(_names(gather_needs(pulls, issues).yours), ["pr 5", "pr 4", "pr 3", "pr 2", "pr 1", "issue 8", "issue 9", "issue 7", "issue 6"])

    def test_to_triage_is_as_on_issues(self) -> None:
        issues = _issues(issue_node(1, updated="2026-12-02T00:00:00Z"), issue_node(2, updated="2026-12-04T00:00:00Z"), issue_node(3, updated="2026-12-03T00:00:00Z"))
        self.assertEqual(_names(gather_needs([], issues).to_triage), ["issue 2", "issue 3", "issue 1"])

    def test_every_view_has_a_title(self) -> None:
        self.assertEqual([view.title for view in View], ["Needs you", "My PRs", "My Reviews", "Issues"])


class NeedsCase(MergeCase):
    def theirs(self, number: int, search: str = "review-requested:@me", **node: Any) -> None:
        """One of bob's, which asks for your review unless said otherwise."""
        self.add_pull(number, self.origin.head, search, title=f"Theirs {number}", **node)

    def page(self, address: str = "/") -> str:
        status, page = self.get(address)
        self.assertEqual(status, 200, page)
        return page

    def sections(self, page: str) -> dict[str, list[str]]:
        """The rows of each section, by number, and whether it is unfolded."""
        return {
            f"{part.split('<h2>')[1].split('</h2>')[0]}{' (open)' if part.split('>')[0].endswith(' open') else ''}": re.findall(r'data-ref="([^"]+)"', part)
            for part in page.split("<main")[1].split('<details class="lane"')[1:]
        }

    def refs(self, page: str) -> list[str]:
        return [ref for rows in self.sections(page).values() for ref in rows]

    def row(self, page: str, number: int) -> str:
        return page.split(f'data-ref="acme/app#{number}"')[1].split('<div class="actions">')[0]

    def switch(self, page: str) -> dict[str, int]:
        """How many need you in each view, as the switch says."""
        links = re.findall(r'<a class="view"[^>]*>(.*?)</a>', page)
        found = [re.fullmatch(r"([^<]+)(?:<span[^>]*>(\d+)</span>)?", link) for link in links]
        return {match[1]: int(match[2] or 0) for match in found if match}


class NeedsPageTests(NeedsCase):
    def everything(self) -> None:
        """Pull requests and issues in every kind of section: those of odd hundreds need you."""
        self.mine(101)  # Ready to merge.
        self.mine(102, mergeable="CONFLICTING", mergeStateStatus="DIRTY")
        self.theirs(103)
        self.theirs(104, "involves:@me", reviewThreads={"totalCount": 1, "nodes": [thread(comment("alice"), starter=ME)]})
        self.mine(201, mergeStateStatus="BLOCKED", reviewDecision="REVIEW_REQUIRED", reviewRequests=asking({"login": "alice"}))  # Waiting.
        self.mine(202, isDraft=True)
        self.theirs(203, "involves:@me")  # Following.
        self.theirs(204, updatedAt=days_ago(400))  # Gone quiet.
        self.mine(205)  # Snoozed below.
        self.add_issue(105)  # To triage.
        self.add_issue(106, "ready-for-human")
        self.add_issue(107, assignees={"nodes": [{"login": ME}]})
        self.add_issue(108, comments={"nodes": [comment("alice")]})
        self.add_issue(206, "needs-info")
        self.add_issue(207, "ready-for-agent")
        self.add_issue(208, "delayed")
        self.refresh()
        self.assertEqual(self.press("snooze", 205)[0], 200)

    def test_each_that_needs_you_is_there_once_and_nothing_else(self) -> None:
        self.everything()
        page = self.page()
        self.assertEqual(sorted(self.refs(page)), [f"acme/app#{number}" for number in range(101, 109)])
        self.assertEqual({title: len(rows) for title, rows in self.sections(page).items()}, {"Others wait for you (open)": 3, "Yours to move on (open)": 4, "To triage": 1})
        self.assertIn("<strong>8</strong> pull requests and issues need you.", page)
        self.assertIn("<title>(8) Needs you · gh-tracker</title>", page)
        switch = self.switch(page)
        self.assertEqual(switch["Needs you"], switch["My PRs"] + switch["My Reviews"] + switch["Issues"])
        self.assertEqual(switch["Needs you"], 8)
        # Those that need you in their own view are those, and no others.
        elsewhere = [
            ref
            for address in ("/?view=mine", "/?view=reviews", "/?view=issues")
            for part in self.page(address).split("<main")[1].split('<details class="lane"')[1:]
            if re.search(r'data-lane="(ready|rebase|review|replies|issue-triage|issue-you|issue-assigned|issue-reply)"', part.split(">")[0])
            for ref in re.findall(r'data-ref="([^"]+)"', part)
        ]
        self.assertEqual(sorted(elsewhere), sorted(self.refs(page)))

    def test_the_header_and_the_switch(self) -> None:
        self.everything()
        page = self.page()
        self.assertEqual(list(self.switch(page)), ["Needs you", "My PRs", "My Reviews", "Issues"])
        self.assertIn('<a class="view" href="/" aria-current="page">Needs you', page)
        self.assertIn('<a class="view" href="?view=mine">My PRs', page)
        self.assertIn("<h2>Your reviews</h2>", page)
        self.assertNotIn("/new-issue", page)
        self.assertNotIn('id="authors"', page)
        self.assertNotIn('id="hide-failing"', page)
        self.assertIn('id="ticked"', page)
        self.assertIn('class="tick"', self.sections_html(page)["To triage"])
        self.assertNotIn('class="tick"', self.sections_html(page)["Yours to move on"])

    def sections_html(self, page: str) -> dict[str, str]:
        return {part.split("<h2>")[1].split("</h2>")[0]: part.split("</details>\n    ")[0] for part in page.split("<main")[1].split('<details class="lane"')[1:]}

    def test_a_single_one_is_named(self) -> None:
        self.mine(1)
        self.refresh()
        self.assertIn("<strong>1</strong> pull request needs you.", self.page())
        self.github.nodes[1]["isDraft"] = True
        self.add_issue(2)
        self.refresh()
        self.assertIn("<strong>1</strong> issue needs you.", self.page())

    def test_a_row_is_as_in_its_view_with_a_tag_that_opens_its_section_there(self) -> None:
        self.mine(1)
        self.add_issue(2)
        self.refresh()
        page = self.page()
        mine, issues = self.page("/?view=mine"), self.page("/?view=issues")
        tags = {
            1: '<a class="badge tone-neutral" title="Open it on My PRs" href="/?view=mine&amp;section=ready">Ready to merge</a>',
            2: '<a class="badge tone-neutral" title="Open it on Issues" href="/?view=issues&amp;section=issue-triage">To triage</a>',
        }
        for number, tag, own in ((1, tags[1], mine), (2, tags[2], issues)):
            with self.subTest(number):
                here = page.split(f'data-ref="acme/app#{number}"')[1].split("</li>")[0]
                self.assertIn(tag, here)
                self.assertEqual(here.replace(tag, ""), own.split(f'data-ref="acme/app#{number}"')[1].split("</li>")[0])

    def test_a_tag_keeps_the_filters(self) -> None:
        self.mine(1)
        self.refresh()
        self.assertIn('href="/?view=mine&amp;repo=acme%2Fapp&amp;days=7&amp;section=ready"', self.page("/?repo=acme/app&days=7"))

    def test_a_stack_has_only_the_rows_that_need_you_each_on_its_own(self) -> None:
        self.mine(1, mergeStateStatus="BLOCKED", reviewDecision="REVIEW_REQUIRED", reviewRequests=asking({"login": "alice"}))  # Waiting.
        self.mine(2, mergeable="CONFLICTING", mergeStateStatus="DIRTY", **based_on(1, "topic-1"))
        self.mine(3, headRefName="topic-3", mergeable="CONFLICTING", mergeStateStatus="DIRTY")
        self.refresh()
        page = self.page()
        self.assertEqual(self.refs(page), ["acme/app#2", "acme/app#3"])
        self.assertNotIn('class="stack"', page)
        self.assertIn(">Stacked on #1</a>", self.row(page, 2))
        # The stack is shown whole there, in that section.
        self.assertIn('href="/?view=mine&amp;section=rebase">Needs rebase</a>', self.row(page, 2))

    def test_a_tag_opens_the_section_that_the_stack_is_shown_in(self) -> None:
        self.mine(1)  # Ready to merge, which comes first.
        self.mine(2, mergeable="CONFLICTING", mergeStateStatus="DIRTY", **based_on(1, "topic-1"))
        self.refresh()
        self.assertIn('href="/?view=mine&amp;section=ready">Needs rebase</a>', self.row(self.page(), 2))

    def test_a_stack_is_merged_from_its_row(self) -> None:
        self.mine(1)
        self.mine(2, **based_on(1, "topic-1"))
        self.refresh()
        page = self.page()
        self.assertEqual(self.refs(page), ["acme/app#1"])  # The one above waits for it: it isn't ready.
        self.assertIn("merge-button", page.split('data-ref="acme/app#1"')[1].split("</li>")[0])

    def test_the_period_repositories_and_hidden_authors_work_as_elsewhere(self) -> None:
        self.mine(1)
        self.theirs(2)
        self.theirs(3, author=user("carol"), commits={"nodes": [{"commit": {"statusCheckRollup": _RED["nodes"][0]["commit"]["statusCheckRollup"]}}]})
        self.add_involving_issue(4, updated=days_ago(20), bodyText=f"@{ME}?")
        self.refresh()
        everything = ["acme/app#1", "acme/app#2", "acme/app#3", "other/tool#4"]
        self.assertEqual(sorted(self.refs(self.page())), everything)
        self.assertEqual(sorted(self.refs(self.page("/?days=7"))), everything[:3])
        self.assertEqual(self.refs(self.page("/?repo=other/tool")), ["other/tool#4"])
        page = self.page()
        self.assertIn('<span>acme/app</span><span class="n">3</span>', page)
        self.assertIn('<span>other/tool</span><span class="n">1</span>', page)
        # What My Reviews leaves out isn't counted there, so it isn't here either.
        for query, left in (("hide-author=carol", "acme/app#3"), ("failing=hide", "acme/app#3")):
            with self.subTest(query):
                page = self.page(f"/?{query}")
                self.assertEqual(sorted(self.refs(page)), [ref for ref in everything if ref != left])
                self.assertEqual(self.switch(page)["Needs you"], 3)

    def test_when_nothing_needs_you_it_says_where_to_look_next(self) -> None:
        self.mine(1, mergeStateStatus="BLOCKED", reviewDecision="REVIEW_REQUIRED", reviewRequests=asking({"login": "alice"}))
        self.add_issue(2, "needs-info")
        self.add_issue(3, "needs-info")
        self.refresh()
        page = self.page()
        self.assertIn("<strong>You're all caught up.</strong> Nothing needs you right now.", page)
        self.assertIn("<title>Needs you · gh-tracker</title>", page)
        self.assertIn(
            'Waiting on others: <a href="/?view=mine&amp;section=waiting">1 pull request</a> · <a href="/?view=issues&amp;section=issue-waiting">2 issues</a>',
            page,
        )
        self.github.nodes[1]["isDraft"] = True
        self.github.issues["acme/app"].clear()
        self.refresh()
        self.assertIn("Nothing waits on others either.", self.page())

    def test_until_the_first_fetch_of_issues_it_shows_the_pull_requests_and_says_so(self) -> None:
        self.mine(1)
        self.theirs(2)
        self.add_issue(3)
        may_answer = threading.Event()
        self.addCleanup(may_answer.set)
        self.github.on_issues_read = lambda: may_answer.wait(30)
        page = self.page()  # The very first fetch: the page doesn't wait for the issues.
        self.assertEqual(sorted(self.refs(page)), ["acme/app#1", "acme/app#2"])
        self.assertIn("Fetching your issues…", page)
        self.assertIn("<strong>2</strong> pull requests need you.", page)
        may_answer.set()
        self.store.refresh()
        page = self.page()
        self.assertEqual(sorted(self.refs(page)), ["acme/app#1", "acme/app#2", "acme/app#3"])
        self.assertNotIn("Fetching your issues…", page)

    def test_without_the_issues_it_does_not_say_that_nothing_needs_you(self) -> None:
        self.add_issue(1)
        self.github.unreadable = "repositories.graphql"
        self.store.refresh()
        page = self.page()
        self.assertIn("Your issues could not be fetched.", page)
        self.assertNotIn("caught up", page)

    def test_a_long_to_triage_comes_when_it_is_unfolded(self) -> None:
        for number in range(1, 102):
            self.add_issue(number)
        self.refresh()
        page = self.page()
        self.assertEqual(self.sections(page), {"To triage": []})
        address = re.search(r'data-lane="need-triage" id="lane-need-triage" data-rows="([^"]+)"', page)
        assert address is not None
        status, body = self.get(address[1].replace("&amp;", "&"))
        self.assertEqual(status, 200, body)
        self.assertEqual(body.count('class=\\"tick\\"'), 101)

    def test_an_address_with_a_section_of_another_view_opens_that_view(self) -> None:
        self.mine(1)
        self.refresh()
        for section, view in (("ready", "mine"), ("waiting", "mine"), ("review", "reviews"), ("issue-triage", "issues")):
            with self.subTest(section):
                status, _, headers = self.fetch("GET", f"/?section={section}&q=a")
                self.assertEqual((status, headers["Location"]), (302, f"/?view={view}&section={section}&q=a"))
        for address in ("/", "/?section=need-yours", "/?section=nope", "/?view=reviews&section=ready"):
            with self.subTest(address):
                self.assertEqual(self.fetch("GET", address)[0], 200)

    def test_its_age_is_that_of_the_oldest_it_shows(self) -> None:
        self.mine(1)
        self.add_issue(2)
        self.refresh()
        ages = [re.search(r'datetime="([^"]+)" data-generated', self.page(address)) for address in ("/", "/?view=mine", "/?view=issues")]
        found = [datetime.fromisoformat(age[1]) for age in ages if age]
        self.assertEqual(found[0], min(found[1:]))

    def test_the_run_button_says_what_it_is_on(self) -> None:
        (self.tmp / "prompts" / "fix.md").write_text("---\nfor: issue\n---\nFix {{url}}")
        self.mine(1)
        self.add_issue(2)
        self.refresh()
        page = self.page()
        for number, target in ((1, "pull request"), (2, "issue")):
            with self.subTest(target):
                self.assertIn(f'class="action run" type="button" data-for="{target}"', page.split(f'data-ref="acme/app#{number}"')[1].split("</li>")[0])
        self.assertIn('data-for="issue" data-action="fix"', page)
        self.assertIn('data-for="pull request" data-action="review-pr"', page)

    def test_a_sub_issue_is_alone_where_the_wait_orders_and_under_its_parent_elsewhere(self) -> None:
        self.add_issue(10, **split_into(2))
        self.add_issue(11, "ready-for-human", **part_of(10, total=2))
        asked: dict[str, Any] = part_of(10, total=2) | _said("alice", "2026-12-03T00:00:00Z")
        self.add_issue(12, **asked)
        self.refresh()
        page = self.sections_html(self.page())
        self.assertNotIn("family-head", page["Others wait for you"])
        self.assertIn("family-head", page["Yours to move on"])


class NeedsNotificationTests(ReviewCase):
    def test_the_view_that_has_all_of_several_opens(self) -> None:
        for number in (1, 2):
            self.add_pull(number, self.origin.head, "author:@me", author=user(ME), title=f"Mine {number}")
        self.refresh()
        self.notified.clear()
        for number in (1, 2):
            self.github.nodes[number] |= {"mergeStateStatus": "CLEAN", "reviewDecision": "APPROVED"}
        self.refresh()
        self.assertEqual([notification.path for notification in self.notified], ["/?view=mine"])


if __name__ == "__main__":
    unittest.main()
