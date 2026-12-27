"""Which whitespace changes a diff shows, by language: see review_case.py."""

from __future__ import annotations

import re
import unittest
from html import unescape

from .review_case import ME, Files, ReviewCase, file_part, shown_query
from .test_triage import review

# Only spacing changes on the first line, a blank line is added further, and the last line is another one.
LINES = "".join(f"line {n}\n" for n in range(9))
BEFORE, AFTER = f"a\n{LINES}{LINES}old\n", f"  a\n{LINES}\n{LINES}new\n"
SPACING, BLANK, OTHER = ["-a", "+  a"], ["+"], ["-old", "+new"]


class WhitespaceCase(ReviewCase):
    def changes(self, before: Files, after: Files, query: str = "") -> str:
        """The diff of a pull request that changes these files."""
        self.origin.commit(before)
        self.add_pull(1, self.origin.open_pull(1, self.origin.commit_aside(after)))
        self.refresh()
        return self.diff(1, query)

    def in_files(self, *paths: str) -> str:
        """The diff of a pull request that changes each of those files from BEFORE to AFTER."""
        return self.changes(dict.fromkeys(paths, BEFORE), dict.fromkeys(paths, AFTER))


class DefaultTests(WhitespaceCase):
    """Without a preference."""

    def test_indentation_is_shown_where_it_changes_what_the_code_does(self) -> None:
        for_python = "if ready:\n    start()\n    log()\n", "if ready:\n    start()\nlog()\n"
        for_swift = "if ready {\n  start()\n}\n", "if ready {\n    start()\n}\nlog()\n"
        diff = self.changes({"a.py": for_python[0], "a.swift": for_swift[0]}, {"a.py": for_python[1], "a.swift": for_swift[1]})
        self.assertEqual(changed(diff, "a.py"), ["-    log()", "+log()"])
        self.assertEqual(changed(diff, "a.swift"), ["+log()"])

    def test_each_language_has_its_own(self) -> None:
        indented = ["a.py", "a.pyi", "a.yml", "a.YAML", "Makefile", "sub/GNUmakefile", "rules.mk", "a.hs", "a.fs", "a.fsx", "a.nim", "a.pug", "a.sass", "a.coffee", "a.elm", "BUILD.bazel", "rules.bzl", "sub/BUILD", "WORKSPACE"]
        everything = ["README.md", "a.markdown", "index.rst"]
        nothing = ["a.swift", "a.scss", "a.ts", "a.json", "Dockerfile.dev", "a.unheard-of", "LICENSE", ".hidden", "script/build"]
        diff = self.in_files(*indented, *everything, *nothing)
        for path in indented:
            self.assertEqual(changed(diff, path), [*SPACING, *OTHER], path)
        for path in everything:
            self.assertEqual(changed(diff, path), [*SPACING, *BLANK, *OTHER], path)
        for path in nothing:
            self.assertEqual(changed(diff, path), OTHER, path)

    def test_a_blank_line_can_have_spaces(self) -> None:
        diff = self.changes({"a.py": LINES, "b.py": LINES + "\n" * 2, "c.py": "x\n"}, {"a.py": LINES.replace("line 4\n", "line 4\n    \n\t\n"), "b.py": LINES + " \r\n   ", "c.py": "x\n\n\ny\n"})
        for path in ("a.py", "b.py"):
            self.assertEqual(changed(diff, path), [], path)
            self.assertIn("Only whitespace changed.", file_part(diff, path))
        self.assertEqual(changed(diff, "c.py"), ["+", "+", "+y"])  # Right next to another change.

    def test_a_file_says_when_it_hides_some(self) -> None:
        before: Files = {"some.swift": BEFORE, "only.swift": "a\n", "none.swift": "a\n", "yarn.lock": "a\n", "shot.bin": b"\0a\n", "moved.swift": "a\n" * 9}
        after: Files = {"some.swift": AFTER, "only.swift": " a\n\n", "none.swift": "b\n", "yarn.lock": " a\n", "shot.bin": b"\0 a\n", "new.swift": "", "blank.swift": "\n", "moved.swift": None, "sub/moved.swift": "a\n" * 9}
        diff = self.changes(before, after)
        for path in ("some.swift", "only.swift", "yarn.lock", "blank.swift"):
            self.assertIn(">Whitespace changes hidden</button>", file_part(diff, path), path)
        for path in ("none.swift", "new.swift", "sub/moved.swift"):
            self.assertIn(">Whitespace</button>", file_part(diff, path), path)
        self.assertNotIn("Whitespace", file_part(diff, "shot.bin"))
        for path in ("only.swift", "blank.swift"):
            self.assertIn('<p class="note">Only whitespace changed.</p>', file_part(diff, path), path)
            self.assertIn('data-lines="0"', file_part(diff, path), path)
        self.assertIn("Lockfile: only whitespace changed.", file_part(diff, "yarn.lock"))
        self.assertIn("Only whitespace changed.", self.file(1, diff, "yarn.lock"))
        self.assertIn("No line changed.", file_part(diff, "new.swift"))
        self.assertNotIn("space", diff[: diff.index("<main")])  # Nothing above the list of files.

    def test_it_says_so_when_as_many_lines_show(self) -> None:
        # The first copy is another one's, only indented: without spacing, the second is the one added.
        block = "".join(f"step({n})\n" for n in range(12))
        indented = "".join(f"  {line}\n" for line in block.splitlines())
        diff = self.changes({"a.swift": f"start\n{block}end\n", "b.swift": BEFORE, "c.swift": "x\n"}, {"a.swift": f"start\n{indented}{block}end\n", "b.swift": BEFORE.replace("old", "new"), "c.swift": " x\n"})
        self.assertEqual(changed(diff, "a.swift"), [f"+{line}" for line in block.splitlines()])
        self.assertIn(">Whitespace changes hidden</button>", file_part(diff, "a.swift"))
        self.assertIn(">Whitespace</button>", file_part(diff, "b.swift"))

    def test_a_link_that_becomes_a_file_hides_nothing(self) -> None:
        (self.origin.path / "a.swift").symlink_to("b.swift")
        self.origin.commit({"b.swift": "x\n"})
        self.origin.git("switch", "-qc", "feature")
        (self.origin.path / "a.swift").unlink()
        self.add_pull(1, self.origin.open_pull(1, self.origin.commit({"a.swift": " b.swift\n"})))
        self.refresh()
        diff = self.diff(1)
        self.assertEqual(changed(diff, "a.swift"), ["-b.swift⦸", "+ b.swift"])
        self.assertIn(">Whitespace</button>", file_part(diff, "a.swift"))

    def test_an_image_made_of_text_says_that_only_whitespace_changed(self) -> None:
        body = file_part(self.changes({"logo.svg": "<svg>\n<g/>\n</svg>\n"}, {"logo.svg": "<svg>\n  <g/>\n</svg>\n"}), "logo.svg")
        self.assertEqual(body.count("<img "), 2)
        self.assertIn('<p class="note">Only whitespace changed.</p>', body)

    def test_the_layout_follows_the_lines_shown(self) -> None:
        lines = "".join(f"line {n}\n" for n in range(600))
        diff = self.changes({"a.swift": lines}, {"a.swift": lines.replace("line", "  line")})
        self.assertIn('data-layout="single"', diff)
        self.assertIn('data-layout="files"', self.diff(1, "?whitespace=all"))


