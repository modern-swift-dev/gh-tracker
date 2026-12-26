"""Decides what a pull request's review shows, from what the git module read. Neither runs git nor makes HTML."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from enum import Enum
from itertools import accumulate, groupby
from posixpath import commonpath

from .git.contents import Match
from .git.diffs import ChangeKind, FileChange, Hunk, Line, LineKind
from .git.history import Commit
from .model import Place, Side, Span
from .moved import Moves
from .triage import Size
from .whitespace import WhitespaceView


@dataclass(frozen=True)
class Shown:
    """Which diff it is: the two commits it is between, and the whitespace changes it hides."""

    base: str  # Where the pull request starts from its base branch.
    old: str
    new: str
    whitespace: WhitespaceView = WhitespaceView()
    old_base: str | None = None  # Where the pull request started when it was at `old`, to show what it changed since.

    @property
    def is_whole(self) -> bool:
        """Whether it starts where the pull request does."""
        return self.old == self.base and self.old_base is None


@dataclass(frozen=True)
class Arrangement:
    """How a diff is laid out, whichever it is."""

    split: bool = False  # Old and new versions side by side.
    tree: bool = False  # Files in a tree of folders, not in a list.


@dataclass(frozen=True)
class CommitStrip:
    """The pull request's commits, and those the diff is narrowed to."""

    listed: tuple[Commit, ...]
    hidden: int  # Merges of the base branch.
    picked: tuple[Commit, ...] = ()  # In a row; none for the whole diff.
    is_reviewed: bool = False  # Whether you did once.
    is_since_review: bool = False  # Whether the diff is what changed since.

    @classmethod
    def of(cls, commits: Sequence[Commit]) -> CommitStrip:
        own = {commit.oid for commit in commits}
        listed = tuple(commit for commit in commits if all(parent in own for parent in commit.parents[1:]))
        return cls(listed, len(commits) - len(listed))

    def pick(self, first: str, last: str) -> CommitStrip:
        """Narrowed to the commits between two of them, in either order; to none when it lacks one."""
        places = sorted(index for index, commit in enumerate(self.listed) if commit.oid in (first, last))
        return replace(self, picked=self.listed[places[0] : places[-1] + 1] if len(places) == len({first, last}) else ())


def changes_differ(then: FileChange | None, now: FileChange | None, hunks_then: Sequence[Hunk], hunks_now: Sequence[Hunk]) -> bool:
    """Whether what a pull request does to a file isn't what it once did, wherever in the file that is: its base branch
    can have changed the rest."""
    if then is None or now is None:
        return then is not now
    if then.is_binary or now.is_binary or then.is_submodule or now.is_submodule:
        return then.new_oid != now.new_oid
    return (then.kind, then.new_mode, _changed_lines(hunks_then)) != (now.kind, now.new_mode, _changed_lines(hunks_now))


def _changed_lines(hunks: Sequence[Hunk]) -> list[tuple[LineKind, str, bool]]:
    return [(line.kind, line.text, line.ends_file) for hunk in hunks for line in hunk.lines if line.kind is not LineKind.CONTEXT]


@dataclass(frozen=True)
class SubmoduleUpdate:
    """What a submodule's new version brings in."""

    repo: str
    commits: tuple[Commit, ...]
    dropped: int  # Commits its old version had that the new one doesn't.
    files: tuple[FileChange, ...]
    hunks: Mapping[str, Sequence[Hunk]]  # Without the files after which there was too much to show.


class Noise(Enum):
    """Why a file starts folded: nobody wrote it by hand, or it only moved."""

    LOCKFILE = "Lockfile"
    SNAPSHOT = "Snapshot"
    MINIFIED = "Minified"
    BUILD_OUTPUT = "Build output"
    GENERATED = "Generated"
    RENAMED = "Only renamed"


_LOCKFILES = frozenset(
    ".terraform.lock.hcl bun.lock bun.lockb cargo.lock cartfile.resolved composer.lock conan.lock deno.lock flake.lock gemfile.lock go.sum gradle.lockfile mix.lock"
    " module.bazel.lock npm-shrinkwrap.json package-lock.json package.resolved packages.lock.json paket.lock pdm.lock pipfile.lock pixi.lock pnpm-lock.yaml podfile.lock"
    " poetry.lock pubspec.lock uv.lock yarn.lock".split()
)
_SNAPSHOTS = re.compile(r"(^|/)(__snapshots__|[^/]*-snapshots)/|\.(snap|ambr)$", re.IGNORECASE)  # Jest, swift-snapshot-testing, Playwright, syrupy.
_MINIFIED = re.compile(r"[.-]min\.(js|mjs|cjs|css)$|\.(js|mjs|cjs|css)\.map$", re.IGNORECASE)
_BUILD_OUTPUT = re.compile(r"(^|/)(dist|node_modules|\.next|DerivedData)/")
# What is shown as an image, and the only types a file's contents are sent as.
_IMAGE_TYPES = {
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif", "webp": "image/webp", "avif": "image/avif", "bmp": "image/bmp",
    "ico": "image/x-icon", "svg": "image/svg+xml",
}


