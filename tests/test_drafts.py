"""Comments you write on a pull request: kept by the server until they are sent, as one review."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from typing import Any
from unittest import mock
from urllib.parse import quote

from ghtracker.config import ROOT
from ghtracker.github.command import FetchError

from .review_case import ME, Files, ReviewCase, shown_query

OLD = "".join(f"line {number}\n" for number in range(1, 41))
# Lines 10 and 11 become 10, new and 11b; line 30 goes.
NEW = OLD.replace("line 11\n", "new\nline 11b\n").replace("line 30\n", "")
Place = tuple[str, int]
LOST = "Could not run gh: timed out after 120 seconds"


class DraftCase(ReviewCase):
    def setUp(self) -> None:
        super().setUp()
        self.origin.commit({"app.py": OLD, "logo.png": b"\x89PNG\0old"})
        self.head = self.origin.open_pull(7, self.origin.commit_aside({"app.py": NEW, "logo.png": b"\x89PNG\0new"}))
        self.add_pull(7, self.head)
        self.refresh()
        self.base = shown_query(self.diff(7)).split("base=")[1][:40]

    def write(self, body: str, start: Place | None = ("RIGHT", 11), end: Place | None = None, id: int = 1, path: str = "app.py", number: int = 7, **more: Any) -> tuple[int, dict[str, Any]]:
        """Writes a comment on a line, a range, or the whole file without a start. As a page that shows what is saved,
        unless `was` says otherwise."""
        lines = {"start": dict(zip(("side", "line"), start)), "end": dict(zip(("side", "line"), end or start))} if start else None
        request = {"id": f"{id:032x}", "file": quote(path, safe=""), "lines": lines, "body": body, "base": self.base, "commit": self.head}
        if "was" not in more:
            more["was"] = [next((comment["body"] for comment in self.drafts(number)["comments"] if comment["id"] == request["id"]), "")]
        return self.post(f"/review/acme/app/{number}/draft", request | more)

    def drafts(self, number: int = 7, query: str = "") -> dict[str, Any]:
        status, body = self.get(f"/review/acme/app/{number}/drafts{query}")
        self.assertEqual(status, 200)
        return json.loads(body)  # type: ignore[no-any-return]

    def bodies(self) -> list[str]:
        return [comment["body"] for comment in self.drafts()["comments"]]

    def send(self, verdict: str = "COMMENT", summary: str = "", **more: Any) -> tuple[int, dict[str, Any]]:
        seen = {comment["id"]: comment["body"] for comment in self.drafts()["comments"]}
        return self.post("/review/acme/app/7/send", {"verdict": verdict, "summary": summary, "comments": seen, "was": [self.drafts()["texts"].get("summary", "")], "base": self.base, "commit": self.head} | more)

    def say(self, body: str, thread: int | None = None, **more: Any) -> tuple[int, dict[str, Any]]:
        """Sends a general comment, or a reply to that thread. As a page that has read what is saved."""
        about = f"PRRT_{thread}" if thread else "comment"
        request = {"body": body, "was": [self.drafts()["texts"].get(about, "")]} | ({"thread": about, "comment": thread} if thread else {})
        return self.post(f"/review/acme/app/7/{'reply' if thread else 'comment'}", request | more)

    def save(self, about: str, body: str, *was: str) -> tuple[int, dict[str, Any]]:
        """Saves a text as a page that has read `was`, or nothing."""
        return self.post("/review/acme/app/7/text", {"about": about, "body": body, "was": was or [""]})

    def push(self, files: Files) -> None:
        """Forced: the new commit doesn't have the last one."""
        self.head = self.origin.open_pull(7, self.origin.commit_aside(files))
        self.github.nodes[7]["headRefOid"] = self.github.details[7]["headRefOid"] = self.head
        self.refresh()
        self.base = shown_query(self.diff(7)).split("base=")[1][:40]

    def lose(self, *writes: str, arrives: bool = True, answer: str | FetchError = LOST) -> None:
        """Loses GitHub's answer to those, which it took all the same if they arrived."""
        self.github.lost, self.github.lost_answer, self.github.arrives = set(writes), answer, arrives


