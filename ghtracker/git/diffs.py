"""Compares two commits."""

from __future__ import annotations

import re
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from enum import Enum, Flag, auto
from functools import lru_cache

from .command import ALL_SUBMODULES, MAX_PATHS, NO_OBJECT, SUBMODULE, Clone, decoded, git

_SYMLINK = "120000"


class ChangeKind(Enum):
    ADDED = "A"
    DELETED = "D"
    MODIFIED = "M"
    RENAMED = "R"
    TYPE_CHANGED = "T"  # A file that became a symbolic link or a submodule, or the other way around.


@dataclass(frozen=True)
class FileChange:
    """A file that differs between two commits. Paths keep bytes that aren't UTF-8 as surrogates: see shown_path."""

    kind: ChangeKind
    path: str  # The old one when it's deleted.
    old_path: str
    old_mode: str
    new_mode: str
    old_oid: str | None  # Of its contents; None when it's added.
    new_oid: str | None  # None when it's deleted.
    added: int  # Lines; 0 for a binary file.
    deleted: int
    is_binary: bool
    hides_whitespace: bool = False  # Whether it has whitespace changes that aren't counted, nor shown.

    @property
    def is_submodule(self) -> bool:
        return SUBMODULE in (self.old_mode, self.new_mode)

    @property
    def is_symlink(self) -> bool:
        return _SYMLINK in (self.old_mode, self.new_mode)

    @property
    def has_lines(self) -> bool:
        return not self.is_binary and not self.is_submodule

    @property
    def lines(self) -> int:
        return self.added + self.deleted


class Whitespace(Flag):
    """Kinds of whitespace changes."""

    SPACING = auto()  # Within a line, its start and its end included.
    BLANK_LINES = auto()  # Lines with nothing else, added or removed.

    @property
    def key(self) -> str:
        """What the page and its requests call it."""
        return (self.name or "").lower()


# To Git, --ignore-blank-lines alone is only about empty lines. The + keeps this from matching where a line ends.
_HIDING = {Whitespace.SPACING: "-w", Whitespace.BLANK_LINES: "-I^[[:space:]]+$"}


class LineKind(Enum):
    CONTEXT = " "
    ADDED = "+"
    DELETED = "-"


@dataclass(frozen=True)
class Line:
    kind: LineKind
    old: int | None  # Its number in the old version; None when added.
    new: int | None
    text: str
    ends_file: bool = False  # Without a newline at the end.


@dataclass(frozen=True)
class Hunk:
    """Changed lines, and the unchanged ones just around them."""

    old_start: int  # The first line it covers in the old version: past where the lines would go when it covers none.
    old_count: int
    new_start: int
    new_count: int
    lines: tuple[Line, ...]


@lru_cache(maxsize=256)  # Commits never change.
def changes(clone: Clone, old: str, new: str, attributes: str, among: frozenset[str] | None = None) -> tuple[FileChange, ...]:
    """The files that differ between two commits, by path. `attributes` is the commit whose .gitattributes apply, and
    `among` the only files to compare, if given."""
    if among is not None and not among:
        return ()
    paths = [path.encode("utf-8", "surrogateescape") for path in sorted(among or ())]
    if len(paths) > MAX_PATHS:  # Too many for a command line.
        return tuple(file for file in changes(clone, old, new, attributes) if among and (file.path in among or file.old_path in among))
    output = git(clone, "--literal-pathspecs", f"--attr-source={attributes}", "diff-tree", "-r", "-M", ALL_SUBMODULES, "--no-ext-diff", "--no-textconv", "--no-abbrev", "-z", "--raw", "--numstat", old, new, "--", *paths)
    fields = [field.decode("utf-8", "surrogateescape") for field in output.split(b"\0")]
    position = 0

    def take() -> str:
        nonlocal position
        position += 1
        return fields[position - 1]

    raw: list[tuple[list[str], str, str]] = []
    while fields[position].startswith(":"):
        entry = take()[1:].split()
        old_path = take()
        raw.append((entry, old_path, take() if entry[4][0] == "R" else old_path))
    counts: dict[str, tuple[str, str]] = {}
    while fields[position]:
        added, deleted, path = take().split("\t", 2)
        if not path:  # Renamed: both paths follow.
            take()
            path = take()
        counts[path] = added, deleted
    result = []
    for (old_mode, new_mode, old_oid, new_oid, status), old_path, path in raw:
        added, deleted = counts.get(path, ("0", "0"))
        is_binary = added == "-"
        result.append(
            FileChange(
                kind=ChangeKind(status[0]),
                path=path,
                old_path=old_path,
                old_mode=old_mode,
                new_mode=new_mode,
                old_oid=None if old_oid == NO_OBJECT else old_oid,
                new_oid=None if new_oid == NO_OBJECT else new_oid,
                added=0 if is_binary else int(added),
                deleted=0 if is_binary else int(deleted),
                is_binary=is_binary,
            )
        )
    return tuple(result)


@lru_cache(maxsize=64)
def without_whitespace(clone: Clone, old: str, new: str, hidden_in: tuple[tuple[Whitespace, tuple[FileChange, ...]], ...]) -> dict[str, FileChange]:
    """Those files, by path, with their lines counted without the whitespace changes to hide in each. All have lines."""
    with ThreadPoolExecutor() as pool:  # Large ones take seconds.
        whole = pool.submit(_patches, clone, old, new, [file for _, files in hidden_in for file in files], Whitespace(0))
        shown = [(files, pool.submit(_patches, clone, old, new, files, hidden)) for hidden, files in hidden_in]
    result = {}
    for files, patches in shown:
        for file in files:
            patch = patches.result().get(_versions(file), b"")  # Git leaves out files where nothing else changed.
            if patch != whole.result().get(_versions(file), b""):  # As many lines can be others, when the same code is there twice.
                changed = patch[patch.find(b"\n@@") :]
                file = replace(file, added=changed.count(b"\n+"), deleted=changed.count(b"\n-"), hides_whitespace=True)
            result[file.path] = file
    return result


