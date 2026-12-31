"""Typed view of the issues read with queries/issues.graphql, what waits for you on each, and which section it belongs to."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import Any

from .model import Actor, Comment, Label, PullRequestState, parse_actor, parse_comments, parse_labels
from .triage import Badge, FollowWindow, PendingComment, Tone, issue_path, mentions, pending_comment, review_path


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

    AWAITING_REPLY = "issue-reply"
    ASSIGNED_TO_YOU = "issue-assigned"
    TO_TRIAGE = "issue-triage"
    READY_FOR_YOU = "issue-you"
    READY_FOR_AGENTS = "issue-agents"
    BLOCKED = "issue-blocked"
    WAITING = "issue-waiting"
    SNOOZED = "issue-snoozed"

    @property
    def title(self) -> str:
        return _SECTION_TEXT[self][0]

    @property
    def summary(self) -> str:
        return _SECTION_TEXT[self][1]

    @property
    def needs_you(self) -> bool:
        return self in (IssueSection.AWAITING_REPLY, IssueSection.ASSIGNED_TO_YOU, IssueSection.TO_TRIAGE, IssueSection.READY_FOR_YOU)

    @property
    def is_open(self) -> bool:
        """Whether it is unfolded. Starting an agent is optional, so one that is doesn't need to need you."""
        return self.needs_you or self is IssueSection.READY_FOR_AGENTS


_SECTION_TEXT: dict[IssueSection, tuple[str, str]] = {
    IssueSection.AWAITING_REPLY: ("Awaiting your reply", "Comments or a mention that you haven’t answered."),
    IssueSection.ASSIGNED_TO_YOU: ("Assigned to you", "Yours, and nobody said yet what comes next."),
    IssueSection.TO_TRIAGE: ("To triage", "Nobody said yet who they wait for."),
    IssueSection.READY_FOR_YOU: ("Ready for you", "Yours to do. Blocked ones come last."),
    IssueSection.READY_FOR_AGENTS: ("Ready for agents", "An agent can start on these."),
    IssueSection.BLOCKED: ("Blocked", "Waiting for another issue, or delayed."),
    IssueSection.WAITING: ("Waiting on others", "A pull request, sub-issues or somebody else has them, they need information, or won’t be done."),
    IssueSection.SNOOZED: ("Snoozed", "Back as soon as there is something new for you."),
}


@dataclass(frozen=True)
class LinkedIssue:
    """An issue that another one names."""

    number: int
    title: str
    url: str
    repo: str


@dataclass(frozen=True)
class SubIssues:
    total: int
    completed: int  # Those closed, as not planned too.

    @property
    def all_closed(self) -> bool:
        """False for an issue without any."""
        return 0 < self.total <= self.completed


@dataclass(frozen=True)
class ParentIssue(LinkedIssue):
    """The issue another one is a sub-issue of."""

    sub_issues: SubIssues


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
class Issue:
    """An open issue."""

    id: str
    number: int
    title: str
    url: str
    repo: str
    body: str  # The description, in plain text.
    created_at: datetime
    updated_at: datetime
    author: Actor | None
    labels: tuple[Label, ...]
    assignees: tuple[str, ...]
    parent: ParentIssue | None
    sub_issues: SubIssues
    blockers: tuple[Blocker, ...]  # The first 5, open or closed.
    open_blockers: int  # All those open.
    closing_pulls: tuple[ClosingPull, ...]  # The first 5.
    comments: tuple[Comment, ...]  # The last few, oldest first.
    you_commented: bool  # What GitHub's search says, of those elsewhere that mention you: your comment may be older than the ones read.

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
    in_your_repository: bool  # One you administer.
    pending_comments: tuple[PendingComment, ...]  # What waits for you, oldest first. The description can be one.
    section_without_comments: IssueSection  # Where it would be if nothing waited.

    @property
    def is_blocked(self) -> bool:
        return self.issue.open_blockers > 0

    @property
    def comes_last(self) -> bool:
        """In Ready for you, those you can't start yet come after the others."""
        return self.section is IssueSection.READY_FOR_YOU and self.is_blocked


