"""What a review page needs of a pull request besides code, saved in the database too."""

from __future__ import annotations

import json
import time
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from ..database import Database
from ..model import MergedPull, PreviousBase, PullRequestDetails, ViewedState, parse_details, parse_merged_from, parse_pull_request
from ..triage import Role, TriagedPR, triage
from .command import UNREADABLE, FetchError, Gh, joined, unreadable
from .completions import ReferenceKind, SavedItem
from .store import Store

_DETAILS_KEPT_SECONDS = 14 * 24 * 60 * 60
_MERGED_WITHIN = timedelta(minutes=1)  # Some tools move what is based on a branch right before they merge it.


@dataclass(frozen=True)
class DetailedPR:
    """A pull request, with what its review page needs besides code."""

    item: TriagedPR
    details: PullRequestDetails


@dataclass(frozen=True)
class SavedDetails:
    """A pull request as its review page was last read."""

    detailed: DetailedPR
    read_at: datetime


class Details:
    def __init__(self, gh: Gh, store: Store, database: Database, long_lived_branches: frozenset[str]) -> None:
        self._gh = gh
        self._store = store
        self._database = database
        self._long_lived_branches = long_lived_branches

    def read(self, repo: str, number: int) -> DetailedPR:
        """Reads one pull request for its review page, on the list or not, open or not. Raises FetchError."""
        owner, name = repo.split("/")
        data, _ = self._gh.graphql("review.graphql", "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={number}")
        try:
            node = data["repository"]["pullRequest"]
            content: dict[str, Any] = {"details": node, "unlisted": None}
            snapshot = self._store.snapshot()
            if snapshot.find(pull_url(repo, number)) is None:
                nodes, problems = self._store.read([node["id"]], snapshot.viewer)
                if not nodes:
                    raise FetchError(joined(problems) or "GitHub did not say anything about it")
                content["unlisted"] = nodes[node["id"]]
            detailed = self._detailed(repo, number, content)
        except UNREADABLE as error:
            raise unreadable(error) from error
        with self._database.transaction() as db:
            db.execute("REPLACE INTO details (repo, number, digest, read_at, content) VALUES (?, ?, ?, ?, ?)", (repo, number, self._digest(), time.time(), json.dumps(content)))
        return detailed

    def cached(self, repo: str, number: int) -> DetailedPR | None:
        """The pull request as last read, if it was."""
        saved = self.saved(repo, number)
        return saved.detailed if saved else None

    def saved(self, repo: str, number: int) -> SavedDetails | None:
        """The same, with when that was."""
        with self._database.transaction() as db:
            row = db.execute("SELECT content, read_at FROM details WHERE repo = ? AND number = ? AND digest = ?", (repo, number, self._digest())).fetchone()
        try:
            return SavedDetails(self._detailed(repo, number, json.loads(row[0])), datetime.fromtimestamp(row[1], UTC)) if row else None
        except UNREADABLE:
            return None

    def of_repository(self, repo: str) -> list[SavedItem]:
        """What is saved of its pull requests whose review pages were read, but for what can't be read."""
        with self._database.transaction() as db:
            rows = db.execute("SELECT number, content FROM details WHERE repo = ? AND digest = ?", (repo, self._digest())).fetchall()
        items: list[SavedItem] = []
        for number, content in rows:
            try:
                saved = json.loads(content)
                details, unlisted = saved["details"], saved["unlisted"]
                parse_details(details)  # These raise when it can't be read.
                if unlisted:
                    parse_pull_request(unlisted, self._long_lived_branches)
            except UNREADABLE:
                continue
            items += [SavedItem(ReferenceKind.PULL, number, node) for node in (details, unlisted) if node]
        return items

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
        with self._database.transaction() as db:
            old = db.execute("SELECT repo, number FROM details WHERE read_at < ?", (now - _DETAILS_KEPT_SECONDS,)).fetchall()
            db.executemany("DELETE FROM details WHERE repo = ? AND number = ?", [(repo, number) for repo, number in old if pull_url(repo, number) not in urls])

    def _detailed(self, repo: str, number: int, content: dict[str, Any]) -> DetailedPR:
        details = parse_details(content["details"])
        snapshot = self._store.snapshot()
        item = snapshot.find(pull_url(repo, number))
        if item is None:
            pr = parse_pull_request(content["unlisted"], self._long_lived_branches)
            item = triage(pr, Role.AUTHOR if pr.author_login == snapshot.viewer else Role.PARTICIPANT, snapshot.viewer)
        return DetailedPR(item, details)

    def _digest(self) -> str:
        return self._gh.digest("review.graphql", "pulls.graphql")


def pull_url(repo: str, number: int) -> str:
    return f"https://github.com/{repo}/pull/{number}"
