"""Typed view of the data downloaded with the queries in queries/."""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from enum import Enum, StrEnum
from typing import Any, Self


class _GraphQLEnum(StrEnum):
    """Maps values GitHub may add in the future to UNRECOGNIZED instead of crashing."""

    @classmethod
    def _missing_(cls, value: object) -> Self:
        return cls("UNRECOGNIZED")


class PullRequestState(_GraphQLEnum):
    OPEN = "OPEN"
    CLOSED = "CLOSED"
    MERGED = "MERGED"
    UNRECOGNIZED = "UNRECOGNIZED"


class StateReason(_GraphQLEnum):
    """Why an issue is closed, or open again."""

    COMPLETED = "COMPLETED"
    NOT_PLANNED = "NOT_PLANNED"
    DUPLICATE = "DUPLICATE"
    REOPENED = "REOPENED"
    UNRECOGNIZED = "UNRECOGNIZED"


class StatusKey(_GraphQLEnum):
    """The category of an issue's status. GitHub says to expect new ones."""

    BACKLOG = "backlog"
    PLANNED = "planned"
    STARTED = "started"
    COMPLETED = "completed"
    NOT_PLANNED = "not_planned"
    DUPLICATE = "duplicate"
    UNRECOGNIZED = "UNRECOGNIZED"


class Mergeable(_GraphQLEnum):
    MERGEABLE = "MERGEABLE"
    CONFLICTING = "CONFLICTING"
    UNKNOWN = "UNKNOWN"  # GitHub computes mergeability lazily; a later fetch resolves it.
    UNRECOGNIZED = "UNRECOGNIZED"


class MergeState(_GraphQLEnum):
    BEHIND = "BEHIND"
    BLOCKED = "BLOCKED"
    CLEAN = "CLEAN"
    DIRTY = "DIRTY"
    DRAFT = "DRAFT"
    HAS_HOOKS = "HAS_HOOKS"
    UNKNOWN = "UNKNOWN"
    UNSTABLE = "UNSTABLE"
    UNRECOGNIZED = "UNRECOGNIZED"


class ReviewDecision(_GraphQLEnum):
    APPROVED = "APPROVED"
    CHANGES_REQUESTED = "CHANGES_REQUESTED"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    UNRECOGNIZED = "UNRECOGNIZED"


class ReviewState(_GraphQLEnum):
    APPROVED = "APPROVED"
    CHANGES_REQUESTED = "CHANGES_REQUESTED"
    COMMENTED = "COMMENTED"
    DISMISSED = "DISMISSED"
    PENDING = "PENDING"
    UNRECOGNIZED = "UNRECOGNIZED"


class Verdict(StrEnum):
    """What you say of a pull request when you review it, as GitHub calls it."""

    APPROVE = "APPROVE"
    REQUEST_CHANGES = "REQUEST_CHANGES"
    COMMENT = "COMMENT"

    @property
    def state(self) -> ReviewState:
        """Of a review with it."""
        return {Verdict.APPROVE: ReviewState.APPROVED, Verdict.REQUEST_CHANGES: ReviewState.CHANGES_REQUESTED, Verdict.COMMENT: ReviewState.COMMENTED}[self]


class RollupState(_GraphQLEnum):
    ERROR = "ERROR"
    EXPECTED = "EXPECTED"
    FAILURE = "FAILURE"
    PENDING = "PENDING"
    SUCCESS = "SUCCESS"
    UNRECOGNIZED = "UNRECOGNIZED"


class MergeQueueState(_GraphQLEnum):
    QUEUED = "QUEUED"
    AWAITING_CHECKS = "AWAITING_CHECKS"
    MERGEABLE = "MERGEABLE"
    UNMERGEABLE = "UNMERGEABLE"
    LOCKED = "LOCKED"
    UNRECOGNIZED = "UNRECOGNIZED"


class ActorKind(_GraphQLEnum):
    USER = "User"
    BOT = "Bot"
    MANNEQUIN = "Mannequin"
    ORGANIZATION = "Organization"
    ENTERPRISE_USER_ACCOUNT = "EnterpriseUserAccount"
    UNRECOGNIZED = "UNRECOGNIZED"


class AuthorAssociation(_GraphQLEnum):
    """What an author has to do with a repository."""

    OWNER = "OWNER"
    MEMBER = "MEMBER"
    COLLABORATOR = "COLLABORATOR"
    CONTRIBUTOR = "CONTRIBUTOR"  # Has a commit there.
    FIRST_TIME_CONTRIBUTOR = "FIRST_TIME_CONTRIBUTOR"  # Has none there yet.
    FIRST_TIMER = "FIRST_TIMER"  # Has none anywhere on GitHub yet.
    MANNEQUIN = "MANNEQUIN"
    NONE = "NONE"
    UNRECOGNIZED = "UNRECOGNIZED"

    @property
    def is_new(self) -> bool:
        return self in (AuthorAssociation.FIRST_TIME_CONTRIBUTOR, AuthorAssociation.FIRST_TIMER, AuthorAssociation.NONE)


class CheckOutcome(StrEnum):
    PASSED = "PASSED"
    FAILED = "FAILED"
    PENDING = "PENDING"
    SKIPPED = "SKIPPED"