def image_type(path: str) -> str | None:
    """None for a file that isn't an image."""
    return _IMAGE_TYPES.get(path.rpartition("/")[2].rpartition(".")[2].lower())


def is_image(file: FileChange) -> bool:
    return image_type(file.path) is not None and not file.is_symlink and not file.is_submodule


@dataclass(frozen=True)
class ReviewedFile:
    change: FileChange
    noise: Noise | None  # None when it starts unfolded.
    beside_source: bool = False  # A test, listed right after the source file it's named after, in another folder.


def noise_of(file: FileChange, is_generated: bool | None) -> Noise | None:
    """`is_generated` is what the base branch's .gitattributes say, if they do: they have the last word."""
    path = file.path
    if file.kind is ChangeKind.RENAMED and file.old_oid == file.new_oid and file.old_mode == file.new_mode:
        return Noise.RENAMED
    if image_type(path) or file.is_submodule or is_generated is False:
        return None
    if is_generated:
        return Noise.GENERATED
    if path.rpartition("/")[2].lower() in _LOCKFILES:
        return Noise.LOCKFILE
    if _SNAPSHOTS.search(path):
        return Noise.SNAPSHOT
    if _MINIFIED.search(path):
        return Noise.MINIFIED
    return Noise.BUILD_OUTPUT if _BUILD_OUTPUT.search(path) else None


# foo.test.ts, foo_test.go, foo-spec.js, FooTests.swift, FooTest.java, test_foo.py. A capital or a separator is
# required, so that `latest.ts` isn't the test of `la.ts`.
_TEST_SUFFIX = re.compile(r"(?:[._-](?:tests?|spec|specs)|(?<=[a-z0-9])(?:Tests?|Specs?))$")
_TEST_PREFIX = re.compile(r"^test[_-]")


def _tested_name(path: str) -> str | None:
    """The name, without extension, of the source file a test is named after; None when it isn't a test."""
    stem = path.rpartition("/")[2].rpartition(".")[0]
    name = _TEST_SUFFIX.sub("", _TEST_PREFIX.sub("", stem))
    return name.lower() if name and name != stem else None


def _folder(path: str) -> str:
    return path.rpartition("/")[0]


def in_reading_order(files: Sequence[ReviewedFile]) -> list[ReviewedFile]:
    """By folder, then by name, with each test right after the source file it's named after."""
    sources: dict[str, list[str]] = {}
    for file in files:
        path = file.change.path
        if _tested_name(path) is None:
            sources.setdefault(path.rpartition("/")[2].rpartition(".")[0].lower(), []).append(path)

    def order(file: ReviewedFile) -> tuple[str, str, bool, str]:
        path = file.change.path
        source = _source_of(path, sources)
        return _folder(source or path), (source or path), source is not None, path

    return [
        replace(file, beside_source=(source := _source_of(file.change.path, sources)) is not None and _folder(source) != _folder(file.change.path))
        for file in sorted(files, key=order)
    ]


@dataclass(frozen=True)
class Folder:
    name: str  # From the folder it is in: `src/main/java` when nothing else is in `src` and `main`.
    folders: tuple[Folder, ...]
    files: tuple[ReviewedFile, ...]

    @classmethod
    def tree(cls, files: Sequence[ReviewedFile]) -> Folder:
        """The top folder, whose name is empty."""
        return cls._of("", [(file.change.path, file) for file in files], depth=0)

    @classmethod
    def _of(cls, name: str, files: Sequence[tuple[str, ReviewedFile]], depth: int) -> Folder:
        """The files come with their paths from this folder."""
        below: dict[str, list[tuple[str, ReviewedFile]]] = {}
        for path, file in files:
            if folder := _folder(path):
                below.setdefault(folder.split("/")[0] if depth < _DEEPEST else folder, []).append((path, file))
        folders = []
        for its_files in below.values():
            shared = commonpath([_folder(path) for path, _ in its_files])
            folders.append(cls._of(shared, [(path[len(shared) + 1 :], file) for path, file in its_files], depth + 1))
        here = [file for path, file in files if not _folder(path)]
        return cls(name, tuple(sorted(folders, key=lambda folder: folder.name.lower())), tuple(sorted(here, key=lambda file: file.change.path.lower())))

    def in_order(self) -> list[ReviewedFile]:
        return [file for folder in self.folders for file in folder.in_order()] + list(self.files)


