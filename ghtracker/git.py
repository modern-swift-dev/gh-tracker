"""Everything about clones: finding one, fetching pull requests into it, and reading its commits, diffs and files.

Nothing else runs git to read code. Pull requests are untrusted, and the clone may be yours: git never prompts, never
runs a program the repository configures, and only ever writes objects and refs under refs/gh-tracker/."""

from __future__ import annotations

import os
import re
import subprocess
import threading
from collections.abc import Sequence
from dataclasses import dataclass, replace
from enum import Enum
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote

_REFS = "refs/gh-tracker"
_FETCH_TIMEOUT = 600
_READ_TIMEOUT = 60
_MAX_PATHS = 200

# Command-line settings win over the repository's. Hooks can come from its config too, whatever core.hooksPath says.
_SETTINGS = (
    "core.hooksPath=/dev/null",
    "hook.reference-transaction.enabled=false",
    "hook.pre-auto-gc.enabled=false",
    "core.fsmonitor=false",
    "core.askPass=",
    "credential.helper=",  # Forgets the others.
    "credential.helper=!gh auth git-credential",
    "gc.auto=0",
    "maintenance.auto=false",
    "http.lowSpeedLimit=1000",  # Gives up on a connection that stalls.
    "http.lowSpeedTime=60",
    "diff.suppressBlankEmpty=false",
    "core.quotePath=false",
)
# Variables that would point git elsewhere than the clone it is given, or run a program.
_DROPPED = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_NAMESPACE", "GIT_EXTERNAL_DIFF", "GIT_SSH", "GIT_SSH_COMMAND")


class GitError(Exception):
    pass


@dataclass(frozen=True)
class Clone:
    repo: str  # `owner/name`
    path: Path


@dataclass(frozen=True)
class PullRef:
    """What to fetch of a pull request."""

    number: int
    head_oid: str  # Its head, as last read from GitHub.
    base_branch: str
    base_oid: str | None  # Once merged or closed, the base branch's commit from before: the branch moved on, or is gone.

    @property
    def _head_ref(self) -> str:
        return f"{_REFS}/{self.number}/head"

    @property
    def _base_ref(self) -> str:
        """Named after what it was fetched from: a pull request can change base branch."""
        return f"{_REFS}/{self.number}/base/{quote(self.base_oid or self.base_branch, safe='')}"

    @property
    def refspecs(self) -> tuple[str, str]:
        return f"+refs/pull/{self.number}/head:{self._head_ref}", f"+{self.base_oid or f'refs/heads/{self.base_branch}'}:{self._base_ref}"


@dataclass(frozen=True)
class Tips:
    """A fetched pull request's head, and its base branch's."""

    head: str
    base: str


class ChangeKind(Enum):
    ADDED = "A"
    DELETED = "D"
    MODIFIED = "M"
    RENAMED = "R"
    TYPE_CHANGED = "T"  # A file that became a symbolic link or a submodule, or the other way around.


_NO_OBJECT = "0" * 40
_SUBMODULE = "160000"
_SYMLINK = "120000"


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

    @property
    def is_submodule(self) -> bool:
        return _SUBMODULE in (self.old_mode, self.new_mode)

    @property
    def is_symlink(self) -> bool:
        return _SYMLINK in (self.old_mode, self.new_mode)

    @property
    def lines(self) -> int:
        return self.added + self.deleted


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


def shown_path(path: str) -> str:
    return path.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


