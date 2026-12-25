"""Decides what a pull request's review shows, from what the git module read. Neither runs git nor makes HTML."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from .git import Hunk


@dataclass(frozen=True)
class Shown:
    """The two commits a diff is between."""

    base: str  # Where the pull request starts from its base branch.
    old: str
    new: str


@dataclass(frozen=True)
class Gap:
    """Unchanged lines left out of a diff."""

    old_start: int
    new_start: int
    count: int


def with_gaps(hunks: Sequence[Hunk], line_count: int) -> list[Hunk | Gap]:
    """The hunks of a file, and what is left out before, between and after them. `line_count` is its new version's."""
    result: list[Hunk | Gap] = []
    old = new = 1  # The next line of each version.
    for hunk in hunks:
        if hunk.new_start > new:
            result.append(Gap(old, new, hunk.new_start - new))
        result.append(hunk)
        old, new = hunk.old_start + hunk.old_count, hunk.new_start + hunk.new_count
    if hunks and line_count >= new:
        result.append(Gap(old, new, line_count - new + 1))
    return result
