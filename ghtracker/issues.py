"""Typed view of the issues read with queries/issues.graphql, and which section each belongs to."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any

from .model import Actor, Comment, Label, PullRequestState, parse_actor, parse_comments, parse_labels
from .triage import Badge, Tone, issue_path, review_path


class TriageLabel(Enum):
    """The label that says who an issue waits for. Declaration order is its priority: with several, the first counts."""

    NEEDS_TRIAGE = "needs-triage"
    DELAYED = "delayed"
    NEEDS_INFO = "needs-info"
    WONTFIX = "wontfix"
    READY_FOR_HUMAN = "ready-for-human"
    READY_FOR_AGENT = "ready-for-agent"

    @classmethod
    def of(cls, labels: Iterable[Label]) -> TriageLabel | None:
        """The one that counts among those, whatever their case; None when the issue hasn't been triaged."""
        names = {label.name.lower() for label in labels}
        return next((label for label in cls if label.value in names), None)


class IssueSection(Enum):
    """Where an issue is shown. Declaration order is display order; each issue is in exactly one. Their values are on the
    page along with the lanes' (triage.Lane), so none is the same."""

    TO_TRIAGE = "issue-triage"
    READY_FOR_YOU = "issue-you"
    READY_FOR_AGENTS = "issue-agents"
    BLOCKED = "issue-blocked"
    WAITING = "issue-waiting"

    @property
    def title(self) -> str:
        return _SECTION_TEXT[self][0]

    @property
    def summary(self) -> str:
        return _SECTION_TEXT[self][1]

    @property
    def needs_you(self) -> bool:
        return self in (IssueSection.TO_TRIAGE, IssueSection.READY_FOR_YOU)

    @property
    def is_open(self) -> bool:
        """Whether it is unfolded. Starting an agent is optional, so one that is doesn't need to need you."""
        return self.needs_you or self is IssueSection.READY_FOR_AGENTS


_SECTION_TEXT: dict[IssueSection, tuple[str, str]] = {
    IssueSection.TO_TRIAGE: ("To triage", "Nobody said yet who they wait for."),
    IssueSection.READY_FOR_YOU: ("Ready for you", "Yours to do. Blocked ones come last."),
    IssueSection.READY_FOR_AGENTS: ("Ready for agents", "An agent can start on these."),
    IssueSection.BLOCKED: ("Blocked", "Waiting for another issue, or delayed."),
    IssueSection.WAITING: ("Waiting on others", "A pull request will close them, they need information, or won’t be done."),
}


@dataclass(frozen=True)
class LinkedIssue:
    """An issue that another one names."""

    number: int
    title: str
    url: str
    repo: str


@dataclass(frozen=True)
class Blocker:
    issue: LinkedIssue
    is_open: bool  # A closed one blocks nothing.


@dataclass(frozen=True)
class ClosingPull:
    """A pull request that closes the issue once merged."""

    number: int
    title: str
    url: str
    repo: str
    state: PullRequestState


@dataclass(frozen=True)
class SubIssues:
    total: int
    completed: int


@dataclass(frozen=True)
class Issue:
    """An open issue."""

    id: str
    number: int
    title: str
    url: str
    repo: str
    created_at: datetime
    updated_at: datetime
    author: Actor | None
    labels: tuple[Label, ...]
    assignees: tuple[str, ...]
    parent: LinkedIssue | None
    sub_issues: SubIssues
    blockers: tuple[Blocker, ...]  # The first 5, open or closed.
    open_blockers: int  # All those open.
    closing_pulls: tuple[ClosingPull, ...]  # The first 5.
    comments: tuple[Comment, ...]  # The last few, oldest first.

    @property
    def author_login(self) -> str:
        """GitHub shows deleted accounts as `ghost`."""
        return self.author.login if self.author else "ghost"


@dataclass(frozen=True)
class TriagedIssue:
    issue: Issue
    section: IssueSection
    badges: tuple[Badge, ...]
    blockers: tuple[LinkedIssue, ...]  # The open ones that were read: `issue.open_blockers` counts them all.

    @property
    def is_blocked(self) -> bool:
        return self.issue.open_blockers > 0


