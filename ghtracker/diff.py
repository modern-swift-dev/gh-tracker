"""Reads the diff on screen from a clone: opened for a version of a pull request, it is then asked for its files, one of
them, or its lines."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from functools import lru_cache
from itertools import accumulate

from .git.addresses import github_repo
from .git.clones import Clones, PullRef, Tips
from .git.command import Clone, GitError
from .git.contents import blob, blob_sizes, file_lines, search
from .git.diffs import ChangeKind, FileChange, Hunk, Line, Whitespace, changes, generated, hunks, without_whitespace
from .git.history import Commit, commits, count_commits, has_commit, is_ancestor, merge_base, touched, writers
from .git.lfs import LfsDownloads, lfs_address, lfs_pointers
from .git.submodules import submodule_addresses
from .model import MergedPull, Place, Side
from .moved import Move, moved_lines
from .review import FileDiff, Folder, Found, ReviewedFile, Shown, SubmoduleUpdate, changes_differ, found_lines, in_reading_order, left_out, noise_of, with_gaps

_MOST_SUBMODULE_LINES = 5000


class ReviewError(Exception):
    """Why a part of the page can't be shown, or a comment saved."""


class CommitGone(ReviewError):
    """A commit the pull request once had can't be fetched."""


class Diffs:
    """Opens them. Everything here raises ReviewError when Git fails."""

    def __init__(self, clones: Clones, lfs: LfsDownloads) -> None:
        self._clones = clones
        self._lfs = lfs

    def fetch(self, repo: str, pull: PullRef, wanted: str | None) -> tuple[str, Tips]:
        """The pull request's commits up to `wanted`, or all of them, and where it starts from its base branch."""
        with _git_errors():
            clone = self._clones.find_or_make(repo)
            tips = self._clones.pull_at(clone, pull, wanted) if wanted else self._clones.pull(clone, pull)
            return merge_base(clone, tips.head, tips.base), tips

    @contextmanager
    def open(self, repo: str, number: int, shown: Shown) -> Iterator[Diff]:
        """To read while it is open. Its commits were fetched before."""
        with _git_errors():
            yield Diff(shown, number, self._clones.find(repo), self._clones, self._lfs)


@contextmanager
def _git_errors() -> Iterator[None]:
    """As the page says them."""
    try:
        yield
    except GitError as error:
        raise ReviewError(str(error)) from error


@dataclass(frozen=True)
class Sources:
    """Where a commit says to download the rest from."""

    lfs: str | None  # None for GitHub.
    submodules: Mapping[str, str]  # By path.


@dataclass(frozen=True)
class Between:
    """What became of the files a pull request changes, from one of its versions to a later one."""

    files: tuple[FileChange, ...]
    _clone: Clone
    _old: str
    _new: str

    def once(self, path: str) -> FileChange | None:
        """The file that had that name in the earlier version; None when it didn't change, or wasn't there."""
        return next((file for file in self.files if file.old_path == path), None)

    def hunks(self, file: FileChange) -> tuple[Hunk, ...]:
        return hunks(self._clone, self._old, self._new, [file])[file.path]


