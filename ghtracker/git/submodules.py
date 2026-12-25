"""Reads what a commit says of its submodules."""

from __future__ import annotations

import os
from dataclasses import dataclass

from .command import SUBMODULE, Clone, git
from .contents import settings_in


def submodule_addresses(clone: Clone, commit: str) -> dict[str, str]:
    """Where that commit says each submodule comes from, by path."""
    return {module.path: module.address for module in declared_modules(clone, commit)}


@dataclass(frozen=True)
class Module:
    """What .gitmodules says of a submodule."""

    name: str  # Often its first path. It stays when it moves.
    path: str
    address: str


def declared_modules(clone: Clone, commit: str) -> list[Module]:
    paths: dict[str, str] = {}
    addresses: dict[str, str] = {}
    for name, value in settings_in(clone, commit, ".gitmodules"):
        if name.startswith("submodule.") and name.endswith(".path"):
            paths[name.removesuffix(".path")] = value
        elif name.startswith("submodule.") and name.endswith(".url"):
            addresses[name.removesuffix(".url")] = value
    return [Module(name.removeprefix("submodule."), path, addresses[name]) for name, path in paths.items() if name in addresses]


def submodule_commits(clone: Clone, commit: str) -> dict[str, str]:
    """The commit of each submodule, by path."""
    entries = (entry.partition(b"\t") for entry in git(clone, "ls-tree", "-r", "-z", commit).split(b"\0")[:-1])
    return {os.fsdecode(path): about.split()[2].decode() for about, _, path in entries if about.startswith(SUBMODULE.encode())}