# CheckRun.conclusion values that GitHub's own rollup treats as failures.
_FAILED_CONCLUSIONS = {"FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE"}
_SKIPPED_CONCLUSIONS = {"SKIPPED", "NEUTRAL", "STALE"}


@dataclass(frozen=True)
class Actor:
    login: str
    kind: ActorKind

    @property
    def is_bot(self) -> bool:
        return self.kind is ActorKind.BOT


TRIAGE_OR_MORE = frozenset({"ADMIN", "MAINTAIN", "WRITE", "TRIAGE"})  # Your permission on a repository.


class Permission(Enum):
    """Yours on a repository, as GitHub names it."""

    ADMIN = "ADMIN"
    MAINTAIN = "MAINTAIN"
    WRITE = "WRITE"
    TRIAGE = "TRIAGE"
    READ = "READ"

    @property
    def can_triage(self) -> bool:
        return self.value in TRIAGE_OR_MORE


@dataclass(frozen=True)
class Person:
    login: str
    name: str  # Empty without one.


@dataclass(frozen=True)
class AskedReviewers:
    """Who is asked to review a pull request now."""

    people: tuple[Person, ...] = ()
    teams: tuple[str, ...] = ()  # `org/slug`
    bots: tuple[str, ...] = ()  # And mannequins: nobody picks them.
    unseen: int = 0  # Those GitHub doesn't let you see.


@dataclass(frozen=True)
class Comment:
    author: Actor | None  # None when the account was deleted.
    body: str  # Plain text, Markdown already rendered away by GitHub.
    created_at: datetime
    url: str


@dataclass(frozen=True)
class ThreadRef:
    """What names a review thread to answer in it."""

    id: str
    first_comment: int  # GitHub's number of the comment that started it.


@dataclass(frozen=True)
class ReviewThread:
    ref: ThreadRef | None  # None without a comment.
    can_reply: bool
    is_resolved: bool
    path: str
    line: int | None  # None when the thread is on a whole file or its line no longer exists.
    started_by: str | None  # Login of whoever wrote the first comment.
    last_comment: Comment | None  # Without yours that you haven't sent.


@dataclass(frozen=True)
class Commit:
    oid: str
    author: str | None  # None when GitHub can't tie its email to an account.
    at: datetime  # When its author last made it: a rebase by somebody else doesn't count.


@dataclass(frozen=True)
class Review:
    author: str | None
    by_bot: bool
    state: ReviewState
    url: str
    submitted_at: datetime
    commit_oid: str | None  # The commit the review was made on.


@dataclass(frozen=True)
class ReviewRequest:
    """Exactly one of `user` or `team` is set when the reviewer is visible to you."""

    user: str | None
    team: str | None


@dataclass(frozen=True)
class WorkflowRun:
    """A run of a GitHub Actions workflow."""

    id: int
    attempt: int  # 1, and one more each time it is re-run.
    workflow: str  # The workflow's name.
    is_running: bool  # One of its jobs can have failed already.


@dataclass(frozen=True)
class Job:
    """What makes a check, in GitHub Actions."""

    id: int  # A new one each time it is re-run.
    name: str
    run: WorkflowRun


@dataclass(frozen=True)
class Check:
    name: str
    outcome: CheckOutcome
    url: str | None
    job: Job | None  # None for the checks of other services.


@dataclass(frozen=True)
class Label:
    name: str
    color: str


@dataclass(frozen=True)
class StackedOn:
    """The open pull request whose head branch is another's base branch: the other is stacked on it, and
    merges into its branch until it is merged."""

    number: int
    title: str
    url: str


@dataclass(frozen=True)
class LeftOn:
    """The merged pull request whose branch another is still based on: merging the other would only go into that branch."""

    number: int
    url: str
    into: str  # The branch it was merged into.
    is_into_deleted: bool


@dataclass(frozen=True)
class MergeQueueEntry:
    position: int
    state: MergeQueueState


class MergeMethod(Enum):
    """In the order GitHub offers them."""

    MERGE = "MERGE"
    SQUASH = "SQUASH"
    REBASE = "REBASE"

    @property
    def title(self) -> str:
        return {MergeMethod.MERGE: "Create a merge commit", MergeMethod.SQUASH: "Squash and merge", MergeMethod.REBASE: "Rebase and merge"}[self]


class MergeProgress(_GraphQLEnum):
    PENDING = "pending"
    MERGED = "merged"
    FAILED = "failed"
    UNRECOGNIZED = "UNRECOGNIZED"


@dataclass(frozen=True)
class MergeRequest:
    """A merge that GitHub was asked for."""

    id: str | None  # What it goes on with; None when it is over at once.
    progress: MergeProgress
    message: str


@dataclass(frozen=True)
class Branch:
    repository_id: str  # GitHub's.
    name: str


@dataclass(frozen=True)
class MergeOptions:
    """How a pull request can be merged."""

    methods: tuple[MergeMethod, ...]  # Those its repository allows.
    preferred: MergeMethod  # The one you last used there, if it's still allowed.
    deletable: Branch | None  # Its branch, when you can delete it, GitHub doesn't by itself, and it isn't a long-lived one.
    stacked_on_it: tuple[int, ...]  # Open pull requests, whoever opened them. Deleting its branch would close them.
    also_from_it: tuple[str, ...]  # The other open ones that come from its branch, which would close too: `#2`, or `owner/name#2` in another repository.
    is_deleted_by_github: bool  # Its branch, once it is merged.


