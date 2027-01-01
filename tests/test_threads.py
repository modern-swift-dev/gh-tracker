"""Threads: what others said on the lines of a pull request, and your answers."""

from __future__ import annotations

import json
import re
from html import unescape
from typing import Any

from .review_case import ME, Files, shown_query
from .test_conversation import UNANSWERED
from .test_drafts import NEW, OLD, DraftCase


class ThreadCase(DraftCase):
    def details(self, number: int = 7) -> str:
        status, body = self.get(f"/review/acme/app/{number}/details")
        self.assertEqual(status, 200, body)
        return str(json.loads(body)["details"])

    def thread(self, id: int = 100) -> str:
        html = self.details()
        start = html.index(f'data-thread="PRRT_{id}"')
        return html[start : html.index("</details>", start)]

    def text(self, id: int = 100) -> str:
        return " ".join(unescape(re.sub(r"<[^>]+>", " ", self.thread(id).partition(">")[2])).split())


class ShowTests(ThreadCase):
    def test_every_comment_is_shown_with_its_line(self) -> None:
        self.github.discuss(7, 100, "bob", "Why <em>new</em>?")
        self.github.discuss(7, 100, "carol", "Same question")
        self.github.discuss(7, 100, "bob", "Anyone?")
        thread = self.thread()
        self.assertIn('data-file="app.py" data-side="RIGHT" data-line="11" open', thread)
        self.assertIn('<div class="markdown"><p>Why <em>new</em>?</p></div>', thread)
        self.assertEqual(re.findall(r"@(\w+)</strong> <time", thread), ["bob", "carol", "bob"])
        self.assertIn('href="https://github.com/acme/app/pull/7#discussion_r100"', thread)
        self.assertIn("1 thread, ", self.details())

    def test_a_range_a_file_and_the_old_version(self) -> None:
        self.github.discuss(7, 100, "bob", "x", startLine=10, startDiffSide="RIGHT")
        self.github.discuss(7, 200, "bob", "x", line=None, originalLine=None)
        self.github.discuss(7, 300, "bob", "x", line=30, diffSide="LEFT")
        self.assertIn("On lines 10 to 11", self.text(100))
        self.assertIn("On the whole file", self.text(200))
        self.assertIn("On line 30 of the old version", self.text(300))
        self.assertIn('data-side="LEFT" data-line="30"', self.thread(300))

    def test_a_resolved_one_is_folded(self) -> None:
        self.github.discuss(7, 100, "bob", "x", isResolved=True)
        self.assertNotIn(" open>", self.thread())
        self.assertIn("Resolved", self.text())
        self.assertIn("Unresolve on GitHub", self.text())
        self.assertIn("1 thread, all resolved", self.details())

    def test_an_outdated_one_shows_the_code_it_was_on(self) -> None:
        self.github.discuss(7, 100, "bob", "x", line=None, isOutdated=True)
        self.assertIn("Was on line 11 Outdated", self.text())
        self.assertIn("<pre> line 9\n line 10\n-line 11\n+new</pre>", self.thread())
        self.assertNotIn("data-line", self.thread())

    def test_what_was_not_read_is_said(self) -> None:
        self.github.discuss(7, 100, "bob", "x")
        self.github.details[7]["reviewThreads"]["totalCount"] = 140
        self.github.details[7]["reviewThreads"]["nodes"][0]["comments"]["totalCount"] = 103
        self.assertIn("Only the first 1 were read", self.details())
        self.assertIn("102 more comments on GitHub", self.text())

    def test_they_are_there_at_once_when_fetched_ahead(self) -> None:
        self.github.discuss(7, 100, "bob", "Ahead of time")
        self.github.nodes[7]["updatedAt"] = self.github.details[7]["updatedAt"] = "2026-12-24T10:00:00Z"
        self.refresh()
        self.github.down = "offline"
        self.assertIn("Ahead of time", self.get("/review/acme/app/7")[1])

    def test_yours_that_wait_on_github_are_left_out(self) -> None:
        self.github.discuss(7, 100, ME, "Not sent")
        self.github.details[7]["reviewThreads"]["nodes"][0]["comments"]["nodes"][0]["state"] = "PENDING"
        self.assertNotIn("Not sent", self.details())
        self.github.discuss(7, 200, "bob", "Sent", isResolved=True)
        self.assertIn("1 thread, all resolved.", self.details())
        self.assertNotIn("were read", self.details())
        self.github.details[7]["reviewThreads"]["totalCount"] = 140
        self.assertIn("Only the first 1 were read", self.details())

    def test_a_deleted_account_and_a_name_with_html(self) -> None:
        self.github.discuss(7, 100, "bob", "x", path='<img src="x">.py')
        self.github.details[7]["reviewThreads"]["nodes"][0]["comments"]["nodes"][0]["author"] = None
        self.assertIn("@ghost", self.text())
        self.assertNotIn("<img", self.thread())


