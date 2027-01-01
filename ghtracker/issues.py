"""Typed view of the issues read with queries/issues.graphql, what waits for you on each, and which section it belongs to."""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from enum import Enum
from typing import Any

from .model import Actor, Comment, Label, Permission, PullRequestState, StatusKey, can_comment, parse_actor, parse_comments, parse_labels
from .triage import Badge, FollowWindow, PendingComment, Tone, issue_path, mentions, pending_comment, review_path


class Meaning(Enum):
    """What a label says of who an issue waits for. Declaration order is their priority: with several, the first counts.
    The values but for `triaged` are the names that have that meaning everywhere, until you say otherwise of one."""

    NEEDS_TRIAGE = "needs-triage"
    DELAYED = "delayed"
    NEEDS_INFO = "needs-info"
    WONTFIX = "wontfix"
    READY_FOR_HUMAN = "ready-for-human"
    READY_FOR_AGENT = "ready-for-agent"
    TRIAGED = "triaged"  # Somebody has looked at it: nothing is said of what comes next.

    @property
    def title(self) -> str:
        return _MEANING_TITLES[self]

    @classmethod
    def by_name(cls, name: str) -> Meaning | None:
        """What a label of that name means, whatever the capitals, when you said nothing of it."""
        return _BY_NAME.get(name.lower())


_MEANING_TITLES: dict[Meaning, str] = {
    Meaning.NEEDS_TRIAGE: "Needs triage",
    Meaning.DELAYED: "Delayed",
    Meaning.NEEDS_INFO: "Needs information",
    Meaning.WONTFIX: "Won’t be done",
    Meaning.READY_FOR_HUMAN: "Ready for a person",
    Meaning.READY_FOR_AGENT: "Ready for an agent",
    Meaning.TRIAGED: "Triaged",
}
_BY_NAME = {meaning.value: meaning for meaning in Meaning if meaning is not Meaning.TRIAGED}


@dataclass(frozen=True)
class Meanings:
    """What the labels of one repository mean."""

    said: Mapping[str, Meaning | None] = field(default_factory=dict)  # Of those you said something of, by name in lowercase.

    def of(self, name: str) -> Meaning | None:
        """None for a label that says nothing of that."""
        return self.said.get(name.lower(), Meaning.by_name(name))

    def that_counts(self, labels: Iterable[Label]) -> Meaning | None:
        """The one of those of an issue; None when it hasn't been triaged."""
        found = {self.of(label.name) for label in labels}
        return next((meaning for meaning in Meaning if meaning in found), None)

    def first(self, meaning: Meaning, names: Iterable[str]) -> str | None:
        """The first of those names that has that meaning."""
        return next((name for name in names if self.of(name) is meaning), None)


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
    IssueSection.ASSIGNED_TO_YOU: ("Assigned to you", "Yours, with no next step decided yet."),
    IssueSection.TO_TRIAGE: ("To triage", "Nobody has said yet who should act on these."),
    IssueSection.READY_FOR_YOU: ("Ready for you", "Yours to do. Blocked ones come last."),
    IssueSection.READY_FOR_AGENTS: ("Ready for agents", "An agent can start on these."),
    IssueSection.BLOCKED: ("Blocked", "Waiting for another issue, or delayed."),
    IssueSection.WAITING: ("Waiting on others", "In progress elsewhere, waiting for someone else or for information, or won’t be done."),
    IssueSection.SNOOZED: ("Snoozed", "Back once there is something new for you, or at the time you picked."),
}


# An owner and a name, as GitHub allows them.
_REPOSITORY = r"[A-Za-z0-9][\w-]*/(?!\.\.?(?:[/#]|$))[\w.-]+"
_NUMBER = r"(?P<number>[1-9]\d{0,9})"
# How you can name an issue: by its number, as GitHub writes one of another repository, or by its address, which can turn
# out to be a pull request's.
_TYPED = tuple(re.compile(pattern, re.ASCII) for pattern in (
    rf"#?{_NUMBER}",
    rf"(?P<repo>{_REPOSITORY})#{_NUMBER}",
    rf"https://github\.com/(?P<repo>{_REPOSITORY})/(?:issues|pull)/{_NUMBER}(?:[/?#]\S*)?",
))


# A repository as you can name it: as `owner/name`, or by an address of it on GitHub.
_TYPED_REPOSITORY = re.compile(rf"(?:(?:https?://)?(?:www\.)?github\.com/)?(?P<repo>{_REPOSITORY}?)(?:\.git)?(?:[/?#]\S*)?", re.ASCII)


