"""Where comments and findings are once the pull request changed: against a real Git repository, without a server."""

from __future__ import annotations

from ghtracker.diff import Diffs, ReviewError
from ghtracker.drafts import Draft
from ghtracker.findings import Finding, Severity
from ghtracker.git.clones import Clones, PullRef
from ghtracker.git.lfs import LfsDownloads
from ghtracker.model import Place, Side, Span
from ghtracker.placing import Placing
from ghtracker.review import Shown
from ghtracker.whitespace import WhitespaceView

from .review_case import Files, RepositoryCase

OLD = "".join(f"line {number}\n" for number in range(1, 41))
# Lines 10 and 11 become 10, new and 11b; line 30 goes.
NEW = OLD.replace("line 11\n", "new\nline 11b\n").replace("line 30\n", "")
At = tuple[str, int]  # `new 11`, for line 11 of the new version.
LOST = None


class PlacingCase(RepositoryCase):
    def setUp(self) -> None:
        super().setUp()
        clones = Clones(self.workdir_template, self.build)
        self.diffs = Diffs(clones, LfsDownloads(self.build))
        self.origin.commit({"app.py": OLD, "logo.png": b"\x89PNG\0old"})
        self.push({"app.py": NEW, "logo.png": b"\x89PNG\0new"})

    def push(self, files: Files) -> None:
        """The pull request becomes these changes to its base branch, as it is now, and the page shows them. It is
        forced: the new commit doesn't have the last one."""
        head = self.origin.open_pull(7, self.origin.commit_aside(files))
        base, tips = self.diffs.fetch("acme/app", PullRef(7, head, "main", None), None)
        self.show(Shown(base, base, tips.head))

    def show(self, shown: Shown) -> None:
        self.shown = shown
        self.placing = Placing(self.diffs, "acme/app", 7, shown)

    def write(self, start: At | None, end: At | None = None, path: str = "app.py") -> Draft:
        """Writes a comment on a line, a range, or the whole file without a start."""
        return self.placing.written("id", path, _span(start, end), "Why?")

    def assert_refused(self, start: At | None, end: At | None = None, path: str = "app.py") -> None:
        with self.assertRaises(ReviewError, msg=(path, start, end)):
            self.write(start, end, path)

    def where(self, draft: Draft) -> tuple[str, At | None, At | None] | None:
        """The file and the lines it is on now."""
        now = self.placing.now(draft)
        if now is None:
            return LOST
        self.assertEqual((now.id, now.body, now.code, now.base, now.commit), (draft.id, draft.body, draft.code, self.shown.base, self.shown.new))
        return now.path, *_ends(now)


class WritingTests(PlacingCase):
    def test_a_line_keeps_the_code_it_is_on(self) -> None:
        draft = self.write(("new", 11))
        self.assertEqual((draft.path, *_ends(draft), draft.code), ("app.py", ("new", 11), ("new", 11), ("new",)))
        self.assertEqual((draft.base, draft.commit), (self.shown.base, self.shown.new))

    def test_a_range_on_either_side(self) -> None:
        self.assertEqual(self.write(("old", 10), ("old", 12)).code, ("line 10", "line 11", "line 12"))
        self.assertEqual(self.write(("new", 10), ("new", 13)).code, ("line 10", "new", "line 11b", "line 12"))

    def test_a_range_across_both_sides(self) -> None:
        draft = self.write(("old", 11), ("new", 12))
        self.assertEqual((*_ends(draft), draft.code), (("old", 11), ("new", 12), ("line 11", "new", "line 11b")))

    def test_a_range_is_put_in_order_and_on_one_side_when_it_can_be(self) -> None:
        self.assertEqual(_ends(self.write(("new", 12), ("new", 10))), (("new", 10), ("new", 12)))
        self.assertEqual(_ends(self.write(("new", 10), ("old", 11))), (("old", 10), ("old", 11)))  # Line 10 is unchanged: it goes with the old version.

    def test_only_lines_of_githubs_diff(self) -> None:
        self.write(("new", 8))
        self.assert_refused(("new", 7))
        self.assert_refused(("new", 20))
        self.assert_refused(("new", 11), ("new", 29))
        self.assert_refused(("new", 99))

    def test_a_whole_file(self) -> None:
        self.assertEqual(_ends(self.write(None, path="logo.png")), (None, None))
        self.assert_refused(None, path="README.md")

    def test_a_file_without_lines(self) -> None:
        self.assert_refused(("new", 1), path="logo.png")

    def test_whitespace_changes_the_page_hides_count(self) -> None:
        self.origin.commit({"app.swift": OLD})
        self.push({"app.swift": OLD.replace("line 20\n", "line 20\n\n")})
        for whitespace in (WhitespaceView(), WhitespaceView(is_all_shown=True)):
            self.show(Shown(self.shown.base, self.shown.old, self.shown.new, whitespace))
            self.assertEqual(self.write(("new", 21), path="app.swift").code, ("",))