class BecameTests(ThreadCase):
    def outdate(self, id: int = 100, **more: Any) -> None:
        """A thread on line 11, "new", that GitHub says is outdated."""
        self.github.discuss(7, id, "bob", "Why?", **{"line": None, "isOutdated": True} | more)

    def push(self, files: Files, onto: str | None = None) -> None:
        """Adds a commit to the pull request, or to `onto`."""
        self.origin.git("switch", "-q", "--detach", onto or self.head)
        self.head = self.origin.open_pull(7, self.origin.commit(files))
        self.origin.git("switch", "-q", "main")
        self.github.nodes[7]["headRefOid"] = self.github.details[7]["headRefOid"] = self.head
        self.refresh()
        self.base = shown_query(self.diff(7)).split("base=")[1][:40]

    def became(self, id: int = 100) -> str | None:
        self.details()  # The page reads them first.
        status, body = self.get(f"/review/acme/app/7/became?base={self.base}&old={self.base}&new={self.head}")
        self.assertEqual(status, 200, body)
        html = json.loads(body).get(f"PRRT_{id}")
        return html if html is None else unescape(re.sub(r"</(?:ins|del|span|p|pre)>", "\n", html).replace("<pre>", "").replace("<span>", "").replace('<p class="none">', ""))

    def test_what_replaced_its_lines_is_shown(self) -> None:
        self.outdate()
        self.push({"app.py": "first\n" + NEW.replace("new\n", "newer <b>\nand more\n")})
        self.assertEqual(self.became(), (
            "What changed there since, now from line 12:\n line 8\n line 9\n line 10\n<del>-new\n<ins>+newer <b>\n<ins>+and more\n line 11b\n line 12\n line 13\n\n"
        ))

    def test_another_change_nearby_is_left_out(self) -> None:
        self.outdate()
        self.push({"app.py": NEW.replace("new\n", "").replace("line 13\n", "13\n")})
        self.assertEqual(self.became(), "What changed there since:\n line 8\n line 9\n line 10\n<del>-new\n line 11b\n line 12\n\n")

    def test_lines_added_right_beside_it_count(self) -> None:
        self.outdate()
        self.push({"app.py": NEW.replace("new\n", "check\nnew\n")})
        self.assertIn("<ins>+check\n new\n", self.became() or "")

    def test_a_range(self) -> None:
        self.outdate(originalStartLine=11, originalLine=13)
        self.push({"app.py": NEW.replace("line 11b\n", "").replace("line 12\n", "12\n")})
        self.assertIn(" new\n<del>-line 11b\n<del>-line 12\n<ins>+12\n", self.became() or "")

    def test_the_same_lines(self) -> None:
        self.outdate()
        self.push({"app.py": NEW.replace("line 40\n", "last\n")})
        self.assertEqual(self.became(), " line 9\n line 10\n-line 11\n+new\nThese lines are still the same.\n")
        self.push({"app.py": NEW, "other.py": "x\n"})
        self.assertIn("still the same", self.became() or "")

    def test_a_renamed_and_a_deleted_file(self) -> None:
        self.outdate()
        self.push({"app.py": None, "main.py": NEW.replace("new\n", "newer\n")})
        self.assertIn("<del>-new\n<ins>+newer\n", self.became() or "")
        self.push({"main.py": None})
        self.assertIn("The file was deleted since.", self.became() or "")

    def test_after_a_force_push(self) -> None:
        self.outdate()
        self.push({"app.py": NEW.replace("new\n", "newer\n")}, onto="main")
        self.assertIn("<del>-new\n<ins>+newer\n", self.became() or "")

    def test_a_commit_that_is_gone(self) -> None:
        self.outdate()
        self.github.details[7]["reviewThreads"]["nodes"][0]["first"]["nodes"][0]["originalCommit"] = {"oid": "a" * 40}
        self.push({"app.py": OLD})
        self.assertEqual(self.became(), " line 9\n line 10\n-line 11\n+new\nGitHub no longer has the commit it was written on.\n")
        self.github.details[7]["reviewThreads"]["nodes"][0]["first"]["nodes"][0]["originalCommit"] = None
        self.assertIn("no longer has the commit", self.became() or "")

    def test_a_file_it_never_changed_is_left_alone(self) -> None:
        self.outdate(path="base.py", originalLine=1)
        self.origin.commit({"base.py": "one\n"})
        self.push({"app.py": NEW}, onto="main")
        self.assertIsNone(self.became())  # The pull request changes no such file, then or now.

    def test_a_long_change_is_cut(self) -> None:
        self.outdate()
        self.push({"app.py": NEW.replace("new\n", "".join(f"new {number}\n" for number in range(50)))})
        became = self.became() or ""
        self.assertIn("+new 39\n", became)
        self.assertNotIn("+new 40\n", became)
        self.assertIn("10 more lines changed there.", became)
        self.push({"app.py": "nothing\n"})
        self.assertIn("line 13\n", became := self.became() or "")
        self.assertNotIn("line 14\n", became)
        self.assertIn("33 more lines changed there.", became)

    def test_the_others_stay_as_they_are(self) -> None:
        self.github.discuss(7, 100, "bob", "Not outdated")
        self.outdate(200, diffSide="LEFT")
        self.outdate(300, originalLine=None)
        self.push({"app.py": OLD})
        self.assertEqual([self.became(id) for id in (100, 200, 300)], [None, None, None])