def typed_repository(text: str) -> str | None:
    """The `owner/name` that `text` names; None when it names none."""
    match = _TYPED_REPOSITORY.fullmatch(text.strip())
    return match["repo"] if match else None


@dataclass(frozen=True)
class IssueKey:
    repo: str  # `owner/name`
    number: int

    @property
    def url(self) -> str:
        return f"https://github.com/{self.repo}/issues/{self.number}"

    @classmethod
    def typed(cls, text: str, here: str) -> IssueKey | None:
        """The one that `text` names, on an issue of the repository `here`; None when it names none."""
        match = next(filter(None, (pattern.fullmatch(text.strip()) for pattern in _TYPED)), None)
        return cls(match.groupdict().get("repo", here), int(match["number"])) if match else None


@dataclass(frozen=True)
class IssueStatus:
    """A status that GitHub gives issues. Their names can change, so nothing that matters depends on one."""

    id: str
    name: str
    is_open: bool  # Whether an issue that has it is open.
    key: StatusKey


def parse_status(node: dict[str, Any] | None) -> IssueStatus | None:
    """None without one, as on an issue older than statuses."""
    if not node or not node.get("category"):
        return None
    return IssueStatus(node["id"], node["name"], node["category"]["state"] == "OPEN", StatusKey(node["category"]["key"]))


# What the list's rows say of a status. Those of other categories say whether it is open.
_STATUS_TONES: dict[StatusKey, Tone] = {
    StatusKey.BACKLOG: Tone.NEUTRAL,
    StatusKey.PLANNED: Tone.INFO,
    StatusKey.STARTED: Tone.SUCCESS,
    StatusKey.NOT_PLANNED: Tone.NEUTRAL,
    StatusKey.DUPLICATE: Tone.NEUTRAL,
}
_UNSAID_STATUS = "Backlog"  # Nearly every issue has it, so a row doesn't say it.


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
    repo_id: str  # GitHub's id of it, which a rename keeps.
    permission: Permission  # Yours on it.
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
    can_comment: bool
    you_commented: bool  # What GitHub's search says, of those elsewhere that mention you: your comment may be older than the ones read.
    status: IssueStatus | None

    @property
    def shown_status(self) -> IssueStatus | None:
        """The one its row says."""
        return self.status if self.status and self.status.name != _UNSAID_STATUS else None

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
    is_followed: bool  # Its repository is one you follow.
    pending_comments: tuple[PendingComment, ...]  # What waits for you, oldest first. The description can be one.
    section_without_comments: IssueSection  # Where it would be if nothing waited.
    snoozed_until: datetime | None = None  # When it comes back at the latest, if at a time.

    @property
    def is_blocked(self) -> bool:
        return self.issue.open_blockers > 0

    @property
    def comes_last(self) -> bool:
        """In Ready for you, those you can't start yet come after the others."""
        return self.section is IssueSection.READY_FOR_YOU and self.is_blocked

    @property
    def back_at(self) -> float:
        """To sort by: those that come back at a time first, soonest first."""
        return self.snoozed_until.timestamp() if self.snoozed_until else math.inf


@dataclass(frozen=True)
class FetchedIssues:
    """The issues of the repositories you follow and those elsewhere, as last fetched."""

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
        repo_id=node["repository"]["id"],
        permission=Permission(node["repository"]["viewerPermission"]),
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
        can_comment=can_comment(node),
        you_commented=node.get("youCommented", False),  # A fetch adds it: it isn't GitHub's.
        status=parse_status(node.get("status")),  # Not in what was saved before they were read.
    )


def parse_linked(node: dict[str, Any]) -> LinkedIssue:
    return LinkedIssue(node["number"], node["title"], node["url"], node["repository"]["nameWithOwner"])


def _parent(node: dict[str, Any]) -> ParentIssue:
    return ParentIssue(node["number"], node["title"], node["url"], node["repository"]["nameWithOwner"], _sub_issues(node))


def _sub_issues(node: dict[str, Any]) -> SubIssues:
    return SubIssues(node["subIssuesSummary"]["total"], node["subIssuesSummary"]["completed"])


def parse_closing_pull(node: dict[str, Any]) -> ClosingPull:
    return ClosingPull(node["number"], node["title"], node["url"], node["repository"]["nameWithOwner"], PullRequestState(node["state"]))


