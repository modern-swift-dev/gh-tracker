"""The conversation: what was said about a pull request as a whole, and your comment."""

from __future__ import annotations

import json
import re
from html import unescape
from typing import Any

from .review_case import ME, ReviewCase
from .test_drafts import DraftCase

UNANSWERED = "GitHub didn’t answer, and what you wrote can’t be found there. It may still show: look there before you send it again."


class ConversationCase(DraftCase):
    def html(self) -> str:
        status, body = self.get("/review/acme/app/7/details")
        self.assertEqual(status, 200, body)
        html = str(json.loads(body)["details"])
        return html[html.index("<h2>Conversation") :]

    def text(self) -> str:
        return " ".join(unescape(re.sub(r"<[^>]+>", " ", self.html())).split())

    def saved(self) -> str:
        """Your comment, as a page that opens gets it."""
        return str(json.loads(self.get("/review/acme/app/7/drafts")[1])["texts"].get("comment", ""))


class ReadTests(ConversationCase):
    def test_comments_and_reviews_are_in_order_with_their_verdicts(self) -> None:
        self.github.converse(7, "bob", "Ready <em>now</em>")
        self.github.converse(7, "carol", "Not yet", "CHANGES_REQUESTED")
        self.github.converse(7, "bob", "Fixed")
        self.github.converse(7, "carol", "", "APPROVED")
        self.github.converse(7, "dave", "Old doubts", "DISMISSED")
        self.github.converse(7, "erin", "Fine by me", "COMMENTED")
        html = self.html()
        self.assertEqual(re.findall(r"@(\w+)</strong> (?:<span class=\"verdict [^>]*>([a-z, ]*))?", html), [
            ("bob", ""), ("carol", "requested changes"), ("bob", ""), ("carol", "approved"), ("dave", "reviewed, since dismissed"), ("erin", "reviewed"),
        ])
        self.assertEqual(html.count("<time"), 6)
        self.assertIn('<div class="markdown"><p>Ready <em>now</em></p></div>', html)
        self.assertIn('href="https://github.com/acme/app/pull/7#pullrequestreview-501"', html)

    def test_reviews_that_only_hold_comments_on_lines_are_left_out(self) -> None:
        self.github.converse(7, "carol", "", "COMMENTED")
        self.assertIn("Nobody said anything yet", self.text())

    def test_bots_are_told_apart(self) -> None:
        self.github.converse(7, "coverage", "91%", is_bot=True)
        self.github.converse(7, "bob", "Nice")
        html = self.html()
        self.assertEqual(html.count('class="by-bot"'), 1)
        self.assertIn("@coverage Bot", self.text())
        self.assertIn("1 from a bot", self.text())

    def test_what_was_not_read_is_said(self) -> None:
        self.github.converse(7, "bob", "Nice")
        self.assertNotIn("Older ones", self.text())
        self.github.details[7]["comments"]["totalCount"] = 130
        self.assertIn("Older ones are on GitHub", self.text())
        self.assertIn('href="https://github.com/acme/app/pull/7"', self.html())

    def test_it_is_there_at_once_when_fetched_ahead(self) -> None:
        self.github.converse(7, "bob", "Ahead of time")
        self.github.nodes[7]["updatedAt"] = self.github.details[7]["updatedAt"] = "2026-12-24T10:00:00Z"
        self.refresh()
        self.github.down = "offline"
        self.assertIn("Ahead of time", self.get("/review/acme/app/7")[1])

    def test_the_list_opens_the_review_at_the_comment(self) -> None:
        self.github.converse(7, ME, "Why?")
        anchor = self.github.converse(7, "bob", f"Because, @{ME}")
        self.refresh()
        self.assertIn(f'href="/review/acme/app/7#{anchor}"', self.get("/?view=reviews")[1])
        self.assertIn(f'id="{anchor}"', self.html())