class PreferenceTests(WhitespaceCase):
    """What the browser remembers, and sends with every request."""

    def test_each_kind_can_be_hidden_or_shown_on_its_own(self) -> None:
        self.in_files("a.py", "a.swift", "a.rb")
        shown = {
            "python.spacing.blank_lines,swift": (OTHER, [*SPACING, *BLANK, *OTHER]),
            "python,swift.spacing": ([*SPACING, *BLANK, *OTHER], [*BLANK, *OTHER]),
            "python.spacing,swift.blank_lines": ([*BLANK, *OTHER], [*SPACING, *OTHER]),
            "swift.nonsense,klingon.spacing,": ([*SPACING, *OTHER], [*SPACING, *BLANK, *OTHER]),
        }
        for choices, (in_python, in_swift) in shown.items():
            diff = self.diff(1, f"?hide={choices}")
            self.assertEqual((changed(diff, "a.py"), changed(diff, "a.swift"), changed(diff, "a.rb")), (in_python, in_swift, OTHER), choices)
            self.assertEqual(changed(self.file(1, diff, "a.swift")), in_swift, choices)  # A file asked for later is shown the same way.

    def test_all_can_be_shown_whatever_the_preferences(self) -> None:
        self.in_files("a.py", "a.swift")
        diff = self.diff(1, "?hide=python.spacing.blank_lines&whitespace=all")
        for path in ("a.py", "a.swift"):
            self.assertEqual(changed(diff, path), [*SPACING, *BLANK, *OTHER])
            self.assertIn(">Whitespace</button>", file_part(diff, path))
        self.assertEqual(self.menu(diff, "a.py"), ("python", "Python files", "spacing blank_lines"))  # The menu still says what you chose.
        self.assertEqual(changed(self.file(1, diff, "a.swift")), [*SPACING, *BLANK, *OTHER])

    def test_the_menu_names_the_language_and_what_it_hides(self) -> None:
        diff = self.in_files("a.py", "a.cs", "NOTES.md", "a.unheard-of")
        self.assertEqual(self.menu(diff, "a.py"), ("python", "Python files", "blank_lines"))
        self.assertEqual(self.menu(diff, "a.cs"), ("c_sharp", "C# files", "spacing blank_lines"))
        self.assertEqual(self.menu(diff, "NOTES.md"), ("markdown", "Markdown files", ""))
        self.assertEqual(self.menu(diff, "a.unheard-of"), ("other", "files of other languages", "spacing blank_lines"))
        self.assertEqual(self.menu(self.diff(1, "?hide=c_sharp.spacing"), "a.cs"), ("c_sharp", "C# files", "spacing"))
        self.assertEqual(re.findall(r'<input type="checkbox" value="(\w+)">', self.get("/review/acme/app/1")[1]), ["spacing", "blank_lines"])

    def test_the_old_address_changes_nothing(self) -> None:
        diff = self.in_files("NOTES.md")
        self.assertEqual(self.diff(1, "?space=hide"), diff)

    def menu(self, diff: str, path: str) -> tuple[str, ...]:
        match = re.search(r'popovertarget="whitespace-menu" data-language="(\w+)" data-files="([^"]+)" data-hidden="([^"]*)"', file_part(diff, path))
        assert match is not None
        return match.groups()