class Clones:
    """Finds the clones of repositories and fetches pull requests into them."""

    def __init__(self, workdir_template: str) -> None:
        self._workdir_template = workdir_template
        self._lock = threading.Lock()  # Guards the locks.
        self._locks: dict[str, threading.Lock] = {}  # One fetch at a time per repository.

    def find(self, repo: str) -> Clone:
        """Raises GitError when there is none to use."""
        clone = Clone(repo, resolve_workdir(self._workdir_template, repo))
        if not (clone.path / ".git").exists():
            raise GitError(f"{clone.path} is not a Git clone.")
        if _git(clone, "rev-parse", "--is-shallow-repository").strip() == b"true":
            raise GitError(f"Your clone at {clone.path} is shallow: it lacks the history a diff needs. Complete it with `git fetch --unshallow`.")
        return clone

    def pull(self, clone: Clone, pull: PullRef) -> Tips:
        """The pull request's commits, fetched unless they already were. Raises GitError."""
        with self._fetching(clone.repo):
            tips = self.fetched(clone, pull)
            if tips is None:
                _fetch(clone, pull.refspecs)
                tips = self.fetched(clone, pull)
        if tips is None:
            raise GitError(f"GitHub did not send #{pull.number}.")
        return tips

    def fetched(self, clone: Clone, pull: PullRef) -> Tips | None:
        """The pull request's commits if they are in the clone, at the head GitHub last gave or a later one."""
        listed = _git(clone, "for-each-ref", "--format=%(refname) %(objectname)", f"{_REFS}/{pull.number}/").decode().splitlines()
        refs = dict(line.split(" ", 1) for line in listed)
        head, base = refs.get(pull._head_ref), refs.get(pull._base_ref)
        if head is None or base is None:
            return None
        return Tips(head, base) if head == pull.head_oid or is_ancestor(clone, pull.head_oid, head) else None

    def _fetching(self, repo: str) -> threading.Lock:
        with self._lock:
            return self._locks.setdefault(repo.lower(), threading.Lock())


def resolve_workdir(template: str, repo: str) -> Path:
    """The clone of `repo` named by GHT_WORKDIR, or a sibling clone whose origin is `repo`. Raises GitError."""
    owner, name = repo.split("/", 1)
    try:
        path = Path(template.format(owner=owner, name=name)).expanduser()
    except (KeyError, IndexError, ValueError) as error:
        raise GitError(f"GHT_WORKDIR={template!r} is invalid; use {{owner}} and {{name}}") from error
    if path.is_dir():
        return path
    # The clone may use another directory name (e.g. gh-tracker cloned as ghtracker).
    if path.parent.is_dir():
        for candidate in sorted(path.parent.iterdir()):
            if (candidate / ".git").exists() and _origin_is(candidate, repo):
                return candidate
    raise GitError(f"No local clone of {repo}: looked for {path} and for another clone in {path.parent}. Clone it there or change GHT_WORKDIR in .env.")


def _origin_is(clone: Path, repo: str) -> bool:
    result = subprocess.run(["git", "-C", str(clone), "remote", "get-url", "origin"], capture_output=True, text=True)
    pattern = rf"github\.com[:/]{re.escape(repo)}(\.git)?/?$"
    return result.returncode == 0 and re.search(pattern, result.stdout.strip(), re.IGNORECASE) is not None


def merge_base(clone: Clone, one: str, other: str) -> str:
    try:
        return _git(clone, "merge-base", one, other).decode().split()[0]
    except (GitError, IndexError) as error:
        raise GitError("The pull request and its base branch have no commit in common.") from error


def is_ancestor(clone: Clone, commit: str, of: str) -> bool:
    """False too when the clone doesn't have the commit."""
    return _call(clone, "merge-base", "--is-ancestor", commit, of).returncode == 0


@lru_cache(maxsize=256)  # Commits never change.
def changes(clone: Clone, old: str, new: str, attributes: str) -> tuple[FileChange, ...]:
    """The files that differ between two commits, by path. `attributes` is the commit whose .gitattributes apply."""
    output = _git(clone, f"--attr-source={attributes}", "diff-tree", "-r", "-M", "--no-ext-diff", "--no-textconv", "--no-abbrev", "--raw", "--numstat", "-z", old, new)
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
                old_oid=None if old_oid == _NO_OBJECT else old_oid,
                new_oid=None if new_oid == _NO_OBJECT else new_oid,
                added=0 if is_binary else int(added),
                deleted=0 if is_binary else int(deleted),
                is_binary=is_binary,
            )
        )
    return tuple(result)


