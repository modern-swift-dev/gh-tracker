"""Everything about clones: finding or making one, fetching pull requests into it, and reading its commits, diffs and files.

Nothing else runs git to read code. Pull requests are untrusted, and the clone may be yours: git never prompts, never
runs a program the repository configures, and only ever writes objects and refs under refs/gh-tracker/. Agents work in
your clone too, or else in a worktree of gh-tracker's own."""

from __future__ import annotations

import json
import os
import posixpath
import re
import shutil
import subprocess
import tempfile
import threading
from collections.abc import Collection, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import Enum, Flag, auto
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import quote, urljoin

_REFS = "refs/gh-tracker"
_FETCH_TIMEOUT = 600
_READ_TIMEOUT = 60
_MAX_PATHS = 200
_AT_ONCE = 4  # Submodules cloned at the same time.
_OWN_KEPT_SECONDS = 14 * 24 * 60 * 60

# Command-line settings win over the repository's. Hooks can come from its config too, whatever core.hooksPath says.
_SETTINGS = (
    "core.hooksPath=/dev/null",
    "hook.reference-transaction.enabled=false",
    "hook.pre-auto-gc.enabled=false",
    "hook.post-checkout.enabled=false",
    "hook.post-index-change.enabled=false",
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
# Leaves pointers in place of Git LFS's files: its own way would take their address from the pull request.
_WITHOUT_LFS = ("filter.lfs.smudge=", "filter.lfs.process=", "filter.lfs.required=false")
_STARTED = "refs/worktree/gh-tracker"  # The commit that a worktree or a submodule in one was made on. Each has its own.
# Variables that would point git elsewhere than the clone it is given, or run a program.
_DROPPED = ("GIT_LFS_SKIP_SMUDGE", "GIT_LFS_SKIP_DOWNLOAD_ERRORS", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_NAMESPACE", "GIT_EXTERNAL_DIFF", "GIT_SSH", "GIT_SSH_COMMAND")


class GitError(Exception):
    pass


@dataclass(frozen=True)
class Clone:
    repo: str  # `owner/name`
    path: Path
    is_own: bool = False  # Made by gh-tracker, and bare. The others are yours.
    promisor: str | None = None  # The remote that a partial clone, which lacks files' contents, gets them from when needed.
    settings: tuple[str, ...] = ()  # Git's, for this clone.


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
    hides_whitespace: bool = False  # Whether it has whitespace changes that aren't counted, nor shown.

    @property
    def is_submodule(self) -> bool:
        return _SUBMODULE in (self.old_mode, self.new_mode)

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


def shown_path(path: str) -> str:
    return path.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


class Clones:
    """Finds the clones of repositories and fetches pull requests into them."""

    def __init__(self, workdir_template: str, build_dir: Path) -> None:
        self._workdir_template = workdir_template
        self._state = build_dir / "fetched.json"  # The repositories pull requests were fetched for.
        self._own_dir = build_dir / "clones"
        self._worktrees_dir = build_dir / "worktrees"
        self._own: dict[str, Clone] = {}
        self._lfs = Clone("", build_dir / "lfs.git", is_own=True)  # Only for Git LFS's downloads: it writes to its repository's settings.
        self._lock = threading.Lock()  # Guards the locks.
        self._locks: dict[str, threading.Lock] = {}  # One fetch at a time per repository.

    def find(self, repo: str) -> Clone:
        """Yours, or else gh-tracker's own. A shallow one lacks the history a diff needs. Raises GitError when there is
        none."""
        try:
            path = resolve_workdir(self._workdir_template, repo)
        except GitError:
            path = None
        if path and (path / ".git").exists():
            clone = Clone(repo, path)
            if _git(clone, "rev-parse", "--is-shallow-repository").strip() == b"false":
                return _with_promisor(clone)
        own = self._own.get(repo.lower()) or Clone(repo, self._own_dir / f"{repo.lower()}.git", is_own=True)
        if not own.path.is_dir():
            raise GitError(f"There is no clone of {repo} yet.")
        return self._own.setdefault(repo.lower(), own if own.promisor else _with_promisor(own))

    def find_or_make(self, repo: str) -> Clone:
        """Raises GitError when it can't be made."""
        try:
            return self.find(repo)
        except GitError:
            with self._fetching(repo):
                path = self._own_dir / f"{repo.lower()}.git"
                if not path.is_dir():
                    _make(Clone(repo, path, is_own=True))
            return self.find(repo)

    def is_new(self, repo: str) -> bool:
        """Whether all of the repository is still to be downloaded."""
        try:
            clone = self.find(repo)
        except GitError:
            return True
        return clone.is_own and not _refs(clone)

    def pull(self, clone: Clone, pull: PullRef) -> Tips:
        """The pull request's commits, fetched unless they already were. When that fails, the ones fetched before, if
        any. Raises GitError."""
        if tips := self.fetched(clone, pull):
            return tips  # Without waiting for others being fetched.
        with self._fetching(clone.repo):
            if tips := self.fetched(clone, pull):
                return tips
            self._remember(clone.repo)
            problem = None
            try:
                _fetch(clone, pull.refspecs)
            except GitError as error:
                problem = str(error)
            else:
                _fetch_contents(clone, _tips(clone, [pull]))
            refs = _refs(clone, pull.number)
        head, base = refs.get(pull._head_ref), refs.get(pull._base_ref)
        if head is None or base is None:
            raise GitError(problem or f"GitHub did not send #{pull.number}.")
        return Tips(head, base, problem)

    def pull_at(self, clone: Clone, pull: PullRef, commit: str) -> Tips:
        """The pull request as it was at one of its commits, or as it is when GitHub no longer has that one. Raises
        GitError."""
        base = _refs(clone, pull.number).get(pull._base_ref)
        if base and _has_commit(clone, commit):
            return Tips(commit, base)
        tips = self.pull(clone, replace(pull, head_oid=commit))
        return replace(tips, head=commit) if _has_commit(clone, commit) else tips

    def submodule(self, repo: str, old: str, new: str) -> Clone:
        """A submodule's clone, with those two commits. Raises GitError."""
        clone = self.find_or_make(repo)
        if clone.is_own:
            os.utime(clone.path / "HEAD")
        for oid in (old, new):
            self.fetch_commit(clone, "submodule", oid)
        _fetch_contents(clone, [Tips(head=new, base=old)])
        return clone

    def fetch_commit(self, clone: Clone, name: int | Literal["submodule"], oid: str) -> None:
        """Makes sure the clone has a commit that no branch may have, like one a pull request had once. `name` is what
        it is kept under. Raises GitError."""
        if not _has_commit(clone, oid):
            with self._fetching(clone.repo):
                self._remember(clone.repo)
                _fetch(clone, [f"+{oid}:{_REFS}/{name}/commit/{oid}"])

    def prefetch(self, repo: str, pulls: Sequence[PullRef]) -> None:
        """Fetches, all at once, the pull requests whose head or base branch changed, and forgets every other one.
        Raises GitError; what was fetched before is kept then."""
        clone = self.find_or_make(repo) if pulls else self.find(repo)
        with self._fetching(repo):
            refs = _refs(clone)
            numbers = {str(pull.number) for pull in pulls}
            _delete_refs(clone, [ref for ref in refs if ref.removeprefix(f"{_REFS}/").split("/")[0] not in numbers])
            new = [pull for pull in pulls if refs.get(pull._head_ref) != pull.head_oid or pull._base_ref not in refs]
            if not new:
                return
            self._remember(repo)
            _fetch_contents(clone, _tips(clone, _fetch_all(clone, new)))

    def forget_others(self, repos: Collection[str], now: float) -> None:
        """Deletes what was fetched for repositories other than those, and gh-tracker's own clones of the ones that
        weren't among them for two weeks, unless an agent's worktree still needs them."""
        listed = {repo.lower() for repo in repos}
        for head in self._own_dir.glob("*/*.git/HEAD"):  # Git never changes it here, so it dates the clone's last use.
            repo = f"{head.parent.parent.name}/{head.parent.name.removesuffix('.git')}"
            if repo in listed and self.find(repo).is_own:
                os.utime(head)
            elif now - head.stat().st_mtime > _OWN_KEPT_SECONDS:
                with self._fetching(repo):
                    _call(Clone(repo, head.parent, is_own=True), "worktree", "prune", "--expire=now")  # Those deleted by hand.
                    if not any((head.parent / "worktrees").glob("*")):
                        shutil.rmtree(head.parent, ignore_errors=True)
        for file in self._lfs.path.glob("lfs/**/*"):
            if file.is_file() and now - file.stat().st_mtime > _OWN_KEPT_SECONDS:
                file.unlink(missing_ok=True)
        for repo in self._fetched_repos() - listed:
            try:
                self.prefetch(repo, ())
            except GitError:
                pass  # The clone is gone, most likely.
            with self._lock:
                self._write_state(self._read_state() - {repo})

    def lfs_content(self, clone: Clone, pointer: LfsPointer, base: str) -> bytes:
        """What a file kept in Git LFS holds, downloaded unless it is stored already. Its address is only ever the one in
        `base`, a commit of the base branch. Raises GitError."""
        for stored in (_common_dir(clone) / pointer.stored_at, self._lfs.path / pointer.stored_at):
            if stored.is_file():
                return stored.read_bytes()
        # Not `git lfs fetch`, which looks up every file of the repository.
        result = _call(self._lfs_for(clone, base, _url(clone.repo)), "lfs", "smudge", stdin=pointer.text, timeout=_FETCH_TIMEOUT)
        if result.returncode != 0:
            raise GitError(_lfs_problem(result.stderr.decode(errors="replace")))
        return result.stdout

    def _lfs_for(self, clone: Clone, base: str, url: str) -> Clone:
        """Git LFS's downloads, set to come from where `base` says for the repository at `url`. Raises GitError."""
        address = lfs_address(clone, base)
        if address is not None and not address.startswith("https://"):
            raise GitError(f"Git LFS files are only downloaded over HTTPS, not from {address}.")
        with self._fetching(""):
            if not self._lfs.path.is_dir():
                self._lfs.path.mkdir(parents=True)
                _git(self._lfs, "init", "--quiet", "--bare", "--template=")
        return replace(self._lfs, settings=(*_address(clone, url)[1], f"remote.origin.url={url}", *([f"lfs.url={address}"] if address else [])))

    def workdir(self, repo: str, pull: PullRef) -> Path:
        """Where an agent works on the pull request: your clone, or else a new worktree of gh-tracker's own, on its head
        and with all its files. Raises GitError when it can't have one of them."""
        yours = resolve_workdir(self._workdir_template, repo)
        if yours is not None:
            return yours
        clone = self.find_or_make(repo)
        tips = self.pull(clone, pull)
        if tips.problem:
            raise GitError(f"Its latest commits can’t be fetched. {tips.problem}")
        self._worktrees_dir.mkdir(parents=True, exist_ok=True)
        path = Path(tempfile.mkdtemp(prefix=f"{repo.split('/')[1]}-{pull.number}-", dir=self._worktrees_dir))
        try:
            with self._fetching(repo):
                _git(clone, "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")  # As in any clone: agents count on it.
                _git(clone, "worktree", "add", "--quiet", "--detach", "--no-checkout", str(path), tips.head)
            self._check_out(replace(clone, path=path, is_own=False), tips.head, merge_base(clone, tips.head, tips.base), _url(repo))
        except Exception:
            _call(clone, "worktree", "remove", "--force", str(path))
            shutil.rmtree(path, ignore_errors=True)  # When it wasn't one yet.
            raise
        return path

    def _check_out(self, tree: Clone, commit: str, base: str, url: str) -> None:
        """Fills a new worktree, or a submodule in one, with a commit's files, those in Git LFS and its submodules'
        included. Their addresses are the ones in `base`, never the commit's. Raises GitError."""
        _git(replace(tree, settings=(*tree.settings, *_WITHOUT_LFS)), "reset", "--quiet", "--hard", commit, timeout=_FETCH_TIMEOUT)
        _git(tree, "update-ref", _STARTED, commit)
        _git(tree, "config", "credential.https://github.com.helper", "!gh auth git-credential")  # For the agent.
        self._check_out_lfs(tree, commit, base, url)

        links, links_before = _submodules(tree, commit), _submodules(tree, base)
        known = {module.name: module for module in _modules(tree, base)}
        modules = [module for module in _modules(tree, commit) if module.path in links]
        urls = {}
        for module in modules:
            before = known.get(module.name)
            if before is None or before.path not in links_before:
                raise GitError(f"Submodule {module.path} can’t be fetched. The base branch doesn’t say where it comes from.")
            urls[module.path] = its_url = _submodule_url(before.address, url)
            if its_url is None:
                raise GitError(f"Submodule {module.path} can’t be fetched. {before.address} isn’t an HTTPS address.")
            _git(tree, "config", f"submodule.{module.name}.url", its_url)
        if not modules:
            return
        _git(tree, "--literal-pathspecs", "submodule", "--quiet", "init", "--", *(module.path for module in modules))

        def fill(module: _Module) -> None:
            its_url = urls[module.path]
            assert its_url is not None
            inner = Clone("", tree.path / module.path, promisor="origin", settings=_address(tree, its_url)[1])
            try:
                _git(
                    replace(tree, settings=(*inner.settings, *_WITHOUT_LFS)), "--literal-pathspecs", "submodule", "--quiet", "update", "--init", "--filter=blob:none", "--", module.path,
                    timeout=_FETCH_TIMEOUT,
                )
                if (inner.path / ".git").exists():  # Some are left out unless asked for: .gitmodules says so.
                    self._check_out(inner, links[module.path], links_before[known[module.name].path], its_url)
            except GitError as error:
                raise GitError(f"Submodule {module.path} can’t be fetched. {error}") from error

        with ThreadPoolExecutor(max_workers=_AT_ONCE) as pool:
            list(pool.map(fill, modules))

    def _check_out_lfs(self, tree: Clone, commit: str, base: str, url: str) -> None:
        listed = _git(tree, "ls-files", "--stage", "-z", "--", ":(attr:filter=lfs)").split(b"\0")[:-1]
        oids = {os.fsdecode(path): about.split()[1].decode() for about, _, path in (entry.partition(b"\t") for entry in listed)}
        pointers = lfs_pointers(tree, set(oids.values()))
        files = {path: pointers[oid] for path, oid in oids.items() if oid in pointers}
        if not files:
            return
        common = _common_dir(tree)

        def link() -> list[str]:
            """Puts those already downloaded in place. Returns the others."""
            for pointer in files.values():
                if (downloaded := self._lfs.path / pointer.stored_at).is_file() and not (stored := common / pointer.stored_at).exists():
                    stored.parent.mkdir(parents=True, exist_ok=True)
                    os.link(downloaded, stored)
            return [path for path, pointer in files.items() if not (common / pointer.stored_at).is_file()]

        problem = ""
        if wanted := link():
            lfs = self._lfs_for(tree, base, url)
            # Only these: any other pointer of the commit, like a test's, may be nowhere, and it stops the rest.
            only = _git(lfs, "mktree", "--missing", stdin="".join(f"100644 blob {oid}\t{oid}\n" for oid in {oids[path] for path in wanted}).encode())
            problem = _call(lfs, "lfs", "fetch", "origin", only.strip(), timeout=_FETCH_TIMEOUT, objects=common / "objects").stderr.decode(errors="replace")
        if left := link():
            others = f" and {len(left) - 1} more" if len(left) > 1 else ""
            raise GitError(f"{shown_path(left[0])}{others} can’t be downloaded from Git LFS. {_lfs_problem(problem)}")
        # Git LFS takes pointers that lfs_pointers doesn't, and downloads them as Git writes them: not from where the
        # pull request says.
        tree = replace(tree, settings=(*tree.settings, f"lfs.url={lfs_address(tree, base) or f'{url}/info/lfs'}"))
        # With its hooks, so that what the agent pushes reaches Git LFS too.
        installed = _call(replace(tree, settings=(*tree.settings, f"core.hooksPath={common / 'hooks'}")), "lfs", "install", "--local")
        if installed.returncode != 0:
            raise GitError(_lfs_problem(installed.stderr.decode(errors="replace")))
        _git(tree, "read-tree", "--empty")  # Git then writes every file again: it takes the pointers for up to date.
        _git(tree, "reset", "--quiet", "--hard", commit, timeout=_FETCH_TIMEOUT)

    def forget_worktrees(self, in_use: Collection[Path], now: float) -> None:
        """Deletes the worktrees made more than two weeks ago, except those in use or with work that is nowhere else."""
        for path in self._worktrees_dir.glob("*"):
            tree = Clone("", path)
            try:
                if path not in in_use and now - (path / ".git").stat().st_mtime > _OWN_KEPT_SECONDS and not _has_work(tree):
                    _git(Clone("", _common_dir(tree), is_own=True), "worktree", "remove", "--force", str(path))
            except (GitError, OSError):
                pass  # It can't be told: it stays.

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

    def head(self, clone: Clone, number: int) -> str | None:
        """The pull request's latest commit when it was last fetched, if it was."""
        return _refs(clone, number).get(PullRef(number, "", "", None)._head_ref)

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


def resolve_workdir(template: str, repo: str) -> Path | None:
    """The clone of `repo` named by GHT_WORKDIR, or a sibling clone whose origin is `repo`, if there is one. Raises
    GitError when the setting is wrong."""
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
    return None


def _origin_is(clone: Path, repo: str) -> bool:
    result = subprocess.run(["git", "-C", str(clone), "remote", "get-url", "origin"], capture_output=True, text=True)
    pattern = rf"github\.com[:/]{re.escape(repo)}(\.git)?/?$"
    return result.returncode == 0 and re.search(pattern, result.stdout.strip(), re.IGNORECASE) is not None


def _make(clone: Clone) -> None:
    """Bare, and without files' contents. Its commits come with its first pull request. Raises GitError."""
    path = clone.path.with_name(f"{clone.path.name}.new")  # Until it is ready.
    shutil.rmtree(path, ignore_errors=True)
    path.mkdir(parents=True)
    new = replace(clone, path=path)
    _git(new, "init", "--quiet", "--bare", "--template=")
    for name, value in (("url", _url(clone.repo)), ("promisor", "true"), ("partialCloneFilter", "blob:none")):
        _git(new, "config", f"remote.origin.{name}", value)
    path.rename(clone.path)


def _with_promisor(clone: Clone) -> Clone:
    """Partial clones fetch from their own remote, by name. Its address is replaced: it can be an SSH one."""
    found = _call(clone, "config", "--type=bool", "--get-regexp", r"^remote\..*\.promisor$").stdout.decode().splitlines()
    name = next((line.removesuffix(".promisor true").removeprefix("remote.") for line in found if line.endswith(" true")), None)
    if name is None:
        return clone
    address = _git(clone, "config", "--get-all", f"remote.{name}.url").decode().splitlines()[0]
    wanted, settings = _address(clone, _url(clone.repo))
    if _git(clone, "ls-remote", "--get-url", name).decode().strip() != wanted:
        settings = (f"url.{wanted}.insteadOf={address}",)
    return replace(clone, promisor=name, settings=(*settings, f"remote.{name}.followRemoteHEAD=never"))


def _url(repo: str) -> str:
    return f"https://github.com/{repo}.git"


def _address(clone: Clone, url: str) -> tuple[str, tuple[str, ...]]:
    """Where to fetch the repository at `url` from, over HTTPS, and the settings it takes."""
    # Your own Git settings can turn GitHub's addresses into SSH ones: this one stays as it is.
    rewritten = _git(clone, "ls-remote", "--get-url", url).decode().strip()
    return (rewritten, ()) if rewritten.startswith(("https://", "file://")) else (url, (f"url.{url}.insteadOf={url}",))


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


def _has_commit(clone: Clone, oid: str) -> bool:
    return _call(clone, "cat-file", "-e", f"{oid}^{{commit}}", is_local=True).returncode == 0


def is_ancestor(clone: Clone, commit: str, of: str) -> bool:
    """False too when the clone doesn't have the commit."""
    return _call(clone, "merge-base", "--is-ancestor", commit, of, is_local=True).returncode == 0


def count_commits(clone: Clone, since: str, until: str) -> int:
    """How many commits `until` has that `since` doesn't."""
    return int(_git(clone, "rev-list", "--count", f"{since}..{until}", is_local=True))


@lru_cache(maxsize=256)  # Commits never change.
def changes(clone: Clone, old: str, new: str, attributes: str, among: frozenset[str] | None = None) -> tuple[FileChange, ...]:
    """The files that differ between two commits, by path. `attributes` is the commit whose .gitattributes apply, and
    `among` the only files to compare, if given."""
    if among is not None and not among:
        return ()
    paths = [path.encode("utf-8", "surrogateescape") for path in sorted(among or ())]
    if len(paths) > _MAX_PATHS:  # Too many for a command line.
        return tuple(file for file in changes(clone, old, new, attributes) if among and (file.path in among or file.old_path in among))
    output = _git(clone, "--literal-pathspecs", f"--attr-source={attributes}", "diff-tree", "-r", "-M", "--no-ext-diff", "--no-textconv", "--no-abbrev", "-z", "--raw", "--numstat", old, new, "--", *paths)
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
    return file.old_oid or _NO_OBJECT, file.new_oid or _NO_OBJECT


@lru_cache(maxsize=256)
def generated(clone: Clone, paths: tuple[str, ...], attributes: str) -> dict[str, bool]:
    """Which of the files that commit's .gitattributes mark as generated, or say aren't."""
    output = _git(clone, f"--attr-source={attributes}", "check-attr", "-z", "--stdin", "linguist-generated", stdin=b"".join(path.encode("utf-8", "surrogateescape") + b"\0" for path in paths))
    fields = output.decode("utf-8", "surrogateescape").split("\0")
    values = zip(fields[0::3], fields[2::3], strict=False)  # Each path, the attribute's name and its value.
    return {path: value in ("set", "true") for path, value in values if value != "unspecified"}


_HUNK = re.compile(rb"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _patch(clone: Clone, old: str, new: str, files: Sequence[FileChange], hidden: Whitespace) -> bytes:
    """What changed in those files."""
    options = [option for kind, option in _HIDING.items() if kind in hidden]
    output = b""
    for start in range(0, len(files), _MAX_PATHS // 2):  # More would be too many for a command line.
        paths = dict.fromkeys(path.encode("utf-8", "surrogateescape") for file in files[start : start + _MAX_PATHS // 2] for path in (file.old_path, file.path))
        # --text: `changes` already said which files are binary.
        output += _git(clone, "--literal-pathspecs", "diff-tree", "-r", "-M", "-p", "-U3", "--text", "--full-index", "--no-ext-diff", "--no-textconv", *options, old, new, "--", *paths)
    return output


def hunks(clone: Clone, old: str, new: str, files: Sequence[FileChange], hidden: Whitespace = Whitespace(0)) -> dict[str, tuple[Hunk, ...]]:
    """The changed lines of each of those files between two commits, and 3 unchanged ones around them, by path."""
    by_contents = _parse_patch(_patch(clone, old, new, files, hidden))
    result = {file.path: by_contents.get(_versions(file), ()) for file in files}
    for file in files:
        if file.kind is ChangeKind.TYPE_CHANGED and file.old_oid and file.new_oid:  # Git removes one file and adds another.
            result[file.path] = _joined((*by_contents.get((file.old_oid, _NO_OBJECT), ()), *by_contents.get((_NO_OBJECT, file.new_oid), ())))
    return result


def _joined(whole: Sequence[Hunk]) -> tuple[Hunk, ...]:
    """The removal of a whole file and the addition of another, as one change."""
    lines = tuple(line for hunk in whole for line in hunk.lines)
    return (Hunk(1, sum(hunk.old_count for hunk in whole), 1, sum(hunk.new_count for hunk in whole), lines),) if lines else ()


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
        rest = result.stdout
        while rest:  # Not line by line: a file's name can have several.
            name, number, rest = rest.split(b"\0", 2)
            content, _, rest = rest.partition(b"\n")
            matches.append(Match(name.decode("utf-8", "surrogateescape").removeprefix(f"{commit}:"), int(number), _text(content)))
    return matches


@dataclass(frozen=True)
class LfsPointer:
    """What the repository has in place of a file kept in Git LFS."""

    oid: str  # Not Git's: the SHA-256 of its contents.
    size: int

    @property
    def text(self) -> bytes:
        return f"version https://git-lfs.github.com/spec/v1\noid sha256:{self.oid}\nsize {self.size}\n".encode()

    @property
    def stored_at(self) -> Path:
        return Path("lfs", "objects", self.oid[:2], self.oid[2:4], self.oid)


_POINTER = re.compile(rb"version https://git-lfs\.github\.com/spec/v1\n(?:ext-.*\n)*oid sha256:([0-9a-f]{64})\nsize (\d{1,18})\n?")
_POINTER_SIZE = 1024  # At most, according to its specification.


def lfs_pointers(clone: Clone, oids: Collection[str]) -> dict[str, LfsPointer]:
    """Which of these contents are pointers to Git LFS."""
    small = [oid for oid, size in blob_sizes(clone, oids).items() if size < _POINTER_SIZE]
    output = _git(clone, "cat-file", "--batch", stdin="".join(f"{oid}\n" for oid in small).encode()) if small else b""
    result = {}
    position = 0
    for oid in small:  # Each is a line that ends with its size, its contents, and a newline.
        start = output.index(b"\n", position) + 1
        position = start + int(output[position:start].split()[2]) + 1
        if match := _POINTER.fullmatch(output, start, position - 1):
            result[oid] = LfsPointer(match[1].decode(), int(match[2]))
    return result


def submodule_addresses(clone: Clone, commit: str) -> dict[str, str]:
    """Where that commit says each submodule comes from, by path."""
    return {module.path: module.address for module in _modules(clone, commit)}


@dataclass(frozen=True)
class _Module:
    """What .gitmodules says of a submodule."""

    name: str  # Often its first path. It stays when it moves.
    path: str
    address: str


def _modules(clone: Clone, commit: str) -> list[_Module]:
    paths: dict[str, str] = {}
    addresses: dict[str, str] = {}
    for name, value in _settings_in(clone, commit, ".gitmodules"):
        if name.startswith("submodule.") and name.endswith(".path"):
            paths[name.removesuffix(".path")] = value
        elif name.startswith("submodule.") and name.endswith(".url"):
            addresses[name.removesuffix(".url")] = value
    return [_Module(name.removeprefix("submodule."), path, addresses[name]) for name, path in paths.items() if name in addresses]


def _submodules(clone: Clone, commit: str) -> dict[str, str]:
    """The commit of each submodule, by path."""
    entries = (entry.partition(b"\t") for entry in _git(clone, "ls-tree", "-r", "-z", commit).split(b"\0")[:-1])
    return {os.fsdecode(path): about.split()[2].decode() for about, _, path in entries if about.startswith(_SUBMODULE.encode())}


def _submodule_url(address: str, beside: str) -> str | None:
    """Where to get it over HTTPS, if that is possible. Its address can be given from the one it is used in."""
    if address.startswith(("./", "../")):
        address = urljoin(f"{beside}/", address)
    if repo := github_repo(address, ""):
        return _url(repo)
    return address if address.startswith("https://") else None


_ON_GITHUB = re.compile(r"(?:https?://(?:[^/@]*@)?|git://|ssh://git@|git@)github\.com[:/]+(?P<repo>[^:]+?)(?:\.git)?/?", re.IGNORECASE)
_REPO = re.compile(r"[A-Za-z0-9][\w-]*/(?!\.\.?$)[\w.-]+", re.ASCII)


def github_repo(address: str, beside: str) -> str | None:
    """The repository a submodule's address is for, if it is on GitHub. It can be given from the one it is used in."""
    if address.startswith(("./", "../")):
        name = posixpath.normpath(posixpath.join(beside, address)).removesuffix(".git")
    elif match := _ON_GITHUB.fullmatch(address):
        name = match["repo"]
    else:
        return None
    return name if _REPO.fullmatch(name) else None


def _settings_in(clone: Clone, commit: str, file: str) -> list[tuple[str, str]]:
    """What a commit's file in the format of Git's settings has; nothing when it isn't there or can't be read."""
    listed = _call(clone, "config", "--blob", f"{commit}:{file}", "--null", "--list").stdout.decode(errors="replace").split("\0")
    return [(name, value) for name, separator, value in (entry.partition("\n") for entry in listed) if separator]


def lfs_address(clone: Clone, commit: str) -> str | None:
    """Where that commit says the repository's Git LFS files are, if not on GitHub."""
    settings = dict(_settings_in(clone, commit, ".lfsconfig"))
    return settings.get("lfs.url") or settings.get("remote.origin.lfsurl")


def _common_dir(tree: Clone) -> Path:
    """What the worktrees of a repository share: its objects, settings and most refs."""
    return Path(os.fsdecode(_git(tree, "rev-parse", "--path-format=absolute", "--git-common-dir")).strip())


def _has_work(tree: Clone) -> bool:
    """Whether a worktree or its submodules have changes that aren't committed, or commits that weren't pushed. A
    branch counts wherever it was made: which worktree it is from can't be told."""
    if _git(tree, "status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=none", "--no-renames", is_local=True):
        return True
    been = _git(tree, "reflog", "show", "--format=%H", "HEAD", is_local=True).decode().split()  # One can be left without a branch.
    if _git(tree, "rev-list", "--max-count=1", "HEAD", *dict.fromkeys(been), "--branches", "--glob=refs/stash*", "--not", "--remotes", f"--glob={_REFS}/*", _STARTED, is_local=True):
        return True
    inner = (Clone("", tree.path / path) for path in _submodules(tree, "HEAD"))
    return any(_has_work(module) for module in inner if (module.path / ".git").exists())


def _lfs_problem(output: str) -> str:
    if "'lfs' is not a git command" in output:
        return "git-lfs isn't installed. Install it, for example with `brew install git-lfs`."
    lines = [line for line in output.splitlines() if line.lower().startswith(("error", "batch response"))] or output.strip().splitlines()[-1:]
    return re.sub(r"^Error downloading object: .*?(batch re\w+|error \w+)", r"\1", lines[0]) if lines else "git-lfs failed without saying why."


def blob(clone: Clone, oid: str) -> bytes:
    """A file's contents."""
    return _git(clone, "cat-file", "blob", oid)


def blob_sizes(clone: Clone, oids: Collection[str]) -> dict[str, int]:
    """In bytes."""
    output = _git(clone, "cat-file", "--batch-check=%(objectname) %(objectsize)", stdin="".join(f"{oid}\n" for oid in oids).encode()) if oids else b""
    return {oid: int(size) for oid, size in (line.split() for line in output.decode().splitlines()) if size.isdigit()}


@lru_cache(maxsize=64)
def file_lines(clone: Clone, oid: str) -> tuple[str, ...]:
    """A file's contents, as lines."""
    lines = blob(clone, oid).split(b"\n")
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


def _fetch_all(clone: Clone, pulls: Sequence[PullRef]) -> list[PullRef]:
    """In one go. One that GitHub no longer has would stop the others: it is left out. Returns those fetched."""
    pulls = list(pulls)
    while pulls:
        try:
            _fetch(clone, [refspec for pull in pulls for refspec in pull.refspecs])
            break
        except GitError as error:
            missing = _NO_REF.search(str(error))
            left = [pull for pull in pulls if missing and not any(spec.startswith(f"+{missing[1]}:") for spec in pull.refspecs)]
            if not missing or len(left) == len(pulls):
                raise
            pulls = left
    return pulls


def _fetch(clone: Clone, refspecs: Sequence[str]) -> None:
    """Over HTTPS with your gh login, whatever the clone's remote. Leaves its branches, tags and FETCH_HEAD alone."""
    url = _url(clone.repo)
    settings = () if clone.promisor else _address(clone, url)[1]
    source = clone.promisor or url
    _git(replace(clone, settings=clone.settings + settings), "fetch", *_FETCH_OPTIONS, source, *refspecs, timeout=_FETCH_TIMEOUT)


_FETCH_OPTIONS = ("--quiet", "--no-tags", "--no-write-fetch-head", "--no-auto-maintenance", "--no-prune", "--no-recurse-submodules", "--no-write-commit-graph", "--refmap=")


def _tips(clone: Clone, pulls: Sequence[PullRef]) -> list[Tips]:
    refs = _refs(clone)
    return [Tips(refs[pull._head_ref], refs[pull._base_ref]) for pull in pulls if pull._head_ref in refs and pull._base_ref in refs]


def _fetch_contents(clone: Clone, pulls: Sequence[Tips]) -> None:
    """For a partial clone, what reading those pull requests, commit by commit too, takes. In one request: git would
    make many as it needs them, which it still does for what is missing."""
    if clone.promisor is None:
        return
    try:
        needed = {oid for pull in pulls for oid in _contents(clone, pull.head, pull.base)}
        found = _git(clone, "cat-file", "--batch-check", stdin="".join(f"{oid}\n" for oid in needed).encode(), is_local=True).decode().splitlines()
        if missing := [line.split()[0] for line in found if line.endswith(" missing")]:
            # This is how git itself gets them.
            _git(
                clone, "-c", "fetch.negotiationAlgorithm=noop", "fetch", *_FETCH_OPTIONS, "--filter=blob:none", "--stdin", clone.promisor,
                stdin="".join(f"{oid}\n" for oid in missing).encode(), timeout=_FETCH_TIMEOUT,
            )
    except GitError:
        pass  # Reading them tries again.


def _contents(clone: Clone, head: str, base: str) -> set[str]:
    """Both versions of every file the pull request's commits change, and the settings files that apply."""
    start = merge_base(clone, head, base)
    options = ("diff-tree", "-r", "--raw", "--no-renames", "--no-abbrev", "-z")
    each = "".join(f"{commit.oid}\n" for commit in commits(clone, (start,), head)).encode()
    fields = (_git(clone, *options, start, head) + _git(clone, *options, "--stdin", "-c", "--root", "--no-commit-id", stdin=each)).split(b"\0")
    result = set()
    for entry in fields[:-1:2]:  # Each is followed by its path.
        words = entry.decode().lstrip(":").split()
        versions = len(words) // 2  # As many modes, then as many hashes, then a status.
        result |= {oid for mode, oid in zip(words[:versions], words[versions : 2 * versions], strict=True) if mode != _SUBMODULE and oid != _NO_OBJECT}
    for entry in _git(clone, "ls-tree", "-r", "-z", start).split(b"\0")[:-1]:
        about, path = entry.split(b"\t", 1)
        if path.rpartition(b"/")[2] == b".gitattributes" or path in (b".lfsconfig", b".gitmodules"):
            result.add(about.split()[2].decode())
    return result


def _git(clone: Clone, *arguments: str | bytes, stdin: bytes = b"", timeout: float = _READ_TIMEOUT, is_local: bool = False) -> bytes:
    result = _call(clone, *arguments, stdin=stdin, timeout=timeout, is_local=is_local)
    if result.returncode != 0:
        raise GitError(result.stderr.decode(errors="replace").strip() or f"git exited with {result.returncode}")
    return result.stdout


def _call(clone: Clone, *arguments: str | bytes, stdin: bytes = b"", timeout: float = _READ_TIMEOUT, is_local: bool = False, objects: Path | None = None) -> subprocess.CompletedProcess[bytes]:
    """`is_local` keeps a partial clone from fetching what it lacks. `objects` are another repository's, to read too."""
    settings = [part for setting in (*_SETTINGS, *clone.settings) for part in ("-c", setting)]
    git_dir = ("--git-dir=.",) if clone.is_own else ()  # Your own Git settings can keep it from looking for a bare one.
    environment = {name: value for name, value in os.environ.items() if name not in _DROPPED}
    environment |= {
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "",  # Set but empty: SSH_ASKPASS isn't used either.
        "GIT_ALLOW_PROTOCOL": "https:file",  # SSH could ask for a password or a touch.
        "GIT_OPTIONAL_LOCKS": "0",
        "LC_ALL": "C",
    } | ({"GIT_NO_LAZY_FETCH": "1"} if is_local else {}) | ({"GIT_ALTERNATE_OBJECT_DIRECTORIES": str(objects)} if objects else {})
    try:
        return subprocess.run(["git", "-C", str(clone.path), *git_dir, *settings, *arguments], capture_output=True, input=stdin, env=environment, timeout=timeout)
    except subprocess.TimeoutExpired as error:
        raise GitError(f"git took more than {timeout:.0f} seconds and was stopped.") from error
    except OSError as error:
        raise GitError(f"Could not run git: {error}") from error