@dataclass(frozen=True)
class RegisteredStack:
    """A stack that GitHub knows as one."""

    number: int
    pulls: tuple[int, ...]  # The numbers of those still open, bottom first.


@dataclass(frozen=True)
class PullRequest:
    id: str  # GitHub's, to read it again.
    number: int
    title: str
    url: str
    repo: str
    state: PullRequestState  # Search results can lag behind: one may have been closed or merged since.
    is_draft: bool
    created_at: datetime
    updated_at: datetime
    additions: int
    deletions: int
    head_ref: str
    head_oid: str
    is_from_fork: bool
    base_ref: str
    stacked_on: StackedOn | None  # None when its base branch is no open pull request's head branch, or is a long-lived one.
    left_on: LeftOn | None
    mergeable: Mergeable
    merge_state: MergeState
    merge_queue: MergeQueueEntry | None  # None when it isn't queued.
    has_merge_queue: bool  # Its base branch does: it is only merged through it.
    auto_merge: bool  # GitHub merges it on its own once it can.
    review_decision: ReviewDecision | None
    author: Actor | None
    labels: tuple[Label, ...]
    review_requests: tuple[ReviewRequest, ...]  # Of people and teams. Bots' are left out: nobody waits on them.
    latest_reviews: tuple[Review, ...]  # Each reviewer's last review, replies to threads included.
    your_last_review: Review | None  # Among your last 30, without those that only answer in threads.
    verdicts: tuple[Review, ...]  # Each reviewer's last review that wasn't only comments: those don't change a verdict.
    review_threads: tuple[ReviewThread, ...]  # The first 50.
    review_thread_count: int  # All of them.
    can_comment: bool  # In the conversation: threads have their own.
    last_comment: Comment | None  # The last by a person, among the last 10 comments.
    commit_count: int
    commits: tuple[Commit, ...]  # The last 100, oldest first.
    rollup: RollupState | None  # None when the head commit has no checks at all.
    checks: tuple[Check, ...]  # The first 100.
    check_count: int  # All of them.
    review_timeline: tuple[ReviewRequested | ReadyForReview, ...]  # The last 20 review requests and ready-for-reviews, oldest first.

    @property
    def author_login(self) -> str:
        """GitHub shows deleted accounts as `ghost`."""
        return self.author.login if self.author else "ghost"

    @property
    def awaits_mergeability(self) -> bool:
        """GitHub still works out whether it can be merged. It never says of one in a merge queue."""
        return self.merge_queue is None and (self.mergeable is Mergeable.UNKNOWN or self.merge_state is MergeState.UNKNOWN)


@dataclass(frozen=True)
class UnpickedPull:
    """An open pull request that nobody has picked up, as far as it is read for its row."""

    id: str
    number: int
    title: str
    url: str
    repo: str
    updated_at: datetime
    additions: int
    deletions: int
    head_ref: str
    author: Actor | None
    association: AuthorAssociation  # Its author's with the repository.
    labels: tuple[Label, ...]

    @property
    def author_login(self) -> str:
        """GitHub shows deleted accounts as `ghost`."""
        return self.author.login if self.author else "ghost"


@dataclass(frozen=True)
class PreviousBase:
    """A base branch that a pull request had."""

    branch: str
    until: datetime  # The last time.


@dataclass(frozen=True)
class MergedPull:
    head_oid: str
    merge_oid: str  # The commit it became, or the last one, in the branch it was merged into.


@dataclass(frozen=True)
class PullRequestDetails:
    """What the list doesn't have about a pull request, and its review page needs."""

    id: str
    state: PullRequestState
    updated_at: datetime
    body_html: str  # Made safe by GitHub.
    head_oid: str
    base_ref: str
    base_oid: str | None  # Once merged or closed, its base branch's commit from before.
    dropped_bases: tuple[str, ...]  # Those its base branch was at before each force-push.
    previous_bases: tuple[PreviousBase, ...]  # Without the one it has now.
    pending_review_url: str | None  # The review you started on GitHub and haven't sent.
    threads: tuple[Thread, ...]  # The first 100.
    thread_count: int
    conversation: tuple[Remark, ...]  # Oldest first: the last 100 comments, and what the last 100 reviews say.
    has_older_remarks: bool
    assignees: tuple[Person, ...]
    asked: AskedReviewers
    can_assign: bool  # Whether GitHub lets you change its assignees,
    can_request: bool  # and whom it asks to review.


class Side(Enum):
    """The version of a file a line belongs to, as GitHub calls them."""

    OLD = "LEFT"
    NEW = "RIGHT"


@dataclass(frozen=True)
class Place:
    """A line of either version of a file."""

    side: Side
    line: int


@dataclass(frozen=True)
class Span:
    """The lines a comment is on, from one to another or a single one."""

    start: Place
    end: Place


class ViewedState(_GraphQLEnum):
    """Whether you marked a file of a pull request as viewed."""

    VIEWED = "VIEWED"
    DISMISSED = "DISMISSED"  # It changed since.
    UNVIEWED = "UNVIEWED"
    UNRECOGNIZED = "UNRECOGNIZED"


