"""Tells which changed lines only moved, from one place of a pull request to another."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from .git.diffs import Hunk, LineKind
from .model import Place, Side

_FEWEST_LINES = 3  # With letters or digits: shorter matches are mostly chance.
_MOST_ALIKE = 50  # A line that is removed in more places than this doesn't tell where code comes from.


@dataclass(frozen=True)
class Move:
    """Where a line that moved is in the other version."""

    path: str  # The file's, as the diff names it.
    place: Place
    starts: bool  # Whether it is the first of those that moved together.
    is_reindented: bool  # Whether those have another indentation there.


Moves = Mapping[Place, Move]  # Of one file's lines.


@dataclass(frozen=True)
class _Changed:
    path: str
    number: int
    text: str
    change: int  # Lines with the same one are changed together.
    code: str  # Without its indentation, which is this wide.
    indent: int
    tells: bool  # Whether it has letters or digits.

    @classmethod
    def of(cls, path: str, number: int, text: str, change: int) -> _Changed:
        code = text.lstrip(" \t")
        return cls(path, number, text, change, code, len(text[: len(text) - len(code)].expandtabs()), any(map(str.isalnum, code)))


def moved_lines(hunks: Mapping[str, Sequence[Hunk]]) -> dict[str, dict[Place, Move]]:
    """The lines that only moved among those changes, by file. Each removed line is taken once."""
    removed, added = _changed(hunks)
    alike: defaultdict[str, list[int]] = defaultdict(list)
    for index, line in enumerate(removed):
        if line.tells:
            alike[line.code].append(index)
    result: defaultdict[str, dict[Place, Move]] = defaultdict(dict)
    taken: set[int] = set()  # Of those removed.
    at = free = 0  # Of those added: where to look, and the first that isn't in a block yet.
    while at < len(added):
        starts = alike.get(added[at].code, ()) if added[at].tells else ()
        blocks = [_around(removed, added, start, at, taken, free) for start in starts if start not in taken] if len(starts) <= _MOST_ALIKE else []
        old, new = max(blocks, key=lambda block: len(block[1]), default=(range(0), range(0)))
        if sum(added[index].tells for index in new) < _FEWEST_LINES:
            at += 1
            continue
        is_reindented = any(removed[before].text != added[after].text for before, after in zip(old, new))
        for before, after in zip(old, new):
            was, now = removed[before], added[after]
            here, there = Place(Side.OLD, was.number), Place(Side.NEW, now.number)
            result[was.path][here] = Move(now.path, there, before == old.start, is_reindented)
            result[now.path][there] = Move(was.path, here, before == old.start, is_reindented)
        taken.update(old)
        at = free = new.stop
    return dict(result)


def _changed(hunks: Mapping[str, Sequence[Hunk]]) -> tuple[list[_Changed], list[_Changed]]:
    """The lines removed, and those added."""
    removed: list[_Changed] = []
    added: list[_Changed] = []
    change = 0
    for path, its_hunks in hunks.items():
        for hunk in its_hunks:
            change += 1
            for line in hunk.lines:
                if line.kind is LineKind.CONTEXT:
                    change += 1
                elif line.old is not None:
                    removed.append(_Changed.of(path, line.old, line.text, change))
                elif line.new is not None:
                    added.append(_Changed.of(path, line.new, line.text, change))
    return removed, added


def _around(removed: Sequence[_Changed], added: Sequence[_Changed], old: int, new: int, taken: set[int], free: int) -> tuple[range, range]:
    """The lines around those two that moved with them, themselves included. None when they were only indented in place."""
    first_old, first_new = removed[old], added[new]
    delta = first_new.indent - first_old.indent

    def moved(by: int) -> bool:
        if not (0 <= old + by < len(removed) and free <= new + by < len(added)) or old + by in taken:
            return False
        was, now = removed[old + by], added[new + by]
        if (was.path, was.number, was.change, now.path, now.number, now.change) != (first_old.path, first_old.number + by, first_old.change, first_new.path, first_new.number + by, first_new.change):
            return False
        if was.code != now.code or (was.code and now.indent - was.indent != delta):
            return False
        return was.text == now.text or was.change != now.change

    before = after = 0
    while moved(-before - 1):
        before += 1
    while moved(after):
        after += 1
    return (range(old - before, old + after), range(new - before, new + after)) if after else (range(0), range(0))
