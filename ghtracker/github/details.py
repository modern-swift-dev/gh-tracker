"""What a review page needs of a pull request besides code, cached in build/ too."""

from __future__ import annotations

import json
import threading
from collections.abc import Collection
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

from ..model import MergedPull, PreviousBase, PullRequestDetails, ViewedState, parse_details, parse_merged_from, parse_pull_request
from ..triage import Role, TriagedPR, triage
from .command import UNREADABLE, FetchError, Gh, joined, unreadable
from .store import Store, write

_DETAILS_KEPT_SECONDS = 14 * 24 * 60 * 60
_MERGED_WITHIN = timedelta(minutes=1)  # Some tools move what is based on a branch right before they merge it.


@dataclass(frozen=True)
class DetailedPR:
    """A pull request, with what its review page needs besides code."""

    item: TriagedPR
    details: PullRequestDetails


class Details:
    def __init__(self, gh: Gh, store: Store, cache_dir: Path, long_lived_branches: frozenset[str]) -> None:
        self._gh = gh
        self._store = store
        self._dir = cache_dir / "details"
        self._long_lived_branches = long_lived_branches
        self._lock = threading.Lock()  # One file is written at a time.

    def read(self, repo: str, number: int) -> DetailedPR:
        """Reads one pull request for its review page, on the list or not, open or not. Raises FetchError."""
        owner, name = repo.split("/")
        data, _ = self._gh.graphql("review.graphql", "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={number}")
        try:
            node = data["repository"]["pullRequest"]
            content: dict[str, Any] = {"queries": self._digest(), "details": node, "unlisted": None}
            snapshot = self._store.snapshot()
            if snapshot.find(pull_url(repo, number)) is None:
                nodes, problems = self._store.read([node["id"]], snapshot.viewer)
                if not nodes:
                    raise FetchError(joined(problems) or "GitHub did not say anything about it")
                content["unlisted"] = nodes[node["id"]]
            detailed = self._detailed(repo, number, content)
        except UNREADABLE as error:
            raise unreadable(error) from error
        path = self._path(repo, number)
        with self._lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            write(path, json.dumps(content).encode())
        return detailed

    def cached(self, repo: str, number: int) -> DetailedPR | None:
        """The pull request as last read, if it was."""
        try:
            content = json.loads(self._path(repo, number).read_bytes())
            return self._detailed(repo, number, content) if content["queries"] == self._digest() else None
        except (OSError, *UNREADABLE):
            return None

    def viewed(self, repo: str, number: int) -> dict[str, ViewedState]:
        """Whether you marked each file of the pull request as viewed, by path. Asks GitHub each time. Raises FetchError."""
        owner, name = repo.split("/")
        states: dict[str, ViewedState] = {}
        after: tuple[str, ...] = ()
        while True:
            data, _ = self._gh.graphql("viewed.graphql", "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={number}", *after)
            try:
                files = data["repository"]["pullRequest"]["files"]
                states |= {node["path"]: ViewedState(node["viewerViewedState"]) for node in files["nodes"]}
                if not files["pageInfo"]["hasNextPage"]:
                    return states
                after = ("-f", f"after={files['pageInfo']['endCursor']}")
            except UNREADABLE as error:
                raise unreadable(error) from error

    def merged_from(self, repo: str, base: PreviousBase) -> MergedPull | None:
        """The pull request that was merged from that branch when another one based on it moved, if one was: what was
        merged from it later can have the commits of that other one. Asks GitHub each time. Raises FetchError."""
        owner, name = repo.split("/")
        data, _ = self._gh.graphql("merged-from.graphql", "-f", f"owner={owner}", "-f", f"name={name}", "-f", f"branch={base.branch}")
        try:
            return parse_merged_from(data["repository"]["pullRequests"]["nodes"], base.until + _MERGED_WITHIN)
        except UNREADABLE as error:
            raise unreadable(error) from error

    def prune(self, urls: Collection[str], now: float) -> None:
        """Forgets the pull requests read over two weeks ago, but for those at `urls`."""
        for path in self._dir.glob("*/*/*.json"):
            repo, number = path.parent.relative_to(self._dir), path.stem
            if now - path.stat().st_mtime > _DETAILS_KEPT_SECONDS and pull_url(str(repo), int(number)) not in urls:
                path.unlink()

    def _detailed(self, repo: str, number: int, content: dict[str, Any]) -> DetailedPR:
        details = parse_details(content["details"])
        snapshot = self._store.snapshot()
        item = snapshot.find(pull_url(repo, number))
        if item is None:
            pr = parse_pull_request(content["unlisted"], self._long_lived_branches)
            item = triage(pr, Role.AUTHOR if pr.author_login == snapshot.viewer else Role.PARTICIPANT, snapshot.viewer)
        return DetailedPR(item, details)

    def _path(self, repo: str, number: int) -> Path:
        return self._dir / repo / f"{number}.json"

    def _digest(self) -> str:
        return self._gh.digest("review.graphql", "pulls.graphql")


def pull_url(repo: str, number: int) -> str:
    return f"https://github.com/{repo}/pull/{number}"