@dataclass(frozen=True)
class ThreadComment:
    id: int  # What GitHub's REST API calls it, to reply to it.
    author: Actor | None
    body_html: str  # Made safe by GitHub.
    created_at: datetime
    url: str


@dataclass(frozen=True)
class Thread:
    """Comments on a line or a file, for the review page: ReviewThread is what the list needs of them."""

    id: str
    path: str
    span: Span | None  # On the latest commit. None on a whole file, or when its lines are gone.
    first_span: Span | None  # When it was started. None on a whole file.
    first_commit: str | None  # The latest one then. None when GitHub doesn't say.
    is_resolved: bool
    is_outdated: bool  # The code it is on changed since.
    can_reply: bool
    can_resolve: bool  # Or unresolve.
    code: str  # The part of the diff it was written on, up to its line.
    comments: tuple[ThreadComment, ...]  # The first 100.
    comment_count: int


@dataclass(frozen=True)
class Remark:
    """What someone said of a pull request as a whole: a general comment, or a review."""

    author: Actor | None
    verdict: ReviewState | None  # None for a comment.
    body_html: str  # Made safe by GitHub. Empty for a verdict alone.
    at: datetime
    url: str


@dataclass(frozen=True)
class Said:
    """A comment or a review of yours, to find what was just sent."""

    id: str
    body: str
    state: ReviewState | None  # None for a comment.
    comments: tuple[str, ...] = ()  # The first 100 of a review, on its lines.
    comment_count: int = 0


@dataclass(frozen=True)
class SearchResult:
    viewer: str
    pull_requests: tuple[PullRequest, ...]


@dataclass(frozen=True)
class ReviewRequested:
    """A review was asked of `user` or `team` (`org/slug`); both are None for a bot or a reviewer you cannot see."""

    at: datetime
    user: str | None
    team: str | None


@dataclass(frozen=True)
class ReviewRequestRemoved:
    """That request was withdrawn. A review answers a request without removing it."""

    at: datetime
    user: str | None
    team: str | None


@dataclass(frozen=True)
class ReadyForReview:
    at: datetime


@dataclass(frozen=True)
class SubmittedReview:
    at: datetime
    author: Actor | None
    state: ReviewState


TimelineEvent = ReviewRequested | ReviewRequestRemoved | ReadyForReview | SubmittedReview


@dataclass(frozen=True)
class PullRequestHistory:
    """An open or closed pull request, with the events the review statistics need, oldest first."""

    url: str
    created_at: datetime
    merged_at: datetime | None  # None while open, or when closed without merging.
    author: Actor | None
    events: tuple[TimelineEvent, ...]
    events_cut: bool  # More events than were read: its statistics may miss some.

    @property
    def repo(self) -> str:
        return repo_of(self.url)

    @property
    def is_by_bot(self) -> bool:
        return self.author is not None and self.author.is_bot


def repo_of(url: str) -> str:
    """The repository of the pull request at that address."""
    return "/".join(url.split("/")[3:5])


def parse_history(content: bytes) -> tuple[PullRequestHistory, ...]:
    """Reads what Store saves for the statistics: the pages of a search run with queries/history.graphql."""
    pages: list[dict[str, Any]] = json.loads(content)
    return tuple(
        PullRequestHistory(
            url=node["url"],
            created_at=_date(node["createdAt"]),
            merged_at=_date(node["mergedAt"]) if node["mergedAt"] else None,
            author=parse_actor(node["author"]),
            events=tuple(e for e in (_event(n) for n in _nodes(node["timelineItems"])) if e is not None),
            events_cut=node["timelineItems"]["pageInfo"]["hasNextPage"],
        )
        for page in pages
        for node in page["search"]["nodes"]
        if node
    )


def parse_teams(content: bytes) -> frozenset[str]:
    """Reads the output of `gh api user/teams --paginate --slurp`: your teams, as `org/slug`."""
    pages: list[list[dict[str, Any]]] = json.loads(content)
    return frozenset(f"{team['organization']['login']}/{team['slug']}" for page in pages for team in page)


def _event(node: dict[str, Any]) -> TimelineEvent | None:
    match node["__typename"]:
        case "ReviewRequestedEvent" | "ReviewRequestRemovedEvent" as name:
            reviewer = node["requestedReviewer"] or {}
            kind = reviewer.get("__typename")
            return (ReviewRequested if name == "ReviewRequestedEvent" else ReviewRequestRemoved)(
                at=_date(node["createdAt"]),
                user=reviewer.get("login") if kind == "User" else None,
                team=reviewer.get("combinedSlug") if kind == "Team" else None,
            )
        case "ReadyForReviewEvent":
            return ReadyForReview(at=_date(node["createdAt"]))
        case "PullRequestReview" if node["submittedAt"]:  # Not yet submitted: not a review.
            return SubmittedReview(at=_date(node["submittedAt"]), author=parse_actor(node["author"]), state=ReviewState(node["state"]))
        case _:
            return None


def parse_search(viewer: str, nodes: Iterable[dict[str, Any]], long_lived_branches: frozenset[str] = frozenset()) -> SearchResult:
    """Reads what Store saves for a search: the viewer's login and the pull requests read with queries/pulls.graphql."""
    return SearchResult(viewer=viewer, pull_requests=tuple(parse_pull_request(node, long_lived_branches) for node in nodes))