def triage_issues(followed: Iterable[Issue], viewer: str, elsewhere: Iterable[Issue] = (), *, meanings: Callable[[str], Meanings]) -> list[TriagedIssue]:
    """In the page's order: by section, then by last update, newest first. Ready for you has those you can start first.
    `followed` are those of the repositories you follow; one that is also in `elsewhere` counts as theirs. `meanings`
    gives those of a repository's labels, by its id."""
    followed, elsewhere = tuple(followed), tuple(elsewhere)
    found = {issue.id for issue in followed}
    commented = {issue.id for issue in elsewhere if issue.you_commented}  # Only the search for those elsewhere says.
    triaged = [_triage(replace(issue, you_commented=True) if issue.id in commented else issue, viewer, True, meanings(issue.repo_id)) for issue in followed]
    triaged += [_triage(issue, viewer, False, meanings(issue.repo_id)) for issue in elsewhere if issue.id not in found]
    return in_page_order(triaged)


def involves(issue: Issue, viewer: str) -> bool:
    """Whether it is yours in some way, as far as what is read of it tells: you opened it, are assigned to it, commented
    or are @mentioned."""
    return (
        issue.author_login == viewer or viewer in issue.assignees or issue.you_commented or mentions(issue.body, viewer)
        or any(comment.author and comment.author.login == viewer or mentions(comment.body, viewer) for comment in issue.comments)
    )


def in_page_order(issues: Iterable[TriagedIssue]) -> list[TriagedIssue]:
    """By section, then by last update, newest first. Ready for you has those you can start first, and Snoozed those that
    come back at a time, soonest first."""
    order = list(IssueSection)
    return sorted(issues, key=lambda item: (order.index(item.section), item.back_at, item.comes_last, -item.issue.updated_at.timestamp()))


def within_period(issues: Iterable[TriagedIssue], window: FollowWindow, now: datetime) -> list[TriagedIssue]:
    """Drops issues outside the repositories you follow that nobody updated within the window."""
    cutoff = now - timedelta(days=window)
    return [item for item in issues if item.is_followed or item.issue.updated_at >= cutoff]


def without_headers(issues: Iterable[TriagedIssue]) -> list[TriagedIssue]:
    """The rows for the issues shown. A parent that one of them names is only their header, unless a comment there waits for
    you."""
    issues = tuple(issues)
    parents = {item.issue.parent.url for item in issues if item.issue.parent}
    return [item for item in issues if item.pending_comments or item.issue.url not in parents]


def group_sub_issues(issues: Iterable[TriagedIssue]) -> list[TriagedIssue | SubIssueGroup]:
    """One section's rows, as triage_issues sorted them, with those of each parent together. A group is placed by the
    first of its rows to come back at a time, then by its newest one, and comes last when all of them do."""
    together: dict[str, list[TriagedIssue]] = {}
    for item in issues:
        together.setdefault(item.issue.parent.url if item.issue.parent else item.issue.url, []).append(item)
    placed = sorted(together.values(), key=lambda rows: (min(row.back_at for row in rows), all(row.comes_last for row in rows), -max(row.issue.updated_at for row in rows).timestamp()))
    return [SubIssueGroup(rows[0].issue.parent, tuple(rows)) if rows[0].issue.parent else rows[0] for rows in placed]


def _triage(issue: Issue, viewer: str, is_followed: bool, meanings: Meanings) -> TriagedIssue:
    closing = tuple(pull for pull in issue.closing_pulls if pull.state is PullRequestState.OPEN)
    blockers = tuple(blocker.issue for blocker in issue.blockers if blocker.is_open)
    badges = [_status_badge(issue.shown_status)] if issue.shown_status else []
    badges += [_sub_issues_badge(issue.sub_issues)] if issue.sub_issues.total else []
    badges += work_badges(issue.repo, issue.url, closing, blockers, issue.open_blockers)
    waiting = _pending_comments(issue, viewer, is_followed and issue.permission is Permission.ADMIN)
    if closing or issue.assignees and viewer not in issue.assignees:
        without_comments = IssueSection.WAITING
    else:
        without_comments = _section(issue, viewer, is_followed and issue.permission.can_triage, meanings)
    section = IssueSection.AWAITING_REPLY if waiting else without_comments
    return TriagedIssue(issue, section, tuple(badges), blockers, is_followed, waiting, without_comments)