class WriteTests(DraftCase):
    def test_a_line_is_commented_on(self) -> None:
        at = {"start": {"side": "RIGHT", "line": 11}, "end": {"side": "RIGHT", "line": 11}, "code": ["new"], "base": self.base, "commit": self.head}
        self.assertEqual(self.write("Why?"), (200, at))
        self.assertEqual(self.drafts()["comments"], [{
            "id": f"{1:032x}", "file": "app.py", "name": "app.py", "body": "Why?", "isLost": False,
        } | at])

    def test_where_github_takes_none(self) -> None:
        status, answer = self.write("x", ("RIGHT", 20))
        self.assertEqual(status, 409)
        self.assertIn("changed lines", answer["error"])
        self.assertEqual(self.drafts()["comments"], [])

    def test_a_whole_file(self) -> None:
        self.assertEqual(self.write("Too dark", None, path="logo.png"), (200, {"start": None, "end": None, "code": [], "base": self.base, "commit": self.head}))
        self.assertEqual(self.write("x", None, path="README.md", id=2)[0], 409)
        self.assertEqual([(comment["name"], comment["start"]) for comment in self.drafts()["comments"]], [("logo.png", None)])

    def test_the_text_changes_and_the_order_stays(self) -> None:
        self.write("One")
        self.write("Two", id=2)
        self.write("One, longer")
        self.assertEqual(self.bodies(), ["One, longer", "Two"])

    def test_an_empty_text_deletes_it(self) -> None:
        self.assertEqual(self.write("")[1]["code"], ["new"])  # Asked for before anything is written.
        self.assertEqual(self.bodies(), [])
        self.write("x")
        self.write(" \n")
        self.assertEqual(self.bodies(), [])
        self.assertNotIn("unsent", self.get("/?view=reviews")[1])

    def test_they_survive_a_restart(self) -> None:
        self.write("é ✓ \"quoted\"\n```suggestion\nnew\n```")
        self.save("summary", "So far so good")
        self.serve()
        self.assertEqual((self.bodies(), self.drafts()["texts"]), (["é ✓ \"quoted\"\n```suggestion\nnew\n```"], {"summary": "So far so good"}))

    def test_a_name_that_is_not_text(self) -> None:
        name = b"caf\xe9.txt".decode("utf-8", "surrogateescape")
        self.origin.git("update-index", "--add", "--cacheinfo", f"100644,{self.origin.git('hash-object', '-w', '--stdin', stdin=b'x' + bytes([10]))},{name}")
        self.head = self.origin.open_pull(8, self.origin.git("commit-tree", self.origin.git("write-tree"), "-p", self.origin.head, "-m", "x"))
        self.add_pull(8, self.head)
        self.refresh()
        self.assertEqual(self.write("x", ("RIGHT", 1), number=8, file="caf%E9.txt")[0], 200)
        self.assertEqual(self.drafts(8)["comments"][0]["file"], "caf%E9.txt")

    def test_a_text_changed_in_another_tab_is_not_replaced(self) -> None:
        self.assertEqual(self.save("summary", "Hm"), (200, {}))
        status, answer = self.save("summary", "Typed elsewhere")
        self.assertEqual(status, 409)
        self.assertIn("another tab", answer["error"])
        self.assertEqual(self.drafts()["texts"], {"summary": "Hm"})
        self.assertEqual(self.save("summary", "Hmm", "", "Hm")[0], 200)  # One of those it sent, whichever came last.
        self.assertEqual(self.save("summary", " ", "Hmm")[0], 200)
        self.assertEqual(self.save("summary", "Again", " ")[0], 200)

    def test_malformed_requests(self) -> None:
        self.assertEqual(self.send(comments=["x"])[0], 400)
        self.assertEqual(self.write("x", id=1, commit="--help")[0], 400)
        self.assertEqual(self.write("x", ("MIDDLE", 1))[0], 400)
        self.assertEqual(self.post("/review/acme/app/7/draft", {"id": "../x"})[0], 400)
        self.assertEqual(self.fetch("POST", "/review/acme/app/7/draft", None, {})[0], 403)

    def test_they_are_not_in_what_make_clean_deletes_and_git_ignores_them(self) -> None:
        from ghtracker.server import BUILD_DIR, DATABASE
        self.assertFalse(DATABASE.is_relative_to(BUILD_DIR))
        self.assertEqual(subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-q", str(DATABASE)]).returncode, 0)


class SendTests(DraftCase):
    def test_comments_on_lines_go_in_one_request(self) -> None:
        self.write("Why?")
        self.write("Both", ("LEFT", 11), ("RIGHT", 12), id=2)
        self.save("summary", "Two things")
        self.assertEqual(self.send("REQUEST_CHANGES", "Two things")[0], 200)
        self.assertEqual(self.github.sent, [{"path": "repos/acme/app/pulls/7/reviews", "commit_id": self.head, "event": "REQUEST_CHANGES", "body": "Two things", "comments": [
            {"path": "app.py", "body": "Why?", "side": "RIGHT", "line": 11},
            {"path": "app.py", "body": "Both", "side": "RIGHT", "line": 12, "start_side": "LEFT", "start_line": 11},
        ]}])
        self.assertEqual(self.drafts(), {"texts": {}, "comments": []})

    def test_comments_on_files_go_through_a_pending_review(self) -> None:
        self.write("Too dark", None, path="logo.png")
        self.write("Both", ("RIGHT", 10), ("RIGHT", 12), id=2)
        self.assertEqual(self.send("APPROVE", "Fine")[0], 200)
        self.assertEqual(self.github.sent, [{
            "pull": "PR_7", "commit": self.head, "event": "APPROVE", "body": "Fine", "files": [{"path": "logo.png", "body": "Too dark"}],
            "threads": [{"path": "app.py", "body": "Both", "side": "RIGHT", "line": 12, "startSide": "RIGHT", "startLine": 10}],
        }])
        self.assertEqual(self.bodies(), [])

    def test_a_comment_is_enough_without_a_summary(self) -> None:
        self.assertEqual(self.send()[0], 409)
        self.write("Why?")
        self.assertEqual(self.send()[0], 200)

    def test_they_are_kept_when_it_fails(self) -> None:
        self.write("Why?")
        self.save("summary", "Hm")
        self.github.refusal = "Pull request review thread line must be part of the diff"
        status, answer = self.send(summary="Hm")
        self.assertEqual((status, answer["error"]), (409, "GitHub refused it: Pull request review thread line must be part of the diff"))
        self.assertEqual((self.bodies(), self.drafts()["texts"]), (["Why?"], {"summary": "Hm"}))

    def test_a_step_that_fails_leaves_no_pending_review(self) -> None:
        self.write("Too dark", None, path="logo.png")
        for step in ("Start", "CommentOnFile", "Submit"):
            self.github.refusal, self.github.refused = "Something went wrong", step
            status, answer = self.send(summary="x")
            self.assertEqual((status, answer["error"]), (409, "GitHub refused it: Something went wrong"), step)
            self.assertIsNone(self.github.pending, step)
        self.assertEqual((self.github.sent, self.bodies()), ([], ["Too dark"]))

    def test_a_file_github_does_not_take_a_comment_on(self) -> None:
        self.head = self.origin.open_pull(7, self.origin.commit_aside({"refused.png": b"\0"}))
        self.github.nodes[7]["headRefOid"] = self.github.details[7]["headRefOid"] = self.head
        self.refresh()
        self.write("x", None, path="refused.png")
        status, answer = self.send()
        self.assertEqual((status, self.github.sent, self.github.pending), (409, [], None))
        self.assertIn("refused.png", answer["error"])


    def test_only_what_the_page_shows_is_sent(self) -> None:
        self.write("Why?")
        seen = {comment["id"]: comment["body"] for comment in self.drafts()["comments"]}
        self.write("From another tab", id=2)
        for shown in (seen, {}, seen | {f"{2:032x}": "Edited since"}):
            status, answer = self.send(comments=shown)
            self.assertEqual((status, answer["isStale"], self.github.sent), (409, True, []))
            self.assertIn("another tab", answer["error"])
        self.assertEqual(self.bodies(), ["Why?", "From another tab"])
        self.assertEqual(self.send()[0], 200)

    def test_another_summary_than_the_one_sent_is_kept(self) -> None:
        self.save("summary", "Longer, from another tab")
        self.assertEqual(self.send(summary="Fine")[0], 200)
        self.assertEqual(self.drafts()["texts"], {"summary": "Longer, from another tab"})


UNANSWERED = "GitHub didn’t answer, and your review can’t be found there. It may still show: look there before you send it again."


class LostAnswerTests(DraftCase):
    """GitHub's answer doesn't come back, and it may have taken the review all the same."""

    def test_a_review_that_is_there_counts_as_sent(self) -> None:
        self.write("Why?")
        self.save("summary", "Hm")
        self.lose("reviews")
        self.assertEqual(self.send(summary="Hm"), (200, {"next": None}))
        self.assertEqual((len(self.github.sent), self.drafts()), (1, {"texts": {}, "comments": []}))
        self.assertNotIn('id="lane-review"', self.get("/?view=reviews")[1])

    def test_one_with_comments_on_files_counts_as_sent_too(self) -> None:
        for lost in ("Submit", "Start"):
            with self.subTest(lost):
                self.github.sent.clear()
                self.write("Too dark", None, path="logo.png")
                self.lose(lost)
                self.assertEqual(self.send("APPROVE", "Fine")[0], 200)
                self.assertEqual((len(self.github.sent), self.bodies(), self.github.pending), (1, [], None))

    def test_one_that_cannot_be_found_is_kept_and_can_be_sent_again(self) -> None:
        for path, start, writes in (("app.py", ("RIGHT", 11), ["reviews"]), ("logo.png", None, ["Start"]), ("logo.png", None, ["CommentOnFile"]), ("logo.png", None, ["Submit"])):
            with self.subTest(writes):
                self.github.sent.clear()
                self.write("Why?", start, path=path)
                self.save("summary", "Hm")
                self.lose(*writes, arrives=False)
                status, answer = self.send(summary="Hm")
                self.assertEqual((status, answer["error"]), (409, UNANSWERED))
                self.assertEqual((self.github.sent, self.github.pending, self.bodies(), self.drafts()["texts"]), ([], None, ["Why?"], {"summary": "Hm"}))
                self.github.lost_answer = None
                self.assertEqual(self.send(summary="Hm")[0], 200)
                self.assertEqual((len(self.github.sent), self.bodies()), (1, []))

    def test_github_can_be_slow_to_show_it(self) -> None:
        self.write("Why?")
        self.lose("reviews")
        self.github.reads_before_sent_shows = 2
        self.assertEqual(self.send()[0], 200)

    def test_an_older_review_is_not_mistaken_for_it(self) -> None:
        self.assertEqual(self.send("APPROVE", "Fine")[0], 200)
        self.github.converse(7, "bob", "Good", "APPROVED")
        self.lose("reviews", arrives=False)
        self.assertEqual(self.send("APPROVE", "Fine")[1]["error"], UNANSWERED)
        self.github.converse(7, "bob", "Fine", "APPROVED")
        self.assertEqual(self.send("APPROVE", "Fine")[1]["error"], UNANSWERED)

    def test_another_review_sent_meanwhile_is_not_mistaken_for_it(self) -> None:
        self.lose("reviews", arrives=False)
        self.github.meanwhile = lambda: self.github.converse(7, ME, "From GitHub", "APPROVED")
        self.assertEqual(self.send("APPROVE", "Fine")[1]["error"], UNANSWERED)

    def test_neither_is_what_you_answered_in_a_thread_meanwhile(self) -> None:
        """GitHub makes a review of it, without a summary."""
        self.write("Why?")
        self.lose("reviews", arrives=False)
        self.github.meanwhile = lambda: self.github.converse(7, ME, "", "COMMENTED", on_lines=("Because",))
        self.assertEqual(self.send()[1]["error"], UNANSWERED)
        self.assertEqual(self.bodies(), ["Why?"])

    def test_a_pending_review_is_left_when_nobody_knows_if_it_was_submitted(self) -> None:
        self.write("Too dark", None, path="logo.png")
        self.lose("Submit", arrives=False)
        self.github.unreadable = "sent.graphql"
        self.assertEqual(self.send("APPROVE")[1]["error"], UNANSWERED)
        self.assertIsNotNone(self.github.pending)
        self.assertEqual(self.bodies(), ["Too dark"])

    def test_one_submitted_while_it_is_being_deleted_counts_as_sent(self) -> None:
        self.write("Too dark", None, path="logo.png")
        self.lose("Submit")
        self.github.reads_before_sent_shows = 4
        self.assertEqual(self.send("APPROVE")[0], 200)
        self.assertEqual((len(self.github.sent), self.bodies()), (1, []))

    def test_every_way_an_answer_is_lost(self) -> None:
        """gh gives no HTTP status with the errors of the GraphQL API, a timeout's included."""
        timeout = "Something went wrong while executing your query. This may be the result of a timeout, or it could be a GitHub bug."
        self.write("Too dark", None, path="logo.png")
        for lost in ("Could not run gh: timed out after 120 seconds", "gh: HTTP 502", FetchError(f"gh: {timeout}", json.dumps({"data": None, "errors": [{"message": timeout}]}).encode())):
            with self.subTest(lost):
                self.lose("Submit", arrives=False, answer=lost)
                self.assertEqual(self.send()[1]["error"], UNANSWERED)


class DamagedTests(DraftCase):
    """Never taken for an empty one: what is left of it would be overwritten."""

    def setUp(self) -> None:
        super().setUp()
        self.write("x")

    def test_the_list_names_it_and_shows_the_others(self) -> None:
        self.assertEqual(self.post("/review/acme/app/8/text", {"about": "summary", "body": "Hm", "was": [""]})[0], 200)
        self.rewrite("drafts", lambda content: json.dumps(json.loads(content) | {"title": "Merged since"}), 8)
        (content,) = self.rewrite("drafts", lambda content: content, 7)
        good = json.loads(content)
        for damaged, reason in (
            ('{"title": "Add', "It isn’t JSON: "), ("", "It isn’t JSON: "), ("[]", "It isn’t what gh-tracker saves."),
            (json.dumps(good | {"texts": []}), "It isn’t what gh-tracker saves."), (json.dumps(good | {"comments": [{"id": "1"}]}), "It isn’t what gh-tracker saves."),
            ("[" * 100_000, "It isn’t JSON"),
        ):
            self.rewrite("drafts", lambda _: damaged, 7)
            status, page = self.get("/?view=reviews")
            self.assertEqual(status, 200, damaged[:40])
            self.assertIn(f"Your draft on acme/app#7, in {self.database.path}, can’t be read. {reason}", page, damaged[:40])
            self.assertIn("https://github.com/acme/app/pull/7", page)
            self.assertIn("Merged since", page)
            self.assertNotIn("1 unsent comment</a>", page)
        self.rewrite("drafts", lambda _: b"{\xff}", 7)
        self.assertIn(f"Your draft on acme/app#7, in {self.database.path}, can’t be read. It isn’t UTF-8.", self.get("/?view=reviews")[1])
        self.rewrite("drafts", lambda _: content, 7)
        page = self.get("/?view=reviews")[1]
        self.assertNotIn("can’t be read", page)
        self.assertEqual(self.bodies(), ["x"])

    def test_its_review_says_so_and_leaves_it_as_it_is(self) -> None:
        self.damage("drafts")
        why = f"Your draft on acme/app#7, in {self.database.path}, can’t be read. It isn’t JSON: "
        status, page = self.get("/review/acme/app/7")
        self.assertEqual(status, 200)
        self.assertIn(why, page)
        self.assertIn("nothing you write here is saved", page)
        self.assertIn(why, json.loads(self.get("/review/acme/app/7/drafts")[1])["error"])
        whole = {"base": self.base, "commit": self.head}
        for status, answer in (
            self.write("y", was=["x"]), self.write("", was=["x"]), self.save("summary", "Hm"), self.save("summary", ""),
            self.post("/review/acme/app/7/comment", {"body": "Nice", "was": [""]}), self.post("/review/acme/app/7/reply", {"thread": "PRRT_100", "comment": 100, "body": "Why", "was": [""]}),
            self.post("/review/acme/app/7/send", {"verdict": "APPROVE", "summary": "", "was": [""], "comments": {}} | whole),
        ):
            self.assertEqual(status, 409)
            self.assertIn(why, answer["error"])
        self.assertEqual(self.github.sent, [])
        self.repair("drafts")
        self.assertNotIn("can’t be read", self.get("/review/acme/app/7")[1])
        self.assertEqual(self.bodies(), ["x"])
        self.assertEqual(self.write("y")[0], 200)

    def test_damaged_while_it_is_sent(self) -> None:
        run = self.github.run

        def damaging(command: tuple[str, ...], stdin: bytes | None = None) -> bytes:
            if "--method" in command:
                self.damage("drafts")
            return run(command, stdin)

        self.write("")
        self.save("PRRT_100", "Later")
        for path, body in (("comment", {"body": "Nice", "was": [""]}), ("send", {"verdict": "COMMENT", "summary": "Hm", "was": [""], "comments": {}, "base": self.base, "commit": self.head})):
            with mock.patch.object(self.github, "run", damaging):
                status, answer = self.post(f"/review/acme/app/7/{path}", body)
            self.assertEqual(status, 200, answer)
            self.repair("drafts")
            self.assertEqual(self.drafts()["texts"]["PRRT_100"], "Later")


BEING_SENT = "It is being sent already, maybe from another tab. Wait until that ends."


class OverlapTests(DraftCase):
    """Something is sent again while GitHub hasn't answered yet: it takes up to two minutes."""

    def setUp(self) -> None:
        super().setUp()
        self.github.discuss(7, 100, "bob", "Why?")
        self.github.discuss(7, 200, "bob", "And this?", line=12)

    def meanwhile(self, send: Callable[[], tuple[int, dict[str, Any]]]) -> list[tuple[int, dict[str, Any]]]:
        """Sends that once GitHub has what is sent next, and before it answers. Returns what it is answered, once it is."""
        answers: list[tuple[int, dict[str, Any]]] = []

        def once() -> None:
            self.github.on_write = lambda: None
            answers.append(send())

        self.github.on_write = once
        return answers

    def reply(self, thread: int = 100, body: str = "Because") -> tuple[int, dict[str, Any]]:
        return self.say(body, thread)

    def comment(self) -> tuple[int, dict[str, Any]]:
        return self.say("Nice")

    def test_only_one_reaches_github(self) -> None:
        def with_a_comment() -> tuple[int, dict[str, Any]]:
            return self.send(comments={f"{1:032x}": "Why?"})

        for name, send in (("reply", self.reply), ("comment", self.comment), ("summary", lambda: self.send(summary="Hm")), ("verdict", lambda: self.send("APPROVE")), ("comments", with_a_comment)):
            with self.subTest(name):
                self.github.sent.clear()
                if name == "comments":
                    self.write("Why?")
                second = self.meanwhile(send)
                self.assertEqual(send()[0], 200)
                self.assertEqual([(status, answer["error"]) for status, answer in second], [(409, BEING_SENT)])
                self.assertEqual(len(self.github.sent), 1)

    def test_what_you_wrote_since_is_kept(self) -> None:
        self.save("PRRT_100", "Because")
        second = self.meanwhile(lambda: (self.save("PRRT_100", "Because of this", "Because"), self.reply(body="Because of this"))[1])
        self.assertEqual(self.reply()[0], 200)
        self.assertEqual(second, [(409, {"error": BEING_SENT})])
        self.assertEqual(self.drafts()["texts"], {"PRRT_100": "Because of this"})

    def test_it_can_be_sent_again_once_the_first_one_ended(self) -> None:
        for name, send in (("reply", self.reply), ("comment", self.comment), ("review", lambda: self.send(summary="Hm"))):
            with self.subTest(name):
                self.github.sent.clear()
                self.assertEqual(send()[0], 200)
                self.github.refusal = "No"
                self.assertEqual(send()[1]["error"], "GitHub refused it: No")
                self.github.refusal = None
                self.lose("replies", "comments", "reviews", arrives=False)
                self.assertIn("GitHub didn’t answer", send()[1]["error"])
                self.github.lost_answer = None
                self.assertEqual(send()[0], 200)
                self.assertEqual(len(self.github.sent), 2)

    def test_capitals_in_the_address_do_not_matter(self) -> None:
        second = self.meanwhile(lambda: self.post("/review/Acme/App/7/comment", {"body": "Nice", "was": ["Nice"]}))
        self.assertEqual(self.comment()[0], 200)
        self.assertEqual(second, [(409, {"error": BEING_SENT})])

    def test_replies_in_two_threads_are_sent_at_the_same_time(self) -> None:
        second = self.meanwhile(lambda: self.reply(200, "That too"))
        self.assertEqual(self.reply()[0], 200)
        self.assertEqual(second, [(200, {})])
        self.assertEqual([sent["body"] for sent in self.github.sent], ["Because", "That too"])


OTHER_TAB = "You changed or sent this text in another tab. Copy what you need from here, then reload the page."


class OtherTabTests(DraftCase):
    """A page that shows an older text than the one another tab saved."""

    def setUp(self) -> None:
        super().setUp()
        self.github.discuss(7, 100, "bob", "Why?")

    def refused(self, answer: tuple[int, dict[str, Any]]) -> None:
        self.assertEqual(answer[0], 409, answer)
        self.assertIn("another tab", answer[1]["error"])

    def test_a_comment_is_neither_replaced_nor_deleted(self) -> None:
        for start, path in (("RIGHT", 11), "app.py"), (None, "logo.png"):
            with self.subTest(path):
                self.write("One", start, path=path)
                self.assertEqual(self.write("Long, from the other", start, path=path)[0], 200)
                for body in ("One!", ""):
                    self.refused(self.write(body, start, path=path, was=["One"]))
                self.assertEqual(self.bodies(), ["Long, from the other"])
                self.assertEqual(self.write("", start, path=path)[0], 200)

    def test_a_comment_deleted_or_sent_there_does_not_come_back(self) -> None:
        self.write("One")
        self.write("")
        self.refused(self.write("One!", was=["One"]))
        self.write("Two")
        self.assertEqual(self.send()[0], 200)
        self.refused(self.write("Two!", was=["Two"]))
        self.assertEqual(self.write("", was=["Two"])[0], 200)
        self.assertEqual(self.bodies(), [])

    def test_a_page_knows_what_it_sent_itself(self) -> None:
        self.write("One")
        self.assertEqual(self.write("One, two, three", was=["", "One", "One, two"])[0], 200)
        self.assertEqual(self.write("One, two, three", was=["One"])[0], 200)  # Its answer was lost.
        self.assertEqual(self.bodies(), ["One, two, three"])

    def test_a_general_comment_and_a_reply_are_not_sent(self) -> None:
        for about, thread in (("comment", None), ("PRRT_100", 100)):
            with self.subTest(about):
                self.save(about, "Much longer")
                self.refused(self.say("Short", thread, was=["Short"]))
                self.assertEqual((self.github.sent, self.drafts()["texts"]), ([], {about: "Much longer"}))
                self.save(about, "", "Much longer")

    def test_what_was_sent_is_not_sent_again(self) -> None:
        for thread in (None, 100):
            with self.subTest(thread):
                self.github.sent.clear()
                self.assertEqual(self.say("Short", thread)[0], 200)
                self.refused(self.say("Short", thread, was=["Short"]))
                self.assertEqual((len(self.github.sent), self.drafts()["texts"]), (1, {}))

    def test_a_review_is_not_sent_with_an_older_summary(self) -> None:
        self.save("summary", "Longer")
        for summary in ("Short", ""):
            status, answer = self.send("APPROVE", summary, was=[summary])
            self.refused((status, answer))
            self.assertTrue(answer["isStale"])
        self.assertEqual((self.github.sent, self.drafts()["texts"]), ([], {"summary": "Longer"}))
        self.assertEqual(self.send(summary="Longer")[0], 200)
        self.refused(self.send(summary="Longer", was=["Longer"]))
        self.assertEqual(len(self.github.sent), 1)


class NewCommitsTests(DraftCase):
    """Comments written before a push, once the page shows its commits."""

    def shown(self) -> list[tuple[str, str, int | None, bool]]:
        """Each comment's text, file, last line, and whether it is to be placed again."""
        comments = self.drafts(query=f"?base={self.base}&old={self.base}&new={self.head}")["comments"]
        return [(comment["body"], comment["name"], comment["end"] and comment["end"]["line"], comment["isLost"]) for comment in comments]

    def test_unchanged_lines_take_their_comment_along(self) -> None:
        self.write("new")
        self.write("old", ("LEFT", 11), id=2)
        self.write("range", ("RIGHT", 10), ("RIGHT", 12), id=3)
        self.write("both", ("LEFT", 11), ("RIGHT", 12), id=4)
        self.push({"app.py": "first\n" + NEW})
        self.assertEqual(self.shown(), [("new", "app.py", 12, False), ("old", "app.py", 11, False), ("range", "app.py", 13, False), ("both", "app.py", 13, False)])
        self.assertEqual(self.send()[0], 200)
        self.assertEqual([(comment["body"], comment["line"], comment.get("start_line")) for comment in self.github.sent[0]["comments"]], [("new", 12, None), ("old", 11, None), ("range", 13, 11), ("both", 13, 11)])
        self.assertEqual(self.github.sent[0]["commit_id"], self.head)

    def test_changed_lines_leave_it_to_place_again(self) -> None:
        self.write("changed")
        self.write("fine", ("RIGHT", 12), id=2)
        self.write("around", ("RIGHT", 10), ("RIGHT", 12), id=3)
        self.push({"app.py": NEW.replace("new\n", "newer\n")})
        self.assertEqual(self.shown(), [("changed", "app.py", 11, True), ("fine", "app.py", 12, False), ("around", "app.py", 12, True)])
        self.assertEqual(self.drafts()["comments"][0]["code"], ["new"])
        status, answer = self.send(summary="x")
        self.assertEqual((status, self.github.sent, len(self.bodies())), (409, [], 3))
        self.assertIn("2 of your comments", answer["error"])
        self.write("", id=1)
        self.write("", id=3)
        self.assertEqual(self.send()[0], 200)

    def test_it_can_still_be_written(self) -> None:
        self.write("new")
        self.push({"app.py": "first\n" + NEW})
        self.assertEqual(self.write("new, longer", ("RIGHT", 12))[1]["end"], {"side": "RIGHT", "line": 12})
        self.assertEqual(self.shown(), [("new, longer", "app.py", 12, False)])
        self.write("", ("RIGHT", 12))
        self.write("again", ("RIGHT", 12))
        self.assertEqual(self.shown(), [("again", "app.py", 12, False)])

    def test_one_to_place_again_can_still_be_written(self) -> None:
        self.write("changed")
        base, commit = self.base, self.head
        self.push({"app.py": NEW.replace("new\n", "newer\n")})
        (lost,) = self.drafts(query=f"?base={self.base}&old={self.base}&new={self.head}")["comments"]
        self.assertEqual((lost["base"], lost["commit"]), (base, commit))
        for body in ("changed, longer", "", "again"):
            self.assertEqual(self.write(body, base=base, commit=commit)[0], 200)
        self.assertEqual(self.shown(), [("again", "app.py", 11, True)])

    def test_until_then_they_stay_as_they_are(self) -> None:
        self.write("changed")
        before = self.drafts()
        self.push({"app.py": NEW.replace("new\n", "newer\n")})
        self.shown()
        self.assertEqual(self.drafts(), before)


class ListTests(DraftCase):
    def test_the_row_says_how_many(self) -> None:
        self.assertNotIn("unsent", self.get("/?view=reviews")[1])
        self.write("x")
        self.assertIn("1 unsent comment</a>", self.get("/?view=reviews")[1])
        self.write("x", id=2)
        self.assertIn("2 unsent comments</a>", self.get("/?view=reviews")[1])
        self.assertNotIn("left this page", self.get("/?view=reviews&repo=acme/other")[1])  # Only filtered out.

    def test_capitals_in_the_address_do_not_matter(self) -> None:
        self.assertEqual(self.post("/review/Acme/App/7/draft", {"id": f"{1:032x}", "file": "app.py", "lines": None, "body": "x", "was": [""], "base": self.base, "commit": self.head})[0], 200)
        page = self.get("/?view=reviews")[1]
        self.assertIn("1 unsent comment</a>", page)
        self.assertNotIn("left this page", page)
        self.assertEqual(self.bodies(), ["x"])
        self.assertEqual(self.write("y")[0], 200)
        self.assertEqual(json.loads(self.get("/review/ACME/app/7/drafts")[1])["comments"][0]["body"], "y")
        self.write("")
        self.assertNotIn("unsent", self.get("/?view=reviews")[1])

    def test_a_summary_alone(self) -> None:
        self.save("summary", "Hm")
        self.assertIn("Unsent summary</a>", self.get("/?view=reviews")[1])

    def test_those_on_pull_requests_that_left_are_listed_until_deleted(self) -> None:
        self.write("x")
        self.github.listed["review-requested:@me"] = []
        self.refresh()
        page = self.get("/?view=mine")[1]
        section = page[page.index("left this page") :]
        self.assertIn('href="/review/acme/app/7"', section)
        self.assertIn("acme/app#7", section)
        self.assertIn(self.github.nodes[7]["title"], section)
        self.write("")
        self.assertNotIn("left this page", self.get("/?view=mine")[1])