class LaterTests(PlacingCase):
    """After a push."""

    def test_as_long_as_nothing_changes_it_stays(self) -> None:
        draft = self.write(("new", 11))
        self.assertEqual(self.placing.now(draft), draft)

    def test_unchanged_lines_take_their_comment_along(self) -> None:
        line, old, code, both = self.write(("new", 11)), self.write(("old", 11)), self.write(("new", 10), ("new", 12)), self.write(("old", 11), ("new", 12))
        self.push({"app.py": "first\n" + NEW})
        self.assertEqual(self.where(line), ("app.py", ("new", 12), ("new", 12)))
        self.assertEqual(self.where(old), ("app.py", ("old", 11), ("old", 11)))
        self.assertEqual(self.where(code), ("app.py", ("new", 11), ("new", 13)))
        self.assertEqual(self.where(both), ("app.py", ("old", 11), ("new", 13)))

    def test_changed_lines_lose_it(self) -> None:
        changed, fine, around = self.write(("new", 11)), self.write(("new", 12)), self.write(("new", 10), ("new", 12))
        self.push({"app.py": NEW.replace("new\n", "newer\n")})
        self.assertEqual((self.where(changed), self.where(around)), (LOST, LOST))
        self.assertEqual(self.where(fine), ("app.py", ("new", 12), ("new", 12)))

    def test_a_line_added_inside_a_range_loses_it(self) -> None:
        around = self.write(("new", 10), ("new", 12))
        self.push({"app.py": NEW.replace("new\n", "new\nmore\n")})
        self.assertEqual(self.where(around), LOST)

    def test_a_line_that_left_the_diff(self) -> None:
        draft = self.write(("new", 29))
        self.push({"app.py": NEW.replace("line 31\n", "line 30\nline 31\n")})  # Line 30 is back: nothing changes there.
        self.assertEqual(self.where(draft), LOST)

    def test_a_file_renamed(self) -> None:
        new, old = self.write(("new", 11)), self.write(("old", 11))
        self.push({"app.py": None, "main.py": NEW})
        self.assertEqual(self.where(new), ("main.py", ("new", 11), ("new", 11)))
        self.assertEqual(self.where(old), ("main.py", ("old", 11), ("old", 11)))

    def test_a_file_renamed_by_the_pull_request_then_changed(self) -> None:
        self.push({"app.py": None, "main.py": NEW})
        new, old = self.write(("new", 11), path="main.py"), self.write(("old", 11), path="main.py")
        self.push({"app.py": None, "main.py": "first\n" + NEW})
        self.assertEqual(self.where(new), ("main.py", ("new", 12), ("new", 12)))
        self.assertEqual(self.where(old), ("main.py", ("old", 11), ("old", 11)))

    def test_a_whole_file(self) -> None:
        draft = self.write(None, path="logo.png")
        self.push({"logo.png": b"\x89PNG\0other"})
        self.assertEqual(self.where(draft), ("logo.png", None, None))
        self.push({"app.py": NEW})
        self.assertEqual(self.where(draft), LOST)

    def test_a_file_that_lost_its_lines(self) -> None:
        draft = self.write(("new", 11))
        self.push({"app.py": b"\0" + NEW.encode()})
        self.assertEqual(self.where(draft), LOST)

    def test_a_rebase_moves_both_versions(self) -> None:
        new, old = self.write(("new", 11)), self.write(("old", 11))
        self.origin.commit({"app.py": "top\n" + OLD}, "Meanwhile")
        self.push({"app.py": "top\n" + NEW})
        self.assertEqual(self.where(new), ("app.py", ("new", 12), ("new", 12)))
        self.assertEqual(self.where(old), ("app.py", ("old", 12), ("old", 12)))

    def test_a_rebase_under_a_file_the_pull_request_renames(self) -> None:
        self.push({"app.py": None, "main.py": NEW})
        old = self.write(("old", 11), path="main.py")
        self.origin.commit({"app.py": "top\n" + OLD}, "Meanwhile")
        self.push({"app.py": None, "main.py": "top\n" + NEW})
        self.assertEqual(self.where(old), ("main.py", ("old", 12), ("old", 12)))

    def test_a_rebase_can_change_an_old_line(self) -> None:
        old, new = self.write(("old", 11)), self.write(("new", 11))
        self.origin.commit({"app.py": OLD.replace("line 11\n", "line eleven\n")}, "Meanwhile")
        self.push({"app.py": NEW})
        self.assertEqual(self.where(old), LOST)
        self.assertEqual(self.where(new), ("app.py", ("new", 11), ("new", 11)))

    def test_it_goes_back_with_the_code(self) -> None:
        """What it was written on is what counts, not where it was last shown."""
        draft, first = self.write(("new", 11)), self.shown
        self.push({"app.py": OLD})
        self.assertEqual(self.where(draft), LOST)
        self.show(first)
        self.assertEqual(self.where(draft), ("app.py", ("new", 11), ("new", 11)))

    def test_hidden_whitespace_changes_do_not_lose_it(self) -> None:
        self.origin.commit({"app.swift": OLD})
        self.push({"app.swift": OLD.replace("line 20\n", "line 20\n\n")})
        blank = self.write(("new", 21), path="app.swift")
        self.push({"app.swift": "first\n" + OLD.replace("line 20\n", "line 20\n\n")})
        self.assertEqual(self.where(blank), ("app.swift", ("new", 22), ("new", 22)))

    def test_a_narrower_diff_on_screen_changes_nothing(self) -> None:
        """Its old version isn't the one that the old lines of a comment are in."""
        old = self.write(("old", 11))
        first = self.origin.commit_aside({"app.py": "first\n" + OLD})
        self.push({"app.py": "first\n" + NEW})
        self.show(Shown(self.shown.base, first, self.shown.new))
        self.assertEqual(self.where(old), ("app.py", ("old", 11), ("old", 11)))

    def test_the_commit_it_was_written_on_can_be_gone(self) -> None:
        draft = self.write(("new", 11))
        self.assertEqual(self.where(Draft(draft.id, draft.path, draft.span, draft.body, draft.base, "1" * 40, draft.code)), LOST)