def _pending_comments(issue: Issue, viewer: str, is_administered: bool) -> tuple[PendingComment, ...]:
    """People's comments since your last one. On an issue that isn't yours in any way, only when the last one @mentions
    you, and only those that do until you comment. Else the description there, when it @mentions you, until you comment."""
    said = [comment for comment in issue.comments if comment.author and not comment.author.is_bot]
    mine = [at for at, comment in enumerate(said) if comment.author and comment.author.login == viewer]
    waiting = said[mine[-1] + 1 :] if mine else said
    if not (is_administered or issue.author_login == viewer or viewer in issue.assignees):
        commented = bool(mine) or issue.you_commented
        if not (waiting and mentions(waiting[-1].body, viewer)):
            asks_you = not commented and mentions(issue.body, viewer)
            return (PendingComment(issue.author_login, issue.body, issue.url, issue.created_at, None, None, issue.can_comment),) if asks_you else ()
        if not commented:
            waiting = [comment for comment in waiting if mentions(comment.body, viewer)]
    return tuple(pending_comment(comment, issue.can_comment) for comment in waiting)


def _section(issue: Issue, viewer: str, can_triage: bool, meanings: Meanings) -> IssueSection:
    """What the sub-issues say, else the labels and blockers, of an issue that is yours to look at."""
    if issue.sub_issues.total:  # A parent with a row: none of its open sub-issues is on the page.
        return IssueSection.READY_FOR_YOU if issue.sub_issues.all_closed else IssueSection.WAITING
    match meanings.that_counts(issue.labels):
        case None if viewer in issue.assignees:
            return IssueSection.ASSIGNED_TO_YOU
        case None | Meaning.NEEDS_TRIAGE if can_triage:
            return IssueSection.TO_TRIAGE
        case None | Meaning.NEEDS_TRIAGE | Meaning.TRIAGED:
            return IssueSection.ASSIGNED_TO_YOU if viewer in issue.assignees else IssueSection.WAITING
        case Meaning.DELAYED:
            return IssueSection.BLOCKED
        case Meaning.NEEDS_INFO | Meaning.WONTFIX:
            return IssueSection.WAITING
        case Meaning.READY_FOR_HUMAN:
            return IssueSection.READY_FOR_YOU
        case Meaning.READY_FOR_AGENT:
            return IssueSection.BLOCKED if issue.open_blockers else IssueSection.READY_FOR_AGENTS


def work_badges(repo: str, url: str, pulls: Iterable[ClosingPull], blockers: tuple[LinkedIssue, ...], open_blockers: int) -> list[Badge]:
    """Where the work on the issue of `repo` at `url` is: the open pull requests among `pulls`, which will close it, and
    what blocks it. `blockers` are the open ones that were read, and `open_blockers` counts them all."""
    badges = [_closing_badge(repo, pull) for pull in pulls if pull.state is PullRequestState.OPEN]
    if open_blockers:
        badges.append(_blocked_badge(repo, url, blockers, open_blockers))
    return badges


def _status_badge(status: IssueStatus) -> Badge:
    tone = _STATUS_TONES.get(status.key, Tone.SUCCESS if status.is_open else Tone.NEUTRAL)
    return Badge(status.name, tone, tip="Its status on GitHub")


def named(here: str, repo: str, number: int) -> str:
    """How GitHub writes, in the repository `here`, an issue or a pull request of `repo`."""
    return f"{'' if repo == here else repo}#{number}"


def _sub_issues_badge(sub_issues: SubIssues) -> Badge:
    """What a parent's own row says of them."""
    total = sub_issues.total
    if sub_issues.all_closed:
        return Badge("All sub-issues closed", Tone.SUCCESS, tip=f"All {total} are closed: check it, then close it.")
    return Badge(f"{sub_issues.completed} of {total} sub-issue{'' if total == 1 else 's'} done", Tone.NEUTRAL)


def _closing_badge(repo: str, pull: ClosingPull) -> Badge:
    return Badge(f"{named(repo, pull.repo, pull.number)} will close it", Tone.INFO, review_path(pull.repo, pull.number), pull.title)


def _blocked_badge(repo: str, url: str, blockers: tuple[LinkedIssue, ...], count: int) -> Badge:
    """Without a blocker that was read, the badge links to the issue, where GitHub lists them."""
    if not blockers:
        return Badge(f"Blocked by {count} issue{'' if count == 1 else 's'}", Tone.WARNING, url)
    first = blockers[0]
    more = f" and {count - 1} more" if count > 1 else ""
    tip = ", ".join(f"{named(repo, blocker.repo, blocker.number)} {blocker.title}" for blocker in blockers)
    return Badge(f"Blocked by {named(repo, first.repo, first.number)}{more}", Tone.WARNING, issue_path(first.repo, first.number), tip)
