"""The review page, as the browser sees it: see review_case.py."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from .review_case import ReviewCase, file_part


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
        self.assertEqual(self.github.reads, [])  # It didn't wait for GitHub.
        policy = headers["Content-Security-Policy"]
        self.assertIn("default-src 'none'", policy)
        self.assertIn(f"script-src http://localhost:{self.port}/assets/;", policy)
        self.assertNotIn("unsafe", policy)
        for asset in ("style.css", "review.css", "review.js"):
            self.assertEqual(self.get(f"/assets/{asset}")[0], 200)
        self.assertEqual(self.get("/assets/../server.py")[0], 404)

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
        self.add_pull(1, self.origin.open_pull(1, self._on_branch({"long.txt": "".join(lines)})))
        self.refresh()
        diff = file_part(self.diff(1), "long.txt")
        self.assertIn("⋯ 46 unchanged lines", diff)  # Before.
        self.assertIn('data-old="54" data-new="54" data-count="47">⋯ 47 unchanged lines', diff)  # After.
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
        self.assertIn("Renamed without changes.", file_part(diff, "new name.txt"))
        self.assertIn("old name.txt → ", file_part(diff, "new name.txt"))
        self.assertIn("<code>G</code>", file_part(diff, "moved too.txt"))
        self.assertIn("Binary file.", file_part(diff, "logo.bin"))
        self.assertIn("<code>caf\xe9</code>", file_part(diff, "latin.txt"))
        self.assertIn("<code>th\xe9</code>", file_part(diff, "latin.txt"))
        self.assertIn("Mode 100644 → 100755", file_part(diff, "script.sh"))
        self.assertIn("<code>accent é</code>", file_part(diff, "é à.txt"))
        self.assertIn("No newline at the end of the file", file_part(diff, "no-end.txt"))
        self.assertIn("w" * 100_000, file_part(diff, "wide.txt"))
        self.assertIn("No line changed.", file_part(diff, "empty.txt"))
        self.assertIn("Type changed", file_part(diff, "text.txt"))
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
        self._git("stash")
        (self.clone / "README.md").write_text("More work\n")
        self._git("add", "README.md")
        self.origin.git("tag", "v1")
        self.add_pull(1, self.origin.open_pull(1, self._on_branch({"new.txt": "x\n"})))
        self.refresh()
        self._git("config", "gc.auto", "1")

        def state() -> tuple[str, bytes, str]:
            return self._git("for-each-ref"), (self.clone / ".git" / "index").read_bytes(), self._git("status", "--porcelain", "-uall")

        refs, index, status = state()
        self.diff(1)
        after, index_after, status_after = state()
        self.assertEqual((index_after, status_after), (index, status))
        added = set(after.splitlines()) - set(refs.splitlines())
        self.assertEqual({line.split("\t")[1] for line in added}, {"refs/gh-tracker/1/head", "refs/gh-tracker/1/base/main"})
        self.assertTrue(set(refs.splitlines()) <= set(after.splitlines()))
        self.assertFalse((self.clone / ".git" / "FETCH_HEAD").exists())

    def test_nothing_the_repository_configures_is_run(self) -> None:
        ran = self.tmp / "ran"
        trap = self.tmp / "trap.sh"
        trap.write_text(f"#!/bin/sh\ntouch {ran}\ncat\n")
        trap.chmod(0o755)
        self.origin.commit({".gitattributes": "*.txt diff=trap filter=trap\n", "a.txt": "1\n"})
        self.add_pull(1, self.origin.open_pull(1, self._on_branch({"a.txt": "2\n"})))
        self.refresh()
        for name in ("diff.external", "diff.trap.command", "diff.trap.textconv", "filter.trap.smudge", "filter.trap.clean", "core.fsmonitor", "core.sshCommand", "core.askPass", "hook.trap.command"):
            self._git("config", name, str(trap))
        self._git("config", "hook.trap.event", "reference-transaction")
        self._git("config", "credential.helper", f"!{trap}")
        hook = self.clone / ".git" / "hooks" / "reference-transaction"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(trap.read_text())
        hook.chmod(0o755)
        ran.unlink(missing_ok=True)
        self.assertIn("<code>2</code>", self.diff(1))
        self.assertFalse(ran.exists())

    def test_fetches_go_over_https_whatever_the_remote(self) -> None:
        self._git("remote", "set-url", "origin", "git@github.com:acme/app.git")  # Can't be reached.
        self.add_pull(1, self.origin.open_pull(1, self._on_branch({"new.txt": "x\n"})))
        self.refresh()
        self.assertIn("new.txt", self.diff(1))

    def test_why_there_is_no_diff(self) -> None:
        self.add_pull(1, "f" * 40)  # GitHub's git doesn't have it.
        self.refresh()
        status, body = self.get("/review/acme/app/1/diff")
        self.assertEqual(status, 502)
        self.assertIn("refs/pull/1/head", body)
        self.assertIn('href="https://github.com/acme/app/pull/1"', body)

        (self.clone / ".git" / "shallow").write_text(self._git("rev-parse", "HEAD") + "\n")
        self.assertIn("is shallow", self.get("/review/acme/app/1/diff")[1])
        self.clone.rename(self.tmp / "elsewhere")
        self.assertIn("No local clone of acme/app", self.get("/review/acme/app/1/diff")[1])
        self.assertEqual(self.get("/review/acme/app/1")[0], 200)

    def test_the_description_is_read_when_opened_as_github_rendered_it(self) -> None:
        self.add_pull(1, self.origin.open_pull(1, self._on_branch({"new.txt": "x\n"})), details={"bodyHTML": '<p>See <img src="https://private-user-images.githubusercontent.com/1.png"></p>'})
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
                head = self._on_branch({f"new-{number}.txt": "x\n"})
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
        head = self._on_branch({"new.txt": "x\n"})
        self.origin.open_pull(1, head)
        self.add_pull(1, head)
        self.refresh()
        before = self.origin.head
        self.origin.git("merge", "-q", "--no-ff", "-m", "Merge", head)
        self.github.details[1] |= {"state": "MERGED", "mergeCommit": {"oid": self.origin.head, "parents": {"nodes": [{"oid": before}]}}}
        self.assertIn("new.txt", self.diff(1))

    def test_a_closed_pull_request_whose_base_branch_is_gone(self) -> None:
        head = self._on_branch({"new.txt": "x\n"})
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

    def _on_branch(self, files: dict[str, str | bytes | None]) -> str:
        """Commits on a branch of its own, and goes back to main. Returns the commit's hash."""
        self.origin.git("switch", "-q", "--detach")
        commit = self.origin.commit(files)
        self.origin.git("switch", "-q", "main")
        return commit

    def _git(self, *arguments: str, cwd: Path | None = None) -> str:
        return subprocess.run(["git", "-C", str(cwd or self.clone), *arguments], check=True, capture_output=True, text=True).stdout.strip()
