"""Everything about clones: finding one, fetching pull requests into it, and reading its commits, diffs and files.

Nothing else runs git to read code. Pull requests are untrusted, and the clone may be yours: git never prompts, never
runs a program the repository configures, and only ever writes objects and refs under refs/gh-tracker/."""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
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
    problem: str | None = None  # Why these may not be its latest commits.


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

    def __init__(self, workdir_template: str, state: Path) -> None:
        """`state` is a file that says which repositories pull requests were fetched for."""
        self._workdir_template = workdir_template
        self._state = state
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
        """The pull request's commits, fetched unless they already were. When that fails, the ones fetched before, if
        any. Raises GitError."""
        with self._fetching(clone.repo):
            tips = self.fetched(clone, pull)
            if tips is not None:
                return tips
            self._remember(clone.repo)
            problem = None
            try:
                _fetch(clone, pull.refspecs)
            except GitError as error:
                problem = str(error)
            refs = _refs(clone, pull.number)
        head, base = refs.get(pull._head_ref), refs.get(pull._base_ref)
        if head is None or base is None:
            raise GitError(problem or f"GitHub did not send #{pull.number}.")
        return Tips(head, base, problem)

    def fetch_commit(self, clone: Clone, number: int, oid: str) -> None:
        """Makes sure the clone has a commit the pull request had once. Raises GitError."""
        if _call(clone, "cat-file", "-e", f"{oid}^{{commit}}").returncode != 0:
            with self._fetching(clone.repo):
                self._remember(clone.repo)
                _fetch(clone, [f"+{oid}:{_REFS}/{number}/reviewed/{oid}"])

    def prefetch(self, repo: str, pulls: Sequence[PullRef]) -> None:
        """Fetches, all at once, the pull requests whose head or base branch changed, and forgets every other one.
        Raises GitError; what was fetched before is kept then."""
        clone = self.find(repo)
        with self._fetching(repo):
            refs = _refs(clone)
            numbers = {str(pull.number) for pull in pulls}
            _delete_refs(clone, [ref for ref in refs if ref.removeprefix(f"{_REFS}/").split("/")[0] not in numbers])
            new = [pull for pull in pulls if refs.get(pull._head_ref) != pull.head_oid or pull._base_ref not in refs]
            if not new:
                return
            self._remember(repo)
            _fetch_all(clone, new)

    def forget_others(self, repos: Collection[str]) -> None:
        """Deletes what was fetched for repositories other than those."""
        for repo in self._fetched_repos() - {repo.lower() for repo in repos}:
            try:
                self.prefetch(repo, ())
            except GitError:
                pass  # The clone is gone, most likely.
            with self._lock:
                self._write_state(self._read_state() - {repo})

    def _fetched_repos(self) -> set[str]:
        with self._lock:
            return self._read_state()

    def _remember(self, repo: str) -> None:
        with self._lock:
            if repo.lower() not in (repos := self._read_state()):
                self._write_state(repos | {repo.lower()})

    def _read_state(self) -> set[str]:
        try:
            return set(json.loads(self._state.read_text()))
        except (OSError, ValueError, TypeError):
            return set()

    def _write_state(self, repos: set[str]) -> None:
        self._state.parent.mkdir(parents=True, exist_ok=True)
        self._state.write_text(json.dumps(sorted(repos)))

    def fetched(self, clone: Clone, pull: PullRef) -> Tips | None:
        """The pull request's commits if they are in the clone, at the head GitHub last gave or a later one."""
        refs = _refs(clone, pull.number)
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


def _refs(clone: Clone, number: int | None = None) -> dict[str, str]:
    """What was fetched for one pull request, or for all of them: each ref and its commit."""
    pattern = f"{_REFS}/{number}/" if number else f"{_REFS}/"
    listed = _git(clone, "for-each-ref", "--format=%(refname) %(objectname)", pattern).decode().splitlines()
    return dict((line.split(" ", 1)[0], line.split(" ", 1)[1]) for line in listed)


def _delete_refs(clone: Clone, refs: Sequence[str]) -> None:
    if refs:
        _git(clone, "update-ref", "--stdin", stdin="".join(f"delete {ref}\n" for ref in refs).encode())


