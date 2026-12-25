"""Files kept in Git LFS: finds and downloads them."""

from __future__ import annotations

import os
import re
import threading
from collections.abc import Collection
from dataclasses import dataclass, replace
from pathlib import Path

from .addresses import github_url, https_address
from .command import FETCH_TIMEOUT, OWN_KEPT_SECONDS, Clone, GitError, call, git
from .contents import blob_sizes, settings_in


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
    output = git(clone, "cat-file", "--batch", stdin="".join(f"{oid}\n" for oid in small).encode()) if small else b""
    result = {}
    position = 0
    for oid in small:  # Each is a line that ends with its size, its contents, and a newline.
        start = output.index(b"\n", position) + 1
        position = start + int(output[position:start].split()[2]) + 1
        if match := _POINTER.fullmatch(output, start, position - 1):
            result[oid] = LfsPointer(match[1].decode(), int(match[2]))
    return result


def lfs_address(clone: Clone, commit: str) -> str | None:
    """Where that commit says the repository's Git LFS files are, if not on GitHub."""
    settings = dict(settings_in(clone, commit, ".lfsconfig"))
    return settings.get("lfs.url") or settings.get("remote.origin.lfsurl")


def common_dir(tree: Clone) -> Path:
    """What the worktrees of a repository share: its objects, settings and most refs."""
    return Path(os.fsdecode(git(tree, "rev-parse", "--path-format=absolute", "--git-common-dir")).strip())


def lfs_problem(output: str) -> str:
    if "'lfs' is not a git command" in output:
        return "git-lfs isn't installed. Install it, for example with `brew install git-lfs`."
    lines = [line for line in output.splitlines() if line.lower().startswith(("error", "batch response"))] or output.strip().splitlines()[-1:]
    return re.sub(r"^Error downloading object: .*?(batch re\w+|error \w+)", r"\1", lines[0]) if lines else "git-lfs failed without saying why."


class LfsDownloads:
    """The files downloaded for every repository."""

    def __init__(self, build_dir: Path) -> None:
        self.path = build_dir / "lfs.git"
        self._repository = Clone("", self.path, is_own=True)  # Only for these downloads: Git LFS writes to its repository's settings.
        self._making = threading.Lock()  # That repository.

    def content(self, clone: Clone, pointer: LfsPointer, base: str) -> bytes:
        """What a file kept in Git LFS holds, downloaded unless it is stored already. Its address is only ever the one in
        `base`, a commit of the base branch. Raises GitError."""
        for stored in (common_dir(clone) / pointer.stored_at, self.path / pointer.stored_at):
            if stored.is_file():
                return stored.read_bytes()
        # Not `git lfs fetch`, which looks up every file of the repository.
        result = call(self.repository(clone, base, github_url(clone.repo)), "lfs", "smudge", stdin=pointer.text, timeout=FETCH_TIMEOUT)
        if result.returncode != 0:
            raise GitError(lfs_problem(result.stderr.decode(errors="replace")))
        return result.stdout

    def repository(self, clone: Clone, base: str, url: str) -> Clone:
        """Git LFS's downloads, set to come from where `base` says for the repository at `url`. Raises GitError."""
        address = lfs_address(clone, base)
        if address is not None and not address.startswith("https://"):
            raise GitError(f"Git LFS files are only downloaded over HTTPS, not from {address}.")
        with self._making:
            if not self.path.is_dir():
                self.path.mkdir(parents=True)
                git(self._repository, "init", "--quiet", "--bare", "--template=")
        return replace(self._repository, settings=(*https_address(clone, url)[1], f"remote.origin.url={url}", *([f"lfs.url={address}"] if address else [])))

    def forget_old(self, now: float) -> None:
        """Deletes those downloaded more than two weeks ago."""
        for file in self.path.glob("lfs/**/*"):
            if file.is_file() and now - file.stat().st_mtime > OWN_KEPT_SECONDS:
                file.unlink(missing_ok=True)
