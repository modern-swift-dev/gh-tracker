"""Finds or makes the clones of repositories, and fetches pull requests into them."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from .addresses import github_url, https_address, is_on_github, rewritten
from .command import FETCH_TIMEOUT, NO_OBJECT, OWN_KEPT_SECONDS, SUBMODULE, Clone, GitError, call, git
from .history import commits, has_commit, merge_base

REFS = "refs/gh-tracker"


@dataclass(frozen=True)
class PullRef:
    """What to fetch of a pull request."""

    number: int
    head_oid: str  # Its head, as last read from GitHub.
    base_branch: str
    base_oid: str | None  # Once merged or closed, the base branch's commit from before: the branch moved on, or is gone.

    @property
    def _head_ref(self) -> str:
        return f"{REFS}/{self.number}/head"

    @property
    def _base_ref(self) -> str:
        """Named after what it was fetched from: a pull request can change base branch. By its hash, as Git makes a file
        of that name, which a branch's can be too long for."""
        return f"{REFS}/{self.number}/base/{hashlib.sha256((self.base_oid or self.base_branch).encode()).hexdigest()}"

    @property
    def refspecs(self) -> tuple[str, str]:
        return f"+refs/pull/{self.number}/head:{self._head_ref}", f"+{self.base_oid or f'refs/heads/{self.base_branch}'}:{self._base_ref}"


@dataclass(frozen=True)
class Tips:
    """A fetched pull request's head, and its base branch's."""

    head: str
    base: str
    problem: str | None = None  # Why these may not be its latest commits.


class Clones:
    """Finds the clones of repositories and fetches pull requests into them."""

    def __init__(self, workdir_template: str, build_dir: Path) -> None:
        self._workdir_template = workdir_template
        self._state = build_dir / "fetched.json"  # The repositories pull requests were fetched for.
        self._own_dir = build_dir / "clones"
        self._own: dict[str, Clone] = {}
        self._lock = threading.Lock()  # Guards the locks.
        self._locks: dict[str, threading.Lock] = {}  # One fetch at a time per repository.

    def find(self, repo: str) -> Clone:
        """Yours, or else gh-tracker's own. A shallow one lacks the history a diff needs. Raises GitError when there is
        none."""
        try:
            path = resolve_workdir(self._workdir_template, repo)
            if path and git(yours := Clone(repo, path), "rev-parse", "--is-shallow-repository").strip() == b"false":
                return _with_promisor(yours)
        except GitError:
            pass  # It is broken, or the setting is wrong.
        own = self._own.get(repo.lower()) or Clone(repo, self._own_dir / f"{repo.lower()}.git", is_own=True)
        if not own.path.is_dir():
            raise GitError(f"There is no clone of {repo} yet.")
        return self._own.setdefault(repo.lower(), own if own.promisor else _with_promisor(own))

    def find_or_make(self, repo: str) -> Clone:
        """Raises GitError when it can't be made."""
        try:
            return self.find(repo)
        except GitError:
            with self.fetching(repo):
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
        with self.fetching(clone.repo):
            return self.fetched(clone, pull) or self._pull_now(clone, pull)

    def pull_now(self, clone: Clone, pull: PullRef) -> Tips:
        """The same, but always fetched: it can have commits that GitHub hadn't when it last gave its head."""
        with self.fetching(clone.repo):
            return self._pull_now(clone, pull)

    def _pull_now(self, clone: Clone, pull: PullRef) -> Tips:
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

    def default_head(self, clone: Clone) -> str:
        """The latest commit of the default branch, which is the remote's HEAD: fetched now. Raises GitError."""
        ref = f"{REFS}/default/head"  # Two parts, as prefetch expects, which drops it.
        with self.fetching(clone.repo):
            self._remember(clone.repo)
            if clone.is_own:
                os.utime(clone.path / "HEAD")  # Dates its last use, as it may have no pull request: see forget_others.
            _fetch(clone, [f"+HEAD:{ref}"])
            return git(clone, "rev-parse", "--verify", ref).decode().strip()

    def pull_at(self, clone: Clone, pull: PullRef, commit: str) -> Tips:
        """The pull request as it was at one of its commits, or as it is when GitHub no longer has that one. Raises
        GitError."""
        base = _refs(clone, pull.number).get(pull._base_ref)
        if base and has_commit(clone, commit):
            return Tips(commit, base)
        tips = self.pull(clone, replace(pull, head_oid=commit))
        return replace(tips, head=commit) if has_commit(clone, commit) else tips

    def submodule(self, repo: str, old: str, new: str) -> Clone:
        """A submodule's clone, with those two commits. Raises GitError."""
        clone = self.find_or_make(repo)
        if clone.is_own:
            os.utime(clone.path / "HEAD")
        self.fetch_commits(clone, "submodule", old, new)
        _fetch_contents(clone, [Tips(head=new, base=old)])
        return clone

    def fetch_commits(self, clone: Clone, name: int | Literal["submodule"], *oids: str) -> None:
        """Makes sure the clone has commits that no branch may have, like one a pull request had once. `name` is what
        they are kept under. Raises GitError, and has none of the missing ones then."""
        if missing := [oid for oid in oids if not has_commit(clone, oid)]:
            with self.fetching(clone.repo):
                self._remember(clone.repo)
                _fetch(clone, [f"+{oid}:{REFS}/{name}/commit/{oid}" for oid in missing])

    def prefetch(self, repo: str, pulls: Sequence[PullRef]) -> None:
        """Fetches these pull requests and their base branches, all at once, and forgets every other one. Even those
        with no new commit: their base branch can have got some of theirs. Raises GitError; what was fetched before is
        kept then."""
        clone = self.find_or_make(repo) if pulls else self.find(repo)
        with self.fetching(repo):
            refs = _refs(clone)
            numbers, bases = {str(pull.number) for pull in pulls}, {pull._base_ref for pull in pulls}
            parts = {ref: ref.removeprefix(f"{REFS}/").split("/") for ref in refs}
            _delete_refs(clone, [ref for ref, (number, kind, *_) in parts.items() if number not in numbers or (kind == "base" and ref not in bases)])
            if not pulls:
                return
            self._remember(repo)
            before = _tips(clone, pulls)
            _fetch_contents(clone, [tips for tips in _tips(clone, _fetch_all(clone, pulls)) if tips not in before])

    def forget_others(self, repos: Collection[str], now: float) -> None:
        """Deletes what was fetched for repositories other than those, and gh-tracker's own clones of the ones that
        weren't among them for two weeks, unless an agent's worktree still needs them."""
        listed = {repo.lower() for repo in repos}
        for head in self._own_dir.glob("*/*.git/HEAD"):  # Git never changes it here, so it dates the clone's last use.
            repo = f"{head.parent.parent.name}/{head.parent.name.removesuffix('.git')}"
            if repo in listed and self.find(repo).is_own:
                os.utime(head)
            elif now - head.stat().st_mtime > OWN_KEPT_SECONDS:
                with self.fetching(repo):
                    call(Clone(repo, head.parent, is_own=True), "worktree", "prune", "--expire=now")  # Those deleted by hand.
                    if not any((head.parent / "worktrees").glob("*")):
                        shutil.rmtree(head.parent, ignore_errors=True)
        for repo in self._fetched_repos() - listed:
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

    def head(self, clone: Clone, number: int) -> str | None:
        """The pull request's latest commit when it was last fetched, if it was."""
        return _refs(clone, number).get(PullRef(number, "", "", None)._head_ref)

    def fetched(self, clone: Clone, pull: PullRef) -> Tips | None:
        """The pull request's commits if they are in the clone, at the head GitHub last gave. Whether a later one replaced
        it, or was dropped by a force-push since, only a fetch tells."""
        refs = _refs(clone, pull.number)
        head, base = refs.get(pull._head_ref), refs.get(pull._base_ref)
        if head is None or base is None:
            return None
        return Tips(head, base) if head == pull.head_oid else None

    def fetching(self, repo: str) -> threading.Lock:
        with self._lock:
            return self._locks.setdefault(repo.lower(), threading.Lock())