def parse_merge_options(node: dict[str, Any], branch: str, long_lived_branches: frozenset[str]) -> MergeOptions:
    """`branch` is the pull request's."""
    repository, head = node["repository"], node["headRepository"]  # The latter is null once deleted.
    allowed = {MergeMethod.MERGE: "mergeCommitAllowed", MergeMethod.SQUASH: "squashMergeAllowed", MergeMethod.REBASE: "rebaseMergeAllowed"}
    methods = tuple(method for method in MergeMethod if repository[allowed[method]])
    last_used = MergeMethod(repository["viewerDefaultMergeMethod"])
    is_fork = node["isCrossRepository"]
    based_on_it = tuple(pull["number"] for pull in _nodes(head["pullRequests"])) if head else ()
    from_it = _nodes(node["headRef"]["associatedPullRequests"]) if node["headRef"] else []
    default_branch = head["defaultBranchRef"] if head else None
    is_default = default_branch is not None and branch == default_branch["name"]
    is_long_lived = branch in long_lived_branches or is_default
    is_deleted_by_github = repository["deleteBranchOnMerge"] and not is_fork and not is_default
    can_delete = (
        head is not None
        and node["headRef"] is not None
        and head["viewerPermission"] in ("ADMIN", "MAINTAIN", "WRITE")
        and (node["headRef"]["refUpdateRule"] or {"allowsDeletions": True})["allowsDeletions"]
        and not any(rule["type"] == "DELETION" for rule in _nodes(node["headRef"]["rules"]))
        and not is_deleted_by_github
    )
    return MergeOptions(
        methods=methods,
        preferred=last_used if last_used in methods else methods[0],
        deletable=Branch(head["id"], branch) if can_delete and not is_long_lived and not (is_fork and based_on_it) else None,
        stacked_on_it=() if is_fork or is_long_lived else based_on_it,
        also_from_it=tuple(_name_from(repository["nameWithOwner"], pull) for pull in from_it if pull["id"] != node["id"]),
        is_deleted_by_github=is_deleted_by_github,
    )


def _name_from(repo: str, pull: dict[str, Any]) -> str:
    """How GitHub writes that pull request in one of `repo`."""
    name = pull["repository"]["nameWithOwner"]
    return f"{'' if name == repo else name}#{pull['number']}"


def parse_merge_request(content: bytes) -> MergeRequest:
    answer = json.loads(content)
    return MergeRequest(answer["details"].get("uuid"), MergeProgress(answer["status"]), answer["details"]["message"])


def parse_registered_stacks(content: bytes) -> RegisteredStack | None:
    """The open one among those a pull request is or was in."""
    return next(
        (RegisteredStack(stack["number"], tuple(pull["number"] for pull in stack["pull_requests"] if pull["state"] == "open")) for stack in json.loads(content) if stack["open"]), None
    )


def may_be_left_behind(node: dict[str, Any], long_lived_branches: frozenset[str]) -> bool:
    """Whether its base branch is still there, isn't a long-lived one, and is no open pull request's: it can be a merged
    one's then, which takes queries/merged-base.graphql to know."""
    return (
        node["state"] == PullRequestState.OPEN
        and node["baseRef"] is not None
        and node["baseRefName"] not in _long_lived(node, long_lived_branches)
        and _stacked_on(node["baseRef"], node["repository"]["nameWithOwner"]) is None
    )


def _long_lived(node: dict[str, Any], branches: frozenset[str]) -> frozenset[str]:
    default_branch = node["repository"]["defaultBranchRef"]  # Null in an empty repository.
    return branches | ({default_branch["name"]} if default_branch else set())