def merge_base(clone: Clone, one: str, other: str) -> str:
    try:
        return _git(clone, "merge-base", one, other).decode().split()[0]
    except (GitError, IndexError) as error:
        raise GitError("The pull request and its base branch have no commit in common.") from error


def is_ancestor(clone: Clone, commit: str, of: str) -> bool:
    """False too when the clone doesn't have the commit."""
    return _call(clone, "merge-base", "--is-ancestor", commit, of).returncode == 0


def count_commits(clone: Clone, since: str, until: str) -> int:
    """How many commits `until` has that `since` doesn't."""
    return int(_git(clone, "rev-list", "--count", f"{since}..{until}"))


@lru_cache(maxsize=256)  # Commits never change.
def changes(clone: Clone, old: str, new: str, attributes: str, ignore_space: bool = False) -> tuple[FileChange, ...]:
    """The files that differ between two commits, by path. `attributes` is the commit whose .gitattributes apply.
    Ignoring whitespace changes how many lines are counted, not which files are listed."""
    command = (f"--attr-source={attributes}", "diff-tree", "-r", "-M", "--no-ext-diff", "--no-textconv", "--no-abbrev", "-z")
    if ignore_space:  # Git leaves out files where only whitespace changed.
        output = _git(clone, *command, "--raw", old, new).removesuffix(b"\0") + b"\0" + _git(clone, *command, "--numstat", "-w", old, new)
    else:
        output = _git(clone, *command, "--raw", "--numstat", old, new)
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


@lru_cache(maxsize=256)
def generated(clone: Clone, paths: tuple[str, ...], attributes: str) -> dict[str, bool]:
    """Which of the files that commit's .gitattributes mark as generated, or say aren't."""
    output = _git(clone, f"--attr-source={attributes}", "check-attr", "-z", "--stdin", "linguist-generated", stdin=b"".join(path.encode("utf-8", "surrogateescape") + b"\0" for path in paths))
    fields = output.decode("utf-8", "surrogateescape").split("\0")
    values = zip(fields[0::3], fields[2::3], strict=False)  # Each path, the attribute's name and its value.
    return {path: value in ("set", "true") for path, value in values if value != "unspecified"}


