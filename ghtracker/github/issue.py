"""What an issue's page shows, as queries/issue.graphql reads it, of one issue by its number or of several by their ids."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any

from ..drafts import unix_lines
from ..issues import ClosingPull, IssueStatus, LinkedIssue, parse_closing_pull, parse_linked, parse_status
from ..model import TRIAGE_OR_MORE, Actor, Label, Permission, Person, Remark, StateReason, parse_actor, parse_labels, parse_people
from .command import UNREADABLE, FetchError, Gh, incomplete, joined, unreadable

_NOT_THERE = "Could not resolve to"  # How GitHub's GraphQL API says that there is nothing by that name, or that you can't see it.


class CommentObstacle(Enum):
    """Why GitHub takes no comment of yours on an issue."""

    ARCHIVED = "The repository is archived: nothing can be changed."
    LOCKED = "This conversation is locked: only people with triage or write access to the repository can comment."


@dataclass(frozen=True)
class IssueLink:
    issue: LinkedIssue
    is_open: bool


@dataclass(frozen=True)
class Links[T]:
    """Those of one kind that an issue names."""

    read: tuple[T, ...]
    total: int  # How many GitHub has.

    @property
    def unread(self) -> int:
        return self.total - len(self.read)


@dataclass(frozen=True)
class OwnComment:
    """One you wrote, that GitHub lets you edit."""

    id: int  # Its databaseId.
    url: str
    body: str  # In Markdown.


@dataclass(frozen=True)
class Original:
    """The issue that another one duplicates."""

    id: str
    issue: LinkedIssue


@dataclass(frozen=True)
class IssueDetails:
    id: str
    repo: str
    number: int
    title: str
    url: str
    is_open: bool
    created_at: datetime
    updated_at: datetime
    author: Actor | None
    labels: tuple[Label, ...]
    assignees: tuple[Person, ...]
    body: str  # In Markdown.
    body_html: str  # Made safe by GitHub.
    comments: tuple[Remark, ...]  # The last 100, oldest first.
    older_comments: int  # How many weren't read.
    own_comments: tuple[OwnComment, ...]  # Those of `comments` you can edit.
    parent: IssueLink | None
    sub_issues: Links[IssueLink]
    blockers: Links[IssueLink]
    pulls: Links[ClosingPull]  # Those that close it once merged, or did.
    obstacle: CommentObstacle | None  # None when you can comment.
    can_close: bool  # Whether GitHub lets you, when it is open.
    can_reopen: bool  # And when it is closed.
    can_label: bool
    can_assign: bool
    can_update: bool  # Whether GitHub lets you edit the title and the description.
    viewer: str  # Your login.
    status: IssueStatus | None  # None for one older than statuses.
    statuses: tuple[IssueStatus, ...]  # Those of its repository, in the order to show them.
    can_set_status: bool
    state_reason: StateReason | None  # Why it is closed, or open again.
    duplicate_of: Original | None
    open_blockers: int  # Also those not among `blockers`.


@dataclass(frozen=True)
class RepositoryLabel:
    """A label that a repository has, to pick from."""

    name: str
    color: str
    description: str  # Empty without one.


@dataclass(frozen=True)
class RepositoryLabels:
    """Every label of a repository, and what you may do with them there."""

    repo_id: str  # GitHub's.
    permission: Permission  # Yours on it.
    all: tuple[RepositoryLabel, ...]  # By name.

    @property
    def may_label(self) -> bool:
        """Whether you may label issues there."""
        return self.permission.can_triage

    @property
    def to_put_on(self) -> tuple[RepositoryLabel, ...]:
        """Those you can put on an issue there."""
        return self.all if self.may_label else ()


@dataclass(frozen=True)
class IsPullRequest:
    """The number is a pull request's, not an issue's."""

    repo: str
    number: int


@dataclass(frozen=True)
class IssueAnswer:
    """An issue as GitHub answered about it."""

    issue: IssueDetails
    content: str  # JSON, which saved_issue makes the same issue of.


def read_issue(gh: Gh, repo: str, number: int) -> IssueDetails | IsPullRequest:
    """Raises FetchError, with status 404 when GitHub finds nothing there."""
    found = ask_about(gh, repo, number)
    return found if isinstance(found, IsPullRequest) else found.issue


def ask_about(gh: Gh, repo: str, number: int) -> IssueAnswer | IsPullRequest:
    """Like read_issue, with what GitHub answered."""
    owner, name = repo.split("/")
    try:
        data, problems = gh.graphql("issue.graphql", "-f", "operationName=One", "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={number}")
        node = data["repository"]["issueOrPullRequest"]
        if node is None:
            raise FetchError(joined([problem.message for problem in problems]) or "GitHub did not say anything about it")
        if node["__typename"] == "PullRequest":
            return IsPullRequest(node["repository"]["nameWithOwner"], node["number"])
        return _answer(node, data["viewer"]["login"])
    except FetchError as error:
        if _NOT_THERE in str(error):
            raise FetchError(str(error), error.output, 404) from error
        raise
    except UNREADABLE as error:
        raise unreadable(error) from error


def read_issues(gh: Gh, ids: Sequence[str]) -> tuple[dict[str, IssueAnswer], bool]:
    """Those issues, by id, at most 50, but for those that GitHub didn't give, and whether it cut some short because that
    was too much at once. Raises FetchError."""
    data, problems = gh.graphql("issue.graphql", "-f", "operationName=ById", *(arg for id in ids for arg in ("-f", f"ids[]={id}")))
    answers: dict[str, IssueAnswer] = {}
    try:
        viewer, nodes = data["viewer"]["login"], list(data["nodes"])
    except UNREADABLE as error:
        raise unreadable(error) from error
    cut_short = [problem for problem in problems if problem.is_too_much]
    lacking = incomplete(cut_short, "nodes")
    for at, node in enumerate(nodes):
        if not node or at in lacking:
            continue
        try:
            answer = _answer(node, viewer)
        except UNREADABLE:
            continue  # It doesn't keep the others from being saved.
        answers[answer.issue.id] = answer
    return answers, bool(cut_short)


def saved_issue(content: str) -> IssueDetails:
    """Of an IssueAnswer's content. Raises one of UNREADABLE when it isn't that."""
    saved = json.loads(content)
    return _details(saved["node"], saved["viewer"])


def read_labels(gh: Gh, repo: str) -> RepositoryLabels:
    """Raises FetchError."""
    owner, name = repo.split("/")
    labels: list[RepositoryLabel] = []
    cursor: tuple[str, ...] = ()
    try:
        while True:
            data, _ = gh.graphql("labels.graphql", "-f", f"owner={owner}", "-f", f"name={name}", *cursor)
            repository = data["repository"]
            page = repository["labels"]
            labels += [RepositoryLabel(node["name"], node["color"], node["description"] or "") for node in page["nodes"] if node]
            if not page["pageInfo"]["hasNextPage"]:
                return RepositoryLabels(repository["id"], Permission(repository["viewerPermission"]), tuple(labels))
            cursor = ("-f", f"endCursor={page['pageInfo']['endCursor']}")
    except UNREADABLE as error:
        raise unreadable(error) from error


def _answer(node: dict[str, Any], viewer: str) -> IssueAnswer:
    return IssueAnswer(_details(node, viewer), json.dumps({"viewer": viewer, "node": node}))


def _details(node: dict[str, Any], viewer: str) -> IssueDetails:
    comments = tuple(
        Remark(parse_actor(comment["author"]), None, comment["bodyHTML"], datetime.fromisoformat(comment["createdAt"]), comment["url"])
        for comment in node["comments"]["nodes"] if comment
    )
    statuses = (node["repository"].get("planningStatuses") or {}).get("nodes") or ()
    return IssueDetails(
        id=node["id"],
        repo=node["repository"]["nameWithOwner"],
        number=node["number"],
        title=node["title"],
        url=node["url"],
        is_open=node["state"] == "OPEN",
        created_at=datetime.fromisoformat(node["createdAt"]),
        updated_at=datetime.fromisoformat(node["updatedAt"]),
        author=parse_actor(node["author"]),
        labels=parse_labels(node["labels"]),
        assignees=parse_people(node["assignees"]),
        body=unix_lines(node["body"]),
        body_html=node["bodyHTML"],
        comments=comments,
        older_comments=node["comments"]["totalCount"] - len(comments),
        own_comments=tuple(
            OwnComment(comment["databaseId"], comment["url"], unix_lines(comment["body"]))
            for comment in node["comments"]["nodes"] if comment and comment["viewerCanUpdate"] and comment["viewerDidAuthor"]
        ),
        parent=_issue_link(node["parent"]) if node["parent"] else None,
        sub_issues=_links(node["subIssues"], _issue_link),
        blockers=_links(node["blockedBy"], _issue_link),
        pulls=_links(node["closedByPullRequestsReferences"], parse_closing_pull),
        obstacle=_obstacle(node),
        can_close=node["viewerCanClose"],
        can_reopen=node["viewerCanReopen"],
        can_label=node["viewerCanLabel"],
        can_assign=node["viewerCanAssign"],
        can_update=node["viewerCanUpdate"],
        viewer=viewer,
        status=parse_status(node.get("status")),
        statuses=tuple(status for status in map(parse_status, statuses) if status),
        can_set_status=node["viewerCanSetStatus"],
        state_reason=StateReason(node["stateReason"]) if node["stateReason"] else None,
        duplicate_of=Original(node["duplicateOf"]["id"], parse_linked(node["duplicateOf"])) if node["duplicateOf"] else None,
        open_blockers=node["issueDependenciesSummary"]["blockedBy"],
    )


def _obstacle(node: dict[str, Any]) -> CommentObstacle | None:
    """GitHub has no field that says whether you can comment."""
    repository = node["repository"]
    if repository["isArchived"]:
        return CommentObstacle.ARCHIVED
    return CommentObstacle.LOCKED if node["locked"] and repository["viewerPermission"] not in TRIAGE_OR_MORE else None


def _issue_link(node: dict[str, Any]) -> IssueLink:
    return IssueLink(parse_linked(node), node["state"] == "OPEN")


def _links[T](connection: dict[str, Any], parse: Callable[[dict[str, Any]], T]) -> Links[T]:
    """GitHub leaves null in place of those it refuses: they count as not read."""
    return Links(tuple(parse(node) for node in connection["nodes"] if node), connection["totalCount"])
