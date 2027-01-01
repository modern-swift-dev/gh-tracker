"""What the pages show and say when GitHub can't be reached, and when it is asked again, over HTTP, on the server
review_case.py runs."""

from __future__ import annotations

import json
import re
import shutil
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest import mock

from .review_case import ME, SAML, ReviewCase, file_part
from .test_drafts import NEW, OLD, DraftCase
from .test_issue_changes import ChangeCase
from .test_issues import AnswerCase, TriageCase
from .test_merge import MergeCase, based_on
from .test_triage import actions_check, rollup, user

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
_NOT_REACHED = f"GitHub can’t be reached: {NO_NAME}"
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

    def alerts(self, address: str = "/?view=mine") -> list[str]:
        return re.findall(r'<p class="error" role="alert">(.*?)</p>', self.get(address)[1], re.DOTALL)


class BannerTests(UnreachedCase):
    def test_one_line_says_so_and_from_when_the_data_is(self) -> None:
        for message in UNREACHED:
            with self.subTest(message):
                self.github.down = message
                self.press_refresh()
                for address in ("/", "/?view=mine", "/?view=reviews", "/?view=issues"):
                    (line,) = self.alerts(address)
                    self.assertRegex(line, _LINE)
                self.github.down = None
                self.press_refresh()
                self.assertEqual(self.alerts(), [])

    def test_with_nothing_saved_the_page_says_why(self) -> None:
        self.start_over()
        self.github.down = NO_NAME
        status, body = self.get("/?view=mine")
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


def _drop_at(case: ReviewCase, *writes: str) -> None:
    """The connection is lost as one of those is to be sent, and stays so: GitHub never gets it."""
    github = case.github
    github.lost, github.lost_answer, github.arrives = set(writes), NO_NAME, False
    github.meanwhile = lambda: setattr(github, "down", NO_NAME)


class UnsentReviewTests(DraftCase):
    """Nothing was sent, so nothing is looked for, which `github.waits` would show."""

    def sent_with(self, verdict: str) -> tuple[int, str]:
        status, answer = self.send(verdict)
        return status, str(answer["error"])

    def test_a_comment_is_kept(self) -> None:
        self.github.down = NO_NAME
        self.assertEqual(self.say("Why?"), (409, {"error": _NOT_REACHED}))
        self.assertEqual((self.drafts()["texts"], self.github.waits), ({"comment": "Why?"}, []))

    def test_a_review_is_kept(self) -> None:
        self.write("Why?")
        _drop_at(self, "reviews")
        self.assertEqual(self.sent_with("APPROVE"), (409, _NOT_REACHED))
        self.assertEqual((self.bodies(), self.github.sent, self.github.waits), (["Why?"], [], []))

    def test_the_review_it_started_is_deleted_when_github_is_reached_again(self) -> None:
        self.write("Too dark", None, path="logo.png")
        for step in ("Start", "CommentOnFile", "Submit"):
            with self.subTest(step):
                self.lose(step, arrives=False, answer=NO_NAME)
                self.assertEqual(self.sent_with("APPROVE"), (409, _NOT_REACHED))
                self.assertEqual((self.github.pending, self.bodies(), self.github.waits), (None, ["Too dark"], []))

    def test_else_it_is_said_to_maybe_be_there(self) -> None:
        self.write("Too dark", None, path="logo.png")
        _drop_at(self, "Submit")
        self.assertEqual(self.sent_with("APPROVE"), (409, f"{_NOT_REACHED} The review it started may still be pending there: {NO_NAME}"))
        self.assertIsNotNone(self.github.pending)
        self.assertEqual((self.bodies(), self.github.waits), (["Too dark"], []))


class UnsentIssueTests(AnswerCase):
    def test_a_comment_is_kept(self) -> None:
        _drop_at(self, "comments")
        self.assertEqual(self.comment("On it"), (409, {"error": _NOT_REACHED}))
        self.assertEqual((self.area(), self.github.sent, self.github.waits), ("On it", [], []))

    def test_closing_after_the_comment_was_sent_says_so(self) -> None:
        _drop_at(self, "state")
        why = f"Your comment was sent, but the issue isn’t closed: {_NOT_REACHED}"
        self.assertEqual(self.close(body="Done"), (409, {"error": why, "isCommentSent": True}))
        self.assertEqual(self.github.waits, [])


class UnsentLabelTests(TriageCase):
    def test_each_that_could_not_be_changed_is_named(self) -> None:
        self.github.repository_labels["acme/app"] = ["Docs", "bug", "ready-for-human"]
        _drop_at(self, "labels")
        why = f"GitHub can’t be reached to add Docs: {NO_NAME} GitHub can’t be reached to remove bug: {NO_NAME}"
        self.assertEqual(self.act("labels", add=["Docs"], remove=["bug"]), (409, {"error": why}))
        self.assertEqual((self.github.sent, self.github.waits), ([], []))


class UnsentRerunTests(ReviewCase):
    def test_the_workflow_is_named(self) -> None:
        self.add_pull(1, self.origin.open_pull(1, self.origin.commit_aside({"a.txt": "a\n"})), "author:@me", author=user(ME), commits=rollup("FAILURE", actions_check("test", 7)))
        self.refresh()
        _drop_at(self, "rerun-failed-jobs")
        self.assertEqual(self.post("/review/acme/app/1/rerun", {}), (409, {"error": f"GitHub can’t be reached to re-run CI: {NO_NAME}"}))
        self.assertEqual((self.github.sent, self.github.waits), ([], []))


class UnsentMergeTests(MergeCase):
    def stack(self) -> None:
        self.mine(1)
        self.mine(2, **based_on(1, "topic-1"))
        self.refresh()

    def test_a_merge(self) -> None:
        self.mine()
        self.refresh()
        _drop_at(self, "merge-async")
        self.assertEqual(self.merge(), (409, {"error": f"{_NOT_REACHED}. Nothing was merged."}))
        self.assertEqual((self.github.sent, self.github.waits), ([], []))

    def test_the_stack_made_for_it_is_said_to_maybe_be_there(self) -> None:
        self.stack()
        _drop_at(self, "merge-async")
        why = f"{_NOT_REACHED}. Nothing was merged. The stack made for it on GitHub couldn’t be removed: {NO_NAME}."
        self.assertEqual(self.merge(2, 1), (409, {"error": why}))
        self.assertEqual(([sent["operation"] for sent in self.github.sent], self.github.waits), (["stacks"], []))

    def test_stacking_them(self) -> None:
        self.stack()
        _drop_at(self, "stacks")
        self.assertEqual(self.merge(2, 1), (409, {"error": f"{_NOT_REACHED}. Nothing was merged."}))
        self.assertEqual((self.github.sent, self.github.waits), ([], []))

    def test_the_branch_that_was_to_be_deleted(self) -> None:
        self.mine()
        self.refresh()
        _drop_at(self, "DeleteBranch")
        self.assertEqual(self.merge(), (200, {"problem": f"It was merged, but the branch topic-1 couldn’t be deleted: {NO_NAME}."}))

    def test_changing_a_base_branch(self) -> None:
        self.left()
        _drop_at(self, "move")
        self.assertEqual(self.post("/review/acme/app/2/base", {"from": "topic-1", "to": "main"}), (409, {"error": _NOT_REACHED}))
        self.assertEqual(self.github.sent, [])