_DEEPEST = 50  # A pull request can have thousands of folders in each other: below, they aren't split.


def _source_of(path: str, sources: Mapping[str, Sequence[str]]) -> str | None:
    """The changed source file a test is named after: with the same extension, and the closest by folder."""
    extension = path.rpartition(".")[2]
    candidates = [source for source in sources.get(_tested_name(path) or "", ()) if source.rpartition(".")[2][:2] == extension[:2]]  # .tsx for .ts.
    parts = set(_folder(path).split("/"))
    return max(candidates, key=lambda source: len(parts & set(_folder(source).split("/"))), default=None)


class Layout(Enum):
    SINGLE = "single"  # Every file's diff on one page.
    FILES = "files"  # One file's diff at a time.

    @classmethod
    def of(cls, files: Sequence[ReviewedFile]) -> Layout:
        """By how many lines the diff changes, without the folded files, never by how many commits it has."""
        return cls.FILES if Size.of_lines(sum(file.change.lines for file in files if file.noise is None)) is Size.HUGE else cls.SINGLE


@dataclass(frozen=True)
class Gap:
    """Unchanged lines left out of a diff, hidden whitespace changes included."""

    old_start: int
    old_end: int | None  # Past its last line in the old version; None for the end of the file.
    new_start: int
    count: int  # Of the new version's lines: the old one can have more or fewer blank ones.


def with_gaps(hunks: Sequence[Hunk], line_count: int) -> list[Hunk | Gap]:
    """The hunks of a file, and what is left out before, between and after them. `line_count` is its new version's."""
    result: list[Hunk | Gap] = []
    old = new = 1  # The next line of each version.
    for hunk in hunks:
        if hunk.new_start > new:
            result.append(Gap(old, hunk.old_start, new, hunk.new_start - new))
        result.append(hunk)
        old, new = hunk.old_start + hunk.old_count, hunk.new_start + hunk.new_count
    if hunks and line_count >= new:
        result.append(Gap(old, None, new, line_count - new + 1))
    return result


@dataclass(frozen=True)
class FileDiff:
    """A file, and what is shown of its diff."""

    change: FileChange
    parts: Sequence[Hunk | Gap]
    sizes: Mapping[str, int]  # Of its contents, by hash.
    is_in_lfs: bool
    moves: Moves  # Its lines that only moved.


def left_out(parts: Sequence[Hunk | Gap], old_lines: Sequence[str], new_lines: Sequence[str], start: int, count: int) -> list[Line] | None:
    """The lines of a gap from line `start` of the new version on, `count` at most. None outside of any gap. Only blank
    ones can be in a single version: those added have no old number, and those removed aren't there."""
    gap = next((part for part in parts if isinstance(part, Gap) and part.new_start <= start < part.new_start + part.count), None)
    if gap is None:
        return None
    result = []
    old, old_end = gap.old_start, gap.old_end or len(old_lines) + 1
    for new in range(gap.new_start, min(start + count, gap.new_start + gap.count)):
        text = new_lines[new - 1]
        if not _is_blank(text):
            while old < old_end and _is_blank(old_lines[old - 1]):
                old += 1
        elif old == old_end or not _is_blank(old_lines[old - 1]):
            result.append(Line(LineKind.CONTEXT, None, new, text))
            continue
        result.append(Line(LineKind.CONTEXT, old, new, text))
        old += 1
    return result[start - gap.new_start :]


def _is_blank(text: str) -> bool:
    return not text.strip(" \t\n\v\f\r")  # As Git takes it: Python knows other spaces.


Ranges = tuple[tuple[int, int], ...]  # Of characters: from, up to but not including.
_WORD = re.compile(r"\w+|\s+|[^\w\s]")
_MOST_WORDS = 400  # Comparing longer lines takes too long, and tells little.


def changed_words(old: str, new: str) -> tuple[Ranges, Ranges]:
    """What differs between two versions of a line, in each. Nothing when they have too little in common to be two
    versions of the same line."""
    old_words, new_words = _WORD.findall(old), _WORD.findall(new)
    if max(len(old_words), len(new_words)) > _MOST_WORDS:
        return (), ()
    matcher = SequenceMatcher(None, old_words, new_words, autojunk=False)
    blocks = matcher.get_matching_blocks()
    common = sum(len(word.strip()) for block in blocks for word in old_words[block.a : block.a + block.size])
    if common * 3 < max(len(old.strip()), len(new.strip())):
        return (), ()
    changed = [code for code in matcher.get_opcodes() if code[0] != "equal"]
    return _ranges(old_words, [(start, end) for _, start, end, _, _ in changed]), _ranges(new_words, [(start, end) for _, _, _, start, end in changed])