_HUNK = re.compile(rb"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def hunks(clone: Clone, old: str, new: str, files: Sequence[FileChange]) -> dict[str, tuple[Hunk, ...]]:
    """The changed lines of each of those files between two commits, and 3 unchanged ones around them, by path."""
    paths = dict.fromkeys(path.encode("utf-8", "surrogateescape") for file in files for path in (file.old_path, file.path))
    if len(paths) > _MAX_PATHS:
        paths = {}  # All of them: too many for a command line.
    # --text: `changes` already said which files are binary.
    output = _git(clone, "--literal-pathspecs", "diff-tree", "-r", "-M", "-p", "-U3", "--text", "--full-index", "--no-ext-diff", "--no-textconv", old, new, "--", *paths)
    by_contents = _parse_patch(output)
    return {file.path: by_contents.get((file.old_oid or _NO_OBJECT, file.new_oid or _NO_OBJECT), ()) for file in files}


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
            lines.append(Line(kind, old_line if in_old else None, new_line if in_new else None, _text(raw[1:])))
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


@lru_cache(maxsize=64)
def file_lines(clone: Clone, oid: str) -> tuple[str, ...]:
    """A file's contents, as lines."""
    content = _git(clone, "cat-file", "blob", oid)
    lines = content.split(b"\n")
    if not lines[-1]:
        lines.pop()
    return tuple(_text(line) for line in lines)


def _text(line: bytes) -> str:
    """Files that aren't UTF-8 are mostly Latin-1, which reads any byte."""
    try:
        return line.decode("utf-8")
    except UnicodeDecodeError:
        return line.decode("latin-1")


def _fetch(clone: Clone, refspecs: Sequence[str]) -> None:
    """Over HTTPS with your gh login, whatever the clone's remote. Leaves its branches, tags and FETCH_HEAD alone."""
    url = f"https://github.com/{clone.repo}.git"
    # Your own Git settings can turn GitHub's addresses into SSH ones: this one stays as it is.
    rewritten = _git(clone, "ls-remote", "--get-url", url).decode().strip()
    settings = () if rewritten.startswith(("https://", "file://")) else ("-c", f"url.{url}.insteadOf={url}")
    _git(
        clone, *settings, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--no-auto-maintenance", "--no-prune", "--no-recurse-submodules",
        "--no-write-commit-graph", "--refmap=", url, *refspecs, timeout=_FETCH_TIMEOUT,
    )


def _git(clone: Clone, *arguments: str | bytes, timeout: float = _READ_TIMEOUT) -> bytes:
    result = _call(clone, *arguments, timeout=timeout)
    if result.returncode != 0:
        raise GitError(result.stderr.decode(errors="replace").strip() or f"git exited with {result.returncode}")
    return result.stdout


def _call(clone: Clone, *arguments: str | bytes, timeout: float = _READ_TIMEOUT) -> subprocess.CompletedProcess[bytes]:
    settings = [part for setting in _SETTINGS for part in ("-c", setting)]
    environment = {name: value for name, value in os.environ.items() if name not in _DROPPED}
    environment |= {
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "",  # Set but empty: SSH_ASKPASS isn't used either.
        "GIT_ALLOW_PROTOCOL": "https:file",  # SSH could ask for a password or a touch.
        "GIT_OPTIONAL_LOCKS": "0",
        "LC_ALL": "C",
    }
    try:
        return subprocess.run(["git", "-C", str(clone.path), *settings, *arguments], capture_output=True, stdin=subprocess.DEVNULL, env=environment, timeout=timeout)
    except subprocess.TimeoutExpired as error:
        raise GitError(f"git took more than {timeout:.0f} seconds and was stopped.") from error
    except OSError as error:
        raise GitError(f"Could not run git: {error}") from error