def parse_issue(node: dict[str, Any]) -> Issue:
    return Issue(
        id=node["id"],
        number=node["number"],
        title=node["title"],
        url=node["url"],
        repo=node["repository"]["nameWithOwner"],
        created_at=datetime.fromisoformat(node["createdAt"]),
        updated_at=datetime.fromisoformat(node["updatedAt"]),
        author=parse_actor(node["author"]),
        labels=parse_labels(node["labels"]),
        assignees=tuple(assignee["login"] for assignee in node["assignees"]["nodes"] if assignee),
        parent=parse_linked(node["parent"]) if node["parent"] else None,
        sub_issues=SubIssues(node["subIssuesSummary"]["total"], node["subIssuesSummary"]["completed"]),
        blockers=tuple(Blocker(parse_linked(blocker), blocker["state"] == "OPEN") for blocker in node["blockedBy"]["nodes"] if blocker),
        open_blockers=node["issueDependenciesSummary"]["blockedBy"],
        closing_pulls=tuple(parse_closing_pull(pull) for pull in node["closedByPullRequestsReferences"]["nodes"] if pull),
        comments=parse_comments(node["comments"]),
    )


def parse_linked(node: dict[str, Any]) -> LinkedIssue:
    return LinkedIssue(node["number"], node["title"], node["url"], node["repository"]["nameWithOwner"])


def parse_closing_pull(node: dict[str, Any]) -> ClosingPull:
    return ClosingPull(node["number"], node["title"], node["url"], node["repository"]["nameWithOwner"], PullRequestState(node["state"]))


def triage_issues(issues: Iterable[Issue]) -> list[TriagedIssue]:
    """In the page's order: by section, then by last update, newest first. Ready for you has those you can start first."""
    order = list(IssueSection)
    return sorted(
        map(_triage, issues),
        key=lambda item: (order.index(item.section), item.section is IssueSection.READY_FOR_YOU and item.is_blocked, -item.issue.updated_at.timestamp()),
    )


def _triage(issue: Issue) -> TriagedIssue:
    closing = tuple(pull for pull in issue.closing_pulls if pull.state is PullRequestState.OPEN)
    blockers = tuple(blocker.issue for blocker in issue.blockers if blocker.is_open)
    badges = [_closing_badge(issue, pull) for pull in closing]
    if issue.open_blockers:
        badges.append(_blocked_badge(issue, blockers))
    return TriagedIssue(issue, IssueSection.WAITING if closing else _section(issue), tuple(badges), blockers)


def _section(issue: Issue) -> IssueSection:
    """What the labels and blockers say."""
    match TriageLabel.of(issue.labels):
        case None | TriageLabel.NEEDS_TRIAGE:
            return IssueSection.TO_TRIAGE
        case TriageLabel.DELAYED:
            return IssueSection.BLOCKED
        case TriageLabel.NEEDS_INFO | TriageLabel.WONTFIX:
            return IssueSection.WAITING
        case TriageLabel.READY_FOR_HUMAN:
            return IssueSection.READY_FOR_YOU
        case TriageLabel.READY_FOR_AGENT:
            return IssueSection.BLOCKED if issue.open_blockers else IssueSection.READY_FOR_AGENTS


def _name(issue: Issue, repo: str, number: int) -> str:
    """How GitHub writes, on that issue, one in `repo`."""
    return f"{'' if repo == issue.repo else repo}#{number}"


def _closing_badge(issue: Issue, pull: ClosingPull) -> Badge:
    return Badge(f"{_name(issue, pull.repo, pull.number)} will close it", Tone.INFO, review_path(pull.repo, pull.number), pull.title)


def _blocked_badge(issue: Issue, blockers: tuple[LinkedIssue, ...]) -> Badge:
    """`blockers` are those that were read; without any, the badge links to the issue, where GitHub lists them."""
    count = issue.open_blockers
    if not blockers:
        return Badge(f"Blocked by {count} issue{'' if count == 1 else 's'}", Tone.WARNING, issue.url)
    first = blockers[0]
    more = f" and {count - 1} more" if count > 1 else ""
    tip = ", ".join(f"{_name(issue, blocker.repo, blocker.number)} {blocker.title}" for blocker in blockers)
    return Badge(f"Blocked by {_name(issue, first.repo, first.number)}{more}", Tone.WARNING, issue_path(first.repo, first.number), tip)