_HUNK = re.compile(rb"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def hunks(clone: Clone, old: str, new: str, files: Sequence[FileChange], ignore_space: bool = False) -> dict[str, tuple[Hunk, ...]]:
    """The changed lines of each of those files between two commits, and 3 unchanged ones around them, by path."""
    paths = dict.fromkeys(path.encode("utf-8", "surrogateescape") for file in files for path in (file.old_path, file.path))
    if len(paths) > _MAX_PATHS:
        paths = {}  # All of them: too many for a command line.
    options = ("-w",) if ignore_space else ()
    # --text: `changes` already said which files are binary.
    output = _git(clone, "--literal-pathspecs", "diff-tree", "-r", "-M", "-p", "-U3", "--text", "--full-index", "--no-ext-diff", "--no-textconv", *options, old, new, "--", *paths)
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


@dataclass(frozen=True)
class Commit:
    oid: str
    parents: tuple[str, ...]
    author: str
    authored_at: datetime
    title: str
    body: str


@lru_cache(maxsize=64)
def commits(clone: Clone, since: tuple[str, ...], until: str) -> tuple[Commit, ...]:
    """The commits `until` has that none of `since` does, parents first."""
    form = "%x00".join(("%H", "%P", "%an", "%at", "%s", "%b", ""))  # A commit message can't have a NUL.
    output = _git(clone, "rev-list", "--topo-order", "--reverse", "--no-commit-header", "--encoding=UTF-8", f"--format={form}", until, *(f"^{commit}" for commit in since))
    fields = output.decode(errors="replace").split("\0")
    entries = zip(*(fields[start::6] for start in range(6)), strict=False)
    return tuple(
        Commit(oid.lstrip("\n"), tuple(parents.split()), author, datetime.fromtimestamp(int(seconds), UTC), title, body.strip())
        for oid, parents, author, seconds, title, body in entries
    )


@lru_cache(maxsize=64)
def touched(clone: Clone, commits: tuple[str, ...]) -> dict[str, frozenset[str]]:
    """The files each of these commits changed, by its hash. A merge only changes those that differ from all its
    parents, like where it settled a conflict. A file renamed is there under both names."""
    output = _git(clone, "diff-tree", "--stdin", "-r", "-c", "--root", "--name-only", "--no-renames", "-z", stdin="".join(f"{commit}\n" for commit in commits).encode())
    result: dict[str, set[str]] = {}
    left = dict.fromkeys(commits)  # A file can be named like a commit, but not like one that comes after it.
    current: set[str] = set()
    for field in output.decode("utf-8", "surrogateescape").split("\0")[:-1]:
        if field in left:
            current = result[field] = set()
            for commit in list(left):
                del left[commit]
                if commit == field:
                    break
        else:
            current.add(field)
    return {commit: frozenset(paths) for commit, paths in result.items()}


@lru_cache(maxsize=64)
def writers(clone: Clone, base: str, commit: str, path: str) -> tuple[str, ...]:
    """The commit that wrote each line of a file, as it is in `commit`. For lines older than `base`, any earlier one."""
    output = _git(clone, "-c", "blame.ignoreRevsFile=", "blame", "--porcelain", "--no-textconv", f"{base}..{commit}", "--", path.encode("utf-8", "surrogateescape"))
    result = []
    is_header = True
    for line in output.split(b"\n")[:-1]:
        if is_header:
            result.append(line.split(b" ", 1)[0].decode())
        is_header = line.startswith(b"\t")  # The line itself, which ends its entry.
    return tuple(result)


@dataclass(frozen=True)
class Match:
    path: str
    line: int
    text: str


def search(clone: Clone, commit: str, paths: Sequence[str], text: str) -> list[Match]:
    """The lines of those files that contain the text, as it is: it's no pattern. Capitals only matter when it has some."""
    matches = []
    for start in range(0, len(paths), _MAX_PATHS):
        batch = [path.encode("utf-8", "surrogateescape") for path in paths[start : start + _MAX_PATHS]]
        case = ("-i",) if text == text.lower() else ()
        result = _call(clone, "--literal-pathspecs", "grep", "--no-color", "--no-column", "--no-textconv", "-I", "-n", "-z", "-F", *case, "-e", text, commit, "--", *batch)
        if result.returncode > 1:  # 1 is for no match.
            raise GitError(result.stderr.decode(errors="replace").strip())
        for line in result.stdout.split(b"\n")[:-1]:
            name, number, content = line.split(b"\0", 2)
            matches.append(Match(name.decode("utf-8", "surrogateescape").removeprefix(f"{commit}:"), int(number), _text(content)))
    return matches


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


_NO_REF = re.compile(r"couldn't find remote ref (\S+)")


def _fetch_all(clone: Clone, pulls: Sequence[PullRef]) -> None:
    """In one go. One that GitHub no longer has would stop the others: it is left out."""
    pulls = list(pulls)
    while pulls:
        try:
            return _fetch(clone, [refspec for pull in pulls for refspec in pull.refspecs])
        except GitError as error:
            missing = _NO_REF.search(str(error))
            left = [pull for pull in pulls if missing and not any(spec.startswith(f"+{missing[1]}:") for spec in pull.refspecs)]
            if not missing or len(left) == len(pulls):
                raise
            pulls = left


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


def _git(clone: Clone, *arguments: str | bytes, stdin: bytes = b"", timeout: float = _READ_TIMEOUT) -> bytes:
    result = _call(clone, *arguments, stdin=stdin, timeout=timeout)
    if result.returncode != 0:
        raise GitError(result.stderr.decode(errors="replace").strip() or f"git exited with {result.returncode}")
    return result.stdout


def _call(clone: Clone, *arguments: str | bytes, stdin: bytes = b"", timeout: float = _READ_TIMEOUT) -> subprocess.CompletedProcess[bytes]:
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
        return subprocess.run(["git", "-C", str(clone.path), *settings, *arguments], capture_output=True, input=stdin, env=environment, timeout=timeout)
    except subprocess.TimeoutExpired as error:
        raise GitError(f"git took more than {timeout:.0f} seconds and was stopped.") from error
    except OSError as error:
        raise GitError(f"Could not run git: {error}") from error
