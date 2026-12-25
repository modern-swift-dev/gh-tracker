"""Comments you write on a pull request: kept by the server until they are sent, as one review."""

from __future__ import annotations

import json
import subprocess
from typing import Any
from urllib.parse import quote

from ghtracker.config import ROOT

from .review_case import ReviewCase, shown_query

OLD = "".join(f"line {number}\n" for number in range(1, 41))
# Lines 10 and 11 become 10, new and 11b; line 30 goes.
NEW = OLD.replace("line 11\n", "new\nline 11b\n").replace("line 30\n", "")
Place = tuple[str, int]


class DraftCase(ReviewCase):
    def setUp(self) -> None:
        super().setUp()
        self.origin.commit({"app.py": OLD, "logo.png": b"\x89PNG\0old"})
        self.head = self.origin.open_pull(7, self.origin.commit_aside({"app.py": NEW, "logo.png": b"\x89PNG\0new"}))
        self.add_pull(7, self.head)
        self.refresh()
        self.base = shown_query(self.diff(7)).split("base=")[1][:40]

    def write(self, body: str, start: Place | None = ("RIGHT", 11), end: Place | None = None, id: int = 1, path: str = "app.py", number: int = 7, **more: Any) -> tuple[int, dict[str, Any]]:
        """Writes a comment on a line, a range, or the whole file without a start."""
        lines = {"start": dict(zip(("side", "line"), start)), "end": dict(zip(("side", "line"), end or start))} if start else None
        request = {"id": f"{id:032x}", "file": quote(path, safe=""), "lines": lines, "body": body, "base": self.base, "commit": self.head}
        return self.post(f"/review/acme/app/{number}/draft", request | more)

    def drafts(self, number: int = 7) -> dict[str, Any]:
        status, body = self.get(f"/review/acme/app/{number}/drafts")
        self.assertEqual(status, 200)
        return json.loads(body)  # type: ignore[no-any-return]

    def bodies(self) -> list[str]:
        return [comment["body"] for comment in self.drafts()["comments"]]

    def send(self, verdict: str = "COMMENT", summary: str = "", **more: Any) -> tuple[int, dict[str, Any]]:
        return self.post("/review/acme/app/7/send", {"verdict": verdict, "summary": summary, "commit": self.head} | more)