class AnswerTests(ConversationCase):
    def test_a_comment_is_sent_and_the_row_follows(self) -> None:
        self.github.converse(7, ME, "Why?")
        self.github.converse(7, "bob", f"Because, @{ME}")
        self.refresh()
        self.assertIn("Because", self.get("/?view=reviews")[1])
        self.assertEqual(self.save("comment", "Than")[0], 200)
        self.assertEqual((self.saved(), self.github.sent), ("Than", []))
        self.assertEqual(self.say("Thanks"), (200, {}))
        self.assertEqual(self.github.sent, [{"path": "repos/acme/app/issues/7/comments", "body": "Thanks"}])
        self.assertIn(f"@{ME}", self.text())
        self.assertEqual(self.saved(), "")
        self.assertNotIn("Because", self.get("/?view=reviews")[1])

    def test_it_is_kept_until_it_is_sent(self) -> None:
        self.github.refusal = "This conversation is locked"
        status, answer = self.say("Thanks")
        self.assertEqual(status, 409)
        self.assertIn("This conversation is locked", answer["error"])
        self.serve()
        self.assertEqual(self.saved(), "Thanks")

    def test_nothing_is_sent_without_a_text_or_the_token(self) -> None:
        self.assertEqual(self.say(" \n")[0], 409)
        self.assertEqual(self.fetch("POST", "/review/acme/app/7/comment", {}, {"body": "x"})[0], 403)
        self.assertEqual(self.github.sent, [])

    def test_one_that_is_there_when_githubs_answer_is_lost_counts_as_sent(self) -> None:
        self.lose("comments")
        self.github.reads_before_sent_shows = 1
        self.assertEqual(self.say("Thanks\n"), (200, {}))
        self.assertEqual((len(self.github.sent), self.saved()), (1, ""))

    def test_one_that_cannot_be_found_is_kept_and_can_be_sent_again(self) -> None:
        self.refresh()
        self.github.converse(7, ME, "Thanks")  # The same words, from GitHub's page.
        self.lose("comments", arrives=False)
        self.github.meanwhile = lambda: (self.github.converse(7, "bob", "Thanks"), self.github.converse(7, ME, "Anyone?"))
        self.assertEqual(self.say("Thanks"), (409, {"error": UNANSWERED}))
        self.assertEqual((self.github.sent, self.saved()), ([], "Thanks"))
        self.assertIn("Anyone?", str(self.store.snapshot().items))  # It was read again.
        self.github.lost_answer = None
        self.assertEqual(self.say("Thanks"), (200, {}))
        self.assertEqual((len(self.github.sent), self.saved()), (1, ""))


class PreviewTests(ReviewCase):
    """What the Preview of a box shows, which GitHub renders and nothing keeps."""

    def preview(self, repo: str, text: str) -> tuple[int, dict[str, Any]]:
        return self.post("/preview", {"repo": repo, "text": text})

    def test_github_renders_it_as_it_would_in_that_repository(self) -> None:
        self.assertEqual(self.preview("acme/app", "See #1 <b>now</b>"), (200, {"html": '<div class="markdown"><p dir="auto">See #1 &lt;b&gt;now&lt;/b&gt;</p></div>'}))
        self.assertEqual(self.github.rendered, [{"mode": "gfm", "context": "acme/app", "text": "See #1 <b>now</b>"}])
        self.assertEqual(self.github.sent, [])

    def test_without_a_repository_it_has_no_context(self) -> None:
        self.assertEqual(self.preview("", "Hi")[0], 200)
        self.assertEqual(self.github.rendered, [{"mode": "gfm", "text": "Hi"}])

    def test_a_refusal_and_a_lost_answer_say_why(self) -> None:
        self.github.unrendered = "The text is too large"
        self.assertEqual(self.preview("acme/app", "Hi"), (409, {"error": "GitHub refused it: The text is too large"}))
        self.github.down = "gh: timeout"
        self.assertEqual(self.preview("acme/app", "Hi"), (502, {"error": "GitHub didn’t answer: gh: timeout"}))

    def test_a_refusal_that_only_gh_can_put_in_words_is_said_without_its_prefix(self) -> None:
        self.github.unrendered = "This API renders Markdown text up to 400 KB in size. The requested text is too large to render via the API."
        # What GitHub answers to a text that long names errors without a message.
        too_long = {"message": self.github.unrendered, "errors": [{"resource": "Markdown", "field": "data", "code": "too_large"}], "status": "403"}
        for output in (b"<html>Too large</html>", json.dumps(too_long).encode()):
            with self.subTest(output=output):
                self.github.unrendered_output = output
                self.assertEqual(self.preview("acme/app", "Hi"), (409, {"error": f"GitHub refused it: {self.github.unrendered} (HTTP 403)"}))

    def test_only_gh_trackers_pages_can_ask(self) -> None:
        self.assertEqual(self.fetch("POST", "/preview", {}, {"repo": "acme/app", "text": "Hi"})[0], 403)
        self.assertEqual(self.preview("../app", "Hi")[0], 400)
        self.assertEqual(self.post("/preview", {"text": "Hi"})[0], 400)
        self.assertEqual(self.github.rendered, [])