class AnswerTests(ThreadCase):
    def setUp(self) -> None:
        super().setUp()
        self.github.discuss(7, 100, ME, "Why?")
        self.github.discuss(7, 100, "bob", "Because")
        self.refresh()

    def reply(self, body: str = "I see", **more: Any) -> tuple[int, dict[str, Any]]:
        return self.say(body, 100, **more)

    def resolve(self, resolved: bool = True) -> tuple[int, dict[str, Any]]:
        return self.post("/review/acme/app/7/resolve", {"thread": "PRRT_100", "resolved": resolved})

    def test_a_reply_is_sent_and_the_row_follows(self) -> None:
        self.assertIn("1 reply to you", self.get("/?view=reviews")[1])
        self.assertEqual(self.reply(), (200, {}))
        self.assertEqual(self.github.sent, [{"path": "repos/acme/app/pulls/7/comments/100/replies", "body": "I see"}])
        self.assertIn("I see", self.text())
        self.assertNotRegex(self.get("/?view=reviews")[1], r"\d repl(y|ies) to you")

    def test_it_is_resolved_and_unresolved(self) -> None:
        self.assertEqual(self.resolve(), (200, {}))
        self.assertIn("Resolved", self.text())
        self.assertNotRegex(self.get("/?view=reviews")[1], r"\d repl(y|ies) to you")
        self.assertEqual(self.resolve(False), (200, {}))
        self.assertNotIn("Resolved", self.text())
        self.assertEqual([sent["operation"] for sent in self.github.sent], ["Resolve", "Unresolve"])

    def test_a_reply_is_kept_until_it_is_sent(self) -> None:
        self.save("PRRT_100", "I se")
        self.serve()
        self.assertEqual(self.drafts()["texts"], {"PRRT_100": "I se"})
        self.assertIn("1 unsent comment<", self.get("/?view=reviews")[1])
        self.github.refusal = "Thread is locked"
        self.assertEqual(self.reply(), (409, {"error": "GitHub refused it: Thread is locked"}))
        self.assertEqual(self.drafts()["texts"], {"PRRT_100": "I see"})
        self.github.refusal = None
        self.reply()
        self.assertEqual(self.drafts()["texts"], {})

    def test_a_reply_that_is_there_when_githubs_answer_is_lost_counts_as_sent(self) -> None:
        self.lose("replies")
        self.assertEqual(self.reply(), (200, {}))
        self.assertEqual((len(self.github.sent), self.drafts()["texts"]), (1, {}))
        self.assertNotRegex(self.get("/?view=reviews")[1], r"\d repl(y|ies) to you")

    def test_a_reply_that_cannot_be_found_is_kept_and_can_be_sent_again(self) -> None:
        self.github.discuss(7, 100, ME, "I see")  # The same words, from GitHub's page.
        self.github.discuss(7, 200, "bob", "Another thread")
        self.lose("replies", arrives=False)
        self.github.meanwhile = lambda: self.github.discuss(7, 200, ME, "I see")
        self.assertEqual(self.reply(), (409, {"error": UNANSWERED}))
        self.assertEqual((self.github.sent, self.drafts()["texts"]), ([], {"PRRT_100": "I see"}))
        self.github.lost_answer = None
        self.assertEqual(self.reply(), (200, {}))
        self.assertEqual((len(self.github.sent), self.drafts()["texts"]), (1, {}))

    def test_resolving_that_fails(self) -> None:
        self.github.refusal = "Resource not accessible"
        self.assertEqual(self.resolve(), (409, {"error": "GitHub refused it: Resource not accessible"}))

    def test_sending_a_review_keeps_replies(self) -> None:
        self.save("PRRT_100", "Later")
        self.assertEqual(self.send(summary="x")[0], 200)
        self.assertEqual(self.drafts()["texts"], {"PRRT_100": "Later"})

    def test_nothing_is_sent_without_a_text_or_the_token(self) -> None:
        self.assertEqual(self.reply(" ")[0], 409)
        self.assertEqual(self.reply(comment="../x")[0], 400)
        self.assertEqual(self.fetch("POST", "/review/acme/app/7/reply", None, {})[0], 403)
        self.assertEqual(self.github.sent, [])

    def test_the_list_opens_the_review_at_the_thread(self) -> None:
        self.assertIn('href="/review/acme/app/7#discussion_r101"', self.get("/?view=reviews")[1])
        self.assertIn('id="discussion_r101"', self.thread())

    def test_the_code_is_still_shown_without_them(self) -> None:
        self.github.down = "offline"
        self.assertIn(NEW.splitlines()[10], self.diff(7))