def parse_pull_request(node: dict[str, Any], long_lived_branches: frozenset[str] = frozenset()) -> PullRequest:
    """Nothing is stacked on a pull request from one of `long_lived_branches`, or from the repository's default branch."""
    head_commit = _nodes(node["commits"])[0]["commit"] if _nodes(node["commits"]) else None
    rollup = head_commit["statusCheckRollup"] if head_commit else None
    comments = [_comment(n) for n in _nodes(node["comments"])]
    reviews = [_review(n) for n in _nodes(node["reviews"]) if n["submittedAt"]]  # Not submitted yet: only you see it.
    long_lived = _long_lived(node, long_lived_branches)
    queue_entry = node["mergeQueueEntry"]
    return PullRequest(
        id=node["id"],
        number=node["number"],
        title=node["title"],
        url=node["url"],
        repo=node["repository"]["nameWithOwner"],
        state=PullRequestState(node["state"]),
        is_draft=node["isDraft"],
        created_at=_date(node["createdAt"]),
        updated_at=_date(node["updatedAt"]),
        additions=node["additions"],
        deletions=node["deletions"],
        head_ref=node["headRefName"],
        head_oid=node["headRefOid"],
        is_from_fork=node["isCrossRepository"],
        base_ref=node["baseRefName"],
        stacked_on=None if node["baseRefName"] in long_lived else _stacked_on(node["baseRef"], node["repository"]["nameWithOwner"]),
        left_on=_left_on(node.get("mergedBase"), node["repository"]["nameWithOwner"]),
        mergeable=Mergeable(node["mergeable"]),
        merge_state=MergeState(node["mergeStateStatus"]),
        merge_queue=MergeQueueEntry(queue_entry["position"], MergeQueueState(queue_entry["state"])) if queue_entry else None,
        has_merge_queue=node["isMergeQueueEnabled"],
        auto_merge=node["autoMergeRequest"] is not None,
        review_decision=ReviewDecision(node["reviewDecision"]) if node["reviewDecision"] else None,
        author=parse_actor(node["author"]),
        labels=parse_labels(node["labels"]),
        review_requests=tuple(
            _review_request(n["requestedReviewer"])
            for n in _nodes(node["reviewRequests"])
            if (n["requestedReviewer"] or {}).get("__typename") != ActorKind.BOT
        ),
        latest_reviews=_last_by_author(reviews),
        your_last_review=next((_review(n) for n in reversed(_nodes(node["yourReviews"])) if n["submittedAt"] and not _only_answers(n)), None),
        verdicts=_last_by_author((*map(_review, _nodes(node["latestOpinionatedReviews"])), *(r for r in reviews if r.state is not ReviewState.COMMENTED))),
        review_threads=tuple(_review_thread(n) for n in _nodes(node["reviewThreads"])),
        review_thread_count=node["reviewThreads"]["totalCount"],
        can_comment=can_comment(node),
        last_comment=next((c for c in reversed(comments) if c.author is None or not c.author.is_bot), None),
        commit_count=node["allCommits"]["totalCount"],
        commits=tuple(_commit(n["commit"]) for n in _nodes(node["allCommits"])),
        rollup=RollupState(rollup["state"]) if rollup else None,
        checks=tuple(_check(n) for n in _nodes(rollup["contexts"])) if rollup else (),
        check_count=rollup["contexts"]["totalCount"] if rollup else 0,
        review_timeline=tuple(
            e for e in (_event(n) for n in _nodes(node["timelineItems"])) if isinstance(e, ReviewRequested | ReadyForReview)
        ),
    )


def parse_unpicked(node: dict[str, Any]) -> UnpickedPull:
    """Reads what Store saves of one: what queries/unpicked.graphql says of it, with its repository."""
    return UnpickedPull(
        id=node["id"],
        number=node["number"],
        title=node["title"],
        url=node["url"],
        repo=node["repository"]["nameWithOwner"],
        updated_at=_date(node["updatedAt"]),
        additions=node["additions"],
        deletions=node["deletions"],
        head_ref=node["headRefName"],
        author=parse_actor(node["author"]),
        association=AuthorAssociation(node["authorAssociation"]),
        labels=parse_labels(node["labels"]),
    )


def parse_labels(connection: dict[str, Any]) -> tuple[Label, ...]:
    return tuple(Label(name=n["name"], color=n["color"]) for n in _nodes(connection))


def can_comment(node: dict[str, Any]) -> bool:
    """Whether the conversation of an issue or of a pull request takes your comment, as far as its lock goes: GitHub has no
    field that says it."""
    return not node["locked"] or node["repository"]["viewerPermission"] in TRIAGE_OR_MORE


def parse_comments(connection: dict[str, Any]) -> tuple[Comment, ...]:
    return tuple(map(_comment, _nodes(connection)))


def parse_checks(node: dict[str, Any]) -> tuple[Check, ...]:
    """Reads a page of a pull request's checks read with queries/checks.graphql."""
    rollups = [n["commit"]["statusCheckRollup"] for n in _nodes(node["commits"])]
    return tuple(_check(n) for rollup in rollups if rollup for n in _nodes(rollup["contexts"]))


def failed_jobs(checks: Iterable[Check]) -> tuple[Job, ...]:
    """The failing checks that are from GitHub Actions."""
    return tuple(check.job for check in checks if check.outcome is CheckOutcome.FAILED and check.job)


def runs_of(jobs: Iterable[Job]) -> tuple[WorkflowRun, ...]:
    """Each of their workflow runs once."""
    return tuple({job.run.id: job.run for job in jobs}.values())


def parse_details(node: dict[str, Any]) -> PullRequestDetails:
    """Reads a pull request read with queries/review.graphql."""
    state = PullRequestState(node["state"])
    merge = node["mergeCommit"]
    parents = _nodes(merge["parents"]) if merge else []
    if state is PullRequestState.OPEN:
        base_oid = None
    elif parents and merge["oid"] != node["headRefOid"]:  # Merging any way makes a commit on top of the base branch.
        base_oid = parents[0]["oid"]
    else:
        base_oid = node["baseRefOid"]
    read = [_thread(n) for n in _nodes(node["reviewThreads"])]
    threads = tuple(thread for thread in read if thread.comments)
    return PullRequestDetails(
        id=node["id"], state=state, updated_at=_date(node["updatedAt"]), body_html=node["bodyHTML"], head_oid=node["headRefOid"], base_ref=node["baseRefName"], base_oid=base_oid,
        dropped_bases=tuple(event["beforeCommit"]["oid"] for event in _nodes(node["timelineItems"]) if event.get("beforeCommit")),
        previous_bases=tuple(PreviousBase(branch, until) for branch, until in {
            event.get("previousRefName") or event["oldBase"]: _date(event["createdAt"]) for event in _nodes(node["timelineItems"]) if "beforeCommit" not in event
        }.items() if branch != node["baseRefName"]),
        pending_review_url=next((review["url"] for review in _nodes(node["pendingReviews"])), None),
        threads=threads, thread_count=node["reviewThreads"]["totalCount"] - (len(read) - len(threads)),  # Without those of a review you haven't sent.
        conversation=_conversation(node), has_older_remarks=any(node[kind]["totalCount"] > len(_nodes(node[kind])) for kind in ("comments", "reviews")),
        assignees=parse_people(node["assignees"]), asked=_asked_reviewers(node["reviewRequests"]), can_assign=node["viewerCanAssign"],
        can_request=state is PullRequestState.OPEN and node["repository"]["viewerPermission"] in TRIAGE_OR_MORE,
    )


