"""Reads and searches the files of a commit."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from functools import lru_cache

from .command import MAX_PATHS, Clone, GitError, call, decoded, git


def blob(clone: Clone, oid: str) -> bytes:
    """A file's contents."""
    return git(clone, "cat-file", "blob", oid)


def blob_sizes(clone: Clone, oids: Collection[str]) -> dict[str, int]:
    """In bytes."""
    output = git(clone, "cat-file", "--batch-check=%(objectname) %(objectsize)", stdin="".join(f"{oid}\n" for oid in oids).encode()) if oids else b""
    return {oid: int(size) for oid, size in (line.split() for line in output.decode().splitlines()) if size.isdigit()}


@lru_cache(maxsize=64)
def file_lines(clone: Clone, oid: str) -> tuple[str, ...]:
    """A file's contents, as lines."""
    lines = blob(clone, oid).split(b"\n")
    if not lines[-1]:
        lines.pop()
    return tuple(decoded(line) for line in lines)


def has_capitals(text: str) -> bool:
    """Whether they matter in a search for it."""
    return text != text.lower()


@dataclass(frozen=True)
class Match:
    path: str
    line: int
    text: str


def search(clone: Clone, commit: str, paths: Sequence[str], text: str) -> list[Match]:
    """The lines of those files that contain the text, as it is: it's no pattern. Capitals only matter when it has some,
    also those with accents, which Git only knows of in a UTF-8 locale: in Latin-1 files, they have to be the same. For a
    text without accents, it only takes A to Z for the capitals."""
    found = _grep(clone, commit, paths, text, text.encode("utf-8", "surrogateescape"), "en_US.UTF-8")
    try:
        in_latin = b"" if text.isascii() else text.encode("latin-1")
    except UnicodeEncodeError:
        in_latin = b""
    if in_latin:  # In a UTF-8 file, the same bytes can be part of other letters.
        known = set(found)
        found += [match for match in _grep(clone, commit, paths, text, in_latin, "C") if match not in known and text in (match.text if has_capitals(text) else match.text.lower())]
    return found


def _grep(clone: Clone, commit: str, paths: Sequence[str], text: str, encoded: bytes, locale: str) -> list[Match]:
    matches = []
    for start in range(0, len(paths), MAX_PATHS):
        batch = [path.encode("utf-8", "surrogateescape") for path in paths[start : start + MAX_PATHS]]
        case = () if has_capitals(text) else ("-i",)
        result = call(clone, "--literal-pathspecs", "grep", "--no-color", "--no-column", "--no-textconv", "-I", "-n", "-z", "-F", *case, "-e", encoded, commit, "--", *batch, locale=locale)
        if result.returncode > 1:  # 1 is for no match.
            raise GitError(result.stderr.decode(errors="replace").strip())
        rest = result.stdout
        while rest:  # Not line by line: a file's name can have several.
            name, number, rest = rest.split(b"\0", 2)
            content, _, rest = rest.partition(b"\n")
            matches.append(Match(name.decode("utf-8", "surrogateescape").removeprefix(f"{commit}:"), int(number), decoded(content)))
    return matches


def settings_in(clone: Clone, commit: str, file: str) -> list[tuple[str, str]]:
    """What a commit's file in the format of Git's settings has; nothing when it isn't there or can't be read."""
    listed = call(clone, "config", "--blob", f"{commit}:{file}", "--null", "--list").stdout.decode(errors="replace").split("\0")
    return [(name, value) for name, separator, value in (entry.partition("\n") for entry in listed) if separator]
