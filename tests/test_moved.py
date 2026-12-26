"""Code that only moved, from one place of a pull request to another."""

from __future__ import annotations

import re
from html import unescape

from .review_case import Files, ReviewCase, file_part

LOAD = "def load(path):\n    text = path.read()\n\n    return parse(text)\n"
REST = "".join(f"rest {number}\n" for number in range(20))


class MovedTests(ReviewCase):
    def changed(self, before: Files, after: Files, query: str = "") -> str:
        """The diff of a pull request that makes that change."""
        self.origin.commit(before)
        self.add_pull(7, self.origin.open_pull(7, self.origin.commit_aside(after)))
        self.refresh()
        return self.diff(7, query)

    def notes(self, html: str) -> list[str]:
        return [unescape(re.sub(r"<[^>]+>", "", note)) for note in re.findall(r'<div class="moved-note">(.*?)</div>', html)]

    def moved(self, html: str) -> list[str]:
        """The lines marked, with + or -."""
        lines = re.findall(r'<div class="line (added|deleted)(?: first)? moved">.*?<code>(.*?)</code>', html)
        return [("+" if kind == "added" else "-") + unescape(text) for kind, text in lines]

    def test_to_another_file(self) -> None:
        html = self.changed({"a.py": LOAD + REST, "b c.py": REST}, {"a.py": REST, "b c.py": REST + LOAD})
        lines = LOAD.splitlines()
        self.assertEqual(self.moved(file_part(html, "a.py")), ["-" + line for line in lines])
        self.assertEqual(self.moved(file_part(html, "b c.py")), ["+" + line for line in lines])
        self.assertEqual(self.notes(file_part(html, "a.py")), ["Moved to b c.py, line 21"])
        self.assertEqual(self.notes(file_part(html, "b c.py")), ["Moved from a.py, line 1"])
        self.assertIn('<a href="#b%20c.py" data-side="RIGHT" data-line="21">', html)
        self.assertIn('<a href="#a.py" data-side="LEFT" data-line="1">', html)
        self.assertIn('<span class="plus">+4</span>', file_part(html, "b c.py"))

    def test_within_a_file_side_by_side(self) -> None:
        html = self.changed({"a.py": LOAD + REST}, {"a.py": REST + LOAD}, "?view=split")
        self.assertEqual(self.notes(html), ["Moved to a.py, line 21", "Moved from a.py, line 1"])
        self.assertEqual((html.count('<code class="deleted moved">'), html.count('<code class="added moved">')), (4, 4))

    def test_one_file_at_a_time(self) -> None:
        long = "".join(f"long {number}\n" for number in range(1200))
        html = self.changed({"a.py": LOAD + REST, "b.py": REST}, {"a.py": REST, "b.py": REST + LOAD, "long.py": long})
        self.assertIn('data-layout="files"', html)
        self.assertEqual(self.notes(self.file(7, html, "b.py")), ["Moved from a.py, line 1"])

    def test_with_another_indentation(self) -> None:
        inside = "class Loader:\n" + "".join(f"    {line}\n" if line else "\n" for line in LOAD.splitlines())
        html = self.changed({"a.py": LOAD + REST, "b.py": REST}, {"a.py": REST, "b.py": REST + inside})
        self.assertEqual(self.notes(file_part(html, "b.py")), ["Moved from a.py, line 1, with another indentation"])
        self.assertNotIn("+class Loader:", self.moved(html))

    def test_an_indentation_that_changes_unevenly_is_not_a_move(self) -> None:
        other = "def load(path):\n    text = path.read()\n\n        return parse(text)\n"
        self.assertEqual(self.notes(self.changed({"a.py": LOAD + REST, "b.py": REST}, {"a.py": REST, "b.py": REST + other})), [])

    def test_code_indented_in_place_is_not_moved(self) -> None:
        body = "    one = 1\n    two = 2\n    three = 3\n"
        html = self.changed({"a.py": f"if ready:\n{body}{REST}"}, {"a.py": body.replace("    ", "") + REST})
        self.assertIn("one = 1", html)
        self.assertEqual(self.notes(html), [])

    def test_a_line_edited_on_the_way_stands_out(self) -> None:
        code = "".join(f"step({number})\n" for number in range(9))
        html = self.changed({"a.py": code + REST, "b.py": REST}, {"a.py": REST, "b.py": REST + code.replace("step(4)", "stop(4)")})
        self.assertEqual(self.notes(file_part(html, "b.py")), ["Moved from a.py, line 1", "Moved from a.py, line 6"])
        self.assertNotIn("+stop(4)", self.moved(html))
        self.assertNotIn("-step(4)", self.moved(html))

    def test_few_lines_are_chance(self) -> None:
        code = "import os\n\n}\n)\nimport re\n"
        self.assertEqual(self.notes(self.changed({"a.py": code + REST, "b.py": REST}, {"a.py": REST, "b.py": REST + code})), [])

    def test_a_copy_is_moved_only_once(self) -> None:
        html = self.changed({"a.py": LOAD + REST, "b.py": REST, "c.py": REST}, {"a.py": REST, "b.py": REST + LOAD, "c.py": REST + LOAD})
        self.assertEqual(self.notes(html), ["Moved to b.py, line 21", "Moved from a.py, line 1"])

    def test_folded_files_are_left_out(self) -> None:
        html = self.changed({"a.py": LOAD + REST, "yarn.lock": REST}, {"a.py": REST, "yarn.lock": REST + LOAD})
        self.assertEqual(self.notes(html), [])
        self.assertEqual(self.notes(self.file(7, html, "yarn.lock")), [])

    def test_a_name_with_html(self) -> None:
        html = self.changed({"<b>.py": LOAD + REST, "b.py": REST}, {"<b>.py": REST, "b.py": REST + LOAD})
        self.assertIn(">&lt;b&gt;.py, line 1</a>", html)

    def test_only_what_moved_in_the_commits_picked(self) -> None:
        self.origin.commit({"a.py": LOAD + REST, "b.py": REST})
        self.origin.git("switch", "-q", "-c", "work")
        self.origin.commit({"a.py": REST})
        last = self.origin.commit({"b.py": REST + LOAD})
        self.add_pull(7, self.origin.open_pull(7, last))
        self.origin.git("switch", "-q", "main")
        self.refresh()
        self.assertEqual(len(self.notes(self.diff(7))), 2)
        self.assertEqual(self.notes(self.diff(7, f"?commits={last}")), [])
