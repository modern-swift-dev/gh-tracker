"""What the tests of the review page share: a running server, real git repositories in place of github.com, and a fake
gh. Tests ask for pages and send actions over HTTP, like a browser would."""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import contextmanager
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from html import escape, unescape
from http.client import HTTPConnection
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.parse import parse_qsl, quote, unquote, urlsplit

from ghtracker.config import ROOT, Config
from ghtracker.database import Database
from ghtracker.github.command import FetchError, Gh
from ghtracker.github.issues import ISSUES_ELSEWHERE, YOUR_ISSUES
from ghtracker.github.store import Download, Store
from ghtracker.issues import Meaning
from ghtracker.notifier import Notifier, NotifierError
from ghtracker.server import TOKEN_HEADER, App, LocalServer, _handler, make_app
from ghtracker.watch import Notification, Watch

from .test_server import _answer, _free_port, _pr_node, _search_data, run, shown_by, wait_for
from .test_triage import ME, STATUSES, asking, commit, hold_today, issue_node, issue_page_node, linked, repository, review, reviews_by, user

Files = dict[str, str | bytes | None]
_MADE = tempfile.TemporaryDirectory()  # The repositories that every test starts with, once one made them.
SAML = "Resource protected by organization SAML enforcement."


def not_answered(status: int, message: str) -> FetchError:
    """How gh says that GitHub answered with an error."""
    return FetchError(f"gh: {message} (HTTP {status})", json.dumps({"message": message, "status": str(status)}).encode())


def person(login: str, name: str = "") -> dict[str, str]:
    """Somebody who can be mentioned, as queries/completions.graphql reads them."""
    return {"login": login, "name": name}


def days_ago(days: float) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds").replace("+00:00", "Z")


def said(who: dict[str, str] | None, days: float = 1) -> dict[str, Any]:
    """What someone wrote so many days ago, as queries/completions.graphql reads it."""
    return {"createdAt": days_ago(days), "author": who}


def opened(who: dict[str, str] | None, days: float = 1, comments: Sequence[dict[str, Any]] = (), reviews: Sequence[dict[str, Any]] = ()) -> dict[str, Any]:
    """A pull request, or an issue when it has no reviews, as who was active is read from it."""
    return said(who, days) | {"comments": {"nodes": list(comments)}, "reviews": {"nodes": list(reviews)}}


def issue_reference(number: int, title: str, state: str = "OPEN", reason: str | None = None, updated: str = "2026-12-01T00:00:00Z") -> dict[str, Any]:
    """An issue to name by its number, as queries/completions.graphql reads it."""
    return {"__typename": "Issue", "number": number, "title": title, "state": state, "stateReason": reason, "updatedAt": updated}


def pull_reference(number: int, title: str, state: str = "OPEN", is_draft: bool = False, updated: str = "2026-12-01T00:00:00Z") -> dict[str, Any]:
    return {"__typename": "PullRequest", "number": number, "title": title, "pullState": state, "isDraft": is_draft, "updatedAt": updated}


def _connection(nodes: Sequence[dict[str, Any]], first: int = 100) -> dict[str, Any]:
    return {"pageInfo": {"hasNextPage": len(nodes) > first}, "nodes": list(nodes[:first])}


class Repo:
    """A repository on the pretend github.com. Pull requests are its refs/pull/<number>/head."""

    def __init__(self, path: Path) -> None:
        """Made when it isn't there."""
        self.path = path
        if not path.exists():
            path.mkdir(parents=True)
            self.git("init", "-q")

    def git(self, *arguments: str, stdin: bytes | None = None) -> str:
        return _run("git", "-C", str(self.path), *arguments, stdin=stdin)

    def commit(self, files: Files, message: str = "Change") -> str:
        """Writes the files (None deletes one) on the current branch. Returns the commit's hash."""
        for name, content in files.items():
            path = self.path / name
            if content is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content.encode() if isinstance(content, str) else content)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.head

    @property
    def head(self) -> str:
        return self.git("rev-parse", "HEAD")

    def commit_aside(self, files: Files, message: str = "Change") -> str:
        """Commits on top of the current branch without moving it, as on a branch of its own. Returns the hash."""
        branch = self.git("branch", "--show-current")
        self.git("switch", "-q", "--detach")
        commit = self.commit(files, message)
        self.git("switch", "-q", branch)
        return commit

    def open_pull(self, number: int, commit: str | None = None) -> str:
        """Points the pull request at the commit, the current one by default. Returns its hash."""
        commit = commit or self.head
        self.git("update-ref", f"refs/pull/{number}/head", commit)
        return commit