class FindingTests(PlacingCase):
    def found(self, line: int | None, path: str = "app.py", commit: str | None = None) -> tuple[str, At | None, At | None] | None:
        draft = self.placing.found(Finding("id", path, line, Severity.LOW, "Why?", commit or self.shown.new))
        return (draft.path, *_ends(draft)) if draft else LOST

    def test_on_what_was_reviewed(self) -> None:
        self.assertEqual(self.found(11), ("app.py", ("new", 11), ("new", 11)))
        self.assertEqual(self.found(None, "logo.png"), ("logo.png", None, None))

    def test_those_without_a_line_of_the_diff_are_lost(self) -> None:
        for line, path in ((20, "app.py"), (-4, "app.py"), (1, "../../etc/passwd"), (None, "README.md")):
            self.assertEqual(self.found(line, path), LOST, (path, line))

    def test_they_move_like_comments(self) -> None:
        reviewed = self.shown.new
        self.origin.commit({"app.py": "top\n" + OLD}, "Meanwhile")
        self.push({"app.py": None, "main.py": "top\n" + NEW.replace("line 11b", "line 11c")})
        self.assertEqual(self.found(11, commit=reviewed), ("main.py", ("new", 12), ("new", 12)))
        self.assertEqual(self.found(12, commit=reviewed), LOST)

    def test_the_commit_reviewed_can_be_gone(self) -> None:
        self.assertEqual(self.found(11, commit="1" * 40), LOST)


_SIDES = {"old": Side.OLD, "new": Side.NEW}


def _span(start: At | None, end: At | None) -> Span | None:
    if start is None:
        return None
    first, last = (Place(_SIDES[side], line) for side, line in (start, end or start))
    return Span(first, last)


def _ends(draft: Draft) -> tuple[At | None, At | None]:
    if draft.span is None:
        return None, None
    first, last = ((place.side.name.lower(), place.line) for place in (draft.span.start, draft.span.end))
    return first, last