@dataclass(frozen=True)
class Diff:
    """Its lines are either as shown, with whitespace changes hidden, or as GitHub has them: the names say which."""

    shown: Shown
    _number: int
    _clone: Clone
    _clones: Clones
    _lfs: LfsDownloads

    # Other diffs of the same pull request.

    def of_commits(self, first: Commit, last: Commit) -> Diff:
        """Narrowed to the commits between those two."""
        if not is_ancestor(self._clone, first.oid, last.oid):
            raise ReviewError("The commits picked are on two branches merged later, so nothing has the changes of both and no others.")
        return replace(self, shown=replace(self.shown, old=first.parents[0] if first.parents else self.shown.base, new=last.oid))

    def since(self, commit: str | None, called: str, branch: str, dropped: Sequence[str], merged: Sequence[MergedPull]) -> Diff:
        """Narrowed to what the pull request changed since it was at `commit`, which an error calls `called`.
        `branch` is its base branch's latest commit, and `dropped` those it was at before each force-push: the pull
        request started from one of them then, if not from an earlier one of the branch. `merged` are those it was based
        on before: they count once they are in the branch."""
        fetched = self._fetched(commit, called)
        # At once, then one by one when GitHub no longer has some. Without them, what only its base branch changed can show too.
        try:
            self._clones.fetch_commits(self._clone, self._number, *dropped)
        except GitError as error:
            for base in dropped if "not our ref" in str(error) else ():
                with suppress(GitError):
                    self._clones.fetch_commits(self._clone, self._number, base)
        bases = (branch, *(base for base in dropped if has_commit(self._clone, base)))
        parents = []
        for pull in merged:
            if is_ancestor(self._clone, pull.merge_oid, branch):
                with suppress(GitError):
                    self._clones.fetch_commits(self._clone, self._number, pull.head_oid)
                    parents.append(pull.head_oid)
        return replace(self, shown=replace(self.shown, old=fetched, old_base=merge_base(self._clone, fetched, *bases), parents=tuple(parents)))

    def at(self, commit: str | None, called: str, base: str | None = None) -> Diff:
        """The whole diff when the pull request was at `commit`, which an error calls `called`. `base` is where it
        started from its base branch then, if known."""
        fetched = self._fetched(commit, called)
        base = base or merge_base(self._clone, fetched, self.shown.base)
        return replace(self, shown=Shown(base, base, fetched, self.shown.whitespace))

    def _fetched(self, commit: str | None, called: str) -> str:
        """A force-push can have dropped it: it is fetched again. Raises CommitGone."""
        gone = f"GitHub no longer has {called}."
        if commit is None:
            raise CommitGone(gone)
        try:
            self._clones.fetch_commits(self._clone, self._number, commit)
        except GitError as error:
            raise CommitGone(gone if "not our ref" in str(error) else f"{called[0].upper()}{called[1:]} could not be fetched: {error}") from error
        return commit

    def between(self, then: Diff, side: Side) -> Between:
        """What became, since that earlier whole diff, of the files that either changes. Only of those: the base branch
        can have changed many others."""
        old, new = (then.shown.new, self.shown.new) if side is Side.NEW else (then.shown.base, self.shown.base)
        among = then.names_on_github() | self.names_on_github()
        return Between(changes(self._clone, old, new, attributes=self.shown.base, among=among), self._clone, old, new)

    # What it has as a whole.

    def commits(self) -> tuple[Commit, ...]:
        """The pull request's, up to where the diff ends."""
        return commits(self._clone, (self.shown.base,), self.shown.new)

    def sources(self, side: Side) -> Sources:
        """`Side.OLD` is for the base branch, which gh-tracker trusts."""
        commit = self.shown.base if side is Side.OLD else self.shown.new
        return Sources(lfs_address(self._clone, commit), submodule_addresses(self._clone, commit))

    def files(self, in_tree: bool = False) -> list[ReviewedFile]:
        """Those that differ, with their lines counted as shown, in reading order or in the order of a tree of folders."""
        files = self._counted(self._changes())
        marked = generated(self._clone, tuple(file.path for file in files), attributes=self.shown.base)
        reviewed = [ReviewedFile(file, noise_of(file, marked.get(file.path))) for file in files]
        return Folder.tree(reviewed).in_order() if in_tree else in_reading_order(reviewed)

    def search(self, text: str, in_tree: bool) -> list[Found]:
        """Every line of its files that contains the text, on screen or not, in the order of those files. Those kept in Git
        LFS aren't searched: what the repository has in their place isn't what they contain."""
        files = [file.change for file in self.files(in_tree) if file.change.has_lines]
        in_new = search(self._clone, self.shown.new, [file.path for file in files if file.new_oid], text)
        in_old = search(self._clone, self.shown.old, [file.old_path for file in files if file.old_oid], text)
        named = {match.path for match in (*in_new, *in_old)}
        matching = [file for file in files if file.path in named or file.old_path in named]
        pointers = lfs_pointers(self._clone, {oid for file in matching for oid in (file.old_oid, file.new_oid) if oid})
        shown = [file for file in matching if file.old_oid not in pointers and file.new_oid not in pointers]
        return found_lines(shown, in_new, in_old, self._hunks(shown))

    # One file. None when it isn't one of those that differ.

    def file(self, path: str) -> FileDiff | None:
        """Its lines are as shown."""
        file = self.on_github(path)
        return self.read(self._counted([file]))[0] if file else None

    def read(self, files: Sequence[FileChange]) -> list[FileDiff]:
        """Several at once, from `files`."""
        by_path = self._hunks(files)
        contents = {oid for file in files if not file.is_submodule for oid in (file.old_oid, file.new_oid) if oid}
        pointers = lfs_pointers(self._clone, contents)
        sizes = blob_sizes(self._clone, contents) | {oid: pointer.size for oid, pointer in pointers.items()}
        moves = _moves(self)
        return [
            FileDiff(file, with_gaps(by_path.get(file.path, ()), self._line_count(file)), sizes, file.old_oid in pointers or file.new_oid in pointers, moves.get(file.path, {}))
            for file in files
        ]

    def left_out(self, path: str, start: int, count: int) -> list[Line] | None:
        """Unchanged lines that aren't shown, from line `start` of the new version on. None when they are."""
        file = self.on_github(path)
        if file is None or not file.has_lines or file.old_oid is None or file.new_oid is None:
            return None
        old_lines, new_lines = file_lines(self._clone, file.old_oid), file_lines(self._clone, file.new_oid)
        return left_out(with_gaps(self._hunks([file])[path], len(new_lines)), old_lines, new_lines, start, count)

    def content(self, path: str, side: Side) -> tuple[str, bytes] | None:
        """One of its versions, and its name then. None too when it has no such version."""
        file = self.on_github(path)
        if file is None or file.is_submodule:
            return None
        name, oid = (file.old_path, file.old_oid) if side is Side.OLD else (file.path, file.new_oid)
        if oid is None:
            return None
        pointer = lfs_pointers(self._clone, [oid]).get(oid)
        return name, self._lfs.content(self._clone, pointer, self.shown.base) if pointer else blob(self._clone, oid)

    def submodule(self, file: FileChange) -> SubmoduleUpdate | str:
        """The commits and the code its new version brings in, or why they aren't shown."""
        if file.old_oid is None or file.new_oid is None or file.old_mode != file.new_mode:
            return ""
        address, latest = (submodule_addresses(self._clone, commit).get(path) for commit, path in ((self.shown.base, file.old_path), (self.shown.new, file.path)))
        if address is None:
            return "The base branch doesn’t say where it comes from."
        if latest != address:
            return "The pull request changes where it comes from, so it isn’t fetched."
        repo = github_repo(address, self._clone.repo)
        if repo is None:
            return f"It isn’t on GitHub, but at {address}."
        try:
            inner = self._clones.submodule(repo, file.old_oid, file.new_oid)
            files = changes(inner, file.old_oid, file.new_oid, attributes=file.old_oid)
            readable = [inside for inside in files if inside.has_lines]
            lines = accumulate(inside.lines for inside in readable)
            its_hunks = hunks(inner, file.old_oid, file.new_oid, [inside for inside, total in zip(readable, lines) if total <= _MOST_SUBMODULE_LINES])
            return SubmoduleUpdate(repo, commits(inner, (file.old_oid,), file.new_oid), count_commits(inner, file.new_oid, file.old_oid), files, its_hunks)
        except GitError as error:
            return f"{repo} can’t be read. {error}"

    def commits_on(self, path: str) -> list[str]:
        """Those of the pull request that touched the file, under any of its names."""
        names = {name for file in self._changes() if path in (file.path, file.old_path) for name in (file.path, file.old_path)} | {path}
        files = touched(self._clone, tuple(commit.oid for commit in self.commits()))
        return [commit for commit, its_files in files.items() if names & its_files]

    def writer(self, path: str, side: Side, line: int) -> Commit | None:
        """The commit of the pull request that wrote a line. None when it is older."""
        file = self.on_github(path)
        commit, name = (self.shown.new, path) if side is Side.NEW else (self.shown.old, file.old_path if file else path)
        base = self.shown.old_base if side is Side.OLD and self.shown.old_base else self.shown.base
        own = {commit.oid: commit for commit in commits(self._clone, (base,), commit)}
        by_line = writers(self._clone, base, commit, name) if own else ()
        return own.get(by_line[line - 1]) if 1 <= line <= len(by_line) else None

    # As GitHub has it, whatever whitespace the page hides: what comments go by.

    def on_github(self, path: str) -> FileChange | None:
        return next((file for file in self._changes() if file.path == path), None)

    def names_on_github(self) -> frozenset[str]:
        """Of the files that differ, before and after."""
        return frozenset(name for file in self._changes() for name in (file.path, file.old_path))

    def hunks_on_github(self, file: FileChange) -> tuple[Hunk, ...]:
        return hunks(self._clone, self.shown.old, self.shown.new, [file])[file.path] if file.has_lines else ()

    def _changes(self) -> tuple[FileChange, ...]:
        """The files that differ. Between two of its commits, those only changed by merging the base branch are left out."""
        shown = self.shown
        if shown.is_whole:
            return changes(self._clone, shown.old, shown.new, attributes=shown.base)
        if shown.old_base:
            return _changed_since(self._clone, shown, shown.old_base)
        by_commit = touched(self._clone, tuple(commit.oid for commit in commits(self._clone, (shown.old, shown.base), shown.new)))
        return changes(self._clone, shown.old, shown.new, attributes=shown.base, among=frozenset[str]().union(*by_commit.values()))

    def _by_whitespace(self, files: Sequence[FileChange]) -> dict[Whitespace, tuple[FileChange, ...]]:
        """Those with lines to show, by what is hidden in them: Git takes one choice at a time. One that became another
        kind of file shows everything: all of it was removed, then added."""
        result: defaultdict[Whitespace, list[FileChange]] = defaultdict(list)
        for file in files:
            if file.has_lines:
                result[Whitespace(0) if file.kind is ChangeKind.TYPE_CHANGED else self.shown.whitespace.hidden_in(file.path)].append(file)
        return {hidden: tuple(its_files) for hidden, its_files in result.items()}

    def _counted(self, files: Sequence[FileChange]) -> list[FileChange]:
        """The same files, with the lines that are shown counted, and no others."""
        hidden_in = tuple((hidden, its_files) for hidden, its_files in self._by_whitespace(files).items() if hidden)
        counted = without_whitespace(self._clone, self.shown.old, self.shown.new, hidden_in) if hidden_in else {}
        return [counted.get(file.path, file) for file in files]

    def _hunks(self, files: Sequence[FileChange]) -> dict[str, tuple[Hunk, ...]]:
        """As shown."""
        return {path: its_hunks for hidden, its_files in self._by_whitespace(files).items() for path, its_hunks in hunks(self._clone, self.shown.old, self.shown.new, its_files, hidden).items()}

    def _line_count(self, file: FileChange) -> int:
        """Of its new version, when it can have unchanged ones."""
        if file.old_oid is None or file.new_oid is None or not file.has_lines:
            return 0
        return len(file_lines(self._clone, file.new_oid))