class WriteTests(DraftCase):
    def test_a_line_is_commented_on(self) -> None:
        self.assertEqual(self.write("Why?"), (200, {"start": {"side": "RIGHT", "line": 11}, "end": {"side": "RIGHT", "line": 11}, "code": ["new"]}))
        self.assertEqual(self.drafts()["comments"], [{
            "id": f"{1:032x}", "file": "app.py", "name": "app.py", "body": "Why?", "commit": self.head,
            "start": {"side": "RIGHT", "line": 11}, "end": {"side": "RIGHT", "line": 11}, "code": ["new"],
        }])

    def test_a_range_on_either_side(self) -> None:
        self.assertEqual(self.write("x", ("LEFT", 10), ("LEFT", 12))[1]["code"], ["line 10", "line 11", "line 12"])
        self.assertEqual(self.write("x", ("RIGHT", 10), ("RIGHT", 13), id=2)[1]["code"], ["line 10", "new", "line 11b", "line 12"])

    def test_a_range_across_both_sides(self) -> None:
        answer = self.write("x", ("LEFT", 11), ("RIGHT", 12))[1]
        self.assertEqual((answer["start"], answer["end"], answer["code"]), ({"side": "LEFT", "line": 11}, {"side": "RIGHT", "line": 12}, ["line 11", "new", "line 11b"]))

    def test_a_range_is_put_in_order_and_on_one_side_when_it_can_be(self) -> None:
        answer = self.write("x", ("RIGHT", 12), ("RIGHT", 10))[1]
        self.assertEqual((answer["start"]["line"], answer["end"]["line"]), (10, 12))
        answer = self.write("x", ("RIGHT", 10), ("LEFT", 11), id=2)[1]  # Line 10 is unchanged: it goes with the old version.
        self.assertEqual((answer["start"], answer["end"]), ({"side": "LEFT", "line": 10}, {"side": "LEFT", "line": 11}))

    def test_only_lines_of_githubs_diff(self) -> None:
        for start, end in ((("RIGHT", 7), None), (("RIGHT", 20), None), (("RIGHT", 11), ("RIGHT", 29)), (("RIGHT", 99), None)):
            status, answer = self.write("x", start, end)
            self.assertEqual(status, 409, (start, end))
            self.assertIn("changed lines", answer["error"])
        self.assertEqual(self.write("x", ("RIGHT", 8))[0], 200)
        self.assertEqual(self.write("x", path="README.md", id=2)[0], 409)
        self.assertEqual(self.write("x", path="logo.png", id=3)[0], 409)

    def test_a_whole_file(self) -> None:
        self.assertEqual(self.write("Too dark", None, path="logo.png"), (200, {"start": None, "end": None, "code": []}))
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
        self.assertEqual(list((self.tmp / "drafts").glob("*/*/*")), [])

    def test_they_survive_a_restart(self) -> None:
        self.write("é ✓ \"quoted\"\n```suggestion\nnew\n```")
        self.post("/review/acme/app/7/summary", {"body": "So far so good"})
        self.serve()
        self.assertEqual((self.bodies(), self.drafts()["summary"]), (["é ✓ \"quoted\"\n```suggestion\nnew\n```"], "So far so good"))

    def test_a_name_that_is_not_text(self) -> None:
        name = b"caf\xe9.txt".decode("utf-8", "surrogateescape")
        self.origin.git("update-index", "--add", "--cacheinfo", f"100644,{self.origin.git('hash-object', '-w', '--stdin', stdin=b'x' + bytes([10]))},{name}")
        self.head = self.origin.open_pull(8, self.origin.git("commit-tree", self.origin.git("write-tree"), "-p", self.origin.head, "-m", "x"))
        self.add_pull(8, self.head)
        self.refresh()
        self.assertEqual(self.write("x", ("RIGHT", 1), number=8, file="caf%E9.txt")[0], 200)
        self.assertEqual(self.drafts(8)["comments"][0]["file"], "caf%E9.txt")

    def test_malformed_requests(self) -> None:
        self.assertEqual(self.write("x", id=1, commit="--help")[0], 400)
        self.assertEqual(self.write("x", ("MIDDLE", 1))[0], 400)
        self.assertEqual(self.post("/review/acme/app/7/draft", {"id": "../x"})[0], 400)
        self.assertEqual(self.fetch("POST", "/review/acme/app/7/draft", None, {})[0], 403)

    def test_they_are_not_in_what_make_clean_deletes_and_git_ignores_them(self) -> None:
        from ghtracker.server import BUILD_DIR, DRAFTS_DIR
        self.assertFalse(DRAFTS_DIR.is_relative_to(BUILD_DIR))
        self.assertEqual(subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-q", str(DRAFTS_DIR / "acme" / "app" / "7.json")]).returncode, 0)


class SendTests(DraftCase):
    def test_comments_on_lines_go_in_one_request(self) -> None:
        self.write("Why?")
        self.write("Both", ("LEFT", 11), ("RIGHT", 12), id=2)
        self.post("/review/acme/app/7/summary", {"body": "Two things"})
        self.assertEqual(self.send("REQUEST_CHANGES", "Two things")[0], 200)
        self.assertEqual(self.github.sent, [{"path": "repos/acme/app/pulls/7/reviews", "commit_id": self.head, "event": "REQUEST_CHANGES", "body": "Two things", "comments": [
            {"path": "app.py", "body": "Why?", "side": "RIGHT", "line": 11},
            {"path": "app.py", "body": "Both", "side": "RIGHT", "line": 12, "start_side": "LEFT", "start_line": 11},
        ]}])
        self.assertEqual(self.drafts(), {"summary": "", "comments": []})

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
        self.post("/review/acme/app/7/summary", {"body": "Hm"})
        self.github.refusal = "Pull request review thread line must be part of the diff"
        status, answer = self.send(summary="Hm")
        self.assertEqual((status, answer["error"]), (409, "GitHub refused it: Pull request review thread line must be part of the diff"))
        self.assertEqual((self.bodies(), self.drafts()["summary"]), (["Why?"], "Hm"))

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

    def test_those_on_an_older_commit_are_not_sent_as_if_on_the_latest(self) -> None:
        self.write("Why?")
        self.head = self.origin.open_pull(7, self.origin.commit_aside({"app.py": "x\n" + NEW}))
        self.github.details[7]["headRefOid"] = self.head
        self.assertEqual(self.send()[0], 409)
        self.assertEqual((self.github.sent, self.bodies()), ([], ["Why?"]))


class ListTests(DraftCase):
    def test_the_row_says_how_many(self) -> None:
        self.assertNotIn("unsent", self.get("/?view=reviews")[1])
        self.write("x")
        self.assertIn("1 unsent comment</a>", self.get("/?view=reviews")[1])
        self.write("x", id=2)
        self.assertIn("2 unsent comments</a>", self.get("/?view=reviews")[1])
        self.assertNotIn("left this page", self.get("/?view=reviews&repo=acme/other")[1])  # Only filtered out.

    def test_a_summary_alone(self) -> None:
        self.post("/review/acme/app/7/summary", {"body": "Hm"})
        self.assertIn("Unsent summary</a>", self.get("/?view=reviews")[1])

    def test_those_on_pull_requests_that_left_are_listed_until_deleted(self) -> None:
        self.write("x")
        self.github.listed["review-requested:@me"] = []
        self.refresh()
        page = self.get("/")[1]
        section = page[page.index("left this page") :]
        self.assertIn('href="/review/acme/app/7"', section)
        self.assertIn("acme/app#7", section)
        self.assertIn(self.github.nodes[7]["title"], section)
        self.write("")
        self.assertNotIn("left this page", self.get("/")[1])
