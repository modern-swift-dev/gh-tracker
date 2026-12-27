"""Reads commits."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache

from .command import ALL_SUBMODULES, Clone, GitError, call, git


def merge_base(clone: Clone, one: str, *others: str) -> str:
    """The latest commit that `one` shares with any of the others."""
    try:
        return git(clone, "merge-base", one, *others).decode().split()[0]
    except (GitError, IndexError) as error:
        raise GitError("The pull request and its base branch have no commit in common.") from error


def has_commit(clone: Clone, oid: str) -> bool:
    return call(clone, "cat-file", "-e", f"{oid}^{{commit}}", is_local=True).returncode == 0


def is_ancestor(clone: Clone, commit: str, of: str) -> bool:
    """False too when the clone doesn't have the commit."""
    return call(clone, "merge-base", "--is-ancestor", commit, of, is_local=True).returncode == 0


def count_commits(clone: Clone, since: str, until: str) -> int:
    """How many commits `until` has that `since` doesn't."""
    return int(git(clone, "rev-list", "--count", f"{since}..{until}", is_local=True))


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
    output = git(clone, "rev-list", "--topo-order", "--reverse", "--no-commit-header", "--encoding=UTF-8", f"--format={form}", until, *(f"^{commit}" for commit in since))
    fields = output.decode(errors="replace").split("\0")
    entries = zip(*(fields[start::6] for start in range(6)), strict=False)
    return tuple(
        Commit(oid.lstrip("\n"), tuple(parents.split()), author, _date(seconds), title, body.strip())
        for oid, parents, author, seconds, title, body in entries
    )


def _date(seconds: str) -> datetime:
    """Anyone can write any date in a commit: 1970 stands for those that can't be one."""
    try:
        return datetime.fromtimestamp(int(seconds), UTC)
    except (ValueError, OverflowError, OSError):
        return datetime.fromtimestamp(0, UTC)


@lru_cache(maxsize=64)
def touched(clone: Clone, commits: tuple[str, ...]) -> dict[str, frozenset[str]]:
    """The files each of these commits changed, by its hash. A merge only changes those that differ from all its
    parents, like where it settled a conflict. A file renamed is there under both names."""
    output = git(clone, "diff-tree", "--stdin", "-r", "-c", "--root", ALL_SUBMODULES, "--name-only", "--no-renames", "-z", stdin="".join(f"{commit}\n" for commit in commits).encode())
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
    output = git(clone, "-c", "blame.ignoreRevsFile=", "blame", "--porcelain", "--no-textconv", f"{base}..{commit}", "--", path.encode("utf-8", "surrogateescape"))
    result = []
    is_header = True
    for line in output.split(b"\n")[:-1]:
        if is_header:
            result.append(line.split(b" ", 1)[0].decode())
        is_header = line.startswith(b"\t")  # The line itself, which ends its entry.
    return tuple(result)
