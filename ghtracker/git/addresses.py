"""Where repositories and submodules are downloaded from."""

from __future__ import annotations

import posixpath
import re
from urllib.parse import urljoin

from .command import Clone, git


def github_url(repo: str) -> str:
    return f"https://github.com/{repo}.git"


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
