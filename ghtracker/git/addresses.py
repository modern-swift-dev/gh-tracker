"""Where repositories and submodules are downloaded from."""

from __future__ import annotations

import posixpath
import re
import subprocess
from collections.abc import Mapping
from urllib.parse import urljoin

from ..commands import run
from .command import Clone, git

_HOSTS = ("github.com", "www.github.com", "ssh.github.com")  # The last one is for SSH through the HTTPS port.
_SSH_TIMEOUT = 10
_REMOTE = re.compile(r"(?:(?P<scheme>[\w+]+)://)?(?P<user>[^/@\s]*@)?(?P<host>[^-/:@\s][^/:@\s]*)(?::\d+/|[:/])/*(?P<repo>.+?)(?:\.git)?/?")


def github_url(repo: str) -> str:
    return f"https://github.com/{repo}.git"


def rewritten(address: str, others: Mapping[str, str]) -> str:
    """What Git makes of it: the longest start that `others` has another one for is replaced."""
    start = max(filter(address.startswith, others), key=len, default=None)
    return address if start is None else others[start] + address.removeprefix(start)


def is_on_github(address: str, repo: str) -> bool:
    """Whether that is the address of `repo` there. With SSH, your settings can have another name for github.com: False
    too when SSH can't say where it leads."""
    found = _REMOTE.fullmatch(address)
    if found is None or found["repo"].lower() != repo.lower():
        return False
    if found["host"].lower() in _HOSTS or (found["scheme"] and "ssh" not in found["scheme"]):
        return found["host"].lower() in _HOSTS
    try:
        settings = run(("ssh", "-G", "--", f"{found['user'] or ''}{found['host']}"), timeout=_SSH_TIMEOUT).stdout.decode(errors="replace")  # It connects to nothing.
    except (OSError, subprocess.TimeoutExpired):
        return False
    return any(line == f"hostname {host}" for line in settings.lower().splitlines() for host in _HOSTS)


def https_address(clone: Clone, url: str) -> tuple[str, tuple[str, ...]]:
    """Where to fetch the repository at `url` from, over HTTPS, and the settings it takes."""
    # Your own Git settings can turn GitHub's addresses into SSH ones: this one stays as it is.
    rewritten = git(clone, "ls-remote", "--get-url", url).decode().strip()
    return (rewritten, ()) if rewritten.startswith(("https://", "file://")) else (url, (f"url.{url}.insteadOf={url}",))


def submodule_url(address: str, beside: str) -> str | None:
    """Where to get it over HTTPS, if that is possible. Its address can be given from the one it is used in."""
    if address.startswith(("./", "../")):
        address = urljoin(f"{beside}/", address)
    if repo := github_repo(address, ""):
        return github_url(repo)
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