def _patches(clone: Clone, old: str, new: str, files: Sequence[FileChange], hidden: Whitespace) -> dict[tuple[str, str], bytes]:
    """Each file's part of the patch, by the hashes of its old and new contents. Only headers start like these lines."""
    parts = re.split(rb"^index ([0-9a-f]+)\.\.([0-9a-f]+)", _patch(clone, old, new, files, hidden).removesuffix(b"\n"), flags=re.MULTILINE)
    return {(before.decode(), after.decode()): part.partition(b"\ndiff --git ")[0] for before, after, part in zip(parts[1::3], parts[2::3], parts[3::3], strict=True)}


def _versions(file: FileChange) -> tuple[str, str]:
    return file.old_oid or NO_OBJECT, file.new_oid or NO_OBJECT


@lru_cache(maxsize=256)
def generated(clone: Clone, paths: tuple[str, ...], attributes: str) -> dict[str, bool]:
    """Which of the files that commit's .gitattributes mark as generated, or say aren't."""
    output = git(clone, f"--attr-source={attributes}", "check-attr", "-z", "--stdin", "linguist-generated", stdin=b"".join(path.encode("utf-8", "surrogateescape") + b"\0" for path in paths))
    fields = output.decode("utf-8", "surrogateescape").split("\0")
    values = zip(fields[0::3], fields[2::3], strict=False)  # Each path, the attribute's name and its value.
    return {path: value in ("set", "true") for path, value in values if value != "unspecified"}


def _patch(clone: Clone, old: str, new: str, files: Sequence[FileChange], hidden: Whitespace) -> bytes:
    """What changed in those files."""
    options = [option for kind, option in _HIDING.items() if kind in hidden]
    output = b""
    for start in range(0, len(files), MAX_PATHS // 2):  # More would be too many for a command line.
        paths = dict.fromkeys(path.encode("utf-8", "surrogateescape") for file in files[start : start + MAX_PATHS // 2] for path in (file.old_path, file.path))
        # --text: `changes` already said which files are binary.
        output += git(clone, "--literal-pathspecs", "diff-tree", "-r", "-M", "-p", "-U3", "--text", "--full-index", "--no-ext-diff", "--no-textconv", *options, old, new, "--", *paths)
    return output


def hunks(clone: Clone, old: str, new: str, files: Sequence[FileChange], hidden: Whitespace = Whitespace(0)) -> dict[str, tuple[Hunk, ...]]:
    """The changed lines of each of those files between two commits, and 3 unchanged ones around them, by path."""
    by_contents = _parse_patch(_patch(clone, old, new, files, hidden))
    result = {file.path: by_contents.get(_versions(file), ()) for file in files}
    for file in files:
        if file.kind is ChangeKind.TYPE_CHANGED and file.old_oid and file.new_oid:  # Git removes one file and adds another.
            result[file.path] = _joined((*by_contents.get((file.old_oid, NO_OBJECT), ()), *by_contents.get((NO_OBJECT, file.new_oid), ())))
    return result


def _joined(whole: Sequence[Hunk]) -> tuple[Hunk, ...]:
    """The removal of a whole file and the addition of another, as one change."""
    lines = tuple(line for hunk in whole for line in hunk.lines)
    return (Hunk(1, sum(hunk.old_count for hunk in whole), 1, sum(hunk.new_count for hunk in whole), lines),) if lines else ()


_HUNK = re.compile(rb"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _parse_patch(patch: bytes) -> dict[tuple[str, str], tuple[Hunk, ...]]:
    """Each file's hunks, by the hashes of its old and new contents: unlike its name, they can't be misread."""
    result: dict[tuple[str, str], list[Hunk]] = {}
    found: list[Hunk] = []  # Of the file being read.
    lines: list[Line] = []
    old_line = new_line = 0
    left_old = left_new = 0  # Lines of the hunk still to come: a changed line can look like a header.
    start = 0, 0, 0, 0
    for raw in patch.split(b"\n"):
        if left_old or left_new:
            if raw.startswith(b"\\"):  # "\ No newline at end of file", between the old and new last lines.
                lines[-1] = replace(lines[-1], ends_file=True)
                continue
            kind = LineKind(raw[:1].decode())
            in_old, in_new = kind is not LineKind.ADDED, kind is not LineKind.DELETED
            lines.append(Line(kind, old_line if in_old else None, new_line if in_new else None, decoded(raw[1:])))
            old_line, new_line = old_line + in_old, new_line + in_new
            left_old, left_new = left_old - in_old, left_new - in_new
            if not (left_old or left_new):
                found.append(Hunk(*start, tuple(lines)))
        elif raw.startswith(b"\\") and found:
            lines[-1] = replace(lines[-1], ends_file=True)
            found[-1] = Hunk(*start, tuple(lines))
        elif raw.startswith(b"index "):
            old_oid, new_oid = raw.split()[1].decode().split("..")
            found = result.setdefault((old_oid, new_oid), [])
            found.clear()
        elif header := _HUNK.match(raw):
            old_start, new_start = int(header[1]), int(header[3])
            left_old, left_new = (int(header[group]) if header[group] is not None else 1 for group in (2, 4))
            # Git gives the line before when a side has no line.
            old_line, new_line = old_start + (left_old == 0), new_start + (left_new == 0)
            lines, start = [], (old_line, left_old, new_line, left_new)
    return {contents: tuple(found) for contents, found in result.items()}