@dataclass(frozen=True)
class FetchedIssues:
    """Your repositories' issues and those elsewhere, as last fetched."""

    issues: tuple[TriagedIssue, ...]
    fetched_at: datetime | None  # When the oldest of the two downloads was; None without any.
    is_complete: bool  # Both have data, so an issue that isn't here isn't open.


@dataclass(frozen=True)
class SubIssueGroup:
    """The sub-issues of one parent that a section shows, under its title."""

    parent: ParentIssue
    issues: tuple[TriagedIssue, ...]


def parse_issue(node: dict[str, Any]) -> Issue:
    return Issue(
        id=node["id"],
        number=node["number"],
        title=node["title"],
        url=node["url"],
        repo=node["repository"]["nameWithOwner"],
        body=node["bodyText"],
        created_at=datetime.fromisoformat(node["createdAt"]),
        updated_at=datetime.fromisoformat(node["updatedAt"]),
        author=parse_actor(node["author"]),
        labels=parse_labels(node["labels"]),
        assignees=tuple(assignee["login"] for assignee in node["assignees"]["nodes"] if assignee),
        parent=_parent(node["parent"]) if node["parent"] else None,
        sub_issues=_sub_issues(node),
        blockers=tuple(Blocker(parse_linked(blocker), blocker["state"] == "OPEN") for blocker in node["blockedBy"]["nodes"] if blocker),
        open_blockers=node["issueDependenciesSummary"]["blockedBy"],
        closing_pulls=tuple(parse_closing_pull(pull) for pull in node["closedByPullRequestsReferences"]["nodes"] if pull),
        comments=parse_comments(node["comments"]),
        you_commented=node.get("youCommented", False),  # A fetch adds it: it isn't GitHub's.
    )


def parse_linked(node: dict[str, Any]) -> LinkedIssue:
    return LinkedIssue(node["number"], node["title"], node["url"], node["repository"]["nameWithOwner"])


def _parent(node: dict[str, Any]) -> ParentIssue:
    return ParentIssue(node["number"], node["title"], node["url"], node["repository"]["nameWithOwner"], _sub_issues(node))


def _sub_issues(node: dict[str, Any]) -> SubIssues:
    return SubIssues(node["subIssuesSummary"]["total"], node["subIssuesSummary"]["completed"])


def parse_closing_pull(node: dict[str, Any]) -> ClosingPull:
    return ClosingPull(node["number"], node["title"], node["url"], node["repository"]["nameWithOwner"], PullRequestState(node["state"]))


def triage_issues(yours: Iterable[Issue], viewer: str, elsewhere: Iterable[Issue] = ()) -> list[TriagedIssue]:
    """In the page's order: by section, then by last update, newest first. Ready for you has those you can start first.
    `yours` are those of your repositories; one that is also in `elsewhere` counts as theirs."""
    yours = tuple(yours)
    found = {issue.id for issue in yours}
    triaged = [_triage(issue, viewer, True) for issue in yours]
    triaged += [_triage(issue, viewer, False) for issue in elsewhere if issue.id not in found]
    return in_page_order(triaged)


def in_page_order(issues: Iterable[TriagedIssue]) -> list[TriagedIssue]:
    """By section, then by last update, newest first. Ready for you has those you can start first."""
    order = list(IssueSection)
    return sorted(issues, key=lambda item: (order.index(item.section), item.comes_last, -item.issue.updated_at.timestamp()))


def within_period(issues: Iterable[TriagedIssue], window: FollowWindow, now: datetime) -> list[TriagedIssue]:
    """Drops issues outside your repositories that nobody updated within the window."""
    cutoff = now - timedelta(days=window)
    return [item for item in issues if item.in_your_repository or item.issue.updated_at >= cutoff]