def resolve_workdir(template: str, repo: str) -> Path | None:
    """Your clone of `repo`: the one named by GHT_WORKDIR, or else one next to it, if there is one. Raises GitError when
    the setting is wrong."""
    if not template:
        return None
    owner, name = repo.split("/", 1)
    try:
        path = Path(template.format(owner=owner, name=name)).expanduser()
    except (KeyError, IndexError, ValueError) as error:
        raise GitError(f"GHT_WORKDIR={template!r} is invalid; use {{owner}} and {{name}}") from error
    if _remotes_for(path, repo):
        return path
    # The clone may use another directory name (e.g. gh-tracker cloned as ghtracker).
    of_fork = None
    if path.parent.is_dir():
        for candidate in sorted(path.parent.iterdir()):
            remotes = _remotes_for(candidate, repo)
            if "origin" in remotes:
                return candidate
            if remotes and of_fork is None:
                of_fork = candidate
    return of_fork


def _remotes_for(folder: Path, repo: str) -> set[str]:
    """The names of a clone's remotes that are `repo` on GitHub; none too when the folder isn't a clone, or is a broken
    one."""
    if not (folder / ".git").exists():
        return set()
    # Git would look for a clone in the parent folders, if it wasn't told where.
    listed = call(Clone(repo, folder), "--git-dir=.git", "config", "--null", "--get-regexp", r"^(remote\..*\.(push)?url|url\..*\.(push)?insteadof)$").stdout.decode(errors="replace")
    settings = [(name, value) for name, separator, value in (entry.partition("\n") for entry in listed.split("\0")) if separator]
    to_fetch, to_push = ({value: name.removeprefix("url.").removesuffix(kind) for name, value in settings if name.startswith("url.") and name.endswith(kind)} for kind in (".insteadof", ".pushinsteadof"))
    # As written, and as your settings change it: they can have a short name for GitHub, or another address to download from.
    return {
        name.removeprefix("remote.").rpartition(".")[0] for name, address in settings
        if name.startswith("remote.") and any(is_on_github(one, repo) for one in {address, rewritten(address, to_fetch), rewritten(address, to_push)})
    }


