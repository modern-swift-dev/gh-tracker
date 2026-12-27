"""Runs git on a clone."""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from ..commands import run

FETCH_TIMEOUT = 600
_READ_TIMEOUT = 60
MAX_PATHS = 200  # In one command.
OWN_KEPT_SECONDS = 14 * 24 * 60 * 60  # What gh-tracker makes on your disk, once it isn't used.
NO_OBJECT = "0" * 40  # In place of a hash.
SUBMODULE = "160000"  # The mode of one.
ALL_SUBMODULES = "--ignore-submodules=none"  # For diff-tree: your clone's .gitmodules can leave some out.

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
    "core.precomposeUnicode=false",  # On macOS, git would change the names it is given, and not find those files.
)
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


def git(clone: Clone, *arguments: str | bytes, stdin: bytes = b"", timeout: float = _READ_TIMEOUT, is_local: bool = False) -> bytes:
    result = call(clone, *arguments, stdin=stdin, timeout=timeout, is_local=is_local)
    if result.returncode != 0:
        raise GitError(result.stderr.decode(errors="replace").strip() or f"git exited with {result.returncode}")
    return result.stdout


def call(clone: Clone, *arguments: str | bytes, stdin: bytes = b"", timeout: float = _READ_TIMEOUT, is_local: bool = False, objects: Path | None = None, locale: str = "C") -> subprocess.CompletedProcess[bytes]:
    """`is_local` keeps a partial clone from fetching what it lacks. `objects` are another repository's, to read too.
    In the default `locale`, letters with accents are only bytes."""
    settings = [part for setting in (*_SETTINGS, *clone.settings) for part in ("-c", setting)]
    git_dir = ("--git-dir=.",) if clone.is_own else ()  # Your own Git settings can keep it from looking for a bare one.
    environment = {name: value for name, value in os.environ.items() if name not in _DROPPED}
    environment |= {
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "",  # Set but empty: SSH_ASKPASS isn't used either.
        "GIT_ALLOW_PROTOCOL": "https:file",  # SSH could ask for a password or a touch.
        "GIT_OPTIONAL_LOCKS": "0",
        "LC_ALL": locale,
    } | ({"GIT_NO_LAZY_FETCH": "1"} if is_local else {}) | ({"GIT_ALTERNATE_OBJECT_DIRECTORIES": str(objects)} if objects else {})
    try:
        return run(["git", "-C", str(clone.path), *git_dir, *settings, *arguments], stdin, timeout, environment)
    except subprocess.TimeoutExpired as error:
        raise GitError(f"git took more than {timeout:.0f} seconds and was stopped.") from error
    except OSError as error:
        raise GitError(f"Could not run git: {error}") from error


def shown_path(path: str) -> str:
    return path.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def decoded(line: bytes) -> str:
    """Files that aren't UTF-8 are mostly Latin-1, which reads any byte."""
    try:
        return line.decode("utf-8")
    except UnicodeDecodeError:
        return line.decode("latin-1")