def parse_person(node: dict[str, Any]) -> Person:
    return Person(node["login"], node.get("name") or "")


def parse_people(connection: dict[str, Any]) -> tuple[Person, ...]:
    return tuple(map(parse_person, _nodes(connection)))


def _asked_reviewers(connection: dict[str, Any]) -> AskedReviewers:
    reviewers = [request["requestedReviewer"] for request in _nodes(connection)]
    seen = [reviewer for reviewer in reviewers if reviewer]
    return AskedReviewers(
        people=tuple(parse_person(reviewer) for reviewer in seen if reviewer["__typename"] == ActorKind.USER),
        teams=tuple(reviewer["combinedSlug"] for reviewer in seen if reviewer["__typename"] == "Team"),
        bots=tuple(reviewer["login"] for reviewer in seen if reviewer["__typename"] in (ActorKind.BOT, ActorKind.MANNEQUIN)),
        unseen=len(reviewers) - len(seen),
    )


def parse_merged_from(nodes: Iterable[dict[str, Any]], until: datetime) -> MergedPull | None:
    """Reads what queries/merged-from.graphql gives: the last pull request merged until then, if one was."""
    merged = [node for node in nodes if not node["isCrossRepository"] and node["mergeCommit"] and _date(node["mergedAt"]) <= until]
    last = max(merged, key=lambda node: _date(node["mergedAt"]), default=None)
    return MergedPull(last["headRefOid"], last["mergeCommit"]["oid"]) if last else None


def parse_said(node: dict[str, Any]) -> tuple[Said, ...]:
    """Reads what queries/sent.graphql gives: only yours."""
    comments = [Said(n["id"], n["body"], None) for n in _nodes(node["comments"]) if n["viewerDidAuthor"]]
    reviews = [
        Said(n["id"], n["body"], ReviewState(n["state"]), tuple(comment["body"] for comment in _nodes(n["comments"])), n["comments"]["totalCount"])
        for n in _nodes(node.get("reviews")) if n["viewerDidAuthor"]
    ]
    return (*comments, *reviews)


def _conversation(node: dict[str, Any]) -> tuple[Remark, ...]:
    comments = [Remark(parse_actor(n["author"]), None, n["bodyHTML"], _date(n["createdAt"]), n["url"]) for n in _nodes(node["comments"])]
    reviews = [Remark(parse_actor(n["author"]), ReviewState(n["state"]), n["bodyHTML"], _date(n["submittedAt"]), n["url"]) for n in _nodes(node["reviews"])]
    # A review without a text or a verdict only holds comments on lines, or a reply to one.
    said = [remark for remark in (*comments, *reviews) if remark.body_html.strip() or remark.verdict in (ReviewState.APPROVED, ReviewState.CHANGES_REQUESTED)]
    return tuple(sorted(said, key=lambda remark: remark.at))


def _thread(node: dict[str, Any]) -> Thread:
    comments, first = _nodes(node["comments"]), next(iter(_nodes(node["first"])), None)
    return Thread(
        id=node["id"], path=node["path"], span=_span(node, node["startLine"], node["line"]), first_span=_span(node, node["originalStartLine"], node["originalLine"]),
        first_commit=first["originalCommit"]["oid"] if first and first["originalCommit"] else None, is_resolved=node["isResolved"], is_outdated=node["isOutdated"],
        can_reply=node["viewerCanReply"], can_resolve=node["viewerCanUnresolve" if node["isResolved"] else "viewerCanResolve"],
        code=first["diffHunk"] if first else "",
        # Those of a review you haven't sent are on GitHub, where you wrote them.
        comments=tuple(
            ThreadComment(int(comment["fullDatabaseId"]), parse_actor(comment["author"]), comment["bodyHTML"], _date(comment["createdAt"]), comment["url"])
            for comment in comments if comment["state"] != "PENDING"
        ),
        comment_count=node["comments"]["totalCount"],
    )


def _span(thread: dict[str, Any], start: int | None, end: int | None) -> Span | None:
    """Those lines, on the thread's side of the diff."""
    if end is None:
        return None
    side = Side(thread["diffSide"])
    last = Place(side, end)
    return Span(Place(Side(thread["startDiffSide"] or side), start) if start is not None else last, last)


def _nodes(connection: dict[str, Any] | None) -> list[dict[str, Any]]:
    return [n for n in (connection or {}).get("nodes") or [] if n]


def _date(value: str) -> datetime:
    return datetime.fromisoformat(value)