def _ranges(words: Sequence[str], spans: Sequence[tuple[int, int]]) -> Ranges:
    """Of words to ranges of characters. Ones only a space apart become one."""
    offsets = [0, *accumulate(map(len, words))]
    result: list[tuple[int, int]] = []
    for first, last in spans:
        start, end = offsets[first], offsets[last]
        if start == end:
            continue
        if result and not "".join(words)[result[-1][1] : start].strip():
            result[-1] = result[-1][0], end
        else:
            result.append((start, end))
    return tuple(result)


def commented_lines(hunks: Sequence[Hunk], span: Span) -> tuple[Span, tuple[str, ...]] | None:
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


def moved_line(hunks: Sequence[Hunk], number: int) -> int | None:
    """Where a line of the old version of a file is in the new one; None when it changed or is gone."""
    moved = number
    for hunk in hunks:
        if number < hunk.old_start:
            break
        if number < hunk.old_start + hunk.old_count:
            return next(line.new for line in hunk.lines if line.old == number)
        moved = number - (hunk.old_start + hunk.old_count) + hunk.new_start + hunk.new_count
    return moved


@dataclass(frozen=True)
class Became:
    """What lines of a file became in a later version."""

    parts: tuple[tuple[Line, ...], ...]  # What changed there, and a little code around. None when they are the same.
    left_out: int  # Changed lines, when there are too many.


_AROUND = 3  # Lines shown before and after, removed ones included.
_MOST_BECAME = 40  # Lines removed, and as many added.


def became(hunks: Sequence[Hunk], start: int, end: int) -> Became:
    """What happened to lines `start` to `end` of the old version, or right beside them."""
    parts, shown, left_out = [], Counter[LineKind](), 0
    for hunk in hunks:
        old = hunk.old_start - 1  # The last line of the old version so far.
        near = []  # Whether each line is part of a change to those lines.
        for is_context, group in groupby(hunk.lines, key=lambda line: line.kind is LineKind.CONTEXT):
            block = list(group)
            first, old = old + 1, old + sum(line.old is not None for line in block)
            near += [not is_context and first <= end + 1 and old >= start - 1] * len(block)
        if True not in near:
            continue
        kept = []
        last = len(near) - 1 - near[::-1].index(True)
        for index in range(max(near.index(True) - _AROUND, 0), min(last + _AROUND + 1, len(near))):
            line = hunk.lines[index]
            if line.kind is LineKind.CONTEXT:
                kept.append(line)
            elif not near[index]:
                continue  # Another change.
            elif shown[line.kind] == _MOST_BECAME or (line.old is not None and not start - _AROUND <= line.old <= end + _AROUND):
                left_out += 1
            else:
                shown[line.kind] += 1
                kept.append(line)
        parts.append(tuple(kept))
    return Became(tuple(parts), left_out)


def _number(line: Line, side: Side) -> int | None:
    return line.old if side is Side.OLD else line.new


@dataclass(frozen=True)
class Found:
    """A line that contains the text searched for."""

    path: str  # The file's, as the diff names it.
    side: Side
    line: int
    text: str
    is_changed: bool


def found_lines(files: Sequence[FileChange], in_new: Sequence[Match], in_old: Sequence[Match], hunks: Mapping[str, Sequence[Hunk]]) -> list[Found]:
    """Matches in the new version of the files, and in the lines removed from the old one: the others are in both.
    In the order of `files`."""
    lines = {path: [line for hunk in its_hunks for line in hunk.lines if line.kind is not LineKind.CONTEXT] for path, its_hunks in hunks.items()}
    added = {(path, line.new) for path, changed in lines.items() for line in changed if line.new}
    removed = {(path, line.old) for path, changed in lines.items() for line in changed if line.old}
    new_names = {file.old_path: file.path for file in files}
    found = [Found(match.path, Side.NEW, match.line, match.text, (match.path, match.line) in added) for match in in_new]
    for match in in_old:
        path = new_names[match.path]
        if (path, match.line) in removed:
            found.append(Found(path, Side.OLD, match.line, match.text, True))
    order = {file.path: index for index, file in enumerate(files)}
    return sorted(found, key=lambda match: (order[match.path], match.line, match.side is Side.NEW))
