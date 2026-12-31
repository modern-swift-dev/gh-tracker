"""The folders that agents work in."""

from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Collection
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

from .addresses import github_url, https_address, submodule_url
from .clones import REFS, Clones, PullRef, resolve_workdir
from .command import FETCH_TIMEOUT, OWN_KEPT_SECONDS, Clone, GitError, call, git, shown_path
from .history import merge_base
from .lfs import LfsDownloads, common_dir, lfs_address, lfs_pointers, lfs_problem
from .submodules import Module, declared_modules, submodule_commits

_AT_ONCE = 4  # Submodules cloned at the same time.
# Leaves pointers in place of Git LFS's files: its own way would take their address from the pull request.
_WITHOUT_LFS = ("filter.lfs.smudge=", "filter.lfs.process=", "filter.lfs.required=false")
_STARTED = "refs/worktree/gh-tracker"  # The commit that a worktree or a submodule in one was made on. Each has its own.


class Worktrees:
    """Your clones, or else gh-tracker's own worktrees."""

    def __init__(self, workdir_template: str, build_dir: Path, clones: Clones, lfs: LfsDownloads) -> None:
        self._workdir_template = workdir_template
        self._dir = build_dir / "worktrees"
        self._clones = clones
        self._lfs = lfs

    def workdir(self, repo: str, pull: PullRef) -> Path:
        """Where an agent works on the pull request: your clone, or else a new worktree of gh-tracker's own, on its head
        and with all its files. Raises GitError when it can't have one of them."""
        yours = resolve_workdir(self._workdir_template, repo)
        if yours is not None:
            return yours
        clone = self._clones.find_or_make(repo)
        tips = self._clones.pull_now(clone, pull)
        if tips.problem:
            raise GitError(f"Its latest commits can’t be fetched. {tips.problem}")
        return self._add(clone, pull.number, tips.head, merge_base(clone, tips.head, tips.base))

    def default_workdir(self, repo: str, number: int) -> Path:
        """Where an agent works on an issue: your clone, or else a new worktree of gh-tracker's own, on the latest commit
        of the default branch and with all its files. Raises GitError when it can't have one of them."""
        yours = resolve_workdir(self._workdir_template, repo)
        if yours is not None:
            return yours
        clone = self._clones.find_or_make(repo)
        try:
            head = self._clones.default_head(clone)
        except GitError as error:
            raise GitError(f"The default branch’s latest commit can’t be fetched. {error}") from error
        return self._add(clone, number, head, base=head)

    def _add(self, clone: Clone, number: int, head: str, base: str) -> Path:
        """A new worktree of gh-tracker's clone on `head`, named after what it is for. `base` says where submodules and
        Git LFS files come from. Raises GitError, and leaves nothing then."""
        self._dir.mkdir(parents=True, exist_ok=True)
        path = Path(tempfile.mkdtemp(prefix=f"{clone.repo.split('/')[1]}-{number}-", dir=self._dir))
        try:
            with self._clones.fetching(clone.repo):
                git(clone, "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")  # As in any clone: agents count on it.
                git(clone, "worktree", "add", "--quiet", "--detach", "--no-checkout", str(path), head)
            self._check_out(replace(clone, path=path, is_own=False), head, base, github_url(clone.repo))
        except BaseException:  # Also when the server stops.
            try:
                call(clone, "worktree", "remove", "--force", str(path))
            finally:
                shutil.rmtree(path, ignore_errors=True)  # When it wasn't one yet.
            raise
        return path

    def discard(self, workdir: Path) -> None:
        """Deletes a worktree that no agent started in. Your clones are left alone."""
        if workdir.parent != self._dir:
            return
        try:
            call(Clone("", common_dir(Clone("", workdir)), is_own=True), "worktree", "remove", "--force", str(workdir))
        except GitError:
            pass  # What Git knows of it goes when it cleans up.
        shutil.rmtree(workdir, ignore_errors=True)

    def _check_out(self, tree: Clone, commit: str, base: str, url: str) -> None:
        """Fills a new worktree, or a submodule in one, with a commit's files, those in Git LFS and its submodules'
        included. Their addresses are the ones in `base`, never the commit's. Raises GitError."""
        git(replace(tree, settings=(*tree.settings, *_WITHOUT_LFS)), "reset", "--quiet", "--hard", commit, timeout=FETCH_TIMEOUT)
        git(tree, "update-ref", _STARTED, commit)
        git(tree, "config", "credential.https://github.com.helper", "!gh auth git-credential")  # For the agent.
        self._check_out_lfs(tree, commit, base, url)

        links, links_before = submodule_commits(tree, commit), submodule_commits(tree, base)
        known = {module.name: module for module in declared_modules(tree, base)}
        modules = [module for module in declared_modules(tree, commit) if module.path in links]
        urls = {}
        for module in modules:
            before = known.get(module.name)
            if before is None or before.path not in links_before:
                raise GitError(f"Submodule {module.path} can’t be fetched. The base branch doesn’t say where it comes from.")
            urls[module.path] = its_url = submodule_url(before.address, url)
            if its_url is None:
                raise GitError(f"Submodule {module.path} can’t be fetched. {before.address} isn’t an HTTPS address.")
            git(tree, "config", f"submodule.{module.name}.url", its_url)
        if not modules:
            return
        git(tree, "--literal-pathspecs", "submodule", "--quiet", "init", "--", *(module.path for module in modules))

        def fill(module: Module) -> None:
            its_url = urls[module.path]
            assert its_url is not None
            inner = Clone("", tree.path / module.path, promisor="origin", settings=https_address(tree, its_url)[1])
            try:
                git(
                    replace(tree, settings=(*inner.settings, *_WITHOUT_LFS)), "--literal-pathspecs", "submodule", "--quiet", "update", "--init", "--filter=blob:none", "--", module.path,
                    timeout=FETCH_TIMEOUT,
                )
                if (inner.path / ".git").exists():  # Some are left out unless asked for: .gitmodules says so.
                    self._check_out(inner, links[module.path], links_before[known[module.name].path], its_url)
            except GitError as error:
                raise GitError(f"Submodule {module.path} can’t be fetched. {error}") from error

        with ThreadPoolExecutor(max_workers=_AT_ONCE) as pool:
            list(pool.map(fill, modules))

    def _check_out_lfs(self, tree: Clone, commit: str, base: str, url: str) -> None:
        listed = git(tree, "ls-files", "--stage", "-z", "--", ":(attr:filter=lfs)").split(b"\0")[:-1]
        oids = {os.fsdecode(path): about.split()[1].decode() for about, _, path in (entry.partition(b"\t") for entry in listed)}
        pointers = lfs_pointers(tree, set(oids.values()))
        files = {path: pointers[oid] for path, oid in oids.items() if oid in pointers}
        if not files:
            return
        common = common_dir(tree)

        def link() -> list[str]:
            """Puts those already downloaded in place. Returns the others."""
            for pointer in files.values():
                if (downloaded := self._lfs.path / pointer.stored_at).is_file() and not (stored := common / pointer.stored_at).exists():
                    stored.parent.mkdir(parents=True, exist_ok=True)
                    os.link(downloaded, stored)
            return [path for path, pointer in files.items() if not (common / pointer.stored_at).is_file()]

        problem = ""
        if wanted := link():
            lfs = self._lfs.repository(tree, base, url)
            # Only these: any other pointer of the commit, like a test's, may be nowhere, and it stops the rest.
            only = git(lfs, "mktree", "--missing", stdin="".join(f"100644 blob {oid}\t{oid}\n" for oid in {oids[path] for path in wanted}).encode())
            problem = call(lfs, "lfs", "fetch", "origin", only.strip(), timeout=FETCH_TIMEOUT, objects=common / "objects").stderr.decode(errors="replace")
        if left := link():
            others = f" and {len(left) - 1} more" if len(left) > 1 else ""
            raise GitError(f"{shown_path(left[0])}{others} can’t be downloaded from Git LFS. {lfs_problem(problem)}")
        # Git LFS takes pointers that lfs_pointers doesn't, and downloads them as Git writes them: not from where the
        # pull request says.
        tree = replace(tree, settings=(*tree.settings, f"lfs.url={lfs_address(tree, base) or f'{url}/info/lfs'}"))
        # With its hooks, so that what the agent pushes reaches Git LFS too.
        installed = call(replace(tree, settings=(*tree.settings, f"core.hooksPath={common / 'hooks'}")), "lfs", "install", "--local")
        if installed.returncode != 0:
            raise GitError(lfs_problem(installed.stderr.decode(errors="replace")))
        git(tree, "read-tree", "--empty")  # Git then writes every file again: it takes the pointers for up to date.
        git(tree, "reset", "--quiet", "--hard", commit, timeout=FETCH_TIMEOUT)

    def forget_old(self, in_use: Collection[Path], now: float) -> None:
        """Deletes the worktrees made more than two weeks ago, except those in use or with work that is nowhere else."""
        for path in self._dir.glob("*"):
            tree = Clone("", path)
            try:
                if path not in in_use and now - (path / ".git").stat().st_mtime > OWN_KEPT_SECONDS and not _has_work(tree):
                    git(Clone("", common_dir(tree), is_own=True), "worktree", "remove", "--force", str(path))
            except (GitError, OSError):
                pass  # It can't be told: it stays.


def _has_work(tree: Clone) -> bool:
    """Whether a worktree or its submodules have changes that aren't committed, or commits that weren't pushed. A
    branch counts wherever it was made: which worktree it is from can't be told."""
    if git(tree, "status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=none", "--no-renames", is_local=True):
        return True
    been = git(tree, "reflog", "show", "--format=%H", "HEAD", is_local=True).decode().split()  # One can be left without a branch.
    if git(tree, "rev-list", "--max-count=1", "HEAD", *dict.fromkeys(been), "--branches", "--glob=refs/stash*", "--not", "--remotes", f"--glob={REFS}/*", _STARTED, is_local=True):
        return True
    inner = (Clone("", tree.path / path) for path in submodule_commits(tree, "HEAD"))
    return any(_has_work(module) for module in inner if (module.path / ".git").exists())
