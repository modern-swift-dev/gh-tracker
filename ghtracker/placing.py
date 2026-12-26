"""Places comments and findings on the diff on screen: where they are now, whichever version they were written on.

The rules: a line is of the version it was written on. An old one only counts from where the pull request started then,
so always on its whole diff. And GitHub shows every line, whatever whitespace the page hides."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from .diff import Diff, Diffs, ReviewError
from .drafts import Draft
from .findings import Finding
from .git.diffs import Hunk, Line
from .model import Place, Side, Span
from .review import Shown


class Placing:
    """On one pull request, as the page shows it."""

    def __init__(self, diffs: Diffs, repo: str, number: int, shown: Shown) -> None:
        self._diffs = diffs
        self._repo = repo
        self._number = number
        self._whole = Shown(shown.base, shown.base, shown.new)

    def written(self, id: str, path: str, span: Span | None, body: str) -> Draft:
        """A comment you write there: on a line, on several, or on the whole file without a `span`. Raises ReviewError
        when GitHub wouldn't take one there."""
        with self._diffs.open(self._repo, self._number, self._whole) as diff:
            return _written(diff, id, path, span, body)

    def now(self, draft: Draft) -> Draft | None:
        """The comment, where it is now. None when the lines it is on changed, or aren't in the diff."""
        if (draft.base, draft.commit) == (self._whole.base, self._whole.new):
            return draft
        try:
            with self._diffs.open(self._repo, self._number, self._whole) as diff:
                return _carried(draft, diff.at(draft.commit, "the commit it was written on", draft.base), diff)
        except ReviewError:
            return None  # Its commit can't be read anymore.

    def found(self, finding: Finding) -> Draft | None:
        """The comment that a finding makes. None when the diff doesn't have its line, then or now."""
        place = Place(Side.NEW, finding.line) if finding.line is not None else None
        try:
            with self._diffs.open(self._repo, self._number, self._whole) as diff:
                then = diff.at(finding.commit, "the commit it was found on")
                draft = _written(then, finding.id, finding.path, Span(place, place) if place else None, finding.text)
        except ReviewError:
            return None
        return self.now(draft)


def _written(diff: Diff, id: str, path: str, span: Span | None, body: str) -> Draft:
    file = diff.on_github(path)
    if file is None:
        raise ReviewError("The pull request doesn’t change that file.")
    if span is None:
        return Draft(id, path, None, body, diff.shown.base, diff.shown.new, ())
    if (found := _commented_lines(diff.hunks_on_github(file), span)) is None:
        raise ReviewError("GitHub only takes comments on the changed lines and the 3 around them, and not across lines left out.")
    return Draft(id, path, found[0], body, diff.shown.base, diff.shown.new, found[1])


def _carried(draft: Draft, then: Diff, now: Diff) -> Draft | None:
    """From the whole diff it was written on to a later one."""
    in_new, in_old = now.between(then, Side.NEW), now.between(then, Side.OLD)
    path = next((file.path for file in in_new.files if file.old_path == draft.path), draft.path)
    was, file = then.on_github(draft.path), now.on_github(path)
    if was is None or file is None:
        return None
    carried = replace(draft, path=path, base=now.shown.base, commit=now.shown.new)
    if draft.span is None:
        return carried

    def moved(place: Place) -> int | None:
        since, name = (in_new, was.path) if place.side is Side.NEW else (in_old, was.old_path)
        change = next((file for file in since.files if file.old_path == name), None)
        if change is None:
            return place.line
        return None if change.is_binary else _moved_line(since.hunks(change), place.line)

    start, end = moved(draft.span.start), moved(draft.span.end)
    if start is None or end is None:
        return None
    found = _commented_lines(now.hunks_on_github(file), Span(Place(draft.span.start.side, start), Place(draft.span.end.side, end)))
    return replace(carried, span=found[0]) if found and found[1] == draft.code else None


def _commented_lines(hunks: Sequence[Hunk], span: Span) -> tuple[Span, tuple[str, ...]] | None:
    """The span as GitHub takes it, in the diff's order, and the text of its lines. None when no hunk has both ends:
    GitHub refuses those."""
    for hunk in hunks:
        ends = [(index, place) for place in (span.start, span.end) for index, line in enumerate(hunk.lines) if _number(line, place.side) == place.line]
        if len(ends) < 2:
            continue
        (first, start), (last, end) = sorted(ends, key=lambda found: found[0])
        if start.side is not end.side:  # An unchanged line is in both versions: it goes with the other end.
            for side in (Side.NEW, Side.OLD):
                if (from_line := _number(hunk.lines[first], side)) and (to_line := _number(hunk.lines[last], side)):
                    start, end = Place(side, from_line), Place(side, to_line)
                    break
        covered = hunk.lines[first : last + 1]
        return Span(start, end), tuple(line.text for line in covered if start.side is not end.side or _number(line, start.side))
    return None


def _moved_line(hunks: Sequence[Hunk], number: int) -> int | None:
    """Where a line of the old version of a file is in the new one; None when it changed or is gone."""
    moved = number
    for hunk in hunks:
        if number < hunk.old_start:
            break
        if number < hunk.old_start + hunk.old_count:
            return next(line.new for line in hunk.lines if line.old == number)
        moved = number - (hunk.old_start + hunk.old_count) + hunk.new_start + hunk.new_count
    return moved


def _number(line: Line, side: Side) -> int | None:
    return line.old if side is Side.OLD else line.new