def parse_actor(node: dict[str, Any] | None) -> Actor | None:
    """Reads an author; None for a deleted account."""
    if not node:
        return None
    return Actor(
        login=node["login"],
        kind=ActorKind(node["__typename"]),
    )


def _comment(node: dict[str, Any]) -> Comment:
    return Comment(
        author=parse_actor(node["author"]), body=node["bodyText"], created_at=_date(node["createdAt"]), url=node["url"]
    )


def _review_thread(node: dict[str, Any]) -> ReviewThread:
    last = next((comment for comment in reversed(_nodes(node["comments"])) if comment["state"] != "PENDING"), None)
    return ReviewThread(
        ref=ThreadRef(node["id"], int((last["replyTo"] or last)["fullDatabaseId"])) if last else None,
        can_reply=node["viewerCanReply"],
        is_resolved=node["isResolved"],
        path=node["path"],
        line=node["line"],
        started_by=_thread_starter(last) if last else None,
        last_comment=_comment(last) if last else None,
    )


def _commit(node: dict[str, Any]) -> Commit:
    author, committer = ((node[who] or {}).get("user") for who in ("author", "committer"))
    return Commit(oid=node["oid"], author=author["login"] if author else None, at=_date(node["committedDate" if author == committer else "authoredDate"]))


def _review(node: dict[str, Any]) -> Review:
    author = parse_actor(node["author"])
    return Review(
        author=author.login if author else None,
        by_bot=author is not None and author.is_bot,
        state=ReviewState(node["state"]),
        url=node["url"],
        submitted_at=_date(node["submittedAt"]),
        commit_oid=node["commit"]["oid"] if node["commit"] else None,
    )


def _only_answers(review: dict[str, Any]) -> bool:
    """Whether it only holds answers in threads: GitHub makes a review of those too, on the latest commit."""
    comments = _nodes(review["comments"])
    return ReviewState(review["state"]) is ReviewState.COMMENTED and not review["bodyText"].strip() and bool(comments) and all(comment["replyTo"] for comment in comments)


def _last_by_author(reviews: Iterable[Review]) -> tuple[Review, ...]:
    """Each author's last review; each author's `reviews` are oldest first."""
    return tuple({review.author: review for review in reviews}.values())


def _thread_starter(last_comment: dict[str, Any]) -> str | None:
    """Login of whoever wrote a review thread's first comment, from its last: every reply replies to the first.
    A thread from before GitHub threaded replies (2016) has none, so its last commenter counts as its starter."""
    first = last_comment["replyTo"] or last_comment
    return first["author"]["login"] if first["author"] else None


def _stacked_on(base_ref: dict[str, Any] | None, repo: str) -> StackedOn | None:
    """The base branch's open pull request in the same repository; ones in forks are about another repository."""
    # The base ref is null when its branch was deleted.
    candidates = _nodes(base_ref["associatedPullRequests"]) if base_ref else []
    parent = next((n for n in candidates if n["repository"]["nameWithOwner"] == repo), None)
    return StackedOn(number=parent["number"], title=parent["title"], url=parent["url"]) if parent else None


def _left_on(base_ref: dict[str, Any] | None, repo: str) -> LeftOn | None:
    """`base_ref` is what queries/merged-base.graphql answers, if it was asked. A branch with other commits since it was
    merged is still in use."""
    if base_ref is None:
        return None
    merged = (n for n in _nodes(base_ref["associatedPullRequests"]) if n["repository"]["nameWithOwner"] == repo and n["headRefOid"] == base_ref["target"]["oid"])
    return next((LeftOn(number=n["number"], url=n["url"], into=n["baseRefName"], is_into_deleted=n["baseRef"] is None) for n in merged), None)


def _review_request(reviewer: dict[str, Any] | None) -> ReviewRequest:
    # The reviewer is null when it is a team or user you cannot see.
    reviewer = reviewer or {}
    return ReviewRequest(user=reviewer.get("login"), team=reviewer.get("slug"))


def _check(node: dict[str, Any]) -> Check:
    if node["__typename"] == "CheckRun":
        conclusion = node["conclusion"]
        if node["status"] != "COMPLETED" or conclusion is None:
            outcome = CheckOutcome.PENDING
        elif conclusion in _FAILED_CONCLUSIONS:
            outcome = CheckOutcome.FAILED
        elif conclusion in _SKIPPED_CONCLUSIONS:
            outcome = CheckOutcome.SKIPPED
        else:
            outcome = CheckOutcome.PASSED
        run = node["checkSuite"]["workflowRun"]
        job = Job(node["databaseId"], node["name"], WorkflowRun(run["databaseId"], run["runAttempt"], run["workflow"]["name"], node["checkSuite"]["status"] != "COMPLETED")) if run else None
        return Check(name=node["name"], outcome=outcome, url=node["detailsUrl"], job=job)

    # StatusContext (commit statuses posted by external CI services).
    state = RollupState(node["state"])
    status_outcome = {
        RollupState.SUCCESS: CheckOutcome.PASSED,
        RollupState.FAILURE: CheckOutcome.FAILED,
        RollupState.ERROR: CheckOutcome.FAILED,
    }.get(state, CheckOutcome.PENDING)
    return Check(name=node["context"], outcome=status_outcome, url=node["targetUrl"], job=None)