@lru_cache(maxsize=16)
def _moves(diff: Diff) -> dict[str, dict[Place, Move]]:
    """The lines that only moved, by file. It takes the whole diff, even to show one file."""
    return moved_lines(diff._hunks([file.change for file in diff.files() if file.noise is None]))


@lru_cache(maxsize=16)
def _changed_since(clone: Clone, shown: Shown, old_base: str) -> tuple[FileChange, ...]:
    """The files that differ because the pull request changes them otherwise than it did, not because its base branch
    did, or one of the merged pull requests it was based on."""
    files = _changed_between(clone, shown, old_base, shown.base)
    for parent in shown.parents:
        own = _changed_between(clone, shown, merge_base(clone, shown.old, old_base, parent), merge_base(clone, shown.new, shown.base, parent))
        names = {name for file in own for name in (file.path, file.old_path)}  # Git can see other renames from there.
        files = tuple(file for file in files if file.path in names or file.old_path in names)
    return files


def _changed_between(clone: Clone, shown: Shown, old_base: str, new_base: str) -> tuple[FileChange, ...]:
    """The files that differ because what the pull request changes from `new_base` isn't what it changed from `old_base`."""
    then, now = (changes(clone, base, commit, attributes=shown.base) for base, commit in ((old_base, shown.old), (new_base, shown.new)))
    by_path_then, by_path_now = ({file.path: file for file in files} for files in (then, now))
    names_then, names_now = (frozenset(path for file in files for path in (file.path, file.old_path)) for files in (then, now))
    differing = changes(clone, shown.old, shown.new, attributes=shown.base, among=names_then | names_now)
    hunks_then = hunks(clone, old_base, shown.old, [by_path_then[file.old_path] for file in differing if file.old_path in by_path_then])
    hunks_now = hunks(clone, new_base, shown.new, [by_path_now[file.path] for file in differing if file.path in by_path_now])
    return tuple(
        file for file in differing
        # Git can pair two files as a rename: one that the pull request had deleted and is back, or one that it deletes now.
        if (file.path != file.old_path and (file.path in names_then or file.old_path in names_now))
        or changes_differ(by_path_then.get(file.old_path), by_path_now.get(file.path), hunks_then.get(file.old_path, ()), hunks_now.get(file.path, ()))
    )