class LineNumberTests(WhitespaceCase):
    """With hidden blank lines, the lines left out between two changes aren't as many in both versions."""

    # Blank lines are added after lines 10 (three more) and 30, removed after 20 and at the start, and lines 50 to 59 are
    # only indented.
    OLD = ["", "", *(text for n in range(1, 81) for text in ([f"line {n}", "", ""] if n == 20 else [f"line {n}", ""] if n == 10 else [f"line {n}"]))]
    NEW = [text for n in range(1, 81) for text in ([f"line {n}", "", " ", "", ""] if n == 10 else [f"line {n}", ""] if n == 30 else [f"\tline {n}"] if n in range(50, 60) else [f"other {n}"] if n in (40, 70) else [f"line {n}"])]

    def test_both_versions_numbers_are_right_everywhere(self) -> None:
        diff = self.changes({"a.swift": "\n".join(self.OLD) + "\n"}, {"a.swift": "\n".join(self.NEW) + "\n"})
        self.assertEqual(changed(diff, "a.swift"), ["-line 40", "+other 40", "-line 70", "+other 70"])
        for query in ("", "?view=split"):
            diff = self.diff(1, query)
            rows = self.rows(file_part(diff, "a.swift"))
            gaps = [(int(start), int(count)) for start, count in re.findall(r'class="gap" data-new="(\d+)" data-count="(\d+)"', diff)]
            self.assertEqual(len(gaps), 3)
            for start, count in gaps:  # In two parts, the second from the middle of the gap to its end.
                rows += self.lines(diff, start, 5) + self.lines(diff, start + 5, count)
            for old, new, text in rows:
                if old:
                    self.assertEqual(self.OLD[old - 1].strip(), text.strip() if new else text, (old, new))
                if new:
                    self.assertEqual(self.NEW[new - 1], text, (old, new))
            self.assertEqual(sorted(new for _, new, _ in rows if new), list(range(1, len(self.NEW) + 1)))
            numbered = {text.strip(): (old, new) for old, new, text in rows if text.strip() and old}
            self.assertEqual({f"line {n}" for n in range(1, 81)} - numbered.keys(), set())
            self.assertEqual([old for old, new, text in rows if new in range(11, 15)], [13, None, None, None])  # One was there before.

    def lines(self, diff: str, start: int, count: int) -> list[tuple[int | None, int | None, str]]:
        status, body = self.get(f"/review/acme/app/1/lines?{shown_query(diff)}&path=a.swift&from={start}&count={count}")
        self.assertEqual(status, 200)
        return self.rows(body)

    def rows(self, html: str) -> list[tuple[int | None, int | None, str]]:
        """Each line's number in the old version and in the new one, and its text: the new version's, if it is there."""
        rows: list[tuple[int | None, int | None, str]] = []
        for row in re.findall(r'<div class="line.*?</div>', html):
            old, new = (int(number) if number else None for number in re.findall(r'<i data-n="(\w*)"', row))
            texts = [unescape(re.sub("<.*?>", "", text)) for text in re.findall(r"<code[^>]*>(.*?)</code>", row)]
            if "pair" in row and old and "deleted" in row:
                rows.append((old, None, texts[0]))
                old = None
            rows.append((old, new, texts[-1]))
        return rows