def _make(clone: Clone) -> None:
    """Bare, and without files' contents. Its commits come with its first pull request. Raises GitError."""
    path = clone.path.with_name(f"{clone.path.name}.new")  # Until it is ready.
    shutil.rmtree(path, ignore_errors=True)
    path.mkdir(parents=True)
    new = replace(clone, path=path)
    git(new, "init", "--quiet", "--bare", "--template=")
    for name, value in (("url", github_url(clone.repo)), ("promisor", "true"), ("partialCloneFilter", "blob:none")):
        git(new, "config", f"remote.origin.{name}", value)
    path.rename(clone.path)


def _with_promisor(clone: Clone) -> Clone:
    """Partial clones fetch from their own remote, by name. Its address is replaced: it can be an SSH one."""
    found = call(clone, "config", "--type=bool", "--get-regexp", r"^remote\..*\.promisor$").stdout.decode().splitlines()
    name = next((line.removesuffix(".promisor true").removeprefix("remote.") for line in found if line.endswith(" true")), None)
    if name is None:
        return clone
    address = git(clone, "config", "--get-all", f"remote.{name}.url").decode().splitlines()[0]
    wanted, settings = https_address(clone, github_url(clone.repo))
    if git(clone, "ls-remote", "--get-url", name).decode().strip() != wanted:
        settings = (f"url.{wanted}.insteadOf={address}",)
    return replace(clone, promisor=name, settings=(*settings, f"remote.{name}.followRemoteHEAD=never"))


def _refs(clone: Clone, number: int | None = None) -> dict[str, str]:
    """What was fetched for one pull request, or for all of them: each ref and its commit."""
    pattern = f"{REFS}/{number}/" if number else f"{REFS}/"
    listed = git(clone, "for-each-ref", "--format=%(refname) %(objectname)", pattern).decode().splitlines()
    return dict((line.split(" ", 1)[0], line.split(" ", 1)[1]) for line in listed)


def _delete_refs(clone: Clone, refs: Sequence[str]) -> None:
    if refs:
        git(clone, "update-ref", "--stdin", stdin="".join(f"delete {ref}\n" for ref in refs).encode())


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
    url = github_url(clone.repo)
    settings = () if clone.promisor else https_address(clone, url)[1]
    source = clone.promisor or url
    git(replace(clone, settings=clone.settings + settings), "fetch", *_FETCH_OPTIONS, source, *refspecs, timeout=FETCH_TIMEOUT)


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
        found = git(clone, "cat-file", "--batch-check", stdin="".join(f"{oid}\n" for oid in needed).encode(), is_local=True).decode().splitlines()
        if missing := [line.split()[0] for line in found if line.endswith(" missing")]:
            # This is how git itself gets them.
            git(
                clone, "-c", "fetch.negotiationAlgorithm=noop", "fetch", *_FETCH_OPTIONS, "--filter=blob:none", "--stdin", clone.promisor,
                stdin="".join(f"{oid}\n" for oid in missing).encode(), timeout=FETCH_TIMEOUT,
            )
    except GitError:
        pass  # Reading them tries again.


def _contents(clone: Clone, head: str, base: str) -> set[str]:
    """Both versions of every file the pull request's commits change, and the settings files that apply."""
    start = merge_base(clone, head, base)
    options = ("diff-tree", "-r", "--raw", "--no-renames", "--no-abbrev", "-z")
    each = "".join(f"{commit.oid}\n" for commit in commits(clone, (start,), head)).encode()
    fields = (git(clone, *options, start, head) + git(clone, *options, "--stdin", "-c", "--root", "--no-commit-id", stdin=each)).split(b"\0")
    result = set()
    for entry in fields[:-1:2]:  # Each is followed by its path.
        words = entry.decode().lstrip(":").split()
        versions = len(words) // 2  # As many modes, then as many hashes, then a status.
        result |= {oid for mode, oid in zip(words[:versions], words[versions : 2 * versions], strict=True) if mode != SUBMODULE and oid != NO_OBJECT}
    for entry in git(clone, "ls-tree", "-r", "-z", start).split(b"\0")[:-1]:
        about, path = entry.split(b"\t", 1)
        if path.rpartition(b"/")[2] == b".gitattributes" or path in (b".lfsconfig", b".gitmodules"):
            result.add(about.split()[2].decode())
    return result