def _cut(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Those issues as GitHub answers about them: with the last 5 comments and the first 5 blockers only."""
    return [node | {"comments": {"nodes": node["comments"]["nodes"][-5:]}, "blockedBy": {"nodes": node["blockedBy"]["nodes"][:5]}} for node in deepcopy(nodes)]


def _involves_you(node: dict[str, Any]) -> bool:
    """What `involves:@me` finds, among those of one repository."""
    comments = node["comments"]["nodes"]
    texts = [node["bodyText"], *(comment["bodyText"] for comment in comments)]
    writers = [node["author"], *(comment["author"] for comment in comments), *node["assignees"]["nodes"]]
    return any(who and who["login"] == ME for who in writers) or any(f"@{ME}" in text for text in texts)


def _commented_and_mentioned(node: dict[str, Any]) -> bool:
    """What `commenter:@me mentions:@me` finds."""
    comments = node["comments"]["nodes"]
    texts = [node["bodyText"], *(comment["bodyText"] for comment in comments)]
    return any(comment["author"] == user(ME) for comment in comments) and any(f"@{ME}" in text for text in texts)


class GitHub(Gh):
    """Answers gh's commands about the pull requests in `nodes` and `details`, by number, all in acme/app."""

    def __init__(self) -> None:
        super().__init__(ROOT / "queries")
        self.nodes: dict[int, dict[str, Any]] = {}  # As queries/pulls.graphql reads them.
        self.details: dict[int, dict[str, Any]] = {}  # As queries/review.graphql does.
        self.listed: dict[str, list[int]] = {"author:@me": [], "review-requested:@me": [], "involves:@me": []}
        self.failing_search: str | None = None  # The one it refuses, among those of `listed`.
        self.search_failure = "gh: Bad Gateway (HTTP 502)"  # What gh says of it.
        self.teams: list[str] | None = []  # Yours, in acme; None when it refuses to say.
        self.hidden: str | None = None  # Why pull requests that are listed can't be read, if they can't.
        self.unfound: set[int] = set()  # Those a search finds, but can't be named: GitHub refuses them there already.
        self.unread: dict[int, tuple[str | int, ...]] = {}  # The part it refuses of each pull request, on the list and in the statistics; an empty one for the whole.
        self.history: dict[str, list[dict[str, Any]]] = {}  # What the statistics' searches find, by qualifier: "reviewed-by:@me", "author:@me" and "repo:<name>".
        self.failing_repository: str | None = None  # Whose pull requests it can't search.
        self.sent: list[dict[str, Any]] = []  # What was posted, in order.
        self.down: str | None = None  # Why GitHub can't be reached, if it can't.
        self.reads: list[int] = []  # Pull requests whose details were read.
        self.refusal: str | None = None  # Why it refuses what is posted, if it does.
        self.viewed_files: dict[str, str] = {}  # Each file's viewed state, in the one pull request asked about.
        self.refused: str | None = None  # The one operation of queries/send.graphql it refuses; None for all.
        self.pending: dict[str, Any] | None = None  # The review started there and not submitted.
        self.pending_id = "PRR_0"
        self.refused_runs: dict[int, str] = {}  # Workflow runs it refuses to re-run, and why.
        self.reads_before_rerun_shows = 0  # How many times a pull request's checks are read without those that were just re-run, as GitHub does.
        self.shows_old_failures = False  # Whether they are still there meanwhile.
        self.jobs: dict[int, dict[str, Any]] = {}  # GitHub Actions jobs, by id.
        self.logs: dict[int, bytes | FetchError] = {}  # Their logs, or why gh can't get them.
        self.downloaded: list[int] = []  # Jobs whose logs were asked for.
        self.settings: dict[str, Any] = {"mergeCommitAllowed": True, "squashMergeAllowed": True, "rebaseMergeAllowed": True, "viewerDefaultMergeMethod": "SQUASH", "deleteBranchOnMerge": False}
        self.head_repository: dict[str, Any] = {"id": "R_1", "viewerPermission": "WRITE", "defaultBranchRef": {"name": "main"}}
        self.head_branch: dict[str, Any] = {"refUpdateRule": None, "rules": {"nodes": []}}
        self.stacks: dict[int, list[int]] = {}  # Those it knows, bottom first.
        self.refused_stack: str | None = None  # Why it refuses to change them, if it does.
        self.failed_merge: str | None = None  # Why merging fails, once it was accepted.
        self.lost_answer: str | FetchError | None = None  # What gh says when it loses the answer to what was posted and accepted, if it does.
        self.lost = {"merge-async", "move"}  # What that is about: REST addresses or their ends, operations of queries/send.graphql, and "state", of an issue.
        self.arrives = True  # Whether GitHub did it. Otherwise it never got there.
        self.silences = 0  # How many writes say now which pull requests they keep out of notifications.
        self.on_write: Callable[[], object] = lambda: None  # What comes of what is posted, at once.
        self.meanwhile: Callable[[], object] = lambda: None  # What happens there then.
        self.unreadable: str | None = None  # The one of queries/ it doesn't answer.
        self.reads_before_sent_shows = 0  # How many times what you said is read as it was, after that.
        self.stale_reads = 0  # How many times one issue is read as it was, after something was posted.
        self.bad_gateways = 0  # How many times the reading of one issue fails, before it answers again.
        self.hidden_parents: str | None = None  # Why it leaves the parent out of one issue read again, if it does.
        self.waits: list[float] = []  # What was waited for it to work something out, in seconds.
        self._answered: dict[tuple[str, int], bytes] = {}  # What it said last of one issue.
        self._changes = 0  # How many times something posted changed an issue.
        self.unsaid_bases: str | None = None  # Why it doesn't say what was merged from the branches others are based on, if it doesn't.
        self.says_other_bases = False  # Whether it answers the rest of that question then.
        self.deleted_branches: set[str] = set()  # Those that merged pull requests went into.
        self.pushed_since: str | None = None  # The commit that merged branches are at, if not the one that was merged.
        self.reads_before_merged = 0  # How many times it says that a merge goes on.
        self.reads_before_rebased = 0  # How many times what is left of a stack is read as it was, after that.
        self.rebased: dict[int, dict[str, Any]] = {}
        self._merging = 0
        self.settles: dict[int, dict[str, Any]] = {}  # What it says of a pull request after it was read once more.
        self.pushed_last: str | None = None  # The commit somebody pushes to the pull request right before it is merged.
        self._to_show: list[int] = []  # Runs that are re-run, and don't show it yet.
        self.repositories: dict[str, str] = {}  # What it lists, by name, with your permission there.
        self.issues: dict[str, list[dict[str, Any]]] = {}  # The open ones of each.
        self.issue_pages: dict[tuple[str, int], dict[str, Any]] = {}  # What queries/issue.graphql finds, by repository and number.
        self.repository_ids: dict[str, str] = {}  # GitHub's id of those that were renamed: else it is made of the name.
        self.contributed: list[str] = []  # Those you contributed to lately, by name.
        self.public: dict[str, str] = {}  # Those it knows that you have nothing to do with, by name, with your permission there.
        self.archived: set[str] = set()
        self.without_issues: set[str] = set()  # Those that have them turned off.
        self.refused_by_id: dict[str, str] = {}  # Why it refuses to say anything of one, by name, when asked by its id.
        self.failing_contributed: str | None = None
        self.repository_asks: list[tuple[str, list[str]]] = []  # Each operation of queries/repositories.graphql, with the ids or the name asked.
        self.unlisted_repositories: set[str] = set()  # Those the list leaves out: it says why, not which they are.
        self.refused_repositories: dict[str, str] = {}  # Why it refuses the issues of one.
        self.unread_issues: set[int] = set()  # Those it refuses to read.
        self.pulls: dict[str, list[dict[str, Any]]] = {}  # The pull requests of each that were opened to close issues, as queries/issues.graphql reads them.
        self.refused_pulls: dict[str, str] = {}  # Why it refuses those of one.
        self.unread_pulls: set[int] = set()  # Those it refuses to read.
        self.rendered: list[dict[str, str]] = []  # The Markdown it was asked to render.
        self.unrendered: str | None = None  # Why it refuses to render it, if it does.
        self.unrendered_output: bytes | None = None  # What it answers then, if not the usual.
        self.open_pulls: dict[str, list[dict[str, Any]]] = {}  # The open ones of each, as queries/unpicked.graphql reads them, with their line counts.
        self.refused_open_pulls: dict[str, str] = {}  # Why it refuses the page of those of one.
        self.unread_open_pulls: set[int] = set()  # Those it refuses to read there.
        self.unsized: set[int] = set()  # Those whose line counts it refuses.
        self.open_pull_reads: list[str] = []  # The repository of each page of open pull requests read.
        self.size_reads: list[list[int]] = []  # The numbers of those whose line counts each request asked for.
        self.issue_reads: list[tuple[str, str]] = []  # The repository and direction of each page of issues read.
        self.change_reads: list[str] = []  # The repository of each page of what changed there.
        self.pull_reads: list[str] = []  # The repository of each page of pull requests that changed there.
        self.reads_by_id: list[int] = []  # The numbers of the issues read by id, in order.
        self.page_reads: list[list[int]] = []  # The numbers of the issues whose pages each request read by id.
        self.on_pages_read: Callable[[list[int]], object] = lambda numbers: None  # What happens before that answer arrives.
        self.on_page_read: Callable[[int], object] = lambda number: None  # And before it answers about one issue's page.
        self.on_issues_read: Callable[[], object] = lambda: None  # What happens there once a page was read.
        self.on_list_read: Callable[[], object] = lambda: None  # And once the list of repositories was, before the issues.
        self.involving: list[dict[str, Any]] = []  # The open issues elsewhere that involve you.
        self.failing_issue_search: str | None = None  # Why the search for them fails.
        self.issue_searches: list[str] = []  # What each search for issues looked for.
        self.closed: dict[str, tuple[list[dict[str, Any]], dict[str, Any], str]] = {}  # The issues closed here, by id: where each was, and why.
        self.reopened: set[str] = set()  # The ids of those reopened.
        self.issue_comments: dict[str, list[dict[str, Any]]] = {}  # Those of each issue, by its id, as queries/sent.graphql reads them.
        self.refused_state: str | None = None  # Why it refuses to close or reopen an issue, if it does.
        self.statuses: list[dict[str, Any]] = deepcopy(list(STATUSES))  # Those of every repository.
        self.repository_labels: dict[str, list[str]] = {}  # Those of one, when it hasn't every triage label.
        self.kept_labels: dict[str, str] = {}  # Why it refuses to remove one from an issue, by name.
        self.label_looks: dict[str, tuple[str, str | None]] = {}  # The colour and description of a label, when not the usual ones.
        self.label_lists: list[str] = []  # The repositories asked for all their labels, once per page.
        self.mentionable: dict[str, list[dict[str, str]]] = {}  # Who can be mentioned in each repository.
        self.active_issues: dict[str, list[dict[str, Any]]] = {}  # What was done in each repository, as opened() gives it.
        self.active_pulls: dict[str, list[dict[str, Any]]] = {}
        self.commits: dict[str, list[tuple[dict[str, str] | None, float]]] = {}  # Who made each, how many days ago. Without any, no branch.
        self.conversations: dict[tuple[str, int], list[dict[str, str]]] = {}  # Who takes part in one issue or pull request there.
        self.references: dict[str, list[dict[str, Any]]] = {}  # The issues and pull requests of each.
        self.completion_asks: list[dict[str, str]] = []  # The variables of each question of queries/completions.graphql.
        self.failing_completions: str | None = None  # Why it answers none of those.
        self.on_completions: Callable[[dict[str, str]], object] = lambda variables: None  # What happens before it answers one.
        self.ignores_assignees = False  # As it silently does with an assignment you may not make.
        self.unassignable: set[str] = set()  # Those it silently leaves as they are, when assigned or asked to review.
        self.assignable: dict[str, list[dict[str, str]]] = {}  # Who can be assigned in each repository.
        self.can_assign = True  # Whether you may change the assignees of a pull request.
        self.refused_reviewers: str | None = None  # Why it refuses to ask anybody for a review, if it does.
        self.opened: dict[str, list[dict[str, Any]]] = {}  # Your latest issues in each, newest first, as queries/opened.graphql reads them.
        self.upload_permission = "WRITE"  # Yours, on any repository a file is added for.
        self.uploaded: list[dict[str, str]] = []  # What the address of each file sent said, in order.
        self.uploaded_files: list[tuple[Path, bytes, float]] = []  # Where each was read, what it held, and how long it may take.
        self.failed_upload: FetchError | None = None  # What gh says instead of answering, if it does.
        self.upload_answer: bytes | None = None  # What it answers, if not the usual.
        self.on_upload: Callable[[str], object] = lambda name: None  # What happens while a file is on its way.
        self._issues_lock = threading.Lock()  # Pages are read at the same time.

    def run(self, command: tuple[str, ...], stdin: bytes | None = None, timeout: float = 120) -> bytes:
        if self.down:
            raise FetchError(self.down)
        if any(part.startswith("https://uploads.github.com/") for part in command):
            return self._upload(command, timeout)
        if "markdown" in command:
            return self._markdown(json.loads(stdin or b""))
        if "--method" in command:
            assert self.silences, f"{command} would notify you of what you do"
            return self._post_or_lose(command, json.loads(stdin or b""))
        if "user/teams" in command:
            if self.teams is None:
                raise FetchError("gh: Bad Gateway (HTTP 502)")
            return json.dumps([[{"slug": team, "organization": {"login": "acme"}} for team in self.teams]]).encode()
        if match := re.fullmatch(r"repos/acme/app/stacks\?pull_request=(\d+)", command[-1]):
            return self._stacks_with(int(match[1]))
        if command[-1].endswith("/merge-async/u-1"):
            return self._merge_result()
        if match := re.fullmatch(r"repos/acme/app/actions/jobs/(\d+)(/logs)?", command[-1]):
            return self._job(int(match[1]), command) if match[2] is None else self._log(int(match[1]), command)
        variables = dict(part.split("=", 1) for part in command if "=" in part)
        variables["query"] = next(path.name for path in (ROOT / "queries").iterdir() if path.read_text() == variables["query"])
        if self.unreadable and variables["query"].endswith(self.unreadable):
            raise FetchError("gh: Bad Gateway (HTTP 502)")
        if variables["query"] == "upload.graphql":
            return _answer({"repository": {"databaseId": 4321, "viewerPermission": self.upload_permission}})
        if variables["query"] == "completions.graphql":
            return self._completions({name: value for name, value in variables.items() if name != "query"})
        if variables["query"] == "labels.graphql":
            return self._labels(f"{variables['owner']}/{variables['name']}", int(variables.get("endCursor", "0")))
        if variables["query"].endswith("issue.graphql"):
            if variables["operationName"] == "ById":
                return self._issue_pages_by_id([part.removeprefix("ids[]=") for part in command if part.startswith("ids[]=")])
            self.on_page_read(int(variables["number"]))
            return self._issue_or_pull(f"{variables['owner']}/{variables['name']}", int(variables["number"]))
        if variables["query"].endswith("opened.graphql"):
            assert variables["viewer"] == ME
            return self._opened(f"{variables['owner']}/{variables['name']}")
        if variables["query"].endswith("unpicked.graphql"):
            if variables["operationName"] == "Sizes":
                return self._sizes([part.removeprefix("ids[]=") for part in command if part.startswith("ids[]=")])
            return self._open_pulls(f"{variables['owner']}/{variables['name']}")
        if variables["query"].endswith("repositories.graphql"):
            operation = variables["operationName"]
            asked = [part.removeprefix("ids[]=") for part in command if part.startswith("ids[]=")]
            self.repository_asks.append((operation, [f"{variables['owner']}/{variables['name']}"] if operation == "Named" else asked))
            if operation == "ById":
                return self._repositories_by_id(asked)
            if operation == "Named":
                return self._named_repository(f"{variables['owner']}/{variables['name']}")
            if operation == "Contributed" and self.failing_contributed:
                raise FetchError(self.failing_contributed)
            names = self.repositories if operation == "Accessible" else self.contributed
            return self._repositories(sorted(names), operation, int(variables.get("endCursor", "0")))
        if variables["query"].endswith("issues.graphql"):
            if variables["operationName"] == "One":
                return self._one_issue(f"{variables['owner']}/{variables['name']}", int(variables["number"]))
            if variables["operationName"] == "ById":
                with self._issues_lock:
                    return self._issues_by_id([part.removeprefix("ids[]=") for part in command if part.startswith("ids[]=")])
            if variables["operationName"] == "Changed":
                with self._issues_lock:
                    return self._changed_issues(f"{variables['owner']}/{variables['name']}", variables["since"], variables.get("endCursor"))
            if variables["operationName"] == "ChangedPulls":
                with self._issues_lock:
                    return self._changed_pulls(f"{variables['owner']}/{variables['name']}", int(variables.get("endCursor", "0")))
            if variables["operationName"] != "Repository":
                return self._search_issues(variables["operationName"], variables["q"], int(variables.get("endCursor", "0")))
            with self._issues_lock:
                return self._issues(f"{variables['owner']}/{variables['name']}", variables["direction"], variables.get("endCursor"))
        if variables["query"].endswith("viewed.graphql"):
            start, files = int(variables.get("after", "0")), list(self.viewed_files.items())
            page = {"hasNextPage": start + 2 < len(files), "endCursor": str(start + 2)}
            return _answer({"repository": {"pullRequest": {"files": {"pageInfo": page, "nodes": [{"path": path, "viewerViewedState": state} for path, state in files[start : start + 2]]}}}})
        if variables["query"].endswith("sent.graphql"):
            return self._sent_by_you(variables["id"])
        if variables["query"].endswith("review.graphql"):
            number = int(variables["number"])
            self.reads.append(number)
            if number not in self.details:
                raise FetchError(f"Could not resolve to a PullRequest with the number of {number}.")
            return _answer({"repository": {"pullRequest": self._people_of(number) | self.details[number]}})
        if variables["query"].endswith("merged-from.graphql"):
            merged = [node for _, node in sorted(self.nodes.items(), reverse=True) if node["state"] == "MERGED" and node["headRefName"] == variables["branch"]]
            return _answer({"repository": {"pullRequests": {"nodes": [{name: node[name] for name in ("headRefOid", "mergedAt", "isCrossRepository", "mergeCommit")} for node in merged[:10]]}}})
        if variables["query"].endswith("checks.graphql"):
            return self._checks(int(variables["id"].removeprefix("PR_")), int(variables.get("after", "0")))
        if variables["query"].endswith("merge.graphql"):
            return self._merge_options(self.nodes[int(variables["id"].removeprefix("PR_"))], variables["branch"])
        ids = [part.removeprefix("ids[]=PR_") for part in command if part.startswith("ids[]=")]
        if variables["query"].endswith("merged-base.graphql"):
            if self.unsaid_bases:
                unsaid = json.dumps({"data": {"nodes": [{"id": f"PR_{number}", "baseRef": None} for number in ids]}, "errors": [{"message": self.unsaid_bases}]})
                raise FetchError(self.unsaid_bases, unsaid.encode() if self.says_other_bases else b"")
            return _answer({"nodes": [self._merged_base(self.nodes[int(number)]) for number in ids]})
        if ids and self.hidden:
            raise FetchError(self.hidden, json.dumps({"data": {"nodes": [None] * len(ids)}, "errors": [{"message": self.hidden}]}).encode())
        if ids:
            says_published = "createdAt: publishedAt" in (ROOT / "queries" / "pulls.graphql").read_text()
            answer = _answer({"nodes": [
                _first_checks(self.nodes[int(number)], are_missing=bool(self._to_show) and not self.shows_old_failures) | {"yourReviews": reviews_by(variables["viewer"], self.nodes[int(number)])} for number in ids
            ]})
            if says_published:  # A comment is created when its author starts to write it.
                answer = json.dumps(json.loads(answer, object_hook=lambda node: node | {"createdAt": node["publishedAt"]} if "publishedAt" in node else node)).encode()
            for id in ids:
                self.nodes[int(id)] |= self.settles.pop(int(id), {})
            return _without(json.loads(answer)["data"], ("nodes",), [self.unread.get(int(number)) for number in ids])
        search = variables["q"]
        if self.failing_search and f" {self.failing_search}" in search:
            raise FetchError(self.search_failure)
        if self.failing_repository and f"repo:{self.failing_repository} " in search:
            raise FetchError("gh: Bad Gateway (HTTP 502)")
        if "is:open" not in search:
            nodes = deepcopy(next((nodes for who, nodes in self.history.items() if f" {who} " in search), []))
            return _without(_search_data([*nodes]), ("search", "nodes"), [self.unread.get(int(node["url"].split("/")[-1])) for node in nodes])
        found = next((numbers for who, numbers in self.listed.items() if f" {who}" in search), [])
        return _without(_search_data([{"id": f"PR_{number}"} for number in found]), ("search", "nodes"), [() if number in self.unfound else None for number in found])

    def wait(self, seconds: float) -> None:
        self.waits.append(seconds)

    def _markdown(self, body: dict[str, str]) -> bytes:
        """Renders a paragraph, as GitHub does of plain text. It posts nothing, so it notifies nobody."""
        self.rendered.append(body)
        if self.unrendered:
            output = json.dumps({"message": self.unrendered, "status": "403"}).encode() if self.unrendered_output is None else self.unrendered_output
            raise FetchError(f"gh: {self.unrendered} (HTTP 403)", output)
        return f'<p dir="auto">{escape(body["text"])}</p>'.encode()

    def _issue_or_pull(self, repo: str, number: int) -> bytes:
        found = self.issue_pages.get((repo, number))
        if found:
            return _answer({"viewer": {"login": ME}, "repository": {"issueOrPullRequest": found | self._asked_of_an_issue(found)}})
        reason = f"Could not resolve to an issue or pull request with the number of {number}."
        error = {"type": "NOT_FOUND", "path": ["repository", "issueOrPullRequest"], "message": reason}
        raise FetchError(f"gh: {reason}", json.dumps({"data": {"repository": {"issueOrPullRequest": None}}, "errors": [error]}).encode())

    def _asked_of_an_issue(self, found: dict[str, Any]) -> dict[str, Any]:
        """What GitHub answers about an issue only. It says of every comment who may edit it: a test that doesn't care gets
        one that nobody here may."""
        if found["__typename"] != "Issue":
            return {}
        unsaid = {"body": "", "viewerCanUpdate": False, "viewerDidAuthor": False}
        said = [comment and {"databaseId": at} | unsaid | comment for at, comment in enumerate(found["comments"]["nodes"], 1)]
        return {
            "id": f"I_{found['repository']['nameWithOwner']}_{found['number']}",
            "repository": found["repository"] | {"planningStatuses": {"nodes": self.statuses}},
            "comments": found["comments"] | {"nodes": said},
        }

    def _issue_pages_by_id(self, ids: list[str]) -> bytes:
        """Those of issue_pages; of the others, it says that there is no such thing."""
        numbers = [int(id.rpartition("_")[2]) for id in ids]
        self.page_reads.append(numbers)
        nodes: list[dict[str, Any] | None] = []
        errors = []
        for at, id in enumerate(ids):
            repo, _, number = id.removeprefix("I_").rpartition("_")
            found = self.issue_pages.get((repo, int(number)))
            nodes.append(found and found | self._asked_of_an_issue(found))
            if not found:
                errors.append({"type": "NOT_FOUND", "path": ["nodes", at], "message": f"Could not resolve to a node with the global id of '{id}'"})
        answer = json.dumps({"data": {"viewer": {"login": ME}, "nodes": nodes}} | ({"errors": errors} if errors else {})).encode()
        self.on_pages_read(numbers)
        if errors:
            raise FetchError(f"gh: {errors[0]['message']}", answer)
        return answer

    def _labels(self, repo: str, start: int) -> bytes:
        """A page of 100, by name."""
        self.label_lists.append(repo)
        if repo not in self.repositories | self.public:
            reason = f"Could not resolve to a Repository with the name '{repo}'."
            raise FetchError(f"gh: {reason}", json.dumps({"data": {"repository": None}, "errors": [{"type": "NOT_FOUND", "path": ["repository"], "message": reason}]}).encode())
        names = sorted(self.repository_labels.get(repo, [meaning.value for meaning in Meaning if meaning is not Meaning.TRIAGED]), key=str.lower)
        nodes = [dict(zip(("name", "color", "description"), (name, *self.label_looks.get(name, ("0e8a16", None))))) for name in names[start : start + 100]]
        page = {"hasNextPage": start + 100 < len(names), "endCursor": str(start + 100)}
        permission = (self.repositories | self.public)[repo]
        return _answer({"repository": {"id": self.repository_id(repo), "viewerPermission": permission, "labels": {"pageInfo": page, "nodes": nodes}}})

    def _completions(self, asked: dict[str, str]) -> bytes:
        self.completion_asks.append(asked)
        self.on_completions(asked)
        if self.failing_completions:
            raise FetchError(f"gh: {self.failing_completions}")
        if asked["operationName"] == "Titled":
            repo, words = re.fullmatch(r"repo:(\S+) in:title (.+)", asked["q"]).groups()  # type: ignore[union-attr]
            titled = [node for node in self.references.get(repo, []) if set(words.split()) <= set(re.findall(r"\w+", node["title"].lower()))]  # Whole words only.
            return _answer({"search": _connection(titled, 10)})
        repo = f"{asked['owner']}/{asked['name']}"
        if repo not in self.repositories:
            reason = f"Could not resolve to a Repository with the name '{repo}'."
            raise FetchError(f"gh: {reason}", json.dumps({"data": {"repository": None}, "errors": [{"type": "NOT_FOUND", "path": ["repository"], "message": reason}]}).encode())
        known = self.references.get(repo, [])
        match asked["operationName"]:
            case "Recent":
                newest = sorted(known, key=lambda node: str(node["updatedAt"]), reverse=True)
                return _answer({"repository": {name: _connection([node for node in newest if node["__typename"] == kind]) for name, kind in (("issues", "Issue"), ("pullRequests", "PullRequest"))}})
            case "Numbered":
                found = next((node for node in known if node["number"] == int(asked["number"])), None)
                return _answer({"repository": {"issueOrPullRequest": found}}) if found else self._without_number({}, int(asked["number"]))
            case "InIssues":
                return _answer({"repository": {"issues": {"nodes": [{name: value for name, value in node.items() if name != "reviews"} for node in self.active_issues.get(repo, [])]}}})
            case "InPulls":
                return _answer({"repository": {"pullRequests": {"nodes": self.active_pulls.get(repo, [])}}})
            case "InCommits":
                commits = [{"committedDate": days_ago(days), "author": {"user": who}} for who, days in self.commits.get(repo, [])]
                return _answer({"repository": {"defaultBranchRef": {"target": {"history": {"nodes": commits}}} if commits else None}})
            case "InConversation":
                conversation = self.conversations.get((repo, int(asked["number"])))
                if conversation is None:
                    return self._without_number({}, int(asked["number"]))
                return _answer({"repository": {"issueOrPullRequest": {"participants": {"nodes": conversation}}}})
            case "Mentionable" | "Assignable" as operation:
                known_people, connection = (self.mentionable, "mentionableUsers") if operation == "Mentionable" else (self.assignable, "assignableUsers")
                text = asked["q"].lower()
                people = [one for one in known_people.get(repo, []) if text in one["login"].lower() or text in one["name"].lower()]
                return _answer({"repository": {connection: _connection(people, 10)}})
            case "CanBeAssigned":
                assignable = self.assignable.get(repo, [])
                answers = {}
                for at in range(10):  # Only the first 10 logins of each count, and none finds anybody.
                    logins = asked[f"l{at}"].lower().split(",")[:10]
                    of_these = [one for one in assignable if not asked[f"l{at}"] or one["login"].lower() in logins]
                    answers[f"l{at}"] = {"nodes": [{"login": one["login"]} for one in of_these[:10]]}
                return _answer({"repository": answers})
        raise AssertionError(f"Unknown operation: {asked}")

    def _people_of(self, number: int) -> dict[str, Any]:
        """Who queries/review.graphql says is assigned and asked to review, and what you may do about it."""
        node = self.nodes.get(number, {})
        asked = [request["requestedReviewer"] for request in node.get("reviewRequests", {"nodes": []})["nodes"]]
        return {
            "repository": {"viewerPermission": self.repositories.get("acme/app", "WRITE")},
            "viewerCanAssign": self.can_assign,
            "assignees": node.get("assignees", {"nodes": []}),
            "reviewRequests": {"nodes": [{"requestedReviewer": _with_combined_slug(reviewer)} for reviewer in asked]},
        }

    def _without_number(self, repository: dict[str, Any], number: int) -> bytes:
        """As GitHub says that there is no issue or pull request of that number, beside the rest."""
        reason = f"Could not resolve to an issue or pull request with the number of {number}."
        error = {"type": "NOT_FOUND", "path": ["repository", "issueOrPullRequest"], "message": reason}
        raise FetchError(f"gh: {reason}", json.dumps({"data": {"repository": repository | {"issueOrPullRequest": None}}, "errors": [error]}).encode())

    def _opened(self, repo: str) -> bytes:
        """What was opened last can take a while to show."""
        nodes = self.opened.get(repo, [])
        if self.reads_before_sent_shows > 0 and self.sent:
            self.reads_before_sent_shows -= 1
            nodes = nodes[1:]
        return _answer({"repository": {"issues": {"nodes": nodes[:20]}}})

    def open_issue(self, repo: str, title: str, body: str, labels: Sequence[str] = ()) -> int:
        """One that you opened there, on the list and with a page. Returns its number."""
        number = 1 + max((node["number"] for node in [*self.issues.get(repo, []), *self.involving] if node["repository"]["nameWithOwner"] == repo), default=0)
        node = issue_node(number, *labels, repo=repo, title=title, bodyText=body, author=user(ME), createdAt="2026-12-30T10:00:00Z", updated="2026-12-30T10:00:00Z")
        (self.issues.setdefault(repo, []) if self.repositories.get(repo) == "ADMIN" else self.involving).append(node)
        self.issue_pages[(repo, number)] = issue_page_node(number, repo, title=title, body=body, bodyHTML=f"<p>{body}</p>", viewerCanUpdate=True, author=user(ME), labels=deepcopy(node["labels"]))
        self.opened.setdefault(repo, []).insert(0, {"id": node["id"], "number": number, "title": title, "body": body})
        self._touch(repo, number)
        return number

    def find_issue(self, repo: str, number: int) -> dict[str, Any] | None:
        """Open or closed, as it was added."""
        known = [*self.issues.get(repo, []), *self.involving, *(node for _, node, _ in self.closed.values())]
        return next((node for node in known if (node["repository"]["nameWithOwner"], node["number"]) == (repo, number)), None)

    def _one_issue(self, repo: str, number: int) -> bytes:
        if self.bad_gateways:
            self.bad_gateways -= 1
            raise FetchError("gh: Bad Gateway (HTTP 502)")
        if self.stale_reads and self.sent:
            self.stale_reads -= 1
            return self._answered[repo, number]
        node = self.find_issue(repo, number)
        if node is None:
            raise _refused(f"Could not resolve to an issue or pull request with the number of {number}.")
        closed = self.closed.get(node["id"])
        state = {"state": "CLOSED", "stateReason": closed[2]} if closed else {"state": "OPEN", "stateReason": "REOPENED" if node["id"] in self.reopened else None}
        issue = self._said_of([node])[0] | state
        if self.hidden_parents:
            error = {"message": self.hidden_parents, "path": ["repository", "issue", "parent"]}
            raise FetchError(f"gh: {self.hidden_parents}", json.dumps({"data": {"repository": {"issue": issue | {"parent": None}}}, "errors": [error]}).encode())
        self._answered[repo, number] = _answer({"repository": {"issue": issue}})
        return self._answered[repo, number]

    def comment_on_issue(self, repo: str, number: int, author: str, body: str) -> None:
        """Adds a comment, on the list and on the issue's page."""
        node = self.find_issue(repo, number)
        assert node is not None
        said = self.issue_comments.setdefault(node["id"], [])
        id = 700 + len(said)
        at, url = f"2026-12-20T12:{id % 60:02}:00Z", f"https://github.com/{repo}/issues/{number}#issuecomment-{id}"
        said.append({"id": f"IC_{id}", "author": user(author), "body": body})
        node["comments"]["nodes"].append({"author": user(author), "bodyText": body, "createdAt": at, "url": url})
        self._touch(repo, number)
        if page := self.issue_pages.get((repo, number)):
            may = {"viewerCanUpdate": author == ME or page["repository"]["viewerPermission"] == "ADMIN", "viewerDidAuthor": author == ME}
            page["comments"]["nodes"].append({"databaseId": id, "author": user(author), "body": body, "bodyHTML": f"<p>{body}</p>", "createdAt": at, "url": url} | may)
            page["comments"]["totalCount"] += 1

    def _edit_issue(self, path: str, repo: str, number: int, texts: dict[str, str]) -> bytes:
        self.sent.append({"path": path} | texts)
        node, page = self.find_issue(repo, number), self.issue_pages[(repo, number)]
        for field, text in texts.items():
            page[field] = text
            if field == "body":
                page["bodyHTML"] = f"<p>{text}</p>"
            if node:
                node["bodyText" if field == "body" else field] = text
        self._touch(repo, number)
        return b"{}"

    def _touch(self, repo: str, number: int) -> None:
        """As GitHub does of an issue that something posted changed."""
        at = self._next_date()
        for node in self._copies(repo, number):
            node["updatedAt"] = at

    def _next_date(self) -> str:
        self._changes += 1
        return f"2026-12-31T12:{self._changes // 60:02}:{self._changes % 60:02}Z"

    def _edit_comment(self, path: str, repo: str, id: int, body: str) -> bytes:
        self.sent.append({"path": path, "body": body})
        for (of, number), page in self.issue_pages.items():
            for comment in page.get("comments", {}).get("nodes", []):
                if of == repo and comment.get("databaseId") == id:
                    comment |= {"body": body, "bodyHTML": f"<p>{body}</p>"}
                    for said in (self.find_issue(repo, number) or {}).get("comments", {}).get("nodes", []):
                        if said["url"] == comment["url"]:
                            said["bodyText"] = body
                    self._touch(repo, number)
                    return b"{}"
        raise FetchError("gh: Not Found (HTTP 404)", json.dumps({"message": "Not Found"}).encode())

    def _change_issue(self, repo: str, number: int, state: str, reason: str) -> bytes:
        """As GitHub's REST API closes or reopens one, which moves its status."""
        if self.refused_state:
            raise FetchError("gh: Forbidden (HTTP 403)", json.dumps({"message": self.refused_state}).encode())
        self.sent.append({"path": f"repos/{repo}/issues/{number}", "state": state, "state_reason": reason})
        self._set_state(repo, number, state, reason.upper())
        if any(node.get("status") for node in self._copies(repo, number)):
            name = {"completed": "Done", "not_planned": "Not planned", "reopened": "Backlog"}[reason]
            self._give_status(repo, number, next(status for status in self.statuses if status["name"] == name))
        self._touch(repo, number)
        return b"{}"

    def _set_status(self, issue_id: str, status_id: str, duplicate_id: str | None) -> None:
        """As GitHub's GraphQL API does, which closes or reopens the issue when the status calls for it."""
        repo, _, number = issue_id.removeprefix("I_").rpartition("_")
        status = next(status for status in self.statuses if status["id"] == status_id)
        key, is_open = status["category"]["key"], status["category"]["state"] == "OPEN"
        assert (key == "duplicate") == (duplicate_id is not None), status
        node = self.find_issue(repo, int(number))
        was_open = node is not None and node["id"] not in self.closed
        if page := self.issue_pages.get((repo, int(number))):
            was_open = page["state"] == "OPEN"
        if not is_open:
            reason = {"completed": "COMPLETED", "not_planned": "NOT_PLANNED", "duplicate": "DUPLICATE"}[key]
            self._set_state(repo, int(number), "closed", reason)
        elif not was_open:
            self._set_state(repo, int(number), "open", "REOPENED")
        self._give_status(repo, int(number), status)
        if duplicate_id and page:
            of, _, other = duplicate_id.removeprefix("I_").rpartition("_")
            found = self.issue_pages[(of, int(other))]
            page["duplicateOf"] = {"id": duplicate_id, "number": int(other), "title": found["title"], "url": found["url"], "repository": {"nameWithOwner": of}}
        self._touch(repo, int(number))

    def _give_status(self, repo: str, number: int, status: dict[str, Any]) -> None:
        for node in self._copies(repo, number):
            node["status"] = status

    def _set_state(self, repo: str, number: int, state: str, reason: str) -> None:
        """A closed one leaves its list, and comes back once it is open. What GitHub says of those related to it follows, but
        not the date they changed."""
        node = self.find_issue(repo, number)
        if node and (node["id"] in self.closed) != (state == "closed"):
            self._tell_related(node, state.upper())
        if node and state == "closed":
            where = self.closed[node["id"]][0] if node["id"] in self.closed else next(nodes for nodes in (*self.issues.values(), self.involving) if node in nodes)
            if node in where:
                where.remove(node)
            self.closed[node["id"]] = (where, node, reason)
        elif node:
            if closed := self.closed.pop(node["id"], None):
                closed[0].append(node)
            self.reopened.add(node["id"])
        if page := self.issue_pages.get((repo, number)):
            page |= {"state": state.upper(), "stateReason": reason, "duplicateOf": None}

    def _tell_related(self, changed: dict[str, Any], state: str) -> None:
        known = self._known_issues()
        for node in known:
            for blocker in node["blockedBy"]["nodes"]:
                if blocker["url"] == changed["url"] and blocker["state"] != state:
                    blocker["state"] = state
                    node["issueDependenciesSummary"] = {"blockedBy": node["issueDependenciesSummary"]["blockedBy"] + (1 if state == "OPEN" else -1)}
        if parent := changed["parent"]:
            now = parent["subIssuesSummary"] | {"completed": parent["subIssuesSummary"]["completed"] + (1 if state == "CLOSED" else -1)}
            for node in known:
                if node["url"] == parent["url"]:
                    node["subIssuesSummary"] = now
                if node["parent"] and node["parent"]["url"] == parent["url"]:
                    node["parent"] = node["parent"] | {"subIssuesSummary": now}

    def _known_issues(self) -> list[dict[str, Any]]:
        """As the lists read them, open or closed."""
        return [*(node for nodes in self.issues.values() for node in nodes), *self.involving, *(node for _, node, _ in self.closed.values())]

    def change_pull(self, repo: str, number: int, *closes: dict[str, Any], is_open: bool = True) -> None:
        """Somebody opens, edits, reopens or closes a pull request, which says that it closes those issues. They say it too
        while it's open, but not that they changed."""
        pull = linked(number, repo=repo, kind="pull")
        others = [other for other in self.pulls.get(repo, []) if other["url"] != pull["url"]]
        self.pulls[repo] = [{"url": pull["url"], "updatedAt": self._next_date(), "closingIssuesReferences": {"nodes": [{"id": node["id"]} for node in closes]}}, *others]
        for node in self._known_issues():
            said = [other for other in node["closedByPullRequestsReferences"]["nodes"] if other["url"] != pull["url"]]
            node["closedByPullRequestsReferences"] = {"nodes": [*said, pull] if is_open and node in closes else said}

    def close_issue(self, repo: str, number: int) -> None:
        """Somebody does."""
        self._set_state(repo, number, "closed", "COMPLETED")
        self._touch(repo, number)

    def reopen_issue(self, repo: str, number: int) -> None:
        self._set_state(repo, number, "open", "REOPENED")
        self._touch(repo, number)

    def change_issue(self, repo: str, number: int, **changes: Any) -> None:
        """Somebody does, at a date of its own, as everything that changes one from then on."""
        for node in self._copies(repo, number):
            node |= changes
        self._touch(repo, number)

    def _copies(self, repo: str, number: int) -> list[dict[str, Any]]:
        """The issue as the list reads it and as its page does, those there are."""
        return [node for node in (self.find_issue(repo, number), self.issue_pages.get((repo, number))) if node]

    def label_issue(self, repo: str, number: int, name: str) -> None:
        for node in self._copies(repo, number):
            if name not in (label["name"] for label in node["labels"]["nodes"]):
                node["labels"] = {"nodes": [*node["labels"]["nodes"], {"name": name, "color": self.label_looks.get(name, ("0e8a16", None))[0]}]}

    def unlabel_issue(self, repo: str, number: int, name: str) -> None:
        for node in self._copies(repo, number):
            node["labels"] = {"nodes": [label for label in node["labels"]["nodes"] if label["name"] != name]}

    def _label(self, path: str, repo: str, number: int, name: str | None, body: dict[str, Any]) -> bytes:
        """`name` is the label to remove; without one, those of `body` are added."""
        if name is None:
            self.sent.append({"path": path} | body)
            before = [node["labels"] for node in self._copies(repo, number)]
            for added in body["labels"]:
                self.label_issue(repo, number, added)
            if [node["labels"] for node in self._copies(repo, number)] != before:
                self._touch(repo, number)
            return b"[]"
        if name in self.kept_labels:
            raise FetchError("gh: Forbidden (HTTP 403)", json.dumps({"message": self.kept_labels[name]}).encode())
        if not any(name in (label["name"] for label in node["labels"]["nodes"]) for node in self._copies(repo, number)):
            raise not_answered(404, "Label does not exist")
        self.sent.append({"path": path, "method": "DELETE"})
        self.unlabel_issue(repo, number, name)
        self._touch(repo, number)
        return b"[]"

    def _request_reviews(self, path: str, number: int, method: str, logins: list[str]) -> bytes:
        if self.refused_reviewers and method == "POST":
            raise FetchError("gh: Unprocessable Entity (HTTP 422)", json.dumps({"message": self.refused_reviewers}).encode())
        self.sent.append({"path": path} | ({"method": method} if method != "POST" else {}) | {"reviewers": logins})
        named = {login for login in logins if login not in self.unassignable}
        asked = [request for request in self.nodes[number]["reviewRequests"]["nodes"] if request["requestedReviewer"].get("login") not in named]
        if method == "POST":
            asked += [{"requestedReviewer": user(login)} for login in logins if login in named]
        self.nodes[number]["reviewRequests"] = {"nodes": asked}
        users = [{"login": request["requestedReviewer"]["login"]} for request in asked if request["requestedReviewer"].get("login")]
        return json.dumps({"requested_reviewers": users}).encode()

    def _assign(self, path: str, repo: str, number: int, method: str, logins: list[str]) -> bytes:
        self.sent.append({"path": path, "method": method, "assignees": logins})
        nodes = self._copies(repo, number)
        if not nodes and repo == "acme/app" and number in self.nodes:  # A pull request's.
            self.nodes[number].setdefault("assignees", {"nodes": []})
            nodes = [self.nodes[number]]
        before = [node["assignees"] for node in nodes]
        now: list[str] = []
        for node in nodes:
            now = [assignee["login"] for assignee in node["assignees"]["nodes"]]
            if not self.ignores_assignees:
                changed = [login for login in logins if login not in self.unassignable]
                now = [login for login in now if login not in changed] + (changed if method == "POST" else [])
            node["assignees"] = {"nodes": [{"login": login} for login in now]}
        if [node["assignees"] for node in nodes] != before:
            self._touch(repo, number)
        return json.dumps({"assignees": [{"login": login} for login in now]}).encode()

    def repository_id(self, name: str) -> str:
        return self.repository_ids.get(name, f"R_{name}")

    def _permission(self, name: str) -> str:
        return self.repositories.get(name) or self.public.get(name, "READ")

    def _repository(self, name: str) -> dict[str, Any]:
        """As queries/repositories.graphql reads one."""
        return {
            "id": self.repository_id(name), "nameWithOwner": name, "viewerPermission": self._permission(name),
            "isArchived": name in self.archived, "hasIssuesEnabled": name not in self.without_issues,
            "issues": {"totalCount": len(self.issues.get(name, []))},
            "latest": {"nodes": [{"updatedAt": node["updatedAt"]} for node in self._by_change(name)[-1:]]},
            "latestPull": {"nodes": [{"updatedAt": pull["updatedAt"]} for pull in sorted((*self.pulls.get(name, []), *self.open_pulls.get(name, [])), key=lambda pull: pull["updatedAt"])[-1:]]},
        }

    def _open_pulls(self, repo: str) -> bytes:
        """The 100 updated last, without their line counts."""
        self.open_pull_reads.append(repo)
        if reason := self.refused_open_pulls.get(repo):
            raise FetchError(f"gh: {reason}", json.dumps({"data": {"repository": None}, "errors": [{"message": reason, "path": ["repository"]}]}).encode())
        latest = sorted(self.open_pulls.get(repo, []), key=lambda pull: pull["updatedAt"], reverse=True)
        nodes = [{name: value for name, value in pull.items() if name not in ("additions", "deletions")} for pull in latest[:100]]
        refused = [() if pull["number"] in self.unread_open_pulls else None for pull in latest[:100]]
        page = {"pageInfo": {"hasNextPage": len(latest) > 100}, "nodes": nodes}
        return _without({"repository": {"pullRequests": page}}, ("repository", "pullRequests", "nodes"), refused)

    def _sizes(self, ids: list[str]) -> bytes:
        known = {pull["id"]: pull for pulls in self.open_pulls.values() for pull in pulls}
        self.size_reads.append([known[id]["number"] for id in ids])
        nodes = [{name: known[id][name] for name in ("id", "additions", "deletions")} for id in ids]
        return _without({"nodes": nodes}, ("nodes",), [() if known[id]["number"] in self.unsized else None for id in ids])

    def _repositories(self, names: list[str], operation: str, start: int) -> bytes:
        """A page of those you may access, or contributed to. The first leaves out what can't be followed, as asked."""
        connection = "repositories" if operation == "Accessible" else "repositoriesContributedTo"
        if operation == "Accessible":
            names = [name for name in names if name not in self.archived | self.without_issues]
        shown = names[start : start + 100]
        page = {"hasNextPage": start + 100 < len(names), "endCursor": str(start + 100)}
        refused = [() if name in self.unlisted_repositories else None for name in shown]
        self.on_list_read()
        return _without({"viewer": {connection: {"pageInfo": page, "nodes": [self._repository(name) for name in shown]}}}, ("viewer", connection, "nodes"), refused)

    def _repositories_by_id(self, ids: list[str]) -> bytes:
        names = {self.repository_id(name): name for name in (*self.public, *self.repositories, *self.contributed)}
        nodes: list[dict[str, Any] | None] = []
        errors = []
        for at, id in enumerate(ids):
            name = names.get(id)
            if name is None:
                errors.append({"type": "NOT_FOUND", "path": ["nodes", at], "message": f"Could not resolve to a node with the global id of '{id}'"})
            elif reason := self.refused_by_id.get(name):
                errors.append({"type": "FORBIDDEN", "path": ["nodes", at], "message": reason})
                name = None
            nodes.append(None if name is None else self._repository(name))
        answer = json.dumps({"data": {"nodes": nodes}} | ({"errors": errors} if errors else {})).encode()
        if errors:
            raise FetchError(f"gh: {errors[0]['message']}", answer)
        return answer

    def _named_repository(self, name: str) -> bytes:
        found = next((known for known in (*self.public, *self.repositories, *self.contributed) if known.lower() == name.lower()), None)
        if found is None:
            reason = f"Could not resolve to a Repository with the name '{name}'."
            raise FetchError(f"gh: {reason}", json.dumps({"data": {"repository": None}, "errors": [{"type": "NOT_FOUND", "path": ["repository"], "message": reason}]}).encode())
        return _answer({"repository": self._repository(found)})

    def _said_of(self, nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Those issues as GitHub answers about them, which says of each repository what it is now."""
        return [node | {"repository": node["repository"] | {"id": self.repository_id(name), "viewerPermission": self._permission(name)}} for node in _cut(nodes) for name in (node["repository"]["nameWithOwner"],)]

    def _issues(self, repo: str, direction: str, after: str | None) -> bytes:
        """A page of 100, as GitHub cuts them: after the last one of the page before, however many opened or closed since."""
        self.issue_reads.append((repo, direction))
        if reason := self.refused_repositories.get(repo):
            raise FetchError(f"gh: {reason}", json.dumps({"data": {"repository": None}, "errors": [{"message": reason, "path": ["repository"]}]}).encode())

        def key(node: dict[str, Any]) -> tuple[str, int]:
            return node["createdAt"], node["number"]

        is_ascending = direction == "ASC"
        ordered = sorted(self.issues.get(repo, []), key=key, reverse=not is_ascending)
        if after:
            created, number = after.split("|")
            ordered = [node for node in ordered if (key(node) > (created, int(number)) if is_ascending else key(node) < (created, int(number)))]
        nodes = ordered[:100]
        page = {"hasNextPage": len(ordered) > 100, "endCursor": f"{nodes[-1]['createdAt']}|{nodes[-1]['number']}" if nodes else None}
        data = {"repository": {"issues": {"pageInfo": page, "nodes": self._said_of(nodes)}}}
        self.on_issues_read()
        return _without(data, ("repository", "issues", "nodes"), [() if node["number"] in self.unread_issues else None for node in nodes])

    def _by_change(self, repo: str) -> list[dict[str, Any]]:
        """Its issues, open or closed: the one that changed last comes last."""
        closed = [node for _, node, _ in self.closed.values() if node["repository"]["nameWithOwner"] == repo]
        return sorted([*self.issues.get(repo, []), *closed], key=lambda node: (node["updatedAt"], node["number"]))

    def _changed_issues(self, repo: str, since: str, after: str | None) -> bytes:
        """A page of 100 of those that changed since then, that very moment included."""
        self.change_reads.append(repo)
        if reason := self.refused_repositories.get(repo):
            raise FetchError(f"gh: {reason}", json.dumps({"data": {"repository": None}, "errors": [{"message": reason, "path": ["repository"]}]}).encode())
        found = [node for node in self._by_change(repo) if datetime.fromisoformat(node["updatedAt"]) >= datetime.fromisoformat(since)]
        if after:
            found = [node for node in found if f"{node['updatedAt']}|{node['number']:09}" > after]
        nodes = found[:100]
        page = {"hasNextPage": len(found) > 100, "endCursor": f"{nodes[-1]['updatedAt']}|{nodes[-1]['number']:09}" if nodes else None}
        data = {"repository": {"issues": {"pageInfo": page, "nodes": [{"id": node["id"], "updatedAt": node["updatedAt"]} for node in nodes]}}}
        self.on_issues_read()
        return _without(data, ("repository", "issues", "nodes"), [() if node["number"] in self.unread_issues else None for node in nodes])

    def _changed_pulls(self, repo: str, start: int) -> bytes:
        """A page of 100 of its pull requests: the one that changed last comes first."""
        self.pull_reads.append(repo)
        if reason := self.refused_repositories.get(repo) or self.refused_pulls.get(repo):
            raise FetchError(f"gh: {reason}", json.dumps({"data": {"repository": None}, "errors": [{"message": reason, "path": ["repository"]}]}).encode())
        pulls = self.pulls.get(repo, [])
        shown = pulls[start : start + 100]
        page = {"hasNextPage": start + 100 < len(pulls), "endCursor": str(start + 100)}
        self.on_issues_read()
        return _without({"repository": {"pullRequests": {"pageInfo": page, "nodes": list(shown)}}}, ("repository", "pullRequests", "nodes"), [() if int(pull["url"].rpartition("/")[2]) in self.unread_pulls else None for pull in shown])

    def _issues_by_id(self, ids: list[str]) -> bytes:
        """Open or closed. One that was deleted is an error of its own kind."""
        known = {node["id"]: node for node in self._known_issues()}
        nodes: list[dict[str, Any] | None] = []
        errors = []
        for at, id in enumerate(ids):
            node = known.get(id)
            self.reads_by_id.append(int(id.rpartition("_")[2]))
            if node is None:
                errors.append({"type": "NOT_FOUND", "path": ["nodes", at], "message": f"Could not resolve to a node with the global id of '{id}'"})
            elif node["number"] in self.unread_issues or node["repository"]["nameWithOwner"] in self.refused_repositories:
                errors.append({"type": "FORBIDDEN", "path": ["nodes", at], "message": SAML})
                node = None
            blocks = [{"id": other["id"]} for other in known.values() if node and node["url"] in (blocker["url"] for blocker in other["blockedBy"]["nodes"])]
            nodes.append(node and self._said_of([node])[0] | {"state": "CLOSED" if id in self.closed else "OPEN", "blocking": {"nodes": blocks}})
        answer = json.dumps({"data": {"nodes": nodes}} | ({"errors": errors} if errors else {})).encode()
        if errors:
            raise FetchError(f"gh: {errors[0]['message']}", answer)
        return answer

    def _search_issues(self, operation: str, search: str, start: int) -> bytes:
        self.issue_searches.append(search)
        if operation == "Involved":
            if self.failing_issue_search:
                raise FetchError(self.failing_issue_search)
            found = self.involving
            if repos := re.findall(r"repo:(\S+)", search):  # Those of these repositories that involve you.
                found = [node for repo in repos for node in self.issues.get(repo, []) if _involves_you(node)]
        else:
            known = [*self.involving, *(node for nodes in self.issues.values() for node in nodes)]
            found = list({node["id"]: node for node in known if _commented_and_mentioned(node)}.values())
        shown = found[start : start + 100]
        page = {"hasNextPage": start + 100 < len(found), "endCursor": str(start + 100)}
        data = {"search": {"pageInfo": page, "nodes": self._said_of(shown) if operation == "Involved" else [{"id": node["id"]} for node in shown]}}
        return _without(data, ("search", "nodes"), [() if node["number"] in self.unread_issues else None for node in shown])

    def _upload(self, command: tuple[str, ...], timeout: float) -> bytes:
        """As uploads.github.com takes a file: an upload notifies nobody."""
        assert command[:4] == ("gh", "api", "--method", "POST") and "Content-Type: application/octet-stream" in command, command
        address = urlsplit(command[4])
        assert f"{address.netloc}{address.path}" == "uploads.github.com/user-attachments/assets", command
        query = dict(parse_qsl(address.query, strict_parsing=True))
        file = Path(command[command.index("--input") + 1])
        self.on_upload(query["name"])
        self.uploaded.append(query)
        self.uploaded_files.append((file, file.read_bytes(), timeout))
        if self.failed_upload:
            raise self.failed_upload
        return self.upload_answer or json.dumps({"url": f"https://github.com/user-attachments/assets/{len(self.uploaded)}"}).encode()

    def _post_or_lose(self, command: tuple[str, ...], body: dict[str, Any]) -> bytes:
        path = command[command.index("--input") - 1]
        is_patch = command[command.index("--method") + 1] == "PATCH"
        patched = ("state" if "state" in body else "edit") if "/issues/" in path else "move"
        name = body["operationName"] if path == "graphql" else patched if is_patch else path.rpartition("/")[2]
        lost = self.lost_answer if {name, path} & self.lost else None
        answer = self._posted(command, body) if lost is None or self.arrives else b""
        self.on_write()
        if lost is not None:
            self.meanwhile()
            raise lost if isinstance(lost, FetchError) else FetchError(lost)
        return answer

    def _sent_by_you(self, id: str) -> bytes:
        """What you said on a pull request, or in a thread. What was said last can take a while to show."""
        if id.startswith("I_"):
            said_there = self.issue_comments.get(id, [])
            if self.reads_before_sent_shows > 0 and self.sent:
                self.reads_before_sent_shows -= 1
                said_there = said_there[:-1]
            return _answer({"node": {"comments": {"nodes": [{"viewerDidAuthor": node["author"] == user(ME), "id": node["id"], "body": node["body"]} for node in said_there]}}})
        details = next((details for number, details in self.details.items() if id == f"PR_{number}"), None)
        threads = [thread for details in self.details.values() for thread in details["reviewThreads"]["nodes"] if thread["id"] == id]
        if not details and not threads:
            raise _refused(f"Could not resolve to a node with the global id of '{id}'.")
        comments = [*(details or threads[0])["comments"]["nodes"]]
        reviews = [*details["reviews"]["nodes"]] if details else []
        if self.reads_before_sent_shows > 0 and self.sent:
            self.reads_before_sent_shows -= 1
            last = (reviews or comments).pop()
            if last["id"] == self.pending_id:
                reviews.append(last | {"state": "PENDING", "body": ""})
        if self.pending:
            reviews.append({"id": self.pending_id, "author": user(ME), "state": "PENDING", "body": "", "comments": {"totalCount": 0, "nodes": []}})

        def said(node: dict[str, Any], *more: str) -> dict[str, Any]:
            return {"viewerDidAuthor": node["author"] == user(ME)} | {name: node[name] for name in ("id", "body", *more)}

        found: dict[str, Any] = {"comments": {"nodes": [said(node) for node in comments]}}
        return _answer({"node": found | ({"reviews": {"nodes": [said(node, "state", "comments") for node in reviews]}} if details else {})})

    def _posted(self, command: tuple[str, ...], body: dict[str, Any]) -> bytes:
        path = command[command.index("--input") - 1]
        if match := re.fullmatch(r"repos/acme/app/actions/runs/(\d+)/rerun-failed-jobs", path):
            return self._rerun(int(match[1]), path)
        if match := re.fullmatch(r"repos/acme/app/pulls/(\d+)/merge-async", path):
            return self._merge_async(int(match[1]), body)
        if path.startswith("repos/acme/app/stacks"):
            return self._stacked(path, body)
        if match := re.fullmatch(r"repos/acme/app/pulls/(\d+)", path):
            return self._moved(int(match[1]), body["base"])
        if path == "graphql":
            return self._mutated(body["operationName"], body["variables"])
        if self.refusal and self.refused is None:
            raise FetchError("gh: Unprocessable Entity (HTTP 422)", json.dumps({"message": "Unprocessable Entity", "errors": [self.refusal]}).encode())
        if match := re.fullmatch(r"repos/([^/]+/[^/]+)/issues/(\d+)", path):
            if "state" in body:
                return self._change_issue(match[1], int(match[2]), body["state"], body["state_reason"])
            return self._edit_issue(path, match[1], int(match[2]), body)
        if match := re.fullmatch(r"repos/([^/]+/[^/]+)/issues/comments/(\d+)", path):
            return self._edit_comment(path, match[1], int(match[2]), body["body"])
        method = command[command.index("--method") + 1]
        if match := re.fullmatch(r"repos/([^/]+/[^/]+)/issues", path):
            self.sent.append({"path": path} | body)
            number = self.open_issue(match[1], body["title"].strip(), body["body"], body["labels"])
            assigned = [login for login in body.get("assignees", []) if not self.ignores_assignees and login not in self.unassignable]
            for node in self._copies(match[1], number):
                node["assignees"] = {"nodes": [{"login": login} for login in assigned]}
            return json.dumps({"number": number, "node_id": f"I_{match[1]}_{number}", "assignees": [{"login": login} for login in assigned]}).encode()
        if match := re.fullmatch(r"repos/([^/]+/[^/]+)/issues/(\d+)/labels(?:/([^/]+))?", path):
            return self._label(path, match[1], int(match[2]), None if match[3] is None else unquote(match[3]), body)
        if match := re.fullmatch(r"repos/([^/]+/[^/]+)/issues/(\d+)/assignees", path):
            return self._assign(path, match[1], int(match[2]), method, body["assignees"])
        if match := re.fullmatch(r"repos/acme/app/pulls/(\d+)/requested_reviewers", path):
            return self._request_reviews(path, int(match[1]), method, body["reviewers"])
        self.sent.append({"path": path} | body)
        if (match := re.fullmatch(r"repos/([^/]+/[^/]+)/issues/(\d+)/comments", path)) and self.find_issue(match[1], int(match[2])):
            self.comment_on_issue(match[1], int(match[2]), ME, body["body"])
            return b"{}"
        if path.endswith("/replies"):
            self.discuss(int(path.split("/")[4]), int(path.split("/")[-2]), ME, body["body"])
            return b"{}"
        if "/issues/" in path:
            self.converse(int(path.split("/")[4]), ME, body["body"])
            return b"{}"
        self._reviewed(int(path.split("/")[4]), body["event"], body["commit_id"], body["body"], on_lines=[line["body"] for line in body["comments"]])
        return b"{}"

    def _merge_options(self, node: dict[str, Any], branch: str) -> bytes:
        self._rebase()
        based_on_it = [{"number": other["number"]} for other in self.nodes.values() if other["baseRefName"] == branch and other["state"] == "OPEN"]
        from_it = [{name: other[name] for name in ("id", "number", "repository")} for other in self.nodes.values() if other["headRefName"] == branch and other["state"] == "OPEN"]
        return _answer({"node": {
            "id": node["id"], "isCrossRepository": node["isCrossRepository"], "repository": self.settings | {"nameWithOwner": node["repository"]["nameWithOwner"]},
            "headRef": None if any(sent.get("operation") == "DeleteBranch" and sent["branch"] == f"refs/heads/{branch}" for sent in self.sent) else self.head_branch | {"associatedPullRequests": {"nodes": from_it}},
            "headRepository": self.head_repository | {"pullRequests": {"nodes": based_on_it}},
        }})

    def _merged_base(self, node: dict[str, Any]) -> dict[str, Any]:
        merged = [other for other in self.nodes.values() if other["state"] == "MERGED" and other["headRefName"] == node["baseRefName"]]
        tip = self.pushed_since or (merged[-1]["headRefOid"] if merged else "0" * 40)
        return {"id": node["id"], "baseRef": {"target": {"oid": tip}, "associatedPullRequests": {"nodes": [self._merged_node(other) for other in merged]}}}

    def _merged_node(self, node: dict[str, Any]) -> dict[str, Any]:
        base = node["baseRefName"]
        return {name: node[name] for name in ("number", "url", "headRefOid", "baseRefName", "repository")} | {"baseRef": None if base in self.deleted_branches else {"name": base}}

    def _moved(self, number: int, base: str) -> bytes:
        if self.refusal:
            raise FetchError("gh: Validation Failed (HTTP 422)", json.dumps({"message": "Validation Failed", "errors": [{"message": self.refusal}]}).encode())
        self.sent.append({"operation": "move", "number": number, "base": base})
        under = next((other for other in self.nodes.values() if other["state"] == "MERGED" and other["headRefName"] == base), None)
        self.nodes[number] |= {"baseRefName": base, "baseRef": {"associatedPullRequests": {"nodes": []}} if under else None}
        return b"{}"

    def _merge_async(self, number: int, body: dict[str, Any]) -> bytes:
        """As GitHub does: with those under it when it is in a stack, and what is left above is then rebased."""
        node = self.nodes[number]
        node["headRefOid"] = self.pushed_last or node["headRefOid"]
        if body["sha"] != node["headRefOid"]:
            raise FetchError("gh: HTTP 400", json.dumps({"status": "failed", "details": {"message": "Pull request head branch was modified."}}).encode())
        if self._merging == number and self.reads_before_merged > 0:
            raise FetchError("gh: HTTP 409", self._merge_result())
        self.sent.append({"operation": "merge", "number": number} | body)
        self._merging = number
        return self._merge_result()

    def _merge_result(self) -> bytes:
        if self.reads_before_merged > 0:
            self.reads_before_merged -= 1
            return json.dumps({"status": "pending", "details": {"message": "Merge request is in progress.", "uuid": "u-1"}}).encode()
        if self.failed_merge:
            return json.dumps({"status": "failed", "details": {"message": self.failed_merge}}).encode()
        stack = next((pulls for pulls in self.stacks.values() if self._merging in pulls), [self._merging])
        still_open = [number for number in stack if self.nodes[number]["state"] == "OPEN"]
        at = still_open.index(self._merging) + 1
        base = self.nodes[still_open[0]]["baseRefName"]
        for number in still_open[:at]:
            self.nodes[number]["state"] = self.details[number]["state"] = "MERGED"
            for other in self.nodes.values():
                if other["baseRefName"] == self.nodes[number]["headRefName"]:
                    other["baseRef"] = {"associatedPullRequests": {"nodes": []}}  # It only gives those that are open.
        for number in still_open[at:]:
            self.rebased[number] = {"headRefOid": f"{number:040x}"} | ({"baseRefName": base, "baseRef": None} if number == still_open[at] else {})
        self._rebase()
        return json.dumps({"status": "merged", "details": {"message": "Pull request was merged.", "sha": "a" * 40}}).encode()

    def _rebase(self) -> None:
        if self.reads_before_rebased > 0:
            self.reads_before_rebased -= 1
            return
        for number, change in self.rebased.items():
            self.nodes[number] |= change
        self.rebased = {}

    def _stacked(self, path: str, body: dict[str, Any]) -> bytes:
        if self.refused_stack:
            raise FetchError("gh: HTTP 422", json.dumps({"message": self.refused_stack}).encode())
        self.sent.append({"operation": path.removeprefix("repos/acme/app/")} | body)
        if match := re.fullmatch(r"repos/acme/app/stacks/(\d+)/(add|unstack)", path):
            number = int(match[1])
            if match[2] == "unstack":
                del self.stacks[number]
                return b""
            self.stacks[number] += body["pull_requests"]
        else:
            assert len(body["pull_requests"]) > 1
            number = 900 + len(self.stacks)
            self.stacks[number] = list(body["pull_requests"])
        for under, pull in itertools.pairwise(self.stacks[number]):
            assert self.nodes[under]["state"] == "MERGED" or self.nodes[pull]["baseRefName"] == self.nodes[under]["headRefName"]
        return json.dumps({"number": number}).encode()

    def _stacks_with(self, number: int) -> bytes:
        def pull(member: int) -> dict[str, Any]:
            return {"number": member, "state": "open" if self.nodes[member]["state"] == "OPEN" else "closed"}

        found = {stack: [pull(member) for member in members] for stack, members in self.stacks.items() if number in members}
        return json.dumps([{"number": stack, "open": any(pull["state"] == "open" for pull in pulls), "pull_requests": pulls} for stack, pulls in found.items()]).encode()

    def _job(self, job: int, command: tuple[str, ...]) -> bytes:
        if job not in self.jobs:
            raise not_answered(404, "Not Found")
        return json.dumps(self.jobs[job]).encode()

    def _log(self, job: int, command: tuple[str, ...]) -> bytes:
        self.downloaded.append(job)
        log = self.logs[job]
        if isinstance(log, FetchError):
            raise log
        if b"\x1b" in log and "--allow-escape-sequences" not in command:
            raise FetchError("the response contains terminal escape sequences; pass --allow-escape-sequences to output it anyway")
        return log

    def _rerun(self, run: int, path: str) -> bytes:
        if run in self.refused_runs:
            raise FetchError("gh: HTTP 403", json.dumps({"message": self.refused_runs[run]}).encode())
        self.sent.append({"path": path})
        self._to_show.append(run)
        return b"{}"

    def _checks(self, number: int, start: int) -> bytes:
        """A page of a pull request's checks. Runs that are re-run show it after a while."""
        if self._to_show and self.reads_before_rerun_shows == 0:
            self._show_reruns(number)
        elif self._to_show:
            self.reads_before_rerun_shows -= 1
        commits = self.nodes[number]["commits"]["nodes"]
        checks = commits[0]["commit"]["statusCheckRollup"]["contexts"]["nodes"] if commits else []
        if self._to_show and not self.shows_old_failures:
            checks = [check for check in checks if (check["checkSuite"]["workflowRun"] or {}).get("databaseId") not in self._to_show or check["conclusion"] != "FAILURE"]
        page = {"pageInfo": {"hasNextPage": start + 100 < len(checks), "endCursor": str(start + 100)}, "nodes": checks[start : start + 100]}
        return _answer({"node": {"commits": {"nodes": [{"commit": {"statusCheckRollup": {"contexts": page}}}]}}})

    def _show_reruns(self, number: int) -> None:
        rollup = self.nodes[number]["commits"]["nodes"][0]["commit"]["statusCheckRollup"]
        for check in rollup["contexts"]["nodes"]:
            run = check["checkSuite"]["workflowRun"]
            if run and run["databaseId"] in self._to_show:
                run["runAttempt"] += 1
                check["checkSuite"]["status"] = "QUEUED"
                if check["conclusion"] == "FAILURE":
                    check |= {"databaseId": check["databaseId"] + 1, "status": "QUEUED", "conclusion": None}
        if not any(check["conclusion"] == "FAILURE" for check in rollup["contexts"]["nodes"]):
            rollup["state"] = "PENDING"
        self._to_show = []

    def _mutated(self, operation: str, variables: dict[str, Any]) -> bytes:
        """As GitHub's GraphQL API does the steps of a pending review."""
        if self.refusal and self.refused in (None, operation):
            raise _refused(self.refusal)
        if operation == "DeleteBranch":
            self.sent.append({"operation": operation} | variables)
            return _answer({})
        if operation == "SetStatus":
            self.sent.append({"operation": operation} | variables)
            self._set_status(variables["issue"], variables["status"], variables.get("duplicate"))
            return _answer({})
        if operation in ("Resolve", "Unresolve"):
            self.sent.append({"operation": operation} | variables)
            for number, details in self.details.items():
                for index, thread in enumerate(details["reviewThreads"]["nodes"]):
                    if thread["id"] == variables["thread"]:
                        thread["isResolved"] = self.nodes[number]["reviewThreads"]["nodes"][index]["isResolved"] = operation == "Resolve"
            return _answer({})
        if operation in ("MarkViewed", "UnmarkViewed"):
            self.sent.append({"operation": operation} | variables)
            self.viewed_files[variables["path"]] = "VIEWED" if operation == "MarkViewed" else "UNVIEWED"
            return _answer({})
        if operation == "Start":
            self.pending_id = f"PRR_{int(self.pending_id.removeprefix('PRR_')) + 1}"
        done = {"pullRequestReview": {"id": self.pending_id}}
        if operation == "Start":
            self.pending = {"pull": variables["pull"], "commit": variables["commit"], "threads": variables["threads"], "files": []}
            return _answer({"addPullRequestReview": done})
        assert variables["review"] == self.pending_id
        if self.pending is None:
            raise _refused("Can not delete a non-pending pull request review")
        match operation:
            case "CommentOnFile":
                known = variables["path"] != "refused.png"  # GitHub answers with no thread, and no error, for a place it doesn't know.
                self.pending["files"] += [{"path": variables["path"], "body": variables["body"]}] if known else []
                return _answer({"addPullRequestReviewThread": {"thread": {"id": "T_1"} if known else None}})
            case "Submit":
                self.sent.append(self.pending | {"event": variables["event"], "body": variables["body"]})
                self._reviewed(int(self.pending["pull"].removeprefix("PR_")), variables["event"], self.pending["commit"], variables["body"], self.pending_id)
                self.pending = None
                return _answer({"submitPullRequestReview": done})
            case "Discard":
                self.pending = None
                return _answer({"deletePullRequestReview": done})
        raise AssertionError(operation)

    def discuss(self, number: int, thread: int, author: str, body: str, **more: Any) -> None:
        """Adds a comment to the thread whose first comment has that id, or starts it on line 11 of app.py. `more` is
        what GitHub says of the thread."""
        details, node = self.details[number]["reviewThreads"], self.nodes[number]["reviewThreads"]
        index = next((index for index, known in enumerate(details["nodes"]) if known["id"] == f"PRRT_{thread}"), None)
        if index is None:
            index = len(details["nodes"])
            details["nodes"].append({
                "id": f"PRRT_{thread}", "path": "app.py", "line": 11, "startLine": None, "diffSide": "RIGHT", "startDiffSide": None, "originalLine": 11, "originalStartLine": None, "isResolved": False, "isOutdated": False,
                "viewerCanReply": True, "viewerCanResolve": True, "viewerCanUnresolve": True, "first": {"nodes": [{"diffHunk": "@@ -8,3 +8,5 @@\n line 8\n line 9\n line 10\n-line 11\n+new", "originalCommit": {"oid": self.details[number]["headRefOid"]}}]},
                "comments": {"totalCount": 0, "nodes": []},
            })
            node["nodes"].append({"id": f"PRRT_{thread}", "isResolved": False, "viewerCanReply": True, "path": "app.py", "line": 11, "comments": {"nodes": []}, "starter": author})
            details["totalCount"] = node["totalCount"] = index + 1
        its, on_list = details["nodes"][index], node["nodes"][index]
        its |= more
        on_list |= {name: more[name] for name in ("isResolved", "viewerCanReply", "path", "line") if name in more}
        id = thread + its["comments"]["totalCount"]
        url = f"https://github.com/acme/app/pull/{number}#discussion_r{id}"
        its["comments"]["nodes"].append({"id": f"PRRC_{id}", "body": body, "fullDatabaseId": str(id), "author": user(author), "bodyHTML": f"<p>{body}</p>", "createdAt": f"2026-12-20T10:{id % 60:02}:00Z", "url": url, "state": "SUBMITTED"})
        its["comments"]["totalCount"] += 1
        on_list["comments"]["nodes"] = [{"fullDatabaseId": str(id), "author": user(author), "bodyText": body, "createdAt": f"2026-12-20T10:{id % 60:02}:00Z", "url": url, "state": "SUBMITTED", "replyTo": {"fullDatabaseId": str(thread), "author": {"login": on_list["starter"]}}}]

    def converse(self, number: int, author: str, body: str, verdict: str | None = None, is_bot: bool = False, on_lines: Sequence[str] = ()) -> str:
        """Adds a general comment, or a review with that body and those comments. Returns where it is on GitHub's page."""
        details = self.details[number]
        kind = "comments" if verdict is None else "reviews"
        id = 500 + len(details["comments"]["nodes"]) + len(details["reviews"]["nodes"])
        anchor, at = f"{'issuecomment-' if verdict is None else 'pullrequestreview-'}{id}", f"2026-12-20T11:{id % 60:02}:00Z"
        said = {"id": anchor, "body": body, "author": user(author) | ({"__typename": "Bot"} if is_bot else {}), "url": f"https://github.com/acme/app/pull/{number}#{anchor}"}
        details[kind]["nodes"].append(said | {"bodyHTML": f"<p>{body}</p>" if body else ""} | ({"createdAt": at} if verdict is None else {"submittedAt": at, "state": verdict, "comments": {"totalCount": len(on_lines), "nodes": [{"body": line} for line in on_lines[:100]]}}))
        details[kind]["totalCount"] += 1
        if verdict is None:
            self.nodes[number]["comments"]["nodes"].append(said | {"bodyText": body, "createdAt": at})
        return anchor

    def _reviewed(self, number: int, event: str, commit: str, body: str, id: str | None = None, on_lines: Sequence[str] = ()) -> None:
        """As GitHub does: a review answers the request for it."""
        node = self.nodes[number]
        state = {"APPROVE": "APPROVED", "REQUEST_CHANGES": "CHANGES_REQUESTED", "COMMENT": "COMMENTED"}[event]
        self.converse(number, ME, body, state, on_lines=on_lines)
        if id:
            self.details[number]["reviews"]["nodes"][-1]["id"] = id
        node["reviews"] = {"nodes": [*node["reviews"]["nodes"], review(ME, state, on=commit, summary=body, starts=len(on_lines))]}
        node["reviewRequests"] = {"nodes": [request for request in node["reviewRequests"]["nodes"] if request["requestedReviewer"].get("login") != ME]}


def _with_combined_slug(reviewer: dict[str, Any] | None) -> dict[str, Any] | None:
    """A team's, which queries/review.graphql asks for in the place of its slug. None is a reviewer you can't see."""
    if not reviewer or reviewer.get("__typename") != "Team":
        return reviewer
    return reviewer | {"combinedSlug": f"acme/{reviewer['slug']}"}


def _refused(reason: str) -> FetchError:
    return FetchError("gh: " + reason, json.dumps({"data": None, "errors": [{"message": reason}]}).encode())


def _without(data: dict[str, Any], where: tuple[str | int, ...], refused: Sequence[tuple[str | int, ...] | None]) -> bytes:
    """The answer with null in place of what is refused of each item of the list that is there, and an error that says
    where, as GitHub does."""
    errors = []
    for index, part in enumerate(refused):
        if part is not None:
            path = (*where, index, *part)
            parent: Any = data
            for step in path[:-1]:
                parent = parent[step]
            parent[path[-1]] = None
            errors.append({"type": "FORBIDDEN", "path": path, "message": SAML})
    answer = json.dumps({"data": data} | ({"errors": errors} if errors else {})).encode()
    if errors:
        raise FetchError(f"gh: {SAML}", answer)
    return answer


def _first_checks(node: dict[str, Any], are_missing: bool) -> dict[str, Any]:
    """Only the first 100 come with a pull request, and none right after they are re-run."""
    node = deepcopy(node)
    for commit in node["commits"]["nodes"]:
        if are_missing:
            commit["commit"]["statusCheckRollup"] = None
        elif rollup := commit["commit"]["statusCheckRollup"]:
            rollup["contexts"]["nodes"] = rollup["contexts"]["nodes"][:100]
    return node


class Mac:
    """The commands that compile and start the app that shows notifications, and what macOS says of them."""

    def __init__(self) -> None:
        self.has_tools = True
        self.compiler_error = ""
        self.answer = "allowed"  # What the app says once started.
        self.compiled = 0
        self.shown: list[Notification] = []

    def __call__(self, *command: str) -> None:
        match command[0]:
            case "xcode-select" if not self.has_tools:
                raise NotifierError("xcode-select: error: unable to get active developer directory")
            case "swiftc" if self.compiler_error:
                raise NotifierError(self.compiler_error)
            case "swiftc":
                self.compiled += 1
            case "open":
                Path(command[command.index("--stdout") + 1]).write_text(self.answer + "\n")
                arguments = command[command.index("--args") + 1 :]
                if self.answer == "allowed" and len(arguments) == 3:
                    self.shown.append(Notification(*arguments))


class RepositoryCase(unittest.TestCase):
    """acme/app has a file on main, and is cloned where GHT_WORKDIR says."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        config = self.tmp / "gitconfig"
        # Git itself is what makes these repositories stand for github.com: gh-tracker doesn't know. Like GitHub, they
        # send any commit asked for by its hash.
        config.write_text(
            f'[url "file://{self.tmp}/github/"]\n\tinsteadOf = https://github.com/\n[user]\n\tname = Alice\n\temail = alice@example.com\n'
            "[init]\n\tdefaultBranch = main\n[protocol \"file\"]\n\tallow = always\n[uploadpack]\n\tallowAnySHA1InWant = true\n\tallowFilter = true\n"
        )
        environment = mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(config), "GIT_CONFIG_NOSYSTEM": "1"})
        environment.start()
        self.addCleanup(environment.stop)

        origin = self.tmp / "github" / "acme" / "app.git"
        self.clone = self.tmp / "work" / "acme" / "app"
        made = Path(_MADE.name)
        if not any(made.iterdir()):  # Copying them takes a tenth of the time.
            self.github_repo("acme/app").commit({"README.md": "Hello\n"}, "Start")
            _run("git", "clone", "-q", "https://github.com/acme/app.git", str(self.clone))
            shutil.copytree(self.clone, made / "clone")
            shutil.copytree(origin, made / "origin")
        else:
            shutil.copytree(made / "origin", origin)
            shutil.copytree(made / "clone", self.clone)
        self.origin = Repo(origin)

        self.workdir_template = f"{self.tmp}/work/{{owner}}/{{name}}"
        self.build = self.tmp / "build"
        self.build.mkdir()

    def github_repo(self, name: str) -> Repo:
        return Repo(self.tmp / "github" / f"{name}.git")


class ReviewCase(RepositoryCase):
    """The same, on the pretend GitHub, with gh-tracker's server running. Tests add pull requests."""

    others: tuple[Download, ...] = (YOUR_ISSUES, ISSUES_ELSEWHERE)  # What a fetch brings besides the pull requests.

    def setUp(self) -> None:
        super().setUp()
        hold_today(self)
        (self.tmp / "prompts").mkdir()
        (self.tmp / "prompts" / "review-pr.md").write_text("# Review PR\n\nReview {{url}} in {{workdir}}. Write what you find to `{{findings}}`.\n")
        self.github = GitHub()
        self.mac = Mac()
        acting_on = Watch.acting_on

        @contextmanager
        def recorded(watch: Watch, ids: Collection[str], decides_merging: bool = False) -> Iterator[None]:
            with acting_on(watch, ids, decides_merging):
                self.github.silences += 1
                try:
                    yield
                finally:
                    self.github.silences -= 1

        recording = mock.patch.object(Watch, "acting_on", recorded)
        recording.start()
        self.addCleanup(recording.stop)
        self.port = _free_port()
        self.config = Config(port=self.port, cache_ttl_seconds=10**9, workdir_template=self.workdir_template, agents=(), default_agent="claude",
                             daily_review_goal=5, weekly_review_goal=25, reviews_per_pr=2, review_target_hours=8, long_lived_branches=frozenset({"develop"}), notifications=True)
        self.server: LocalServer | None = None
        self.token = "secret"
        self.start_over()
        self.addCleanup(self.stop)

    def start_over(self) -> None:
        """With nothing saved."""
        self.stop()
        self.start_with(Path(tempfile.mkdtemp(dir=self.tmp)) / "ghtracker.db")

    def start_with(self, database: Path) -> None:
        self.database = Database(database)
        self.addCleanup(self.database.close)
        self.addCleanup(wait_for, "issue")
        self.addCleanup(wait_for, "saved-issues")
        self.addCleanup(wait_for, "prefetch")
        self.addCleanup(wait_for, "fetch")
        self.store = Store(self.github, self.database, self.config.cache_ttl_seconds, self.config.long_lived_branches, others=self.others)
        self.serve()

    def serve(self) -> None:
        """Starts the server, again if it was running: nothing is left but what it saved."""
        self.stop()
        self.app: App = make_app(self.config, self.tmp / "config.env", self.store, self.database, self.build, self.tmp / "prompts", token=self.token, notifier=Notifier(self.build, f"http://127.0.0.1:{self.port}", run=self.mac))
        self.server = server = self.listen()
        run(server)

    def listen(self) -> LocalServer:
        """A command that starts in the background has the port of the last one too, for a moment."""
        end = time.monotonic() + 5
        while True:
            try:
                return LocalServer(("127.0.0.1", self.port), _handler(self.app))
            except OSError:
                if time.monotonic() > end:
                    raise
                time.sleep(0.05)

    def stop(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None

    def add_pull(self, number: int, head: str, search: str | None = "review-requested:@me", base: str = "main", details: dict[str, Any] | None = None, **node: Any) -> None:
        """Makes GitHub know the pull request, by bob, and list it for that search, if any."""
        self.github.nodes[number] = _pr_node() | {
            "id": f"PR_{number}", "number": number, "url": f"https://github.com/acme/app/pull/{number}", "author": user("bob"),
            "headRefOid": head, "baseRefName": base, "allCommits": {"totalCount": 1, "nodes": [commit(head)]},
            "reviewThreads": {"totalCount": 0, "nodes": []},
        } | ({"reviewRequests": asking({"login": ME})} if search == "review-requested:@me" else {}) | node
        self.github.details[number] = {
            "id": f"PR_{number}", "state": "OPEN", "updatedAt": self.github.nodes[number]["updatedAt"], "bodyHTML": "<p>What it does</p>", "headRefOid": head, "baseRefName": base,
            "baseRefOid": self.origin.git("rev-parse", "main"), "mergeCommit": None, "timelineItems": {"nodes": []}, "pendingReviews": {"nodes": []}, "reviewThreads": {"totalCount": 0, "nodes": []},
            "comments": {"totalCount": 0, "nodes": []}, "reviews": {"totalCount": 0, "nodes": []},
        } | (details or {})
        if search:
            self.github.listed[search].append(number)

    def add_issue(self, number: int, *labels: str, repo: str = "acme/app", **node: Any) -> dict[str, Any]:
        """Makes GitHub know an open issue of one of your repositories."""
        self.github.repositories.setdefault(repo, "ADMIN")
        found = issue_node(number, *labels, repo=repo, **node)
        self.github.issues.setdefault(repo, []).append(found)
        return found

    def add_issue_page(self, number: int, repo: str = "acme/app", **node: Any) -> None:
        """Makes GitHub able to show one issue, on the list or not."""
        self.github.issue_pages[(repo, number)] = issue_page_node(number, repo, **node)

    def add_involving_issue(self, number: int, *labels: str, repo: str = "other/tool", **node: Any) -> dict[str, Any]:
        """Makes GitHub find an open issue elsewhere that involves you."""
        found = issue_node(number, *labels, repo=repo, **node)
        self.github.involving.append(found)
        return found

    def change_queries(self) -> None:
        """As an update of gh-tracker that reads more: what was fetched before isn't used until it is fetched again."""
        wait_for("prefetch")  # No update happens while it reads, here or at the end.
        changed = mock.patch.object(self.github, "digest", lambda *queries: "another")
        changed.start()
        self.addCleanup(changed.stop)
        self.addCleanup(wait_for, "prefetch")

    def rewrite(self, table: str, change: Callable[[str], str | bytes], number: int | None = None) -> list[str]:
        """Changes what you wrote, or snoozed, behind the server's back, on all pull requests and issues or on that one.
        Returns what was there."""
        with self.database.transaction() as db:
            rows = db.execute(f"SELECT rowid, content FROM {table}" + (f" WHERE number = {number}" if number else "")).fetchall()
            db.executemany(f"UPDATE {table} SET content = CAST(? AS TEXT) WHERE rowid = ?", [(change(content), rowid) for rowid, content in rows])
        self.assertTrue(rows)
        return [content for _, content in rows]

    def damage(self, table: str) -> None:
        """Whoever takes it for nothing and saves over it loses what repair brings back."""
        self.rewrite(table, lambda content: "{" + content)

    def repair(self, table: str) -> None:
        self.rewrite(table, lambda content: content.removeprefix("{"))

    def refresh(self) -> None:
        """Fetches the list, then the code and descriptions of its pull requests."""
        self.store.refresh()
        self.assertIsNone(self.store.last_error)
        wait_for("prefetch")
        wait_for("saved-issues")

    @property
    def notified(self) -> list[Notification]:
        wait_for("notifier")
        return self.mac.shown

    def get(self, path: str, headers: dict[str, str] | None = None) -> tuple[int, str]:
        status, body, _ = self.fetch("GET", path, headers)
        return status, body.decode()

    def fetch(self, method: str, path: str, headers: dict[str, str] | None = None, body: dict[str, Any] | None = None) -> tuple[int, bytes, dict[str, str]]:
        connection = HTTPConnection("127.0.0.1", self.port, timeout=30)
        connection.request(method, path, body=json.dumps(body) if body is not None else None, headers={"Host": f"localhost:{self.port}"} | (headers or {}))
        response = connection.getresponse()
        result = response.status, response.read(), dict(response.getheaders())
        connection.close()
        return result

    def post(self, path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        status, answer, _ = self.fetch("POST", path, {TOKEN_HEADER: self.token}, body)
        return status, json.loads(answer)

    def press(self, name: str, number: int = 1, page: str | None = None, **more: str) -> tuple[int, dict[str, Any]]:
        """What a button of the pull request's row sends, on that page or on the list as it is now. `more` is what you pick
        in the menu of Snooze, whose first choice it is otherwise."""
        url = f"https://github.com/acme/app/pull/{number}"
        return self.post(f"/{name}", {"url": url, "shown": shown_by(name, url, page or self.get("/?view=mine")[1] + self.get("/?view=reviews")[1])} | ({"until": "something-new"} | more if name == "snooze" else {}))

    def diff(self, number: int, query: str = "") -> str:
        status, body = self.get(f"/review/acme/app/{number}/diff{query}")
        self.assertEqual(status, 200, body)
        return body

    def file(self, number: int, diff: str, path: str) -> str:
        """One file of that diff, as the page asks for it."""
        status, body = self.get(f"/review/acme/app/{number}/file?{shown_query(diff)}&path={quote(path, safe='')}")
        self.assertEqual(status, 200, body)
        return body


def git(path: Path, *arguments: str) -> str:
    return _run("git", "-C", str(path), *arguments)


def shown_query(diff: str) -> str:
    """What the page sends back to ask for a part of that diff."""
    match = re.search(r'data-query="([^"]+)"', diff)
    assert match is not None
    return unescape(match[1])


def file_part(html: str, path: str) -> str:
    """The part of a diff about one file."""
    start = html.index(f'data-file="{quote(path, safe="")}"')
    return html[start : html.index("</article>", start)]


def lfs_pointer(content: bytes) -> str:
    """What Git has in place of a file kept in Git LFS."""
    return f"version https://git-lfs.github.com/spec/v1\noid sha256:{hashlib.sha256(content).hexdigest()}\nsize {len(content)}\n"


def lfs_store(git_dir: Path, content: bytes) -> None:
    oid = hashlib.sha256(content).hexdigest()
    path = git_dir / "lfs" / "objects" / oid[:2] / oid[2:4] / oid
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def _run(*command: str, stdin: bytes | None = None) -> str:
    result = subprocess.run(command, capture_output=True, input=stdin)
    if result.returncode != 0:
        raise AssertionError(f"{' '.join(command)}: {result.stderr.decode()}")
    return result.stdout.decode().strip()


__all__ = ["ME", "SAML", "Files", "GitHub", "Repo", "RepositoryCase", "ReviewCase", "file_part", "git", "issue_reference", "lfs_pointer", "lfs_store", "not_answered", "person", "pull_reference", "shown_by", "shown_query", "repository", "user"]