def without_headers(issues: Iterable[TriagedIssue]) -> list[TriagedIssue]:
    """The rows for the issues shown. A parent that one of them names is only their header, unless a comment there waits for
    you."""
    issues = tuple(issues)
    parents = {item.issue.parent.url for item in issues if item.issue.parent}
    return [item for item in issues if item.pending_comments or item.issue.url not in parents]


def group_sub_issues(issues: Iterable[TriagedIssue]) -> list[TriagedIssue | SubIssueGroup]:
    """One section's rows, as triage_issues sorted them, with those of each parent together. A group is placed by its newest
    row, and comes last when all of them do."""
    together: dict[str, list[TriagedIssue]] = {}
    for item in issues:
        together.setdefault(item.issue.parent.url if item.issue.parent else item.issue.url, []).append(item)
    placed = sorted(together.values(), key=lambda rows: (all(row.comes_last for row in rows), -max(row.issue.updated_at for row in rows).timestamp()))
    return [SubIssueGroup(rows[0].issue.parent, tuple(rows)) if rows[0].issue.parent else rows[0] for rows in placed]


def _triage(issue: Issue, viewer: str, in_your_repository: bool) -> TriagedIssue:
    closing = tuple(pull for pull in issue.closing_pulls if pull.state is PullRequestState.OPEN)
    blockers = tuple(blocker.issue for blocker in issue.blockers if blocker.is_open)
    badges = [_sub_issues_badge(issue.sub_issues)] if issue.sub_issues.total else []
    badges += [_closing_badge(issue, pull) for pull in closing]
    if issue.open_blockers:
        badges.append(_blocked_badge(issue, blockers))
    waiting = _pending_comments(issue, viewer, in_your_repository)
    if closing or issue.assignees and viewer not in issue.assignees:
        without_comments = IssueSection.WAITING
    else:
        without_comments = _section(issue, viewer, in_your_repository)
    section = IssueSection.AWAITING_REPLY if waiting else without_comments
    return TriagedIssue(issue, section, tuple(badges), blockers, in_your_repository, waiting, without_comments)


def _pending_comments(issue: Issue, viewer: str, in_your_repository: bool) -> tuple[PendingComment, ...]:
    """People's comments since your last one. On an issue that isn't yours in any way, only when the last one @mentions
    you, and only those that do until you comment. Else the description there, when it @mentions you, until you comment."""
    said = [comment for comment in issue.comments if comment.author and not comment.author.is_bot]
    mine = [at for at, comment in enumerate(said) if comment.author and comment.author.login == viewer]
    waiting = said[mine[-1] + 1 :] if mine else said
    if not (in_your_repository or issue.author_login == viewer or viewer in issue.assignees):
        commented = bool(mine) or issue.you_commented
        if not (waiting and mentions(waiting[-1].body, viewer)):
            asks_you = not commented and mentions(issue.body, viewer)
            return (PendingComment(issue.author_login, issue.body, issue.url, issue.created_at, None),) if asks_you else ()
        if not commented:
            waiting = [comment for comment in waiting if mentions(comment.body, viewer)]
    return tuple(pending_comment(comment, None) for comment in waiting)


def _section(issue: Issue, viewer: str, in_your_repository: bool) -> IssueSection:
    """What the sub-issues say, else the labels and blockers, of an issue that is yours to look at."""
    if issue.sub_issues.total:  # A parent with a row: none of its open sub-issues is on the page.
        return IssueSection.READY_FOR_YOU if issue.sub_issues.all_closed else IssueSection.WAITING
    match TriageLabel.of(issue.labels):
        case None if viewer in issue.assignees:
            return IssueSection.ASSIGNED_TO_YOU
        case None if not in_your_repository:
            return IssueSection.WAITING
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


def _sub_issues_badge(sub_issues: SubIssues) -> Badge:
    """What a parent's own row says of them."""
    total = sub_issues.total
    if sub_issues.all_closed:
        return Badge("All sub-issues closed", Tone.SUCCESS, tip=f"All {total} are closed: check it, then close it.")
    return Badge(f"{sub_issues.completed} of {total} sub-issue{'' if total == 1 else 's'} done", Tone.NEUTRAL)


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
