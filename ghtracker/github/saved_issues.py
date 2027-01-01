"""The saved copies of issues' pages: what GitHub said of each last, saved in the database. Those of the issues on your
lists are read in the background after a fetch, and one is shown when GitHub can't be asked. In a repository with very
many open issues, only those of the issues that need you are."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from itertools import batched
from typing import Any

from ..database import Database
from .command import UNREADABLE, FetchError, Gh
from .completions import ReferenceKind, SavedItem
from .issue import IssueAnswer, IssueDetails, IsPullRequest, ask_about, read_issues, saved_issue
from .issues import ISSUES_ELSEWHERE, YOUR_ISSUES
from .store import Store

_BATCH = 50  # As queries/issue.graphql reads them by id.
_SMALLER_BATCH = 10  # Of one that fails: GitHub gives up after about 10 seconds, which long issues can take together.
_KEPT_SECONDS = timedelta(weeks=2).total_seconds()
_ANSWER_WAIT_SECONDS = 5.0  # Before the saved copy is shown.
_LARGE = 1000  # Open issues of one repository: beyond that, only those that need you are read in the background.

type _Key = tuple[str, int]  # A repository, in lower case, and a number.


@dataclass(frozen=True)
class SavedCopy:
    """Shown in the place of what GitHub has."""

    issue: IssueDetails
    read_at: datetime
    why: str  # Why what GitHub has isn't shown.


class SavedIssues:
    def __init__(self, gh: Gh, store: Store, database: Database, needing_you: Callable[[], Collection[str]]) -> None:
        """`needing_you` gives the ids of the issues that need you."""
        self._needing_you = needing_you
        self._gh = gh
        self._store = store
        self._database = database
        self._reading = threading.Lock()  # One reading in the background at a time.

    def open(self, repo: str, number: int) -> IssueDetails | IsPullRequest | SavedCopy:
        """Asks GitHub, and saves what it answers. With a saved copy, gives that one when GitHub doesn't answer in time, or
        can't be asked. Raises FetchError without one, and when GitHub says that there is nothing there."""
        copy = self._opened(repo, number)
        if copy is None:
            return self._ask(repo, number)
        answer: Future[IssueDetails | IsPullRequest] = Future()

        def ask() -> None:
            """Saves the answer however late it comes."""
            try:
                answer.set_result(self._ask(repo, number))
            except Exception as error:
                answer.set_exception(error)

        threading.Thread(target=ask, name="issue", daemon=True).start()
        try:
            return answer.result(_ANSWER_WAIT_SECONDS)
        except TimeoutError:
            why = f"GitHub didn’t answer within {_ANSWER_WAIT_SECONDS:g} seconds."
        except FetchError as error:
            if error.status == HTTPStatus.NOT_FOUND:
                raise
            why = str(error)
        issue, read_at = copy
        return SavedCopy(issue, read_at, why)

    def of_repository(self, repo: str) -> list[SavedItem]:
        """Its issues as the lists have them, and the saved copies of their pages, but for those that can't be read."""
        listed = [node for (name, _), node in self._listed()[0].items() if name == repo.lower()]
        with self._database.transaction() as db:
            rows = db.execute("SELECT content FROM issue_pages WHERE repo = ? AND digest = ?", (repo, self._digest())).fetchall()
        copies: list[dict[str, Any]] = []
        for (content,) in rows:
            try:
                saved_issue(content)  # Raises when it can't be read.
                copies.append(json.loads(content)["node"])
            except UNREADABLE:
                continue
        return [SavedItem(ReferenceKind.ISSUE, node["number"], node) for node in (*listed, *copies)]

    def read_in_background(self) -> None:
        """Saves the copies of the issues on the lists that have none, or changed there since, and deletes the old ones. Of a
        large repository, only of those that need you."""
        threading.Thread(target=self._read_listed, name="saved-issues", daemon=True).start()

    def _read_listed(self) -> None:
        with self._reading:  # The last one to start sees the latest lists, so it can't be skipped.
            listed, is_complete = self._listed()
            self._prune(listed, is_complete, time.time())
            with self._database.transaction() as db:
                rows = db.execute("SELECT repo, number, listed FROM issue_pages WHERE digest = ?", (self._digest(),)).fetchall()
            read_for = {(repo.lower(), number): digest for repo, number, digest in rows}
            changed = [node for key, node in self._kept_copies(listed).items() if read_for.get(key) != _digest_of(node)]
            for batch in batched(changed, _BATCH):
                if not self._read_batch(batch):
                    return  # The next fetch asks again.

    def _kept_copies(self, listed: Mapping[_Key, dict[str, Any]]) -> Mapping[_Key, dict[str, Any]]:
        """Those of the listed issues whose copies are read in the background."""
        open_issues = Counter(repo for repo, _ in listed)
        large = {repo for repo, count in open_issues.items() if count > _LARGE}
        if not large:
            return listed
        needing_you = set(self._needing_you())
        return {key: node for key, node in listed.items() if key[0] not in large or node["id"] in needing_you}

    def _read_batch(self, batch: Sequence[dict[str, Any]]) -> bool:
        """Reads the pages of these issues, as the lists have them, and saves them as they arrive; in smaller batches those
        that GitHub gives up on together. Returns whether to go on with others: not when GitHub can't be reached, or
        refuses."""
        asked_at = time.time()
        answers: Mapping[str, IssueAnswer] = {}
        try:
            answers, is_cut_short = read_issues(self._gh, [node["id"] for node in batch])
        except FetchError as error:
            if not error.is_given_up:
                return False
            is_cut_short = True
        for node in batch:
            if answer := answers.get(node["id"]):
                self._save(answer, asked_at, node, kept_since=None)
        if not is_cut_short or len(batch) <= _SMALLER_BATCH:
            return True  # What it still gives up on waits for the next fetch, and holds nothing else back.
        left = [node for node in batch if node["id"] not in answers]
        return all(self._read_batch(smaller) for smaller in batched(left, _SMALLER_BATCH))

    def _listed(self) -> tuple[dict[_Key, dict[str, Any]], bool]:
        """The issues on the lists as last fetched, and whether both lists are there, so that one that isn't in them isn't
        open."""
        saved = [self._store.saved(download) for download in (ISSUES_ELSEWHERE, YOUR_ISSUES)]  # Yours count, when in both.
        nodes = [node for one in saved if one for node in one.nodes()]
        return {(node["repository"]["nameWithOwner"].lower(), node["number"]): node for node in nodes}, all(saved)

    def _ask(self, repo: str, number: int) -> IssueDetails | IsPullRequest:
        """Raises FetchError."""
        asked_at = time.time()
        listed = self._listed()[0].get((repo.lower(), number))  # Before GitHub is asked: a fetch can change it meanwhile.
        try:
            found = ask_about(self._gh, repo, number)
        except FetchError as error:
            if error.status == HTTPStatus.NOT_FOUND:
                self._forget(repo, number)
            raise
        if isinstance(found, IsPullRequest):
            return found
        if (found.issue.repo.lower(), found.issue.number) != (repo.lower(), number):  # Renamed or transferred.
            self._forget(repo, number)
        self._save(found, asked_at, listed, kept_since=None if listed else asked_at)
        return found.issue

    def _opened(self, repo: str, number: int) -> tuple[IssueDetails, datetime] | None:
        """The saved copy, if there is one, with when it was read. Its two weeks start again, if they had."""
        with self._database.transaction() as db:
            db.execute("UPDATE issue_pages SET kept_since = ? WHERE repo = ? AND number = ? AND kept_since IS NOT NULL", (time.time(), repo, number))
            row = db.execute("SELECT content, read_at FROM issue_pages WHERE repo = ? AND number = ? AND digest = ?", (repo, number, self._digest())).fetchone()
        try:
            return (saved_issue(row[0]), datetime.fromtimestamp(row[1], UTC)) if row else None
        except UNREADABLE:
            return None

    def _save(self, answer: IssueAnswer, asked_at: float, listed: dict[str, Any] | None, kept_since: float | None) -> None:
        """Unless the copy there was asked for later."""
        issue = answer.issue
        with self._database.transaction() as db:
            db.execute(
                "INSERT INTO issue_pages (repo, number, digest, read_at, listed, kept_since, content) VALUES (?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (repo, number) DO UPDATE SET repo = excluded.repo, digest = excluded.digest, read_at = excluded.read_at,"
                " listed = excluded.listed, kept_since = excluded.kept_since, content = excluded.content WHERE excluded.read_at >= issue_pages.read_at",
                (issue.repo, issue.number, self._digest(), asked_at, None if listed is None else _digest_of(listed), kept_since, answer.content),
            )

    def _forget(self, repo: str, number: int) -> None:
        with self._database.transaction() as db:
            db.execute("DELETE FROM issue_pages WHERE repo = ? AND number = ?", (repo, number))

    def _prune(self, listed: Mapping[_Key, object], is_complete: bool, now: float) -> None:
        """Deletes the copies whose issues left the lists over two weeks ago, and weren't opened since."""
        with self._database.transaction() as db:
            rows = db.execute("SELECT repo, number, kept_since FROM issue_pages").fetchall()
            db.executemany("UPDATE issue_pages SET kept_since = ? WHERE repo = ? AND number = ?", [
                (None if (repo.lower(), number) in listed else kept_since or (now if is_complete else None), repo, number)
                for repo, number, kept_since in rows
            ])
            db.execute("DELETE FROM issue_pages WHERE kept_since < ?", (now - _KEPT_SECONDS,))

    def _digest(self) -> str:
        return self._gh.digest("issue.graphql")


def _digest_of(listed: dict[str, Any]) -> str:
    """Of an issue as the lists have it: another one once anything there changed, which GitHub doesn't always date."""
    return hashlib.sha256(json.dumps(listed, sort_keys=True).encode()).hexdigest()
