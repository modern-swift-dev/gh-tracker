"""The review page, as the browser sees it: see review_case.py."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import time
import unittest
from base64 import b64encode
from collections.abc import Sequence
from html import escape
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.parse import quote, unquote

from .review_case import ME, Files, ReviewCase, file_part, git, lfs_pointer, lfs_store, repository, shown_query
from .test_server import wait_for
from .test_triage import commit, review, user


class SingleDiffTests(ReviewCase):
    """A pull request's page, its description and its diff."""

    def test_a_row_opens_the_review_and_the_page_shows_before_its_code(self) -> None:
        self.add_pull(1, self.origin.open_pull(1), title="Add <b>feature</b>")
        self.refresh()
        self.assertIn('href="/review/acme/app/1"', self.get("/?view=reviews")[1])
        status, body, headers = self.fetch("GET", "/review/acme/app/1")
        page = body.decode()
        self.assertEqual(status, 200)
        self.assertIn("Add &lt;b&gt;feature&lt;/b&gt;", page)
        self.assertNotIn("<b>feature", page)
        self.assertIn("Fetching the code…", page)
        policy = headers["Content-Security-Policy"]
        self.assertIn("default-src 'none'", policy)
        self.assertIn(f"script-src http://localhost:{self.port}/assets/;", policy)
        self.assertNotIn("unsafe", policy)
        for asset in ("style.css", "review.css", "review.js"):
            self.assertEqual(self.get(f"/assets/{asset}")[0], 200)
        self.assertEqual(self.get("/assets/../server.py")[0], 404)

    def test_only_the_list_s_own_scripts_run_there(self) -> None:
        self.add_pull(1, self.origin.open_pull(1))
        self.refresh()
        _, body, headers = self.fetch("GET", "/?view=reviews")
        rules = dict(rule.strip().split(" ", 1) for rule in headers["Content-Security-Policy"].split(";"))
        scripts = re.findall(rb"<script>(.*?)</script>", body, re.DOTALL)
        hashes = [f"'sha256-{b64encode(hashlib.sha256(script).digest()).decode()}'" for script in scripts]
        self.assertEqual(rules["script-src"].split(), [f"http://localhost:{self.port}/assets/", *hashes])
        others = dict(rule.strip().split(" ", 1) for rule in self.fetch("GET", "/review/acme/app/1")[2]["Content-Security-Policy"].split(";"))
        for policy in (rules, others):
            del policy["script-src"], policy["style-src"]
        self.assertEqual(rules, others)

    def test_the_list_comes_without_what_it_takes_to_write(self) -> None:
        self.add_pull(1, self.origin.open_pull(1))
        self.refresh()
        page = self.get("/?view=reviews")[1]
        self.assertNotIn("<script src=", page)
        for asset in ("writing.css", "reading.js", "composing.js", "attaching.js", "completing.js", "writing.js", "replying.js"):
            status, text = self.get(f"/assets/{asset}")
            self.assertEqual(status, 200)
            self.assertNotIn(text, page)

    def test_no_other_site_can_show_a_page_in_a_frame(self) -> None:
        self.add_pull(1, self.origin.open_pull(1))
        self.refresh()
        for address in ("/?view=mine", "/?view=reviews", "/review/acme/app/1"):
            with self.subTest(address):
                status, _, headers = self.fetch("GET", address)
                self.assertEqual(status, 200)
                self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])

    def test_both_pages_load_what_sends_their_requests_before_the_rest(self) -> None:
        self.add_pull(1, self.origin.open_pull(1))
        self.refresh()
        script = self.get("/assets/requests.js")
        self.assertEqual(script[0], 200)
        review_page, listing = self.get("/review/acme/app/1")[1], self.get("/?view=mine")[1]
        self.assertEqual(re.findall(r'<script src="/assets/([^"]+)">', review_page)[0], "requests.js")
        self.assertEqual(re.findall(r"<script>(.*?)</script>", listing, re.DOTALL)[0], script[1])

    def test_other_web_pages_cannot_read_the_token(self) -> None:
        self.add_pull(1, self.origin.open_pull(1))
        self.refresh()
        for path in ("/?view=mine", "/review/acme/app/1"):
            status, page, headers = self.fetch("GET", path, {"Origin": "https://example.com", "Sec-Fetch-Site": "cross-site"})
            self.assertEqual((status, b"secret" in page), (200, True))
            self.assertNotIn("Access-Control-Allow-Origin", headers)

    def test_the_diff_runs_from_the_merge_base(self) -> None:
        self.origin.git("switch", "-qc", "feature")
        head = self.origin.commit({"src/app.py": "one\ntwo\n"})
        self.origin.open_pull(1)
        self.origin.git("switch", "-q", "main")
        self.origin.commit({"other.txt": "Since then\n"})
        self.add_pull(1, head)
        self.refresh()
        diff = self.diff(1)
        self.assertIn("1 file<", diff)
        self.assertNotIn("other.txt", diff)
        self.assertIn('<div class="line added"><i data-n=""></i><i data-n="2"></i><code>two</code></div>', file_part(diff, "src/app.py"))

    def test_a_stacked_pull_request_shows_only_its_own_changes(self) -> None:
        self.origin.git("switch", "-qc", "below")
        self.origin.open_pull(1, below := self.origin.commit({"below.txt": "1\n"}))
        self.origin.git("switch", "-qc", "above")
        self.origin.open_pull(2, above := self.origin.commit({"above.txt": "2\n"}))
        self.add_pull(1, below)
        self.add_pull(2, above, base="below")
        self.refresh()
        diff = self.diff(2)
        self.assertIn("above.txt", diff)
        self.assertNotIn("below.txt", diff)

    def test_unchanged_lines_are_left_out_with_their_count(self) -> None:
        lines = [f"line {n}\n" for n in range(1, 101)]
        self.origin.commit({"long.txt": "".join(lines)})
        lines[49] = "changed\n"
        self.add_pull(1, self.origin.open_pull(1, self.origin.commit_aside({"long.txt": "".join(lines)})))
        self.refresh()
        diff = file_part(self.diff(1), "long.txt")
        self.assertIn('data-new="1" data-count="46">', diff)
        self.assertIn("⋯ 46 unchanged lines", diff)  # Before.
        self.assertIn('data-new="54" data-count="47">', diff)
        self.assertIn("⋯ 47 unchanged lines", diff)  # After.
        self.assertNotIn("<code>line 46</code>", diff)
        self.assertLess(diff.index("<code>line 50</code>"), diff.index("<code>changed</code>"))  # Removed lines come first.
        self.assertIn('<div class="line"><i data-n="47"></i><i data-n="47"></i><code>line 47</code></div>', diff)

    def test_every_kind_of_file_is_shown(self) -> None:
        self.origin.commit({
            "gone.txt": "bye\n", "old name.txt": "same\n" * 20, "moved.txt": "a\nb\nc\nd\ne\nf\n", "logo.bin": b"\0\1", "latin.txt": "caf\xe9\n".encode("latin-1"),
            "script.sh": "true\n", "é à.txt": "accent\n", "no-end.txt": "x", "text.txt": "to link\n",
        })
        self.origin.git("switch", "-qc", "feature")
        self.origin.git("mv", "old name.txt", "new name.txt")
        self.origin.git("mv", "moved.txt", "moved too.txt")
        (self.origin.path / "script.sh").chmod(0o755)
        (self.origin.path / "text.txt").unlink()
        (self.origin.path / "text.txt").symlink_to("README.md")
        head = self.origin.commit({
            "gone.txt": None, "moved too.txt": "a\nb\nc\nd\ne\nG\n", "logo.bin": b"\0\2\3", "latin.txt": "th\xe9\n".encode("latin-1"), "é à.txt": "accent é\n",
            "no-end.txt": "y", "wide.txt": "w" * 100_000 + "\n", "empty.txt": "", "<img src=x onerror=alert(1)>.txt": "<script>alert(1)</script>\r\n", "--output=x": "option\n",
        })
        self.origin.open_pull(1)
        self.add_pull(1, head)
        self.refresh()
        diff = self.diff(1)
        self.assertIn("Deleted", file_part(diff, "gone.txt"))
        self.assertIn("Only renamed: no line changed", file_part(diff, "new name.txt"))
        self.assertIn("Renamed without changes.", self.file(1, diff, "new name.txt"))
        self.assertIn("old name.txt → ", file_part(diff, "new name.txt"))
        self.assertIn("<code>G</code>", file_part(diff, "moved too.txt"))
        self.assertIn("Binary file, ", file_part(diff, "logo.bin"))
        self.assertIn("<code>caf\xe9</code>", file_part(diff, "latin.txt"))
        self.assertIn("<code>th\xe9</code>", file_part(diff, "latin.txt"))
        self.assertIn("Mode 100644 → 100755", file_part(diff, "script.sh"))
        self.assertIn("<code>accent<mark> é</mark></code>", file_part(diff, "é à.txt"))
        self.assertIn("No newline at the end of the file", file_part(diff, "no-end.txt"))
        self.assertIn("w" * 100_000, file_part(diff, "wide.txt"))
        self.assertIn("No line changed.", file_part(diff, "empty.txt"))
        self.assertIn("Type changed", file_part(diff, "text.txt"))
        self.assertIn("<code>to link</code>", file_part(diff, "text.txt"))
        self.assertIn("<code>README.md<span", file_part(diff, "text.txt"))
        self.assertIn("<code>option</code>", file_part(diff, "--output=x"))
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", diff)
        self.assertNotIn("<script", diff)
        self.assertNotIn("<img", diff)

    def test_a_file_name_that_is_not_utf_8(self) -> None:
        self.origin.git("switch", "-qc", "feature")
        blob = self.origin.git("hash-object", "-w", "--stdin", stdin=b"content\n")
        self.origin.git("update-index", "-z", "--index-info", stdin=b"100644 " + blob.encode() + b"\tcaf\xe9.txt\0")  # macOS can't write such a file.
        self.origin.git("commit", "-qm", "Latin-1 name")
        self.add_pull(1, self.origin.open_pull(1))
        self.refresh()
        diff = self.diff(1)
        self.assertIn('data-file="caf%E9.txt"', diff)
        self.assertIn("caf\N{REPLACEMENT CHARACTER}.txt", diff)
        self.assertIn("<code>content</code>", diff)

    def test_the_clone_only_gains_private_refs(self) -> None:
        (self.clone / "README.md").write_text("Work in progress\n")
        git(self.clone, "stash")
        (self.clone / "README.md").write_text("More work\n")
        git(self.clone, "add", "README.md")
        self.origin.git("tag", "v1")
        self.add_pull(1, self.origin.open_pull(1, self.origin.commit_aside({"new.txt": "x\n"})))
        git(self.clone, "config", "gc.auto", "1")

        def state() -> tuple[str, bytes, str]:
            return git(self.clone, "for-each-ref"), (self.clone / ".git" / "index").read_bytes(), git(self.clone, "status", "--porcelain", "-uall")

        refs, index, status = state()
        self.refresh()
        self.diff(1)
        after, index_after, status_after = state()
        self.assertEqual((index_after, status_after), (index, status))
        added = set(after.splitlines()) - set(refs.splitlines())
        self.assertEqual({re.sub("/base/.*", "/base", line.split("\t")[1]) for line in added}, {"refs/gh-tracker/1/head", "refs/gh-tracker/1/base"})
        self.assertTrue(set(refs.splitlines()) <= set(after.splitlines()))
        self.assertFalse((self.clone / ".git" / "FETCH_HEAD").exists())

    def test_nothing_the_repository_configures_is_run(self) -> None:
        ran = self.tmp / "ran"
        trap = self.tmp / "trap.sh"
        trap.write_text(f"#!/bin/sh\ntouch {ran}\ncat\n")
        trap.chmod(0o755)
        self.origin.commit({".gitattributes": "*.txt diff=trap filter=trap\n", "a.txt": "1\n"})
        self.add_pull(1, self.origin.open_pull(1, self.origin.commit_aside({"a.txt": "2\n"})))
        self.refresh()
        for name in ("diff.external", "diff.trap.command", "diff.trap.textconv", "filter.trap.smudge", "filter.trap.clean", "core.fsmonitor", "core.sshCommand", "core.askPass", "hook.trap.command"):
            git(self.clone, "config", name, str(trap))
        git(self.clone, "config", "hook.trap.event", "reference-transaction")
        git(self.clone, "config", "credential.helper", f"!{trap}")
        hook = self.clone / ".git" / "hooks" / "reference-transaction"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(trap.read_text())
        hook.chmod(0o755)
        ran.unlink(missing_ok=True)
        self.assertIn("<code>2</code>", self.diff(1))
        self.assertFalse(ran.exists())

    def test_fetches_go_over_https_whatever_the_remote(self) -> None:
        git(self.clone, "remote", "set-url", "origin", "git@github.com:acme/app.git")  # Can't be reached.
        self.add_pull(1, self.origin.open_pull(1, self.origin.commit_aside({"new.txt": "x\n"})))
        self.refresh()
        self.assertIn("new.txt", self.diff(1))

    def test_why_there_is_no_diff(self) -> None:
        self.add_pull(1, "f" * 40)  # GitHub's git doesn't have it.
        self.refresh()
        status, body = self.get("/review/acme/app/1/diff")
        self.assertEqual(status, 502)
        self.assertIn("refs/pull/1/head", body)
        self.assertIn('href="https://github.com/acme/app/pull/1"', body)

    def test_the_description_is_read_when_opened_as_github_rendered_it(self) -> None:
        self.add_pull(1, self.origin.open_pull(1, self.origin.commit_aside({"new.txt": "x\n"})), details={"bodyHTML": '<p>See <img src="https://private-user-images.githubusercontent.com/1.png"></p>'})
        self.refresh()
        status, body = self.get("/review/acme/app/1/details")
        self.assertEqual(status, 200)
        parts = json.loads(body)
        self.assertIn('<img src="https://private-user-images.githubusercontent.com/1.png">', parts["details"])
        self.assertIn("Awaiting approval", parts["details"])
        self.assertIn(">Open</span>", parts["header"])
        self.github.down = "rate limited"
        status, body = self.get("/review/acme/app/1/details")
        self.assertEqual((status, json.loads(body)), (502, {"error": "Could not read it from GitHub: rate limited"}))
        self.assertEqual(self.get("/review/acme/app/1/diff")[0], 200)  # The diff doesn't need it.

    def test_a_merged_pull_request_still_opens_and_says_so(self) -> None:
        for number, squash in ((1, False), (2, True)):
            with self.subTest(squash=squash):
                head = self.origin.commit_aside({f"new-{number}.txt": "x\n"})
                self.origin.open_pull(number, head)
                before = self.origin.head
                self.origin.git("merge", "-q", *(("--squash",) if squash else ("--no-ff", "-m", "Merge")), head)
                merge = self.origin.commit({}, "Merge")
                parent = self.origin.git("rev-parse", "HEAD^") if squash else before
                merged = {"state": "MERGED", "mergeCommit": {"oid": merge, "parents": {"nodes": [{"oid": parent}]}}}
                self.add_pull(number, head, search=None, details=merged, state="MERGED", title="Not on the list")
                self.refresh()
                diff = self.diff(number)
                self.assertIn("1 file<", diff)
                self.assertIn(f"new-{number}.txt", diff)
                header = json.loads(self.get(f"/review/acme/app/{number}/details")[1])["header"]
                self.assertIn(">Merged</span>", header)
                self.assertIn("Not on the list", header)
                self.assertIn("Not on the list", self.get(f"/review/acme/app/{number}")[1])  # Known from then on.

    def test_a_pull_request_merged_since_the_list_was_fetched(self) -> None:
        head = self.origin.commit_aside({"new.txt": "x\n"})
        self.origin.open_pull(1, head)
        self.add_pull(1, head)
        self.refresh()
        before = self.origin.head
        self.origin.git("merge", "-q", "--no-ff", "-m", "Merge", head)
        self.github.details[1] |= {"state": "MERGED", "mergeCommit": {"oid": self.origin.head, "parents": {"nodes": [{"oid": before}]}}}
        self.assertIn("new.txt", self.diff(1))

    def test_a_closed_pull_request_whose_base_branch_is_gone(self) -> None:
        head = self.origin.commit_aside({"new.txt": "x\n"})
        self.origin.open_pull(1, head)
        self.add_pull(1, head, search=None, base="deleted", details={"state": "CLOSED"}, state="CLOSED")
        self.refresh()
        self.assertIn("new.txt", self.diff(1))
        self.assertIn(">Closed</span>", json.loads(self.get("/review/acme/app/1/details")[1])["header"])

    def test_an_unknown_pull_request(self) -> None:
        self.refresh()
        self.assertEqual(self.get("/review/acme/app/9")[0], 200)
        self.assertIn("Could not resolve to a PullRequest", self.get("/review/acme/app/9/diff")[1])
        for path in ("/review/acme/app/0", "/review/acme/..%2Fapp/1", "/review/acme/../1", "/review/-x/app/1", "/review/acme/app/1/nope"):
            self.assertEqual(self.get(path)[0], 404, path)

    def test_only_its_own_page_gets_its_parts(self) -> None:
        self.add_pull(1, self.origin.open_pull(1))
        self.refresh()
        self.assertEqual(self.get("/review/acme/app/1", {"Host": "evil.example"})[0], 421)
        self.assertEqual(self.get("/review/acme/app/1/diff", {"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.get("/review/acme/app/1/diff", {"Sec-Fetch-Site": "same-origin"})[0], 200)


class LayoutTests(ReviewCase):
    """How much a diff changes decides whether it shows on one page or file by file."""

    def test_the_lines_changed_pick_the_layout(self) -> None:
        self.origin.commit({"a.txt": "old\n"})
        for number, lines, layout in ((1, 999, "single"), (2, 1000, "files")):  # And the line deleted: 1,000 and 1,001.
            with self.subTest(lines=lines):
                self.add_pull(number, self.origin.open_pull(number, self.origin.commit_aside({"a.txt": "new\n" * lines})))
                self.refresh()
                self.assertIn(f'data-layout="{layout}"', self.diff(number))

    def test_many_commits_with_few_changes_are_a_single_diff(self) -> None:
        self.origin.git("switch", "-qc", "feature")
        for n in range(30):
            self.origin.commit({"a.txt": f"{n}\n" * 100})
        self.add_pull(1, self.origin.open_pull(1), allCommits={"totalCount": 1200, "nodes": []})
        self.refresh()
        self.assertIn('data-layout="single"', self.diff(1))

    def test_a_huge_one_lists_its_files_and_sends_one_at_a_time(self) -> None:
        self.add_pull(1, self.origin.open_pull(1, self.origin.commit_aside({"big.txt": "x\n" * 1200, "sp ace é.txt": "<b>one</b>\n"})))
        self.refresh()
        diff = self.diff(1)
        self.assertIn("2 files", diff)
        self.assertIn('data-waiting="1200"', file_part(diff, "big.txt"))
        self.assertNotIn('class="code"', diff)
        body = self.file(1, diff, "sp ace é.txt")
        self.assertIn("<code>&lt;b&gt;one&lt;/b&gt;</code>", body)
        self.assertNotIn("<code>x</code>", body)
        big = self.file(1, diff, "big.txt")
        self.assertEqual(big.count("<code>x</code>"), 1200)
        self.assertEqual(big.count('class="chunk"'), 12)
        self.assertEqual(self.get(f"/review/acme/app/1/file?{shown_query(diff)}&path=other.txt")[0], 404)
        self.assertEqual(self.get("/review/acme/app/1/file?base=x&old=y&new=z&path=big.txt")[0], 404)
        nowhere = "&".join(f"{name}={'e' * 40}" for name in ("base", "old", "new"))
        self.assertEqual(self.get(f"/review/acme/app/1/file?{nowhere}&path=big.txt")[0], 502)


class FoldingTests(ReviewCase):
    """What starts folded, and the order of the files."""

    def test_noise_is_folded_with_the_lines_it_changes(self) -> None:
        self.origin.commit({".gitattributes": "*.pb.go linguist-generated\n/kept/** -linguist-generated\n", "old.txt": "same\n" * 9})
        self.origin.git("switch", "-qc", "feature")
        self.origin.git("mv", "old.txt", "moved.txt")
        head = self.origin.commit({
            ".gitattributes": "*.pb.go -linguist-generated\n*.py linguist-generated\n",  # The pull request has no say.
            "app.py": "code\n", "api.pb.go": "x\n", "web/yarn.lock": "x\n" * 1200, "Package.resolved": "{}\n", "t/__snapshots__/a.snap": "x\n",
            "lib.min.js": "x\n", "dist/app.js": "x\n", "kept/yarn.lock": "x\n", "t/__snapshots__/shot.png": b"\x89PNG\0", "logo.svg": "<svg/>\n",
        })
        self.origin.open_pull(1)
        self.add_pull(1, head)
        self.refresh()
        diff = self.diff(1)
        self.assertIn('data-layout="single"', diff)  # Whatever the size of the lockfile.
        folded = {
            "api.pb.go": "Generated: 1 line changed", "web/yarn.lock": "Lockfile: 1200 lines changed", "Package.resolved": "Lockfile: 1 line changed",
            "t/__snapshots__/a.snap": "Snapshot: 1 line changed", "lib.min.js": "Minified: 1 line changed", "dist/app.js": "Build output: 1 line changed",
            "moved.txt": "Only renamed: no line changed",
        }
        self.assertEqual(diff.count('class="file folded"'), len(folded))
        for path, note in folded.items():
            self.assertIn(note, file_part(diff, path))
        for path in ("app.py", "kept/yarn.lock", "t/__snapshots__/shot.png", "logo.svg"):
            self.assertNotIn("data-waiting", file_part(diff, path))
        self.assertEqual(self.file(1, diff, "web/yarn.lock").count("<code>x</code>"), 1200)  # Asked for once unfolded.

    def test_files_are_grouped_by_folder_with_tests_after_their_source(self) -> None:
        files = ["README.txt", "Sources/App/Cart.swift", "Sources/App/Zoo.swift", "Tests/AppTests/CartTests.swift", "Tests/AppTests/OtherTests.swift", "src/a/button.test.tsx",
                 "src/a/button.tsx", "src/a/latest.ts", "src/b.ts", "src/util.py", "checks/test_util.py", "z.go", "z_test.go"]
        self.add_pull(1, self.origin.open_pull(1, self.origin.commit_aside({name: "x\n" for name in files})))
        self.refresh()
        diff = self.diff(1)
        self.assertEqual([unquote(name) for name in re.findall(r'data-file="([^"]+)"', diff)], [
            "README.txt", "z.go", "z_test.go", "Sources/App/Cart.swift", "Tests/AppTests/CartTests.swift", "Sources/App/Zoo.swift", "Tests/AppTests/OtherTests.swift",
            "src/b.ts", "src/util.py", "checks/test_util.py", "src/a/button.tsx", "src/a/button.test.tsx", "src/a/latest.ts",
        ])
        self.assertEqual(re.findall(r"<h3>([^<]+)</h3><ul>", diff), ["Sources/App/", "Tests/AppTests/", "src/", "src/a/"])
        self.assertIn('<li class=beside><a href="#checks%2Ftest_util.py"', diff)


class ReadingTests(ReviewCase):
    """What makes a diff easier to read."""

    def test_changed_words_are_highlighted(self) -> None:
        self.origin.commit({"a.py": "total = price * count  # <old>\nnothing alike\n"})
        self.add_pull(1, self.origin.open_pull(1, self.origin.commit_aside({"a.py": "total = price * quantity  # <new>\ncompletely different\n"})))
        self.refresh()
        diff = self.diff(1)
        self.assertIn("<code>total = price * <mark>count</mark>  # &lt;<mark>old</mark>&gt;</code>", diff)
        self.assertIn("<code>total = price * <mark>quantity</mark>  # &lt;<mark>new</mark>&gt;</code>", diff)
        self.assertIn("<code>completely different</code>", diff)  # Marking all of it would say nothing.

    def test_side_by_side(self) -> None:
        self.origin.commit({"a.txt": "same\nold one\nold two\n"})
        self.add_pull(1, self.origin.open_pull(1, self.origin.commit_aside({"a.txt": "same\nnew one\n"})))
        self.refresh()
        diff = self.diff(1, "?view=split")
        self.assertIn('<div class="line pair"><i data-n="1"></i><code>same</code><i data-n="1"></i><code>same</code></div>', diff)
        self.assertIn('<div class="line pair first"><i data-n="2" class="deleted"></i><code class="deleted"><mark>old</mark> one</code>'
                      '<i data-n="2" class="added"></i><code class="added"><mark>new</mark> one</code></div>', diff)
        self.assertIn('<i data-n="3" class="deleted"></i><code class="deleted">old two</code><i data-n="" class="none"></i><code class="none"></code>', diff)
        self.assertIn("line pair", self.file(1, diff, "a.txt"))  # A file asked for later is shown the same way.

    def test_more_lines_can_be_shown_up_to_the_whole_file(self) -> None:
        lines = [f"<i>{n}</i>\n" for n in range(1, 101)]
        self.origin.commit({"a.txt": "".join(lines)})
        self.add_pull(1, self.origin.open_pull(1, self.origin.commit_aside({"a.txt": "".join(["added\n", *lines[:49], "changed\n", *lines[50:]])})))
        self.refresh()
        diff = self.diff(1)
        ask = f"/review/acme/app/1/lines?{shown_query(diff)}&path=a.txt"

        def shown(start: int, count: int) -> list[tuple[str, str, str]]:
            status, body = self.get(f"{ask}&from={start}&count={count}")
            self.assertEqual(status, 200)
            return re.findall(r'<div class="line"><i data-n="(\d+)"></i><i data-n="(\d+)"></i><code>&lt;i&gt;(\d+)&lt;/i&gt;</code></div>', body)

        self.assertEqual(shown(10, 2), [("9", "10", "9"), ("10", "11", "10")])  # Both versions' numbers, escaped like the rest.
        self.assertEqual(shown(90, 1000)[-1], ("100", "101", "100"))  # No further than the file.
        self.assertEqual(len(shown(5, 1000)), 43)  # Nor than the next change.
        for start in ("51", "0", "102", "x"):
            self.assertEqual(self.get(f"{ask}&from={start}&count=5")[0], 404, start)


class BinaryTests(ReviewCase):
    """Images and other binary files."""

    PNG = b"\x89PNG\r\n\x1a\n\0"

    def setUp(self) -> None:
        super().setUp()
        self.svg = '<svg xmlns="http://www.w3.org/2000/svg" width="1"><script>alert(1)</script></svg>\n'
        self.origin.commit({"old.png": self.PNG, "both.PNG": self.PNG + b"1", "font.woff2": b"\0" * 1500, "drawing.svg": self.svg})
        self.origin.git("switch", "-qc", "feature")
        self.origin.git("mv", "font.woff2", "caf\u00e9.woff2")
        self.origin.commit({"old.png": None, "both.PNG": self.PNG + b"22", "new name.jpg": b"\0jpg", "caf\u00e9.woff2": b"\0" * 1501, "page.html": b"\0<script>", "drawing.svg": self.svg.replace("1", "2")})
        (self.origin.path / "link.png").symlink_to("both.PNG")
        self.add_pull(1, self.origin.open_pull(1, self.origin.commit({})))
        self.refresh()
        self.html = self.diff(1)

    def content(self, path: str, side: str) -> tuple[int, bytes, dict[str, str]]:
        return self.fetch("GET", f"/review/acme/app/1/content?{shown_query(self.html)}&path={quote(path)}&side={side}")

    def test_images_show_the_versions_there_are_with_their_sizes(self) -> None:
        both = file_part(self.html, "both.PNG")
        self.assertEqual(re.findall(r'<img src="([^"]+)"', both), [f"/review/acme/app/1/content?{escape(shown_query(self.html))}&amp;path=both.PNG&amp;side={side}" for side in ("LEFT", "RIGHT")])
        self.assertIn("10 bytes", both)
        self.assertIn("11 bytes", both)
        self.assertIn("Swipe", both)
        for path, side in (("old.png", "LEFT"), ("new name.jpg", "RIGHT")):
            part = file_part(self.html, path)
            self.assertEqual(re.findall(r'<img [^>]*data-side="(\w+)"', part), [side])
            self.assertNotIn("Swipe", part)
            self.assertIn(f'data-image="{side}"', self.html)
        self.assertIn(">4 images</button>", self.html)
        self.assertNotIn("<img", file_part(self.html, "link.png"))

    def test_images_are_sent_as_images_that_run_nothing(self) -> None:
        for path, side, kind, body in (("both.PNG", "LEFT", "image/png", self.PNG + b"1"), ("both.PNG", "RIGHT", "image/png", self.PNG + b"22"), ("new name.jpg", "RIGHT", "image/jpeg", b"\0jpg"),
                                       ("drawing.svg", "LEFT", "image/svg+xml", self.svg.encode())):
            status, found, headers = self.content(path, side)
            self.assertEqual((status, found, headers["Content-Type"]), (200, body, kind))
            self.assertIn("sandbox", headers["Content-Security-Policy"])
            self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
            self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(self.content("new name.jpg", "LEFT")[0], 404)
        self.assertEqual(self.content("README.md", "RIGHT")[0], 404)  # It isn't changed.

    def test_an_svg_shows_its_text_too(self) -> None:
        part = file_part(self.html, "drawing.svg")
        self.assertIn("<img", part)
        self.assertIn("&lt;script&gt;", part)

    def test_other_binary_files_are_downloads(self) -> None:
        part = file_part(self.html, "caf\u00e9.woff2")
        self.assertIn("font/woff2", part)
        self.assertIn("1.5 KB", part)
        self.assertEqual(part.count("download</a>"), 2)
        self.assertEqual(self.content("caf\u00e9.woff2", "LEFT")[2]["Content-Disposition"], "attachment; filename*=UTF-8''font.woff2")
        self.assertEqual(self.content("caf\u00e9.woff2", "RIGHT")[2]["Content-Disposition"], "attachment; filename*=UTF-8''caf%C3%A9.woff2")
        _, _, headers = self.content("page.html", "RIGHT")
        self.assertEqual(headers["Content-Type"], "application/octet-stream")
        self.assertIn("attachment", headers["Content-Disposition"])


class LfsTests(ReviewCase):
    OLD, NEW = b"\x89PNG old", b"\x89PNG newer"

    def setUp(self) -> None:
        super().setUp()
        self.origin.commit({"shot.png": lfs_pointer(self.OLD), "movie.mp4": lfs_pointer(self.OLD), "text.txt": "1\n"})
        self.head = self.origin.commit_aside({"shot.png": lfs_pointer(self.NEW), "movie.mp4": lfs_pointer(self.NEW), "text.txt": "2\n"})

    def open(self) -> str:
        self.add_pull(1, self.origin.open_pull(1, self.head))
        self.refresh()
        return self.diff(1)

    def content(self, html: str, path: str, side: str) -> tuple[int, bytes]:
        return self.fetch("GET", f"/review/acme/app/1/content?{shown_query(html)}&path={path}&side={side}")[:2]

    def test_what_is_stored_locally_is_used(self) -> None:
        for content in (self.OLD, self.NEW):
            lfs_store(self.clone / ".git", content)
        html = self.open()
        part = file_part(html, "shot.png")
        self.assertIn("In Git LFS", part)
        self.assertIn(f"{len(self.NEW)} bytes", part)
        self.assertIn("<img", part)
        self.assertNotIn("oid sha256", html)
        self.assertIn("In Git LFS, video/mp4.", file_part(html, "movie.mp4"))
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}):  # Without git-lfs, most likely.
            self.assertEqual(self.content(html, "shot.png", "LEFT"), (200, self.OLD))
        self.assertEqual(self.content(html, "shot.png", "RIGHT"), (200, self.NEW))
        self.assertEqual(self.content(html, "movie.mp4", "RIGHT"), (200, self.NEW))
        self.assertFalse((self.build / "lfs.git").exists())

    def test_pointers_are_not_searched(self) -> None:
        html = self.open()
        self.assertIn("No match", self.get(f"/review/acme/app/1/search?{shown_query(html)}&q=sha256")[1])
        self.assertIn("text.txt", self.get(f"/review/acme/app/1/search?{shown_query(html)}&q=2")[1])

    @unittest.skipUnless(shutil.which("git-lfs"), "needs git-lfs")
    def test_the_others_are_downloaded_and_your_clone_is_left_alone(self) -> None:
        for content in (self.OLD, self.NEW):
            lfs_store(self.origin.path / ".git", content)
        settings = git(self.clone, "config", "--list", "--local")
        html = self.open()
        self.assertEqual(self.content(html, "shot.png", "RIGHT"), (200, self.NEW))
        (self.origin.path / ".git" / "lfs").rename(self.tmp / "gone")
        self.assertEqual(self.content(html, "shot.png", "RIGHT"), (200, self.NEW))  # Kept.
        self.assertFalse((self.clone / ".git" / "lfs").exists())
        self.assertEqual(git(self.clone, "config", "--list", "--local"), settings)

        kept = next(path for path in (self.build / "lfs.git" / "lfs" / "objects").rglob("*") if path.is_file())
        os.utime(kept, (0, 0))
        self.refresh()
        self.assertFalse(kept.exists())

    def test_one_that_is_unavailable_says_why(self) -> None:
        html = self.open()
        status, body = self.content(html, "shot.png", "RIGHT")
        self.assertEqual(status, 502)
        self.assertRegex(body.decode(), "remote missing object|isn't installed")
        self.assertIn("<code>2</code>", html)

    def test_the_address_only_comes_from_the_base_branch(self) -> None:
        self.origin.git("switch", "-qc", "feature", self.head)
        self.head = self.origin.commit({".lfsconfig": "[lfs]\n\turl = https://evil.example.com/lfs\n"})
        lfs_store(self.origin.path / ".git", self.NEW)
        html = self.open()
        self.assertIn("It changes where Git LFS files come from.", html)
        self.assertIn("https://evil.example.com/lfs", html)
        if shutil.which("git-lfs"):
            self.assertEqual(self.content(html, "shot.png", "RIGHT"), (200, self.NEW))

        self.origin.git("switch", "-q", "main")
        self.origin.commit({".lfsconfig": "[lfs]\n\turl = ssh://git@example.com/lfs\n"})
        self.add_pull(2, self.origin.open_pull(2, self.origin.commit_aside({"shot.png": lfs_pointer(self.NEW)})))
        self.refresh()
        html = self.diff(2)
        self.assertNotIn("It changes where", html)
        status, body, _ = self.fetch("GET", f"/review/acme/app/2/content?{shown_query(html)}&path=shot.png&side=LEFT")
        self.assertEqual(status, 502)
        self.assertIn("only downloaded over HTTPS, not from ssh://git@example.com/lfs", body.decode())


class SubmoduleTests(ReviewCase):
    def setUp(self) -> None:
        super().setUp()
        self.library = self.github_repo("acme/library")
        self.old = self.library.commit({"code.txt": "one\n"}, "Start")
        self.library.commit({"code.txt": "one\ntwo\n"}, "Add <two>")
        self.library.git("update-index", "--add", "--cacheinfo", f"160000,{'a' * 40},deep")
        self.library.git("commit", "-qm", "Go deeper")
        self.new = self.library.head
        self.modules = '[submodule "lib"]\n\tpath = libs/library\n\turl = ../library.git\n'

    def commit(self, oid: str | None, files: Files, message: str = "Change") -> str:
        """Commits the submodule at that version, and the files."""
        for name, content in files.items():
            (self.origin.path / name).write_text(str(content))
        self.origin.git("add", "-A")
        if oid:
            self.origin.git("update-index", "--add", "--cacheinfo", f"160000,{oid},libs/library")
        self.origin.git("commit", "-qm", message)
        self.origin.git("reset", "-q", "--hard")
        return self.origin.head

    def update(self, files: Files | None = None, new: str | None = None) -> str:
        """A pull request that updates the submodule. Returns its diff."""
        self.commit(self.old, {".gitmodules": self.modules})
        self.origin.git("switch", "-qc", "feature")
        self.add_pull(1, self.origin.open_pull(1, self.commit(new or self.new, (files or {}) | {"other.txt": "still here\n"})))
        self.refresh()
        return self.diff(1)

    def test_an_update_shows_its_commits_and_code(self) -> None:
        html = self.update()
        self.assertIn("still here", html)
        self.assertNotIn("problem reason", html)
        part = self.file(1, html, "libs/library")
        self.assertIn("It brings in 2 commits, and changes 2 files.", part)
        self.assertIn("Add &lt;two&gt;", part)
        self.assertIn("<code>two</code>", part)
        self.assertIn(f"Submodule: none → <code>{'a' * 12}</code>", part)  # Its own submodule.
        self.assertIn(f"https://github.com/acme/library/compare/{self.old}...{self.new}", part)
        own = self.build / "clones" / "acme" / "library.git"
        self.assertTrue(own.exists())
        os.utime(own / "HEAD", (0, 0))
        self.refresh()
        self.assertFalse(own.exists())

    def test_your_clone_of_it_is_used(self) -> None:
        git(self.tmp, "clone", "-q", "https://github.com/acme/library.git", str(self.tmp / "work" / "acme" / "library"))
        self.assertIn("<code>two</code>", self.file(1, self.update(), "libs/library"))
        self.assertFalse((self.build / "clones").exists())

    def test_a_new_one_is_a_warning(self) -> None:
        self.origin.git("switch", "-qc", "feature")
        self.add_pull(1, self.origin.open_pull(1, self.commit(self.new, {".gitmodules": self.modules})))
        self.refresh()
        html = self.diff(1)
        self.assertIn("It adds a submodule.", html)
        self.assertIn("libs/library comes from ../library.git", html)
        self.assertIn(f"none → <code>{self.new[:12]}</code>", self.file(1, html, "libs/library"))
        self.assertFalse((self.build / "clones").exists())

    def test_a_new_one_from_nowhere_is_a_warning(self) -> None:
        self.origin.git("switch", "-qc", "feature")
        self.add_pull(1, self.origin.open_pull(1, self.commit(self.new, {})))
        self.refresh()
        self.assertIn("libs/library doesn’t say where it comes from", self.diff(1))

    def test_a_new_address_is_a_warning(self) -> None:
        html = self.update({".gitmodules": self.modules.replace("../library", "https://evil.example.com/library")})
        self.assertIn("It changes where a submodule comes from.", html)
        self.assertIn("https://evil.example.com/library.git", html)
        self.assertIn("so it isn’t fetched", self.file(1, html, "libs/library"))
        self.assertFalse((self.build / "clones").exists())

    def test_one_that_cannot_be_read_says_so(self) -> None:
        self.library.path.rename(self.tmp / "gone")
        html = self.update()
        part = self.file(1, html, "libs/library")
        self.assertIn(f"<code>{self.old[:12]}</code> → <code>{self.new[:12]}</code>. acme/library can’t be read.", part)
        self.assertIn("still here", html)

    def test_one_that_is_not_on_github(self) -> None:
        self.modules = self.modules.replace("../library.git", "https://example.com/library.git")
        self.assertIn("It isn’t on GitHub, but at https://example.com/library.git.", self.file(1, self.update(), "libs/library"))

    def test_an_update_shows_whatever_your_clone_ignores(self) -> None:
        self.commit(self.old, {".gitmodules": self.modules})
        self.origin.git("switch", "-qc", "feature")
        for number, ignored in enumerate(("all", "dirty", "untracked", "none"), 1):
            with self.subTest(ignored):
                (self.clone / ".gitmodules").write_text(f"{self.modules}\tignore = {ignored}\n")
                self.origin.git("reset", "-q", "--hard", "main")
                updated = self.commit(self.new, {"other.txt": f"{number}\n"})
                self.add_pull(number, self.origin.open_pull(number, self.commit(None, {"other.txt": "more\n"})))
                self.refresh()
                html = self.diff(number)
                self.assertIn("2 files<", html)
                for shown in (html, self.diff(number, f"?commits={updated}")):
                    self.assertIn('data-file="libs%2Flibrary"', shown)
                touching = self.get(f"/review/acme/app/{number}/commits?{shown_query(html)}&path=libs/library")[1]
                self.assertEqual(json.loads(touching), {"commits": [updated]})


class SearchTests(ReviewCase):
    def setUp(self) -> None:
        super().setUp()
        self.origin.commit({"a.txt": "".join(f"line {n}\n" for n in range(1, 60)) + "Needle here\n", "other.txt": "needle\n", "gone.txt": "a needle gone\n", "big.lock": "x\n"})
        self.origin.git("switch", "-qc", "feature")
        self.origin.git("mv", "a.txt", "sub dir.txt")
        text = (self.origin.path / "sub dir.txt").read_text()
        self.origin.commit({"sub dir.txt": "a <needle>\n" + text.replace("line 5\n", "changed\n"), "gone.txt": None, "yarn.lock": "needle\n", "x.bin": b"\0needle"})
        self.add_pull(1, self.origin.open_pull(1))
        self.refresh()
        self.shown = shown_query(self.diff(1))

    def search(self, text: str) -> list[tuple[str, str, str, str, str]]:
        """Each match: its file, side, line, text, and whether it is in a changed line."""
        status, body = self.get(f"/review/acme/app/1/search?{self.shown}&q={quote(text)}")
        self.assertEqual(status, 200, body)
        found = re.findall(r'<a href="#([^"]+)" data-side="(\w+)" data-line="(\d+)"><i [^>]+></i><code>(.*?)</code>(?:<span class="\w+">(\w+)</span>)?</a>', body)
        return [(unquote(path), side, line, code, tag) for path, side, line, code, tag in found]

    def test_every_changed_file_is_searched_changed_lines_or_not(self) -> None:
        self.assertEqual(self.search("needle"), [
            ("gone.txt", "LEFT", "1", "a <mark>needle</mark> gone", "removed"),
            ("sub dir.txt", "RIGHT", "1", "a &lt;<mark>needle</mark>&gt;", "changed"),
            ("sub dir.txt", "RIGHT", "61", "<mark>Needle</mark> here", ""),
            ("yarn.lock", "RIGHT", "1", "<mark>needle</mark>", "changed"),
        ])
        self.assertEqual([match[2] for match in self.search("Needle")], ["61"])
        self.assertEqual([match[:3] for match in self.search("line 5")][:1], [("sub dir.txt", "LEFT", "5")])

    def test_a_file_name_on_two_lines(self) -> None:
        self.add_pull(2, self.origin.open_pull(2, self.origin.commit({"on two\nlines.txt": "one\nneedle\n"})))
        self.refresh()
        self.shown = shown_query(self.diff(2))
        self.assertIn(("on two\nlines.txt", "RIGHT", "2", "<mark>needle</mark>", "changed"), [match for match in self.search("needle")])

    def test_the_text_is_literal_and_never_an_option(self) -> None:
        for text in ("n..dle", "--help", "-O/usr/bin/true", ".*", "$(id)"):
            self.assertEqual(self.search(text), [], text)
        self.assertEqual(len(self.search("<needle>")), 1)
        self.assertEqual(self.get(f"/review/acme/app/1/search?{self.shown}&q=a%0Ab")[0], 404)
        self.assertEqual(self.get(f"/review/acme/app/1/search?{self.shown}&q=")[0], 404)

    def open_with(self, before: Files, after: Files) -> str:
        """Another pull request, which does that. Returns its diff."""
        self.origin.git("switch", "-q", "main")
        self.origin.commit(before)
        self.add_pull(3, self.origin.open_pull(3, self.origin.commit_aside(after)))
        self.refresh()
        html = self.diff(3)
        self.shown = shown_query(html)
        return html

    def test_capitals_of_letters_with_accents(self) -> None:
        self.open_with({"u.txt": "x\n"}, {"u.txt": "École\nune école\nCAFÉ\n"})
        self.assertEqual([match[2:4] for match in self.search("école")], [("1", "<mark>École</mark>"), ("2", "une <mark>école</mark>")])
        self.assertEqual([match[2:4] for match in self.search("École")], [("1", "<mark>École</mark>")])
        self.assertEqual([match[2:4] for match in self.search("café")], [("3", "<mark>CAFÉ</mark>")])

    def test_a_text_with_accents_in_a_file_that_is_not_utf_8(self) -> None:
        self.open_with({"l.txt": "x\n", "u.txt": "x\n"}, {"l.txt": "un caf\xe9\nCAF\xe9\nCAF\xc9\nna\xefve\n".encode("latin-1"), "u.txt": "café\n\u9a6c\n"})
        self.assertEqual([match[0:4:3] for match in self.search("café")], [("l.txt", "un <mark>café</mark>"), ("l.txt", "<mark>CAFé</mark>"), ("u.txt", "<mark>café</mark>")])
        self.assertEqual([match[0:4:3] for match in self.search("CAFÉ")], [("l.txt", "<mark>CAFÉ</mark>")])
        self.assertEqual("\u9a6c".encode(), "é©¬".encode("latin-1"))
        self.assertEqual([match[0:3:2] for match in self.search("é")], [("l.txt", "1"), ("l.txt", "2"), ("u.txt", "1")])
        self.assertEqual(self.search("é©¬"), [])
        self.assertEqual([match[3] for match in self.search("\u9a6c")], ["<mark>\u9a6c</mark>"])
        self.assertEqual(self.get(f"/review/acme/app/1/search?{self.shown}&q=%E9")[0], 502)  # Git refuses what isn't UTF-8 itself, and the page says why.

    def test_what_is_marked_is_what_was_found(self) -> None:
        self.open_with({"u.txt": "x\n"}, {"u.txt": "İİİİ Needle tail\nİ İstanbul, istanbul\n"})
        self.assertEqual([match[3] for match in self.search("needle")], ["İİİİ <mark>Needle</mark> tail"])
        self.assertEqual([match[3] for match in self.search("istanbul")], ["İ İstanbul, <mark>istanbul</mark>"])

    def test_a_line_whose_whitespace_change_is_hidden_is_found_once(self) -> None:
        self.open_with({"ws.js": "indented();\nold();\n"}, {"ws.js": "  indented();\nnew();\n"})
        self.assertEqual(self.search("indented"), [("ws.js", "RIGHT", "1", "<mark>indented</mark>();", "")])
        self.shown += "&whitespace=all"
        self.assertEqual([match[1::3] for match in self.search("indented")], [("LEFT", "removed"), ("RIGHT", "changed")])

    def test_what_is_found_in_a_file_without_a_changed_line_can_be_shown(self) -> None:
        text = "".join(f"line {n}\n" for n in range(1, 60)) + "far away\n"
        run = self.origin.path / "run.sh"
        self.origin.git("switch", "-q", "main")
        self.origin.commit({"old.txt": text, "run.sh": "far away, in a program\n", "ws.js": "f(far, away); // far away\n", "drawing.svg": "<svg>\n<!-- far away -->\n</svg>\n"})
        self.origin.git("switch", "-qc", "other")
        self.origin.git("mv", "old.txt", "new.txt")
        self.origin.git("mv", "drawing.svg", "picture.svg")
        run.chmod(0o755)
        self.add_pull(3, self.origin.open_pull(3, self.origin.commit({"ws.js": "f(far,  away); // far away\n"})))
        self.refresh()
        html = self.diff(3)
        self.shown = shown_query(html)
        found = [(path, line) for path, _, line, _, _ in self.search("far away")]
        self.assertEqual(found, [("new.txt", "60"), ("picture.svg", "2"), ("run.sh", "1"), ("ws.js", "1")])
        notes = {"new.txt": "Renamed without changes.", "picture.svg": 'class="images"', "run.sh": "No line changed.", "ws.js": "Only whitespace changed."}
        for path, line in found:
            with self.subTest(path):
                body = self.file(3, html, path)
                self.assertIn(notes[path], body)
                self.assertIn('data-new="1"', body)
                status, lines = self.get(f"/review/acme/app/3/lines?{self.shown}&path={path}&from={line}&count=1")
                self.assertEqual((status, "far" in lines), (200, True))


class TreeTests(ReviewCase):
    def tree(self, files: Files) -> str:
        self.add_pull(1, self.origin.open_pull(1, self.origin.commit_aside(files)))
        self.refresh()
        html = self.diff(1, "?files=tree")
        return html[html.index("<nav") : html.index("</nav>")]

    def outline(self, nav: str) -> list[str]:
        """Each folder and file of the tree, indented by depth."""
        rows, depth = [], 0
        for folder, closing, file in re.findall(r"<summary>([^<]*)</summary>|(</details>)|<li><a [^>]*>([^<]*)</a>", nav.replace("<wbr>", "")):
            if closing:
                depth -= 1
            else:
                rows.append("  " * depth + (folder or file))
                depth += bool(folder)
        return rows

    def test_folders_that_only_hold_another_share_its_row(self) -> None:
        nav = self.tree({name: "x\n" for name in (
            "build.gradle", "app/src/main/java/com/acme/pay/Card.java", "app/src/main/java/com/acme/pay/api/v1/Api.java", "app/src/main/java/com/acme/App.java",
            "app/src/test/java/com/acme/pay/CardTest.java", "docs/guide/intro.md", "docs/guide/Setup.md",
        )})
        self.assertEqual(self.outline(nav), [
            "app/src/",
            "  main/java/com/acme/",
            "    pay/",
            "      api/v1/",
            "        Api.java",
            "      Card.java",
            "    App.java",
            "  test/java/com/acme/pay/",
            "    CardTest.java",
            "docs/guide/",
            "  intro.md",
            "  Setup.md",
            "build.gradle",
        ])

    def test_the_diffs_follow_the_order_shown(self) -> None:
        self.tree({"a.txt": "x\n", "src/Foo.kt": "x\n", "test/FooTest.kt": "x\n", "src/Zoo.kt": "x\n"})
        names = {query: re.findall(r'<article [^>]*data-file="([^"]+)"', self.diff(1, query)) for query in ("", "?files=tree")}
        self.assertEqual(names[""], ["a.txt", "src%2FFoo.kt", "test%2FFooTest.kt", "src%2FZoo.kt"])
        self.assertEqual(names["?files=tree"], ["src%2FFoo.kt", "src%2FZoo.kt", "test%2FFooTest.kt", "a.txt"])

    def test_folder_names_are_text(self) -> None:
        self.assertEqual(self.outline(self.tree({"<b>/a.txt": "x\n", "c/a.txt": "x\n"}))[0], "&lt;b&gt;/")

    def test_very_deep_folders(self) -> None:
        # Too deep for the file system, which is no limit to Git.
        blob = self.origin.git("hash-object", "-w", "--stdin", stdin=b"x\n")
        entries = "".join(f"100644 {blob}\t{'d/' * depth}f\n" for depth in range(1500))
        self.origin.git("read-tree", "HEAD")
        self.origin.git("update-index", "--index-info", stdin=entries.encode())
        commit = self.origin.git("commit-tree", self.origin.git("write-tree"), "-p", "HEAD", "-m", "Deep")
        self.origin.git("reset", "-q")
        self.add_pull(1, self.origin.open_pull(1, commit))
        self.assertEqual(self.diff(1, "?files=tree").count("<article"), 1500)


class CommitTests(ReviewCase):
    """main moves on while the pull request, on `feature`, adds one.txt, merges main, then changes one.txt again."""

    def setUp(self) -> None:
        super().setUp()
        self.origin.commit({"shared.txt": "a\nb\nc\n", "old name.txt": "kept\n" * 20})
        self.origin.git("switch", "-qc", "feature")
        self.first = self.origin.commit({"one.txt": "1\n", "shared.txt": "a\nb\nfeature\n"}, "Add one <b>\n\nBecause <i>two</i>.")
        self.origin.git("switch", "-q", "main")
        self.origin.commit({"base.txt": "from main\n", "shared.txt": "main\nb\nc\n"}, "On main")
        self.origin.git("switch", "-q", "feature")
        self.origin.git("merge", "-q", "--no-edit", "main")
        self.merge = self.origin.head
        self.origin.git("mv", "old name.txt", "new name.txt")
        self.second = self.origin.commit({"one.txt": "1\n2\n"}, "Change one")
        self.third = self.origin.commit({"new name.txt": "kept\n" * 20 + "more\n"}, "Change the other")
        self.add_pull(1, self.origin.open_pull(1))
        self.refresh()

    def listed(self, html: str) -> list[str]:
        return re.findall(r'<li data-commit="(\w+)"', html)

    def picked(self, html: str) -> list[str]:
        return re.findall(r'<li data-commit="(\w+)" class=picked>', html)

    def files(self, html: str) -> list[str]:
        return sorted(unquote(name) for name in re.findall(r'<article [^>]*data-file="([^"]+)"', html))

    def test_the_commits_are_folded_and_all_listed_but_merges_of_the_base_branch(self) -> None:
        html = self.diff(1)
        self.assertEqual(self.listed(html), [self.first, self.second, self.third])
        self.assertIn(">3 commits</button>", html)
        self.assertIn('id="commit-list" hidden', html)
        self.assertIn("1 merge of the base branch isn’t listed", html)
        self.assertIn("Add one &lt;b&gt;", html)
        self.assertEqual(self.picked(html), [])

    def test_a_merge_of_another_branch_is_listed(self) -> None:
        self.origin.git("switch", "-qc", "side", self.second)
        side = self.origin.commit({"side.txt": "x\n"}, "Aside")
        self.origin.git("switch", "-q", "feature")
        self.origin.git("merge", "-q", "--no-edit", "side")
        self.add_pull(2, self.origin.open_pull(2))
        html = self.diff(2)
        self.assertEqual(set(self.listed(html)), {self.first, self.second, self.third, side, self.origin.head})
        # Neither of the two has the other's changes.
        html = self.diff(2, f"?commits={self.third}..{side}")
        self.assertIn("on two branches merged later", html)
        self.assertEqual(self.files(html), self.files(self.diff(2)))

    def test_one_commit(self) -> None:
        html = self.diff(1, f"?commits={self.first}")
        self.assertEqual(self.files(html), ["one.txt", "shared.txt"])
        self.assertEqual(self.picked(html), [self.first])
        self.assertIn("Commit 1 of 3", html)
        self.assertIn("Because &lt;i&gt;two&lt;/i&gt;.", html)
        self.assertNotIn("main", file_part(html, "shared.txt"))
        self.assertIn(f'data-head="{self.third}"', html)

    def test_a_range_leaves_out_files_only_the_base_branch_changed(self) -> None:
        for commits in (f"{self.first}..{self.second}", f"{self.second}..{self.first}"):
            html = self.diff(1, f"?commits={commits}")
            self.assertEqual(self.files(html), ["new name.txt", "one.txt", "shared.txt"])
            self.assertEqual(self.picked(html), [self.first, self.second])
            self.assertIn("Commits 1 to 2 of 3", html)
        self.assertEqual(self.get(f"/review/acme/app/1/file?{shown_query(html)}&path=base.txt")[0], 404)
        self.assertIn("feature", self.file(1, html, "shared.txt"))
        self.assertNotIn("from main", self.get(f"/review/acme/app/1/search?{shown_query(html)}&q=from+main")[1])

    def test_conflicts_settled_by_merging_the_base_branch_are_in_a_range(self) -> None:
        self.origin.git("switch", "-q", "main")
        self.origin.commit({"base.txt": "again\n"})
        self.origin.git("switch", "-q", "feature")
        self.origin.git("merge", "-q", "--no-commit", "main")
        self.origin.commit({"base.txt": "settled\n"}, "Merge main")
        last = self.origin.commit({"one.txt": "3\n"}, "Last")
        self.add_pull(2, self.origin.open_pull(2))
        self.assertEqual(self.files(self.diff(2, f"?commits={self.third}..{last}")), ["base.txt", "new name.txt", "one.txt"])

    def test_commits_no_longer_there(self) -> None:
        html = self.diff(1, f"?commits={'1' * 40}")
        self.assertIn("This is the whole diff.", html)
        self.assertEqual(self.files(html), ["new name.txt", "one.txt", "shared.txt"])
        self.assertEqual(self.picked(self.diff(1, "?commits=--help")), [])

    def test_the_layout_follows_the_size_of_what_is_shown(self) -> None:
        big = self.origin.commit({"big.txt": "x\n" * 2000}, "Big")
        self.add_pull(2, self.origin.open_pull(2))
        self.assertIn('data-layout="files"', self.diff(2))
        self.assertIn('data-layout="files"', self.diff(2, f"?commits={big}"))
        self.assertIn('data-layout="single"', self.diff(2, f"?commits={self.second}"))

    def test_a_commit_from_an_impossible_date(self) -> None:
        with mock.patch.dict(os.environ, {"GIT_AUTHOR_DATE": "@999999999999 +0000"}):
            head = self.origin.commit_aside({"late.txt": "x\n"}, "From the future")
        self.add_pull(2, self.origin.open_pull(2, head))
        self.refresh()
        self.assertIn("From the future", self.diff(2))

    def test_hundreds_of_commits(self) -> None:
        stream = "".join(
            f"commit refs/heads/many\ncommitter A <a@example.com> {1700000000 + n} +0000\ndata <<END\nCommit {n}\nEND\n" + (f"from {self.third}\n" if n == 0 else "")
            + f"M 644 inline many.txt\ndata <<END\n{n}\nEND\n\n"
            for n in range(300)
        )
        self.origin.git("fast-import", "--quiet", stdin=stream.encode())
        self.add_pull(2, self.origin.open_pull(2, self.origin.git("rev-parse", "many")))
        html = self.diff(2)
        self.assertEqual(len(self.listed(html)), 303)
        self.assertIn('data-layout="single"', html)

    def touching(self, path: str) -> list[str]:
        status, body = self.get(f"/review/acme/app/1/commits?{shown_query(self.diff(1))}&path={quote(path)}")
        self.assertEqual(status, 200, body)
        return [commit for commit in json.loads(body)["commits"] if commit != self.merge]

    def test_the_commits_that_touched_a_file(self) -> None:
        self.assertEqual(self.touching("one.txt"), [self.first, self.second])
        self.assertEqual(self.touching("shared.txt"), [self.first])
        self.assertEqual(self.touching("new name.txt"), [self.second, self.third])

    def writer(self, html: str, path: str, side: str, line: int) -> str | None:
        status, body = self.get(f"/review/acme/app/1/writer?{shown_query(html)}&path={quote(path)}&side={side}&line={line}")
        self.assertEqual(status, 200, body)
        commit: str | None = json.loads(body).get("commit")
        return commit

    def test_the_commit_that_wrote_a_line(self) -> None:
        html = self.diff(1)
        self.assertEqual([self.writer(html, "one.txt", "RIGHT", line) for line in (1, 2, 3)], [self.first, self.second, None])
        self.assertEqual([self.writer(html, "shared.txt", "RIGHT", line) for line in (1, 2, 3)], [None, None, self.first])
        self.assertEqual(self.writer(html, "new name.txt", "RIGHT", 21), self.third)
        self.assertIsNone(self.writer(html, "shared.txt", "LEFT", 3))
        narrowed = self.diff(1, f"?commits={self.second}")
        self.assertEqual(self.writer(narrowed, "one.txt", "LEFT", 1), self.first)
        self.assertIsNone(self.writer(self.diff(1, f"?commits={self.first}"), "shared.txt", "LEFT", 1))


class SinceReviewTests(ReviewCase):
    """You reviewed the pull request at `reviewed`. main changed since."""

    def setUp(self) -> None:
        super().setUp()
        self.shared = "".join(f"{n}\n" for n in range(1, 21))
        self.origin.commit({"shared.txt": self.shared, "base.txt": "a\n"})
        self.origin.git("switch", "-qc", "feature")
        self.reviewed = self.origin.commit({"one.txt": "1\n", "kept.txt": "same\n", "shared.txt": self.shared + "feature\n", "dropped.txt": "x\n"}, "First")
        self.origin.git("switch", "-q", "main")
        self.origin.commit({"base.txt": "b\n", "shared.txt": "main\n" + self.shared}, "On main")
        self.origin.git("switch", "-q", "feature")

    def review(self, head: str, reviewer: str = ME, commit: str | None = None) -> None:
        self.add_pull(1, self.origin.open_pull(1, head), reviews={"nodes": [review(reviewer, "COMMENTED", on=commit or self.reviewed)]})
        self.refresh()

    def files(self, html: str) -> list[str]:
        return sorted(re.findall(r'<article [^>]*data-file="([^"]+)"', html))

    def test_only_what_changed_since(self) -> None:
        self.origin.git("merge", "-q", "--no-edit", "main")
        self.review(self.origin.commit({"one.txt": "1\n2\n", "dropped.txt": None}, "Second"))
        self.assertIn('id="since-review"', self.diff(1))
        html = self.diff(1, "?since=review")
        self.assertEqual(self.files(html), ["dropped.txt", "one.txt"])
        self.assertNotIn('data-n="1"></i><i data-n=""></i><code>1<', html)
        self.assertIn("Changes since your last review", html)
        self.assertIn('id="whole-diff"', html)
        self.assertIn(">2<", self.file(1, html, "one.txt"))
        self.assertEqual(self.get(f"/review/acme/app/1/file?{shown_query(html)}&path=shared.txt")[0], 404)
        self.assertIn('href="/review/acme/app/1?since=review"', self.get("/?view=reviews")[1])

    def test_after_a_force_push_the_reviewed_commit_is_fetched(self) -> None:
        self.origin.git("reset", "-q", "--hard", "main")
        rebased = self.origin.commit({"one.txt": "new\n", "kept.txt": "same\n", "shared.txt": "main\n" + self.shared + "feature\n", "dropped.txt": "x\n"}, "Rebased")
        self.review(rebased)
        self.assertNotIn(self.reviewed, git(self.clone, "rev-list", "--all"))
        self.assertEqual(self.files(self.diff(1, "?since=review")), ["one.txt"])

    def test_a_file_with_another_name(self) -> None:
        text, image = "".join(f"{n}\n" for n in range(20)), b"\0" + bytes(range(200))
        self.origin.git("switch", "-q", "main")
        self.origin.commit({"kept-name.txt": text, "kept-name.bin": image, "back.bin": image[::-1], "base-name.txt": text + "base\n"})
        self.origin.git("switch", "-q", "feature")
        self.origin.git("merge", "-q", "--no-edit", "main")
        self.origin.git("mv", "kept-name.txt", "moved.txt")
        self.origin.git("mv", "kept-name.bin", "moved.bin")
        self.origin.git("mv", "back.bin", "away.bin")
        self.reviewed = self.origin.commit({"added.txt": text + "added\n", "added.bin": image + b"added", "away.bin": image[::-1] + b"edited", "base-name.txt": text + "base, edited\n"}, "Named")
        self.origin.git("switch", "-q", "main")
        self.origin.git("mv", "base-name.txt", "renamed-by-base.txt")
        self.origin.commit({})
        self.origin.git("switch", "-q", "feature")
        self.origin.git("merge", "-q", "--no-edit", "main")
        self.assertEqual(self.files_since_review(), [])
        for old, new in (("added.txt", "added-too.txt"), ("added.bin", "added-too.bin"), ("moved.txt", "moved-too.txt"), ("moved.bin", "kept-name.bin"), ("away.bin", "back.bin")):
            self.origin.git("mv", old, new)
        self.origin.commit({})
        self.assertEqual(self.files_since_review(), ["added-too.bin", "added-too.txt", "back.bin", "kept-name.bin", "moved-too.txt"])

    def make_executable(self, *names: str) -> None:
        for name in names:
            (self.origin.path / name).chmod(0o755)
        self.origin.commit({})

    def test_a_file_that_became_executable(self) -> None:
        files: Files = {"tool.bin": b"\0\1", "tool.txt": "1\n"}
        self.origin.git("switch", "-q", "main")
        self.origin.commit(files)
        self.origin.git("switch", "-q", "feature")
        self.origin.git("merge", "-q", "--no-edit", "main")
        self.reviewed = self.origin.commit({"tool.bin": b"\0\2", "tool.txt": "1\n2\n", "added.bin": b"\0\3"})
        self.origin.git("switch", "-q", "main")
        self.make_executable("tool.bin", "tool.txt")
        self.origin.git("switch", "-q", "feature")
        self.origin.git("merge", "-q", "--no-edit", "main")
        self.assertEqual(self.files_since_review(), [])  # Only the base branch did it.
        self.make_executable("added.bin", "one.txt")
        self.assertEqual(self.files_since_review(), ["added.bin", "one.txt"])
        self.assertIn("Mode 100644 → 100755", file_part(self.diff(1, "?since=review"), "added.bin"))

    def test_a_file_that_was_deleted_or_brought_back(self) -> None:
        copied: Files = {"copied.txt": "".join(f"{n}\n" for n in range(20)), "copied.bin": b"\0" + bytes(range(100))}
        renamed: Files = {"renamed.txt": "".join(f"line {n}\n" for n in range(20)), "renamed.bin": b"\0" + bytes(range(100, 200))}
        self.origin.git("switch", "-q", "main")
        self.origin.commit(copied | renamed)
        self.origin.git("switch", "-q", "feature")
        self.origin.git("merge", "-q", "--no-edit", "main")
        for kind in ("txt", "bin"):
            self.origin.git("mv", f"renamed.{kind}", f"new-name.{kind}")
        self.reviewed = self.origin.commit({"copy.txt": copied["copied.txt"], "copy.bin": copied["copied.bin"]})
        self.origin.git("switch", "-q", "main")
        self.origin.commit({"base.txt": "c\n"})
        self.origin.git("switch", "-q", "feature")
        self.origin.git("merge", "-q", "--no-edit", "main")
        self.assertEqual(self.files_since_review(), [])
        self.origin.commit({"copied.txt": None, "copied.bin": None} | renamed)
        self.assertEqual(self.files_since_review(), ["copied.bin", "copied.txt", "renamed.bin", "renamed.txt"])

    def test_a_binary_file_whose_contents_the_base_branch_changed(self) -> None:
        image = b"\0" + bytes(range(200))
        self.origin.git("switch", "-q", "main")
        self.origin.commit({"tool.bin": image, "image.bin": image[::-1]})
        self.origin.git("switch", "-q", "feature")
        self.origin.git("merge", "-q", "--no-edit", "main")
        self.origin.git("mv", "image.bin", "moved.bin")
        self.make_executable("tool.bin")
        self.reviewed = self.origin.head
        self.origin.git("switch", "-q", "main")
        self.origin.commit({"tool.bin": image + b"base", "image.bin": image[::-1] + b"base"})
        self.origin.git("switch", "-q", "feature")
        self.origin.git("merge", "-q", "--no-edit", "main")
        self.assertEqual(self.files_since_review(), [])
        self.origin.commit({"tool.bin": image + b"changed", "moved.bin": image[::-1] + b"changed"})
        self.assertEqual(self.files_since_review(), ["moved.bin", "tool.bin"])

    def test_an_edit_that_went_to_a_copy_of_the_file(self) -> None:
        text = "".join(f"{n}\n" for n in range(20))
        self.origin.git("switch", "-q", "main")
        self.origin.commit({"v1.txt": text})
        self.origin.git("switch", "-q", "feature")
        self.origin.git("merge", "-q", "--no-edit", "main")
        self.reviewed = self.origin.commit({"v1.txt": text + "edited\n"})
        self.origin.git("switch", "-q", "main")
        self.origin.commit({"v2.txt": text})
        self.origin.git("switch", "-q", "feature")
        self.origin.git("merge", "-q", "--no-edit", "main")
        self.assertEqual(self.files_since_review(), [])
        self.origin.commit({"v1.txt": None, "v2.txt": text + "edited\n"})
        self.assertEqual(self.files_since_review(), ["v2.txt"])  # Which says that it was v1.txt.

    def test_lines_that_only_moved(self) -> None:
        lines = [f"{n}\n" for n in range(20)]
        self.origin.git("switch", "-q", "main")
        self.origin.commit({"own.txt": "".join(lines), "both.txt": "".join(lines)})
        self.origin.git("switch", "-q", "feature")
        self.origin.git("merge", "-q", "--no-edit", "main")
        self.reviewed = self.origin.commit({name: "".join([*lines[:15], "added\n", *lines[15:]]) for name in ("own.txt", "both.txt")})
        self.origin.git("switch", "-q", "main")
        self.origin.commit({"both.txt": "".join(["base\n", *lines])})
        self.origin.git("switch", "-q", "feature")
        self.origin.git("merge", "-q", "--no-edit", "main")
        self.assertEqual(self.files_since_review(), [])
        self.origin.commit({"own.txt": "".join([*lines[:4], "added\n", *lines[4:]])})
        self.assertEqual(self.files_since_review(), ["own.txt"])

    def test_a_file_renamed_from_another_one(self) -> None:
        first: Files = {"first.txt": "".join(f"{n}\n" for n in range(20)), "first.bin": b"\0" + bytes(range(100))}
        self.origin.git("switch", "-q", "main")
        self.origin.commit(first | {"second.txt": "".join(f"line {n}\n" for n in range(20)), "second.bin": b"\0" + bytes(range(100, 200))})
        self.origin.git("switch", "-q", "feature")
        self.origin.git("merge", "-q", "--no-edit", "main")
        for kind in ("txt", "bin"):
            self.origin.git("mv", f"first.{kind}", f"icon.{kind}")
        self.reviewed = self.origin.commit({})
        for kind in ("txt", "bin"):
            self.origin.git("mv", "-f", f"second.{kind}", f"icon.{kind}")
        self.origin.commit(first)
        self.assertLessEqual({"icon.bin", "icon.txt"}, {*self.files_since_review()})

    def files_since_review(self) -> list[str]:
        self.github.listed["review-requested:@me"].clear()
        self.review(self.origin.head)
        return self.files(self.diff(1, "?since=review"))

    def test_github_no_longer_has_the_reviewed_commit(self) -> None:
        self.review(self.origin.commit({"one.txt": "2\n"}), commit="1" * 40)
        html = self.diff(1, "?since=review")
        self.assertIn("GitHub no longer has the commit you last reviewed.", html)
        self.assertEqual(self.files(html), ["dropped.txt", "kept.txt", "one.txt", "shared.txt"])

    def test_nothing_changed(self) -> None:
        self.origin.git("merge", "-q", "--no-edit", "main")
        self.review(self.origin.head)
        html = self.diff(1, "?since=review")
        self.assertIn("Nothing changed since your last review.", html)
        self.assertIn('id="whole-diff"', html)

    def test_not_offered_before_you_review_it(self) -> None:
        self.review(self.origin.commit({"one.txt": "2\n"}), reviewer="alice")
        self.assertNotIn('id="since-review"', self.diff(1))
        self.assertIn("You haven’t reviewed this pull request.", self.diff(1, "?since=review"))

    def test_an_answer_in_a_thread_is_no_review(self) -> None:
        second = self.origin.commit({"one.txt": "1\n2\n"}, "Second")
        head = self.origin.commit({"kept.txt": "changed\n"}, "Third")
        mine = [review(ME, "COMMENTED", on=self.reviewed, starts=1), review(ME, "COMMENTED", on=head, answers=1)]
        commits = {"totalCount": 3, "nodes": [commit(oid) for oid in (self.reviewed, second, head)]}
        self.add_pull(1, self.origin.open_pull(1), "involves:@me", reviews={"nodes": mine}, allCommits=commits)
        self.refresh()
        page = self.get("/?view=reviews")[1]
        self.assertIn('id="lane-commits"', page)
        self.assertIn("2 unseen commits", page)
        self.assertEqual(self.files(self.diff(1, "?since=review")), ["kept.txt", "one.txt"])

    def test_the_layout_follows_what_is_shown(self) -> None:
        self.origin.commit({"big.txt": "x\n" * 2000})
        self.reviewed = self.origin.head
        self.review(self.origin.commit({"one.txt": "2\n"}))
        self.assertIn('data-layout="files"', self.diff(1))
        self.assertIn('data-layout="single"', self.diff(1, "?since=review"))


class SinceReviewInAStackTests(ReviewCase):
    """You reviewed #2, which is based on the branch of #1. Both were rewritten since."""

    def setUp(self) -> None:
        super().setUp()
        self.origin.git("switch", "-qc", "parent")
        self.parents = [self.origin.commit({"parent.txt": "1\n"}, "Parent")]
        self.origin.git("switch", "-qc", "child")
        self.reviewed = self.origin.commit({"child.txt": "1\n", "kept.txt": "same\n"}, "Child")

    def amend_parent(self, files: Files) -> None:
        """And rebases the child on it."""
        self.origin.git("switch", "-q", "parent")
        self.origin.git("reset", "-q", "--soft", "HEAD~")
        self.origin.commit(files, "Parent, amended")
        self.rebase()

    def rebase(self) -> None:
        self.origin.git("switch", "-q", "child")
        self.origin.git("rebase", "-q", "--onto", "parent", self.parents[-1])
        self.parents.append(self.origin.git("rev-parse", "parent"))

    def files(self, dropped: Sequence[str]) -> list[str]:
        """What is new since your review, when force-pushes dropped those commits from the parent's branch."""
        self.add_pull(1, self.origin.open_pull(1, self.parents[-1]))
        self.add_pull(2, self.origin.open_pull(2, self.origin.git("rev-parse", "child")), base="parent", reviews={"nodes": [review(ME, "COMMENTED", on=self.reviewed)]},
                      details={"timelineItems": {"nodes": [{"beforeCommit": {"oid": commit}} for commit in dropped]}})
        self.refresh()
        html = self.diff(2, "?since=review")
        self.assertNotIn("This is the whole diff.", html)
        found = sorted(re.findall(r'<article [^>]*data-file="([^"]+)"', html))
        self.assertEqual("Nothing changed since your last review." in html, not found)
        return found

    def test_nothing_is_new_when_only_the_parent_was_amended(self) -> None:
        self.amend_parent({"parent.txt": "2\n"})
        self.assertEqual(self.files(dropped=self.parents[:1]), [])

    def test_what_the_child_changed_is_new(self) -> None:
        self.amend_parent({"parent.txt": "2\n"})
        self.origin.commit({"child.txt": "2\n"})
        self.assertEqual(self.files(dropped=self.parents[:1]), ["child.txt"])

    def test_a_file_that_both_change(self) -> None:
        self.origin.git("switch", "-q", "child")
        self.origin.commit({"parent.txt": "1\nchild\n"})
        self.reviewed = self.origin.head
        self.amend_parent({"parent.txt": "1\n", "other.txt": "x\n"})
        self.assertEqual(self.files(dropped=self.parents[:1]), [])
        self.origin.commit({"parent.txt": "1\nchanged\n"})
        self.github.listed["review-requested:@me"].clear()
        self.assertEqual(self.files(dropped=self.parents[:1]), ["parent.txt"])

    def test_the_parent_was_amended_before_and_after_the_review(self) -> None:
        self.amend_parent({"parent.txt": "2\n"})
        self.reviewed = self.origin.head
        self.amend_parent({"parent.txt": "3\n"})
        self.amend_parent({"parent.txt": "4\n", "more.txt": "x\n"})
        self.assertEqual(self.files(dropped=self.parents[:3]), [])

    def test_the_parent_only_got_more_commits(self) -> None:
        self.origin.git("switch", "-q", "parent")
        self.origin.commit({"parent.txt": "2\n"})
        self.rebase()
        self.assertEqual(self.files(dropped=[]), [])

    def test_it_got_more_commits_then_was_amended(self) -> None:
        self.origin.git("switch", "-q", "parent")
        self.origin.commit({"parent.txt": "2\n"})  # The child you reviewed isn't on this one.
        later = self.origin.head
        self.origin.git("reset", "-q", "--hard", "HEAD~")
        self.amend_parent({"parent.txt": "3\n"})
        self.assertEqual(self.files(dropped=[later]), [])

    def test_github_no_longer_has_one_of_what_the_parent_was(self) -> None:
        self.origin.git("switch", "-q", "parent")
        self.origin.commit({"parent.txt": "2\n"})
        later = self.origin.head
        self.origin.git("reset", "-q", "--hard", "HEAD~")
        self.amend_parent({"parent.txt": "3\n"})
        self.assertEqual(self.files(dropped=["1" * 40, later, "2" * 40]), [])

    def test_github_no_longer_has_what_the_parent_was(self) -> None:
        self.amend_parent({"parent.txt": "2\n"})
        self.origin.commit({"child.txt": "2\n"})
        self.assertEqual(self.files(dropped=["1" * 40]), ["child.txt", "parent.txt"])

    MOVED = {"oldBase": "parent", "createdAt": "2026-12-09T10:00:04Z"}  # By GitHub, when the parent's branch was deleted.

    def merge_parent(self, files: Files, merged_at: str = "2026-12-09T10:00:02Z", into: str = "main") -> None:
        """All of it is one commit there now. `files` are what it changes."""
        self.origin.git("switch", "-q", into)
        commit = {"oid": self.origin.commit(files, "Parent (#1)")}
        self.add_pull(1, self.origin.open_pull(1, self.origin.git("rev-parse", "parent")), None, headRefName="parent", state="MERGED", mergedAt=merged_at, mergeCommit=commit)
        self.origin.git("switch", "-q", "child")

    def merge_changed_parent(self) -> None:
        """It got another commit since your review."""
        self.origin.git("switch", "-q", "parent")
        self.origin.commit({"parent.txt": "2\n"})
        self.merge_parent({"parent.txt": "2\n"})

    def files_once_moved(self, event: dict[str, str]) -> list[str]:
        """What is new since your review, now that the child is based on main."""
        self.add_pull(2, self.origin.open_pull(2), reviews={"nodes": [review(ME, "COMMENTED", on=self.reviewed)]}, details={"timelineItems": {"nodes": [event]}})
        self.refresh()
        return self.files_shown()

    def files_shown(self) -> list[str]:
        html = self.diff(2, "?since=review")
        found = sorted(re.findall(r'<article [^>]*data-file="([^"]+)"', html))
        for path in found:
            self.file(2, html, path)
        return found

    def test_the_parent_was_merged_as_one_commit(self) -> None:
        self.merge_changed_parent()
        self.origin.git("rebase", "-q", "--onto", "main", self.parents[0])
        self.assertEqual(self.files_once_moved(self.MOVED), [])

    def test_what_the_child_changed_after_its_parent_was_merged_is_new(self) -> None:
        self.merge_changed_parent()
        self.origin.git("rebase", "-q", "--onto", "main", self.parents[0])
        self.origin.commit({"child.txt": "2\n"})
        self.assertEqual(self.files_once_moved(self.MOVED), ["child.txt"])
        self.assertEqual(self.get(f"/review/acme/app/2/file?{shown_query(self.diff(2, '?since=review'))}&path=parent.txt")[0], 404)

    def test_somebody_moved_the_child_right_before_its_parent_was_merged(self) -> None:
        self.merge_changed_parent()
        self.origin.git("rebase", "-q", "--onto", "main", self.parents[0])
        self.assertEqual(self.files_once_moved({"previousRefName": "parent", "createdAt": "2026-12-09T09:59:58Z"}), [])

    def test_the_child_of_a_merged_parent_got_main_without_a_rebase(self) -> None:
        self.merge_changed_parent()
        self.origin.git("merge", "-q", "--no-edit", "-X", "theirs", "main")
        self.assertEqual(self.files_once_moved(self.MOVED), [])

    def test_the_child_of_a_merged_parent_still_has_its_commits(self) -> None:
        lines = [f"{n}\n" for n in range(1, 21)]
        self.origin.git("switch", "-q", "main")
        self.origin.commit({"both.txt": "".join(lines)})
        for branch in ("parent", "child"):
            self.origin.git("switch", "-q", branch)
            self.origin.git("rebase", "-q", "main" if branch == "parent" else "parent")
            self.origin.commit({"both.txt": "parent\n" + "".join(lines[1:])} if branch == "parent" else {"child.txt": "2\n"})
        self.reviewed = self.origin.head
        self.origin.git("switch", "-q", "main")
        self.origin.commit({"both.txt": "".join(lines[:-1]) + "main\n"})
        for branch, below in (("parent", "main"), ("child", "parent")):
            self.origin.git("switch", "-q", branch)
            self.origin.git("merge", "-q", "--no-edit", below)
        self.merge_parent({"both.txt": "parent\n" + "".join(lines[1:-1]) + "main\n"})
        self.assertEqual(self.files_once_moved(self.MOVED), [])

    def test_what_was_merged_from_the_parents_branch_later_has_the_childs_commits(self) -> None:
        self.origin.commit({"dropped.txt": "x\n"})
        self.reviewed = self.origin.head
        self.origin.git("switch", "-q", "parent")
        self.origin.git("merge", "-q", "--no-edit", "child")
        self.merge_parent({"parent.txt": "2\n"}, merged_at="2026-12-10T10:00:00Z")
        self.origin.git("reset", "-q", "--hard", "main")
        self.origin.commit({"child.txt": "1\n", "kept.txt": "same\n"}, "Child, rebased")
        self.assertIn("dropped.txt", self.files_once_moved(self.MOVED))

    def test_the_child_got_main_before_more_of_its_parent(self) -> None:
        self.origin.git("switch", "-q", "main")
        self.origin.commit({"other.txt": "main\n"})
        self.origin.git("switch", "-q", "child")
        self.origin.git("merge", "-q", "--no-edit", "main")
        self.origin.git("switch", "-q", "parent")
        self.origin.commit({"parent.txt": "2\n"})
        self.origin.git("switch", "-q", "child")
        self.origin.git("merge", "-q", "--no-edit", "parent")
        self.merge_parent({"parent.txt": "2\n"})
        self.assertEqual(self.files_once_moved(self.MOVED), [])

    def test_a_file_the_child_deleted_looks_renamed_to_one_its_parent_added(self) -> None:
        text = "".join(f"{n}\n" for n in range(20))
        self.origin.git("switch", "-q", "main")
        self.origin.commit({"old.txt": text})
        for branch, below in (("parent", "main"), ("child", "parent")):
            self.origin.git("switch", "-q", branch)
            self.origin.git("rebase", "-q", below)
        self.reviewed = self.origin.head
        self.origin.git("switch", "-q", "parent")
        self.origin.commit({"copy.txt": text + "more\n"})
        self.origin.git("switch", "-q", "child")
        self.origin.git("merge", "-q", "--no-edit", "parent")
        self.origin.commit({"old.txt": None})
        self.merge_parent({"parent.txt": "1\n", "copy.txt": text + "more\n"})
        self.assertEqual(self.files_once_moved(self.MOVED), ["copy.txt"])  # Which says that it was old.txt.

    def test_the_parent_was_merged_into_another_branch_than_the_child_moved_to(self) -> None:
        self.origin.git("switch", "-q", "parent")
        self.origin.commit({"parent.txt": "2\n"})
        self.origin.git("branch", "develop", "main")
        self.origin.git("switch", "-q", "child")
        self.origin.git("merge", "-q", "--no-edit", "parent")
        self.merge_parent({"parent.txt": "2\n"}, into="develop")
        self.assertEqual(self.files_once_moved(self.MOVED), ["parent.txt"])  # It is a part of the child there.

    def test_others_were_merged_from_branches_of_the_parents_name(self) -> None:
        self.merge_changed_parent()
        main = self.origin.git("rev-parse", "main~")
        self.add_pull(3, main, None, headRefName="parent", state="MERGED", mergedAt="2026-12-09T10:00:03Z", mergeCommit={"oid": main}, isCrossRepository=True)
        self.add_pull(4, main, None, headRefName="parent", state="MERGED", mergedAt="2026-12-01T10:00:00Z", mergeCommit={"oid": main})
        self.origin.git("rebase", "-q", "--onto", "main", self.parents[0])
        self.assertEqual(self.files_once_moved(self.MOVED), [])

    def test_github_does_not_say_what_was_merged_from_the_parents_branch(self) -> None:
        self.merge_changed_parent()
        self.origin.git("rebase", "-q", "--onto", "main", self.parents[0])
        self.github.unreadable = "merged-from.graphql"
        self.assertEqual(self.files_once_moved(self.MOVED), ["parent.txt"])
        self.github.unreadable = None
        self.assertEqual(self.files_shown(), [])
        self.github.nodes[1]["state"] = "CLOSED"
        self.assertEqual(self.files_shown(), ["parent.txt"])


class OwnCloneTests(ReviewCase):
    """Reviews of repositories you have no full clone of."""

    def setUp(self) -> None:
        super().setUp()
        self.own = self.build / "clones" / "acme" / "app.git"
        self.origin.commit({"big.txt": "not needed\n", ".gitattributes": "made.txt linguist-generated\n", "a.txt": "1\n", "b.txt": "x\n" * 9})
        self.origin.git("switch", "-qc", "feature")
        self.first = self.origin.commit({"a.txt": "2\n", "made.txt": "x\n"}, "First")
        self.origin.git("switch", "-q", "main")
        self.origin.commit({"other.txt": "from main\n"})
        self.origin.git("switch", "-q", "feature")
        self.origin.git("merge", "-q", "--no-edit", "main")
        self.origin.git("mv", "b.txt", "c.txt")
        self.head = self.origin.commit({"a.txt": "3\n"}, "Second")
        self.add_pull(1, self.origin.open_pull(1))

    def parts(self) -> list[str]:
        """Everything a review shows of the code."""
        whole = self.diff(1)
        path = f"/review/acme/app/1/{{}}?{shown_query(whole)}&path=a.txt"
        return [whole, *(self.diff(1, f"?commits={commits}") for commits in (self.first, self.head, f"{self.first}..{self.head}")), self.file(1, whole, "made.txt"),
                self.get(path.format("commits"))[1], self.get(path.format("writer") + "&side=RIGHT&line=1")[1], self.get(path.format("search") + "&q=x")[1]]

    def test_the_same_as_from_a_full_clone(self) -> None:
        self.refresh()
        yours = self.parts()
        self.assertFalse(self.own.exists())
        self.clone.rename(self.tmp / "elsewhere")
        self.assertEqual(self.parts(), yours)
        self.assertEqual(git(self.own, "rev-parse", "--is-bare-repository", "--is-shallow-repository").split(), ["true", "false"])

    def test_the_contents_needed_come_in_one_request(self) -> None:
        self.clone.rename(self.tmp / "elsewhere")
        trace = self.tmp / "trace"
        with mock.patch.dict(os.environ, {"GIT_TRACE": str(trace)}):
            self.refresh()
            self.assertEqual(sum("built-in: git fetch " in line for line in trace.read_text().splitlines()), 2)  # Commits, then contents.
            self.parts()
            self.assertEqual(sum("built-in: git fetch " in line for line in trace.read_text().splitlines()), 2)
        missing = {line for line in git(self.own, "rev-list", "--objects", "--all", "--missing=print").splitlines() if line.startswith("?")}
        self.assertIn("?" + self.origin.git("rev-parse", "main:big.txt"), missing)

    def test_a_shallow_clone_is_not_used(self) -> None:
        (self.clone / ".git" / "shallow").write_text(git(self.clone, "rev-parse", "HEAD") + "\n")
        self.refresh()
        self.assertIn("Second", self.diff(1))
        self.assertTrue(self.own.exists())
        self.assertNotIn("gh-tracker", git(self.clone, "for-each-ref"))

    def test_the_page_says_a_clone_is_being_made(self) -> None:
        self.store.refresh()
        self.assertIn("Fetching the code", self.get("/review/acme/app/1")[1])
        self.clone.rename(self.tmp / "elsewhere")
        self.add_pull(2, "f" * 40, url="https://github.com/acme/gone/pull/2", repository=repository("acme/gone"))
        self.refresh()
        self.assertIn("Fetching the code", self.get("/review/acme/app/1")[1])
        self.assertIn("You have no full clone of acme/gone", self.get("/review/acme/gone/2")[1])
        status, body = self.get("/review/acme/gone/2/diff")
        self.assertEqual(status, 502)
        self.assertIn("does not appear to be a git repository", body)

    def test_unused_ones_are_deleted_after_two_weeks(self) -> None:
        self.clone.rename(yours := self.tmp / "elsewhere")
        self.refresh()
        long_ago = time.time() - 15 * 24 * 60 * 60
        os.utime(self.own / "HEAD", (long_ago, long_ago))
        self.refresh()
        self.assertTrue(self.own.exists())  # Its pull request is still on the page.
        self.github.listed["review-requested:@me"].clear()
        self.refresh()
        self.assertTrue(self.own.exists())
        os.utime(self.own / "HEAD", (long_ago, long_ago))
        yours.rename(self.clone)
        self.refresh()
        self.assertFalse(self.own.exists())
        self.assertTrue(self.clone.exists())

    def test_your_own_partial_clone_over_ssh(self) -> None:
        self.refresh()
        yours = self.parts()
        shutil.rmtree(self.clone)
        git(self.tmp, "clone", "-q", "--filter=blob:none", "--no-checkout", "https://github.com/acme/app.git", str(self.clone))
        git(self.clone, "remote", "set-url", "origin", "git@github.com:acme/app.git")  # Can't be reached.
        before = git(self.clone, "for-each-ref"), git(self.clone, "config", "--list", "--local")
        self.serve()
        self.assertEqual(self.parts(), yours)
        self.assertFalse(self.own.exists())
        self.assertEqual("\n".join(line for line in git(self.clone, "for-each-ref").splitlines() if "gh-tracker" not in line), before[0])
        self.assertEqual(git(self.clone, "config", "--list", "--local"), before[1])


class AccentTests(ReviewCase):
    """Files whose names have accents: Git keeps the bytes it was given, and on macOS some tools decompose them."""

    COMPOSED, DECOMPOSED = "Caf\u00e9.txt", "Re\u0301sume\u0301.txt"

    def setUp(self) -> None:
        super().setUp()
        self.origin.git("config", "core.precomposeUnicode", "false")
        self.origin.commit({self.COMPOSED: "1\n", self.DECOMPOSED: "2\n"})
        self.head = self.origin.commit_aside({self.COMPOSED: "1\ntwo\n", self.DECOMPOSED: "2\ntwo\n"})
        self.add_pull(1, self.origin.open_pull(1, self.head))

    def check(self) -> None:
        self.refresh()
        html = self.diff(1)
        for name in (self.COMPOSED, self.DECOMPOSED):
            with self.subTest(ascii(name)):
                self.assertIn("<code>two</code>", file_part(html, name))
                self.assertIn("<code>two</code>", self.file(1, html, name))
                asked = f"{shown_query(html)}&path={quote(name)}"
                self.assertIn(quote(name), self.get(f"/review/acme/app/1/search?{shown_query(html)}&q=two")[1])
                self.assertEqual(json.loads(self.get(f"/review/acme/app/1/commits?{asked}")[1]), {"commits": [self.head]})
                self.assertEqual(json.loads(self.get(f"/review/acme/app/1/writer?{asked}&side=RIGHT&line=2")[1])["commit"], self.head)

    def test_they_show_their_lines_from_your_clone(self) -> None:
        git(self.clone, "config", "core.precomposeUnicode", "true")  # As Git does on macOS.
        settings = git(self.clone, "config", "--list", "--local")
        self.check()
        self.assertEqual(git(self.clone, "config", "--list", "--local"), settings)
        self.assertFalse((self.build / "clones").exists())

    def test_they_show_their_lines_from_gh_trackers_own(self) -> None:
        self.clone.rename(self.tmp / "elsewhere")
        self.check()


class SendReviewTests(ReviewCase):
    def setUp(self) -> None:
        super().setUp()
        requests = {"nodes": [{"requestedReviewer": user(ME)}]}
        self.heads = {number: self.origin.open_pull(number, self.origin.commit_aside({f"{number}.txt": "x\n"})) for number in (1, 2, 3)}
        for number, head in self.heads.items():
            self.add_pull(number, head, title=f"Pull {number}", createdAt=f"2026-12-0{number}T10:00:00Z", reviewRequests=requests)
        self.refresh()

    def send(self, number: int = 2, verdict: str = "APPROVE", summary: str = "", **more: Any) -> tuple[int, dict[str, Any]]:
        return self.post(f"/review/acme/app/{number}/send", {"verdict": verdict, "summary": summary, "comments": {}, "was": [""], "base": self.origin.head, "commit": self.heads[number]} | more)

    def test_it_is_sent_with_the_commit_on_screen(self) -> None:
        status, answer = self.send(summary="Fine & <b>good</b>")
        self.assertEqual((status, answer), (200, {"next": {"title": "Pull 3", "address": "/review/acme/app/3"}}))
        self.assertEqual(self.github.sent, [{"path": "repos/acme/app/pulls/2/reviews", "commit_id": self.heads[2], "event": "APPROVE", "body": "Fine & <b>good</b>", "comments": []}])

    def test_it_moves_to_its_section_and_the_next_one_is_offered(self) -> None:
        self.assertEqual(self.send(3, "REQUEST_CHANGES", "No")[1]["next"]["title"], "Pull 1")  # Nothing after it: from the top.
        self.assertEqual(self.send(1)[1]["next"]["title"], "Pull 2")
        self.assertEqual(self.send(2), (200, {"next": None}))
        self.assertNotIn("review", {item.lane.value for item in self.store.snapshot().items})

    def test_one_gone_quiet_is_not_offered(self) -> None:
        self.github.nodes[3]["updatedAt"] = "2026-11-01T10:00:00Z"
        self.refresh()
        self.assertEqual(self.send(2)[1]["next"]["title"], "Pull 1")

    def test_one_that_is_not_on_the_list(self) -> None:
        self.heads[4] = self.origin.open_pull(4, self.origin.commit_aside({"4.txt": "x\n"}))
        self.add_pull(4, self.heads[4], search=None)
        self.assertEqual(self.send(4)[1]["next"]["title"], "Pull 1")

    def test_new_commits_are_said_before_sending(self) -> None:
        new = self.origin.open_pull(2, self.origin.commit_aside({"2.txt": "y\n"}))
        self.github.details[2]["headRefOid"] = new
        status, answer = self.send()
        self.assertEqual((status, answer["head"], self.github.sent), (409, new, []))
        self.assertIn("new commits", answer["error"])
        self.assertEqual(self.send(despiteNewCommits=True)[0], 200)
        self.assertEqual(self.github.sent[0]["commit_id"], self.heads[2])

    def test_a_review_pending_on_github(self) -> None:
        self.github.details[2]["pendingReviews"] = {"nodes": [{"url": "https://github.com/acme/app/pull/2#pullrequestreview-9"}]}
        status, answer = self.send()
        self.assertEqual((status, answer["pending"], self.github.sent), (409, "https://github.com/acme/app/pull/2#pullrequestreview-9", []))

    def test_why_it_was_refused(self) -> None:
        self.github.refusal = "Can not approve this"
        status, answer = self.send()
        self.assertEqual((status, answer["error"]), (409, "GitHub refused it: Can not approve this"))
        self.github.down = "offline"
        self.assertIn("offline", self.send()[1]["error"])

    def test_your_own_can_only_be_commented_on(self) -> None:
        self.heads[4] = self.origin.open_pull(4, self.origin.commit_aside({"4.txt": "x\n"}))
        self.add_pull(4, self.heads[4], search="author:@me", author=user(ME))
        self.refresh()
        self.assertIn("data-own", self.get("/review/acme/app/4")[1])
        self.assertNotIn("data-own", self.get("/review/acme/app/1")[1])
        for verdict in ("APPROVE", "REQUEST_CHANGES"):
            self.assertEqual(self.send(4, verdict, "x")[0], 409)
        self.assertEqual(self.github.sent, [])
        self.assertEqual(self.send(4, "COMMENT", "x")[0], 200)

    def test_nothing_is_sent_without_the_token_or_a_summary(self) -> None:
        body = {"verdict": "APPROVE", "summary": "", "comments": {}, "base": self.origin.head, "commit": self.heads[1]}
        self.assertEqual(self.fetch("POST", "/review/acme/app/1/send", None, body)[0], 403)
        self.assertEqual(self.fetch("GET", "/review/acme/app/1/send")[0], 404)
        self.assertEqual(self.send(verdict="COMMENT", summary=" ")[0], 409)
        self.assertEqual(self.send(verdict="MERGE")[0], 400)
        self.assertEqual(self.github.sent, [])


class ColourTests(ReviewCase):
    def test_everything_it_takes_comes_from_the_server(self) -> None:
        imports = re.findall(r"importScripts\(([^)]*)\)", self.get("/assets/highlight-worker.js")[1])
        self.assertEqual(len(imports), 1)
        scripts = re.findall(r'"([^"]*)"', imports[0])
        modules = ["highlight-dockerfile.min.js", "highlight-gradle.min.js", "highlight-cmake.min.js"]
        self.assertEqual(scripts, ["highlight.min.js", *modules, "highlight-terraform.js", "highlight-zig.js"])
        for script in ("highlight-worker.js", *scripts):
            status, _, headers = self.fetch("GET", f"/assets/{script}")
            self.assertEqual((script, status, headers["Content-Type"]), (script, 200, "text/javascript; charset=utf-8"))
        self.assertEqual(self.get("/assets/highlight.LICENSE")[0], 404)

        self.assertIn("Highlight.js v11.11.1 ", self.get("/assets/highlight.min.js")[1])
        for module in modules:
            self.assertIn("grammar compiled for Highlight.js 11.11.1 ", self.get(f"/assets/{module}")[1])

    def test_each_version_of_a_file_is_read_whole(self) -> None:
        old = "# <script>\n" + "x = 1\r\n" * 50
        self.origin.commit({"a b.py": old})
        self.origin.git("switch", "-qc", "feature")
        self.origin.git("mv", "a b.py", "c.py")
        new = old + "caf\u00e9 = 2"
        self.add_pull(1, self.origin.open_pull(1, self.origin.commit({"c.py": new})))
        self.refresh()
        query = shown_query(self.diff(1))
        for side, text in (("LEFT", old), ("RIGHT", new)):
            status, body, headers = self.fetch("GET", f"/review/acme/app/1/content?{query}&path=c.py&side={side}")
            self.assertEqual((status, body.decode()), (200, text))
            self.assertEqual(headers["Content-Type"], "application/octet-stream")  # Never a page.


class ViewedTests(ReviewCase):
    def setUp(self) -> None:
        super().setUp()
        self.add_pull(7, self.origin.open_pull(7, self.origin.commit_aside({"a.py": "a\n", "b c.py": "b\n", "d.py": "d\n"})))
        self.refresh()
        self.github.viewed_files = {"a.py": "VIEWED", "b c.py": "DISMISSED", "d.py": "UNVIEWED", "e.py": "VIEWED"}

    def viewed(self) -> dict[str, Any]:
        status, body = self.get("/review/acme/app/7/viewed")
        self.assertEqual(status, 200)
        return json.loads(body)  # type: ignore[no-any-return]

    def mark(self, file: str, viewed: bool) -> tuple[int, dict[str, Any]]:
        return self.post("/review/acme/app/7/viewed", {"file": file, "viewed": viewed})

    def test_every_page_is_read(self) -> None:
        self.assertEqual(self.viewed(), {"viewed": ["a.py", "e.py"], "changed": ["b%20c.py"]})

    def test_it_is_marked_on_github_and_kept_nowhere_else(self) -> None:
        self.assertEqual(self.mark("b%20c.py", True), (200, {}))
        self.assertEqual(self.mark("a.py", False), (200, {}))
        self.assertEqual(self.github.sent, [{"operation": "MarkViewed", "pull": "PR_7", "path": "b c.py"}, {"operation": "UnmarkViewed", "pull": "PR_7", "path": "a.py"}])
        self.assertEqual(self.viewed(), {"viewed": ["b%20c.py", "e.py"], "changed": []})
        self.github.viewed_files = {}  # Unmarked on github.com.
        self.assertEqual(self.viewed(), {"viewed": [], "changed": []})

    def test_one_that_left_the_list(self) -> None:
        self.github.listed["review-requested:@me"].clear()
        self.change_queries()
        self.refresh()
        self.assertEqual(self.mark("a.py", False), (200, {}))

    def test_a_failure_says_why(self) -> None:
        self.github.refusal = "Resource not accessible"
        self.assertEqual(self.mark("a.py", False), (409, {"error": "GitHub refused it: Resource not accessible"}))
        self.github.down = "offline"
        status, body = self.get("/review/acme/app/7/viewed")
        self.assertEqual(status, 502)
        self.assertIn("offline", json.loads(body)["error"])


class PrefetchTests(ReviewCase):
    """What a refresh fetches ahead, and what it leaves alone."""

    def test_opening_a_fetched_pull_request_needs_no_network(self) -> None:
        self.add_pull(1, self.origin.open_pull(1, self.origin.commit_aside({"new.txt": "x\n"})))
        self.refresh()
        self.github.down = "offline"
        (self.tmp / "github").rename(self.tmp / "gone")
        self.assertIn("<p>What it does</p>", self.get("/review/acme/app/1")[1])  # The description was fetched ahead too.
        self.assertIn("new.txt", self.diff(1))

    def test_commits_that_the_base_branch_got_are_left_out(self) -> None:
        self.origin.git("switch", "-qc", "one")
        self.add_pull(1, self.origin.open_pull(1, self.origin.commit({"one.txt": "1\n"})))
        self.origin.git("switch", "-qc", "two")
        self.add_pull(2, self.origin.open_pull(2, self.origin.commit({"two.txt": "2\n"})))
        self.refresh()
        self.assertIn("one.txt", self.diff(2))
        self.origin.git("switch", "-q", "main")
        self.origin.git("merge", "-q", "--no-ff", "--no-edit", "one")
        self.refresh()
        html = self.diff(2)
        self.assertIn("two.txt", html)
        self.assertNotIn("one.txt", html)

    def test_one_fetch_per_repository(self) -> None:
        one, two = (self.origin.open_pull(n, self.origin.commit_aside({f"{n}.txt": "x\n"})) for n in (1, 2))
        self.add_pull(1, one)
        self.add_pull(2, two)
        trace = self.tmp / "trace"
        with mock.patch.dict(os.environ, {"GIT_TRACE": str(trace)}):
            self.refresh()
            self.assertEqual(self._fetches(trace), 1)
            self.refresh()
            self.assertEqual(self._fetches(trace), 2)  # For the base branch.
            self.assertEqual(sorted(self.github.reads), [1, 2])  # Descriptions are only read when they changed.
            self.github.nodes[2] |= {"headRefOid": self.origin.open_pull(2, self.origin.commit_aside({"2.txt": "y\n"})), "updatedAt": "2026-12-03T10:00:00Z"}
            self.github.details[2] |= {"updatedAt": "2026-12-03T10:00:00Z"}
            self.refresh()
            self.assertEqual(self._fetches(trace), 3)
            self.assertEqual(sorted(self.github.reads), [1, 2, 2])

    def test_a_repository_that_fails_keeps_what_it_had_and_does_not_stop_others(self) -> None:
        head = self.origin.open_pull(1, self.origin.commit_aside({"old.txt": "x\n"}))
        self.add_pull(1, head)
        web = self.github_repo("acme/web")
        web.commit({"web.txt": "1\n"})
        git(self.tmp / "work", "clone", "-q", "https://github.com/acme/web.git", "acme/web")
        self.refresh()
        self.github.nodes[1] |= {"headRefOid": "f" * 40}  # Not there to fetch.
        web.open_pull(7, web_head := web.commit_aside({"web.txt": "2\n"}))
        self.add_pull(7, web_head, url="https://github.com/acme/web/pull/7", repository=repository("acme/web"))
        (self.origin.path / ".git").rename(self.origin.path / "broken")
        self.refresh()
        self.assertIn("<code>2</code>", self.get("/review/acme/web/7/diff")[1])
        diff = self.diff(1)
        self.assertIn("old.txt", diff)
        self.assertIn("could not be fetched: this is as last fetched", diff)

    def test_a_pull_request_github_no_longer_has_does_not_stop_the_others(self) -> None:
        self.add_pull(1, "f" * 40)
        self.add_pull(2, self.origin.open_pull(2, self.origin.commit_aside({"new.txt": "x\n"})))
        self.refresh()
        self.assertEqual(self._refs(), {"2/head", "2/base"})

    def test_pull_requests_that_left_the_page_are_forgotten(self) -> None:
        for number in (1, 2):
            self.add_pull(number, self.origin.open_pull(number, self.origin.commit_aside({f"{number}.txt": "x\n"})))
        self.refresh()
        self.assertEqual(self._refs(), {"1/head", "1/base", "2/head", "2/base"})
        self.github.listed["review-requested:@me"].remove(1)
        self.refresh()
        self.assertEqual(self._refs(), {"2/head", "2/base"})
        self.github.listed["review-requested:@me"].remove(2)  # The last one of its repository.
        self.refresh()
        self.assertEqual(self._refs(), set())

    def test_a_new_base_branch_is_fetched(self) -> None:
        self.origin.git("switch", "-qc", "team/next")
        self.add_pull(1, self.origin.open_pull(1, self.origin.commit({"next.txt": "x\n"})))
        self.refresh()
        self.assertIn("next.txt", self.diff(1))
        self.github.nodes[1] |= {"baseRefName": "team/next"}
        self.refresh()
        self.assertNotIn("next.txt", self.diff(1))

    def test_a_base_branch_with_a_long_name_in_any_alphabet(self) -> None:
        for number, name in enumerate(("機能" * 41, "a" * 240, "é/" * 60 + "é"), 1):
            self.origin.git("branch", name)
            self.add_pull(number, self.origin.open_pull(number, self.origin.commit_aside({f"{number}.txt": "x\n"})), base=name)
        self.add_pull(9, self.origin.open_pull(9, self.origin.commit_aside({"9.txt": "x\n"})))
        self.refresh()
        self.assertEqual(self._refs(), {f"{number}/{kind}" for number in (1, 2, 3, 9) for kind in ("head", "base")})
        for number in (1, 2, 3, 9):
            self.assertIn(f"{number}.txt", self.diff(number))

    def test_refs_that_are_no_longer_used_are_deleted(self) -> None:
        self.add_pull(1, self.origin.open_pull(1, self.origin.commit_aside({"new.txt": "x\n"})))
        git(self.clone, "update-ref", "refs/gh-tracker/1/base/main", "HEAD")  # As earlier versions named it.
        git(self.clone, "update-ref", "refs/gh-tracker/1/commit/kept", "HEAD")
        self.refresh()
        listed = git(self.clone, "for-each-ref", "--format=%(refname)", "refs/gh-tracker").splitlines()
        self.assertEqual(len(listed), 3, listed)
        self.assertNotIn("refs/gh-tracker/1/base/main", listed)
        self.assertIn("refs/gh-tracker/1/commit/kept", listed)

    def test_new_commits_show_only_when_asked(self) -> None:
        first = self.origin.open_pull(1, self.origin.commit_aside({"new.txt": "first\n"}))
        self.add_pull(1, first)
        self.refresh()
        self.assertIn(f'data-head="{first}"', self.diff(1))
        self.assertEqual(self._news(first), {"head": first, "count": 0})
        self.origin.git("switch", "-q", "--detach", first)
        second = self.origin.open_pull(1, self.origin.commit({"new.txt": "second\n"}))
        # GitHub's answer about this one, read on opening it, is ahead of the list.
        self.github.details[1] |= {"headRefOid": second, "updatedAt": "2026-12-09T10:00:00Z"}
        self.get("/review/acme/app/1/details")
        self.assertEqual(self._news(first), {"head": second, "count": None})  # Not fetched yet.
        self.assertIn("<code>first</code>", self.diff(1, f"?head={first}"))
        self.assertIn("<code>second</code>", self.diff(1, f"?head={second}"))
        self.assertEqual(self._news(first), {"head": second, "count": 1})
        self.assertEqual(self._news(second), {"head": second, "count": 0})  # Though the list still has the first.
        self.assertEqual(self.get("/review/acme/app/1/news?shown=--all")[0], 404)
        for query in ("&view=split", "&since=review", f"&commits={first}"):  # As the keys ask: once fetched, it stays the one shown.
            self.assertIn(f'data-head="{first}"', self.diff(1, f"?head={first}{query}"))
        self.assertIn(f'data-head="{second}"', self.diff(1))

    def test_commits_dropped_by_a_force_push_are_news(self) -> None:
        first = self.origin.commit_aside({"new.txt": "first\n"})
        self.origin.git("switch", "-q", "--detach", first)
        second = self.origin.open_pull(1, self.origin.commit({"new.txt": "second\n"}))
        self.add_pull(1, second)
        self.refresh()
        self.assertEqual(self._news(second), {"head": second, "count": 0})
        self.github.nodes[1]["headRefOid"] = self.github.details[1]["headRefOid"] = self.origin.open_pull(1, first)
        self.refresh()
        self.assertEqual(self._news(second), {"head": first, "count": 0})
        self.assertIn(f'data-head="{second}"', self.diff(1, f"?head={second}&view=split"))
        self.assertIn(f'data-head="{first}"', self.diff(1, f"?head={first}"))

    def test_commits_dropped_by_a_force_push_are_not_shown_as_the_latest(self) -> None:
        kept = self.origin.commit_aside({"new.txt": "kept\n"})
        self.origin.git("switch", "-q", "--detach", kept)
        dropped = self.origin.commit({"dropped.txt": "x\n"})
        for number, search, is_list_fetched in ((1, "review-requested:@me", True), (2, "review-requested:@me", False), (3, None, False)):
            with self.subTest(is_listed=search is not None, is_list_fetched=is_list_fetched):
                self.add_pull(number, self.origin.open_pull(number, dropped), search=search)
                self.refresh()
                self.assertIn("dropped.txt", self.diff(number))
                self.github.nodes[number]["headRefOid"] = self.github.details[number]["headRefOid"] = self.origin.open_pull(number, kept)
                self.github.details[number]["updatedAt"] = "2026-12-20T10:00:00Z"
                if is_list_fetched:
                    self.store.refresh()
                else:
                    self.get(f"/review/acme/app/{number}/details")  # The page asks for it, along with the diff.
                    self.assertEqual(json.loads(self.get(f"/review/acme/app/{number}/news?shown={dropped}")[1]), {"head": kept, "count": 0})
                html = self.diff(number)
                self.assertIn(f'data-head="{kept}"', html)
                self.assertNotIn("dropped.txt", html)

    def test_opening_one_does_not_wait_for_others_to_be_fetched(self) -> None:
        self.add_pull(1, self.origin.open_pull(1, self.origin.commit_aside({"new.txt": "x\n"})))
        self.refresh()
        self.add_pull(2, self.origin.open_pull(2, self.origin.commit_aside({"other.txt": "x\n"})))
        started, go_on = self.tmp / "started", self.tmp / "go-on"
        hook = self.tmp / "slow"
        hook.write_text(f'#!/bin/sh\ntouch "{started}"\nwhile [ ! -e "{go_on}" ]; do sleep 0.02; done\nexec "$@"\n')
        hook.chmod(0o755)
        with (self.tmp / "gitconfig").open("a") as config:
            config.write(f'[uploadpack]\n\tpackObjectsHook = "{hook}"\n')
        self.addCleanup(wait_for, "prefetch")  # Once it goes on: without this folder, it would wait without end.
        self.addCleanup(go_on.touch)
        self.store.refresh()
        until = time.monotonic() + 20
        while not started.exists() and time.monotonic() < until:
            time.sleep(0.02)
        self.assertTrue(started.exists())
        opened = threading.Thread(target=self.diff, args=(1,))
        opened.start()
        opened.join(10)
        self.assertFalse(opened.is_alive())

    def _news(self, shown: str) -> dict[str, str | int | None]:
        answer: dict[str, str | int | None] = json.loads(self.get(f"/review/acme/app/1/news?shown={shown}")[1])
        return answer

    def _refs(self) -> set[str]:
        """What is kept in your clone for pull requests, whatever base branches are kept as."""
        return {re.sub("/base/.*", "/base", line.removeprefix("refs/gh-tracker/")) for line in git(self.clone, "for-each-ref", "--format=%(refname)", "refs/gh-tracker").splitlines()}

    @staticmethod
    def _fetches(trace: Path) -> int:
        return sum("built-in: git fetch " in line for line in trace.read_text().splitlines())


class PeopleCase(ReviewCase):
    """#1, by bob, assigned to alice, with a review asked of carol and of a team."""

    def setUp(self) -> None:
        super().setUp()
        self.add_pull(
            1, self.origin.open_pull(1), assignees={"nodes": [{"login": "alice", "name": "Alice <Example>"}]},
            reviewRequests={"nodes": [{"requestedReviewer": user("carol")}, {"requestedReviewer": {"__typename": "Team", "slug": "core"}}]},
        )
        self.refresh()

    def section(self, part: str) -> str:
        status, body = self.get("/review/acme/app/1/details")
        self.assertEqual(status, 200, body)
        return json.loads(body)["details"].split(f'<section class="{part}"')[1].split("</section>")[0]  # type: ignore[no-any-return]

    def tags(self, part: str) -> list[str]:
        return re.findall(r'<span class="(?:author|none)"[^>]*>([^<]*)</span>', self.section(part))

    def change(self, part: str, add: Sequence[str] = (), remove: Sequence[str] = ()) -> tuple[int, dict[str, Any]]:
        return self.post(f"/review/acme/app/1/{part}", {"add": list(add), "remove": list(remove)})

    def sent(self) -> list[tuple[str, str, list[str]]]:
        """The method, what of the pull request, and whom."""
        return [(sent.get("method", "POST"), sent["path"].rpartition("/")[2], sent.get("assignees") or sent["reviewers"]) for sent in self.github.sent]


class PeopleShownTests(PeopleCase):
    def test_who_is_asked_to_review_and_who_is_assigned(self) -> None:
        self.assertEqual(self.tags("reviewers"), ["@carol", "@acme/core"])
        self.assertEqual(self.tags("assignees"), ["@alice"])
        self.assertIn('data-login="alice" data-name="Alice &lt;Example&gt;"', self.section("assignees"))
        self.assertIn('data-login="carol"', self.section("reviewers"))
        self.assertNotIn('data-login="acme/core"', self.section("reviewers"))  # Teams are only shown.
        self.assertIn('data-author="bob"', self.section("reviewers"))
        self.assertIn(">Edit reviewers</button>", self.section("reviewers"))
        self.assertIn(">Edit assignees</button>", self.section("assignees"))

    def test_bots_are_shown_and_those_you_cannot_see_are_counted(self) -> None:
        self.github.nodes[1]["reviewRequests"] = {"nodes": [{"requestedReviewer": user("copilot", "Bot")}, {"requestedReviewer": None}]}
        self.assertEqual(self.tags("reviewers"), ["@copilot", "and 1 you can’t see"])
        self.assertNotIn("data-login", self.section("reviewers"))
        self.github.nodes[1]["reviewRequests"] = {"nodes": [{"requestedReviewer": None}]}
        self.assertEqual(self.tags("reviewers"), ["1 you can’t see"])

    def test_nobody(self) -> None:
        self.github.nodes[1] |= {"reviewRequests": {"nodes": []}, "assignees": {"nodes": []}}
        self.assertIn("Nobody is asked to review.", self.section("reviewers"))
        self.assertIn("Nobody is assigned.", self.section("assignees"))

    def test_buttons_only_where_you_may(self) -> None:
        self.github.can_assign = False
        for permission, may_ask in (("ADMIN", True), ("MAINTAIN", True), ("WRITE", True), ("TRIAGE", True), ("READ", False)):
            with self.subTest(permission):
                self.github.repositories["acme/app"] = permission
                self.assertEqual("Edit reviewers" in self.section("reviewers"), may_ask)
                self.assertNotIn("Edit assignees", self.section("assignees"))
        self.github.repositories["acme/app"] = "ADMIN"
        self.github.details[1]["state"] = "MERGED"
        self.assertNotIn("Edit reviewers", self.section("reviewers"))
        self.assertEqual(self.tags("reviewers"), ["@carol", "@acme/core"])


class PeopleChangeTests(PeopleCase):
    def test_only_those_changed_are_asked_and_unasked(self) -> None:
        self.assertEqual(self.change("reviewers", ["alice", "dave"], ["carol"]), (200, {}))
        self.assertEqual(self.sent(), [("DELETE", "requested_reviewers", ["carol"]), ("POST", "requested_reviewers", ["alice", "dave"])])
        self.assertEqual(self.tags("reviewers"), ["@alice", "@dave", "@acme/core"])

    def test_the_assignees_of_a_pull_request(self) -> None:
        self.assertEqual(self.change("assignees", ["dave"], ["alice"]), (200, {}))
        self.assertEqual(self.sent(), [("DELETE", "assignees", ["alice"]), ("POST", "assignees", ["dave"])])
        self.assertEqual(self.tags("assignees"), ["@dave"])

    def test_those_github_ignores_are_said(self) -> None:
        self.github.unassignable = {"dave", "alice", "carol"}
        self.assertEqual(self.change("assignees", ["dave"]), (409, {"error": "GitHub didn’t assign @dave. You or they may not be allowed to in this repository."}))
        self.assertEqual(self.change("reviewers", ["dave"]), (409, {"error": "GitHub didn’t ask @dave. You or they may not be allowed to in this repository."}))
        self.assertEqual(self.change("reviewers", remove=["carol"]), (409, {"error": "GitHub didn’t remove the request to @carol. You or they may not be allowed to in this repository."}))

    def test_one_refused_leaves_what_was_removed(self) -> None:
        self.github.refused_reviewers = "Reviews may only be requested from collaborators."
        self.assertEqual(self.change("reviewers", ["dave", "erin"], ["carol"]), (409, {"error": "GitHub refused to ask @dave and @erin: Reviews may only be requested from collaborators."}))
        self.assertEqual(self.tags("reviewers"), ["@acme/core"])

    def test_a_lost_answer_counts_as_done_when_github_has_it(self) -> None:
        self.github.lost_answer, self.github.lost = "gh: timeout", {"requested_reviewers", "assignees"}
        self.assertEqual(self.change("reviewers", ["dave"], ["carol"]), (200, {}))
        self.assertEqual(self.change("assignees", ["dave"], ["alice"]), (200, {}))

    def test_one_that_did_not_arrive_is_not_called_done(self) -> None:
        self.github.lost_answer, self.github.lost, self.github.arrives = "gh: timeout", {"requested_reviewers", "assignees"}, False
        self.assertEqual(self.change("reviewers", ["dave"]), (409, {"error": "GitHub didn’t answer about asking @dave: look there before you try again."}))
        self.assertEqual(self.change("assignees", remove=["alice"]), (409, {"error": "GitHub didn’t answer about unassigning @alice: look there before you try again."}))

    def test_a_malformed_request(self) -> None:
        requests: tuple[dict[str, Any], ...] = ({"add": "dave", "remove": []}, {"add": [""], "remove": []}, {"remove": []})
        for request in requests:
            with self.subTest(request=request):
                self.assertEqual(self.post("/review/acme/app/1/reviewers", request), (400, {"error": "Malformed request"}))
        self.assertEqual(self.github.sent, [])