class CombinedTests(WhitespaceCase):
    """With what else narrows a diff, or changes how it shows."""

    def setUp(self) -> None:
        super().setUp()
        self.paths = ["a.md", "a.py", "a.swift"]
        self.origin.commit({"other.swift": "a\n", **dict.fromkeys(self.paths, BEFORE)})
        self.origin.git("switch", "-qc", "feature")
        self.first = self.origin.commit(dict.fromkeys(self.paths, AFTER))
        self.last = self.origin.commit({"other.swift": " a\n", "big.swift": "x\n" * 1200})
        self.add_pull(1, self.origin.open_pull(1), reviews={"nodes": [review(ME, "COMMENTED", on=self.first)]})
        self.refresh()

    def expect(self, diff: str) -> None:
        """Each file as its language has it, wherever the page gets it from."""
        for path, lines in zip(self.paths, ([*SPACING, *BLANK, *OTHER], [*SPACING, *OTHER], OTHER), strict=True):
            self.assertEqual(changed(self.file(1, diff, path)), lines, path)

    def test_one_file_at_a_time(self) -> None:
        diff = self.diff(1)
        self.assertIn('data-layout="files"', diff)
        self.expect(diff)

    def test_narrowed_to_a_commit(self) -> None:
        diff = self.diff(1, f"?commits={self.first}")
        self.assertIn('data-layout="single"', diff)
        self.expect(diff)
        self.assertEqual([changed(diff, path) for path in self.paths], [[*SPACING, *BLANK, *OTHER], [*SPACING, *OTHER], OTHER])

    def test_since_your_last_review(self) -> None:
        diff = self.diff(1, "?since=review")
        self.assertEqual(re.findall(r'data-file="([^"]+)"', diff), ["big.swift", "other.swift"])
        self.assertIn("Whitespace changes hidden", file_part(diff, "other.swift"))
        self.assertIn("Only whitespace changed.", self.file(1, diff, "other.swift"))

    def test_side_by_side_and_as_a_tree(self) -> None:
        diff = self.diff(1, f"?commits={self.first}&view=split&files=tree&hide=markdown.spacing.blank_lines")
        shown = {path: len(re.findall('class="line pair first"', file_part(diff, path))) for path in self.paths}
        self.assertEqual(shown, {"a.md": 1, "a.py": 2, "a.swift": 1})

    def test_comments_go_on_the_lines_shown_and_on_hidden_ones(self) -> None:
        diff = self.diff(1)
        base, (new_line,) = diff.split('data-base="')[1][:40], re.findall(r'<i data-n=""></i><i data-n="(\d+)"></i><code>(?:<mark>)?new', self.file(1, diff, "a.swift"))
        for id, line, text in ((1, int(new_line), "new"), (2, 11, "")):  # The second one is on the blank line added, which is hidden.
            place = {"side": "RIGHT", "line": line}
            answer = self.post("/review/acme/app/1/draft", {"id": f"{id:032x}", "file": "a.swift", "lines": {"start": place, "end": place}, "body": "Why?", "was": [""], "base": base, "commit": self.last})
            self.assertEqual((answer[0], answer[1]["end"], answer[1]["code"]), (200, place, [text]))


def changed(diff: str, path: str | None = None) -> list[str]:
    """The lines added and deleted that a file's diff shows, after checking that those are the ones counted. Without a
    path, `diff` is the one file's."""
    part = file_part(diff, path) if path else diff
    lines = [f"{'+' if kind == 'added' else '-'}{unescape(re.sub('<.*?>', '', text))}" for kind, text in re.findall(r'<div class="line (added|deleted)[^>]*>.*?<code>(.*?)</code>', part)]
    if path:
        counted = re.search(r'class="plus">\+(\d+)</span> <span class="minus">−(\d+)', part)
        assert counted is not None and [int(count) for count in counted.groups()] == [sum(line[0] == sign for line in lines) for sign in "+-"], (path, lines)
    return lines


if __name__ == "__main__":
    unittest.main()
