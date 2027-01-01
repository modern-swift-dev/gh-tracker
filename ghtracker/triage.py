"""Decides which lane each pull request belongs to, which badges explain why, and what can be merged or re-run."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import Enum, IntEnum
from urllib.parse import quote

from .model import (
    Check,
    CheckOutcome,
    Comment,
    LeftOn,
    Mergeable,
    MergeQueueState,
    MergeState,
    PullRequest,
    PullRequestState,
    ReadyForReview,
    Review,
    ReviewDecision,
    ReviewRequest,
    ReviewRequested,
    ReviewState,
    RollupState,
    StackedOn,
    ThreadRef,
    UnpickedPull,
    WorkflowRun,
    failed_jobs,
    runs_of,
)


def review_path(repo: str, number: int) -> str:
    """The address of a pull request's review page."""
    return f"/review/{quote(repo)}/{number}"


def pull_path(repo: str, number: int) -> str:
    """Where a link to a pull request goes: its review, or GitHub (see server.py)."""
    return f"/pull/{quote(repo)}/{number}"


def issue_path(repo: str, number: int) -> str:
    """The address of an issue's page."""
    return f"/issue/{quote(repo)}/{number}"


class Role(Enum):
    AUTHOR = "author"  # You opened the pull request.
    REVIEWER = "reviewer"  # Your review (or your team's) is requested.
    PARTICIPANT = "participant"  # You commented on it, were mentioned or are assigned, without being its author or reviewer.


class FollowWindow(IntEnum):
    """How many days back to show others' pull requests you only commented on or were mentioned in."""

    WEEK = 7
    TWO_WEEKS = 14
    MONTH = 30
    TWO_MONTHS = 60
    QUARTER = 90

    @classmethod
    def default(cls) -> FollowWindow:
        return cls.MONTH

    @classmethod
    def widest(cls) -> FollowWindow:
        return max(cls)


class View(Enum):
    """The page shows one at a time. Declaration order is that of the switch, and of the keys that pick one."""

    NEEDS_YOU = "needs-you"  # What needs you in all the others (see needs.py): no Lane belongs to it.
    MY_PRS = "mine"  # Pull requests you opened.
    MY_REVIEWS = "reviews"  # Others' pull requests: review requests, and ones you commented on or were mentioned in.
    ISSUES = "issues"  # Issues, not pull requests: no Lane belongs to it (see issues.IssueSection).

    @property
    def title(self) -> str:
        return _VIEW_TITLES[self]

    @classmethod
    def default(cls) -> View:
        return cls.NEEDS_YOU


_VIEW_TITLES: dict[View, str] = {View.NEEDS_YOU: "Needs you", View.MY_PRS: "My PRs", View.MY_REVIEWS: "My Reviews", View.ISSUES: "Issues"}


class Lane(Enum):
    """Where a pull request is shown. Declaration order is display order; each PR is in exactly one lane."""

    # My PRs
    READY_TO_MERGE = "ready"
    CHANGES_REQUESTED = "changes"
    NEEDS_REBASE = "rebase"
    CHECKS_FAILING = "checks"
    AWAITING_REPLY = "reply"
    WAITING = "waiting"
    DRAFT = "draft"
    SNOOZED = "snoozed"
    # My Reviews
    REVIEW_REQUESTED = "review"
    REPLIES = "replies"
    NEW_COMMITS = "commits"
    FOLLOWING = "following"
    REVIEW_QUIET = "review-quiet"
    REVIEW_CHECKS_FAILING = "review-checks"
    NOBODY_REVIEWING = "nobody"  # Of model.UnpickedPull, not of a TriagedPR.
    REVIEW_SNOOZED = "review-snoozed"

    @property
    def view(self) -> View:
        return View.MY_REVIEWS if self in _REVIEW_LANES else View.MY_PRS

    @property
    def title(self) -> str:
        return _LANE_TEXT[self][0]

    @property
    def summary(self) -> str:
        return _LANE_TEXT[self][1]

    @property
    def needs_you(self) -> bool:
        return self not in _QUIET_LANES

    @property
    def is_snoozed(self) -> bool:
        return self in (Lane.SNOOZED, Lane.REVIEW_SNOOZED)


_REVIEW_LANES = frozenset(
    {Lane.REVIEW_REQUESTED, Lane.REPLIES, Lane.NEW_COMMITS, Lane.FOLLOWING, Lane.REVIEW_QUIET, Lane.REVIEW_CHECKS_FAILING, Lane.NOBODY_REVIEWING, Lane.REVIEW_SNOOZED}
)
_QUIET_LANES = frozenset(
    {Lane.WAITING, Lane.DRAFT, Lane.SNOOZED, Lane.FOLLOWING, Lane.REVIEW_QUIET, Lane.REVIEW_CHECKS_FAILING, Lane.NOBODY_REVIEWING, Lane.REVIEW_SNOOZED}
)
_QUIET_AFTER = timedelta(days=30)  # Without an update, a review request has gone quiet.


# The section of a pull request that has a reason to be in several is the first one here.
BY_PRIORITY = (
    Lane.CHANGES_REQUESTED, Lane.NEEDS_REBASE, Lane.CHECKS_FAILING, Lane.AWAITING_REPLY, Lane.READY_TO_MERGE,
    Lane.REVIEW_REQUESTED, Lane.REPLIES, Lane.REVIEW_CHECKS_FAILING, Lane.NEW_COMMITS,
)


@dataclass(frozen=True)
class Reasons:
    """The sections that a pull request has a reason to be in."""

    sections: frozenset[Lane]
    unsure: frozenset[Lane]  # Those that hinge on whether it can be merged, while GitHub works that out.

    @property
    def first(self) -> Lane | None:
        return next((lane for lane in BY_PRIORITY if lane in self.sections), None)

    def completed(self, other: Reasons) -> Reasons:
        """What isn't sure here, and is there, taken from there."""
        taken = self.unsure - other.unsure
        return Reasons((self.sections - taken) | (other.sections & taken), self.unsure & other.unsure)


_LANE_TEXT: dict[Lane, tuple[str, str]] = {
    Lane.READY_TO_MERGE: ("Ready to merge", "GitHub would merge these now."),
    Lane.CHANGES_REQUESTED: ("Changes requested", "Reviewers asked for changes on your pull request."),
    Lane.NEEDS_REBASE: ("Needs rebase", "Conflicts with its base branch, is behind it, or is based on a branch that was already merged."),
    Lane.CHECKS_FAILING: ("Checks failing", "CI or other status checks are red."),
    Lane.AWAITING_REPLY: ("Awaiting your reply", "Unresolved review threads or new comments from others."),
    Lane.WAITING: ("Waiting on others", "Reviews or checks still in progress. Nothing to do yet."),
    Lane.DRAFT: ("Drafts", "Your work in progress."),
    Lane.SNOOZED: ("Snoozed", "Back once there is something new for you, or at the time you picked."),
    Lane.REVIEW_REQUESTED: ("Review requested", "Someone is waiting on your review, for the first time or again."),
    Lane.REPLIES: ("Replies to you", "Someone answered in a thread you started, or @mentioned you."),
    Lane.NEW_COMMITS: ("New commits", "Pull requests you reviewed, with commits pushed since."),
    Lane.FOLLOWING: ("Following", "Pull requests you commented on or were mentioned in. Nothing new for you."),
    Lane.REVIEW_QUIET: ("Review requested, gone quiet", "Nobody updated these for 30 days. Back in Review requested once they are."),
    Lane.REVIEW_CHECKS_FAILING: ("Checks failing", "Not worth reviewing until CI is green."),
    Lane.NOBODY_REVIEWING: ("Nobody is reviewing", "Open pull requests of the repositories you follow that nobody has picked up."),
    Lane.REVIEW_SNOOZED: ("Snoozed", "Back once there is something new for you, or at the time you picked."),
}


class Size(Enum):
    """How big a pull request is, by lines changed (added plus deleted). Declaration order is smallest first."""

    SMALL = "S"
    MEDIUM = "M"
    LARGE = "L"
    HUGE = "H"

    @property
    def title(self) -> str:
        return self.name.title()

    @classmethod
    def of(cls, pr: PullRequest) -> Size:
        return cls.of_lines(pr.additions + pr.deletions)

    @classmethod
    def of_lines(cls, lines: int) -> Size:
        return next((size for size, most in _SIZE_LIMITS if lines <= most), cls.HUGE)


# The most lines changed of each size but the last.
_SIZE_LIMITS: tuple[tuple[Size, int], ...] = ((Size.SMALL, 50), (Size.MEDIUM, 250), (Size.LARGE, 1000))


class Tone(Enum):
    DANGER = "danger"
    WARNING = "warning"
    SUCCESS = "success"
    INFO = "info"
    NEUTRAL = "neutral"


class MergeStatus(Enum):
    """Whether GitHub would let this pull request be merged right now."""

    MERGEABLE = "mergeable"  # Green: nothing stands in the way.
    BLOCKED = "blocked"  # Red: something is wrong (changes requested, conflicts, failing checks).
    PENDING = "pending"  # Gray: something is missing (approval, running checks, draft, ...).


@dataclass(frozen=True)
class Badge:
    label: str
    tone: Tone
    url: str | None = None
    tip: str | None = None  # Shown on hover; the label when None.


@dataclass(frozen=True)
class PendingComment:
    """The last word of a conversation, written by someone else and not answered by you yet."""

    author: str
    body: str
    url: str
    created_at: datetime
    location: str | None  # "path/to/file.swift:42" for review threads, None for the conversation tab.
    thread: ThreadRef | None  # Where an answer goes, None for the conversation.
    can_answer: bool  # As far as the list knows.


class EventKind(Enum):
    COMMENT = "comment"  # The last one of a thread, or of the conversation.
    REVIEW = "review"  # Somebody's last one.
    REQUEST = "request"  # For a review.


@dataclass(frozen=True)
class Event:
    """Something that somebody said or asked on a pull request."""

    kind: EventKind
    name: str  # What tells it from the others there. It stays the same when the repository is renamed.
    place: str  # Where only the last one is read: a thread (those on a file that somebody started count as one), the conversation, or whose review or request it is.
    at: datetime
    is_for_you: bool  # A comment that waits for you, a review by somebody else, or a request for yours.
    by_bot: bool
    text: str  # What a notification says of it.


@dataclass(frozen=True)
class UnseenCommits:
    """Commits pushed since your last review of someone else's pull request."""

    count: int
    last_review: Review | None  # Yours; None when you never reviewed it.
    hint: str  # What the count is measured from, for a tooltip.
    at_least: bool = False  # Only the last 100 commits are read: there are `count` or more.


@dataclass(frozen=True)
class Wait:
    """Someone waits on a review: on My Reviews the author waits on you, on My PRs you wait on reviewers."""

    since: datetime  # The longest-standing request still unanswered, or when it was marked ready, if later.
    on: tuple[str, ...]  # On My PRs, the reviewers asked (logins and team slugs), none if nobody is. Empty on My Reviews.


@dataclass(frozen=True)
class TriagedPR:
    pr: PullRequest
    role: Role
    lane: Lane
    reasons: Reasons  # The first one is `lane`, unless there is none or it is snoozed.
    size: Size
    merge_status: MergeStatus
    merge_reasons: tuple[str, ...]  # Why it has that status, for a tooltip.
    badges: tuple[Badge, ...]
    checks_failing: bool  # Can be True with no failed_checks when GitHub didn't list them all.
    failed_checks: tuple[Check, ...]
    unlisted_checks: int  # Checks GitHub has beyond the ones read, so beyond failed_checks too.
    pending_comments: tuple[PendingComment, ...]
    events: tuple[Event, ...]  # Whether they are for you or not.
    unseen_commits: UnseenCommits | None  # None on your own, and on ones you only commented on or were mentioned in.
    wait: Wait | None  # Only in Review requested and Waiting on others, when a review was asked.
    ask_again: tuple[str, ...]  # On your own, who requested changes and hasn't been asked to review the commits since.
    snoozed_until: datetime | None = None  # When it comes back at the latest, if at a time.

    @property
    def checks_url(self) -> str:
        return f"{self.pr.url}/checks"

    @property
    def failed_runs(self) -> tuple[WorkflowRun, ...]:
        """What can be re-run: other services' checks can't."""
        return runs_of(failed_jobs(self.pr.checks))


@dataclass(frozen=True)
class _Findings:
    """What the lane, the badges and the merge status are all decided from."""

    changes_requested_by: tuple[Review, ...]  # Without who was asked to review again: they no longer wait on you.
    approved: bool
    conflicts: bool
    behind: bool
    failed_checks: tuple[Check, ...]
    checks_failing: bool  # Can be True with no failed_checks when GitHub didn't list them all.
    checks_pending: bool
    checks_optional: bool  # GitHub would merge it whatever the checks not passing say.
    queued: bool  # In a merge queue, which merges it on its own.
    ready: bool  # GitHub would merge it now, and nobody's requested changes stand.
    pending_comments: tuple[PendingComment, ...]
    unseen_commits: UnseenCommits | None


def triage(pr: PullRequest, role: Role, viewer: str, teams: frozenset[str] = frozenset()) -> TriagedPR:
    """`teams` are yours, as `org/slug`; empty when not fetched yet, and then any team asked may be yours."""
    found = _findings(pr, role, viewer)
    reasons = _reasons_of_mine(pr, found) if role is Role.AUTHOR else _reasons_of_theirs(role, found)
    lane = reasons.first or (Lane.FOLLOWING if role is not Role.AUTHOR else Lane.DRAFT if pr.is_draft else Lane.WAITING)
    merge_status, merge_reasons = _merge_status(pr, found)
    awaits_review = lane in (Lane.REVIEW_REQUESTED, Lane.WAITING) and not pr.is_draft and not found.queued
    return TriagedPR(
        pr=pr,
        role=role,
        lane=lane,
        reasons=reasons,
        size=Size.of(pr),
        merge_status=merge_status,
        merge_reasons=merge_reasons,
        badges=_badges(pr, role, viewer, teams, found),
        checks_failing=found.checks_failing,
        failed_checks=found.failed_checks,
        unlisted_checks=max(pr.check_count - len(pr.checks), 0),
        pending_comments=found.pending_comments,
        events=tuple(_events(pr, role, viewer, teams, found.pending_comments)),
        unseen_commits=found.unseen_commits,
        wait=_wait(pr, role, viewer, teams) if awaits_review else None,
        ask_again=_ask_again(pr, found) if role is Role.AUTHOR else (),
    )


def _findings(pr: PullRequest, role: Role, viewer: str) -> _Findings:
    pending_reviewers = {r.user for r in pr.review_requests if r.user}
    approved = pr.review_decision is ReviewDecision.APPROVED or (
        pr.review_decision is None and any(r.state is ReviewState.APPROVED for r in pr.verdicts)
    )
    failed_checks = _unique_by_name([c for c in pr.checks if c.outcome is CheckOutcome.FAILED])
    checks_failing = bool(failed_checks) or pr.rollup in (RollupState.FAILURE, RollupState.ERROR)
    # UNSTABLE: GitHub would merge it although checks don't pass. Only a repository that requires approvals is taken
    # at its word: one without rules calls every check optional, and red ones there are still yours to fix.
    checks_optional = pr.merge_state is MergeState.UNSTABLE and pr.review_decision is ReviewDecision.APPROVED
    return _Findings(
        changes_requested_by=tuple(
            r for r in pr.verdicts if r.state is ReviewState.CHANGES_REQUESTED and r.author not in pending_reviewers
        ),
        approved=approved,
        conflicts=pr.mergeable is Mergeable.CONFLICTING,
        behind=pr.merge_state is MergeState.BEHIND,
        failed_checks=tuple(failed_checks),
        checks_failing=checks_failing,
        checks_pending=not checks_failing and pr.rollup in (RollupState.PENDING, RollupState.EXPECTED),
        checks_optional=checks_optional,
        queued=pr.merge_queue is not None and pr.merge_queue.state is not MergeQueueState.UNMERGEABLE,
        ready=not pr.is_draft
        and (pr.merge_state in (MergeState.CLEAN, MergeState.HAS_HOOKS) or checks_optional)
        and (approved or not pr.review_requests)
        and not any(r.state is ReviewState.CHANGES_REQUESTED for r in pr.verdicts),
        pending_comments=tuple(_pending_comments(pr, role, viewer)),
        unseen_commits=None if role is Role.AUTHOR else _unseen_commits(pr, role),
    )


def _reasons_of_mine(pr: PullRequest, found: _Findings) -> Reasons:
    if pr.is_draft or found.queued:
        return Reasons(frozenset(), frozenset())
    has = {
        Lane.CHANGES_REQUESTED: bool(found.changes_requested_by),
        Lane.NEEDS_REBASE: found.conflicts or found.behind or pr.left_on is not None,
        Lane.CHECKS_FAILING: found.checks_failing and not found.checks_optional,
        Lane.AWAITING_REPLY: bool(found.pending_comments),
        # Stacked: it waits for the pull request under it to be merged. Auto-merge: GitHub is about to merge it.
        Lane.READY_TO_MERGE: found.ready and pr.stacked_on is None and not pr.auto_merge,
    }
    hinges = {
        Lane.NEEDS_REBASE: not has[Lane.NEEDS_REBASE],
        Lane.CHECKS_FAILING: found.checks_failing and pr.review_decision is ReviewDecision.APPROVED,  # They may be optional.
        Lane.READY_TO_MERGE: True,
    }
    return Reasons(_those(has), _those(hinges) if pr.awaits_mergeability else frozenset())


def _reasons_of_theirs(role: Role, found: _Findings) -> Reasons:
    is_requested = role is Role.REVIEWER
    has = {
        Lane.REVIEW_REQUESTED: is_requested,
        Lane.REPLIES: bool(found.pending_comments),
        Lane.REVIEW_CHECKS_FAILING: found.checks_failing,
        Lane.NEW_COMMITS: not is_requested and found.unseen_commits is not None and found.unseen_commits.count > 0,
    }
    return Reasons(_those(has), frozenset())


def _those(lanes: Mapping[Lane, bool]) -> frozenset[Lane]:
    return frozenset(lane for lane, is_so in lanes.items() if is_so)


def _badges(pr: PullRequest, role: Role, viewer: str, teams: frozenset[str], found: _Findings) -> tuple[Badge, ...]:
    badges: list[Badge] = []
    if role is Role.REVIEWER:
        badges.extend(_review_request_badges(pr, viewer, teams))
        if _approval_unblocks(pr, viewer, found):
            tip = (
                "Approved by others, checks green and no conflicts, yet GitHub still requires a review: probably yours. "
                "A guess: GitHub doesn't say how many approvals a branch needs."
            )
            badges.append(Badge("Your approval unblocks it", Tone.SUCCESS, f"{pr.url}/files", tip))
    if pr.merge_queue is not None:
        if found.queued:
            badges.append(Badge(f"In merge queue · {pr.merge_queue.position}", Tone.INFO, pr.url, _queue_text(pr.merge_queue.position)))
        else:
            badges.append(Badge("Stuck in merge queue", Tone.DANGER, pr.url, "The merge queue can't merge it"))
    elif pr.auto_merge:
        badges.append(Badge("Auto-merge on", Tone.INFO, pr.url, "GitHub merges it on its own once nothing blocks it"))
    if found.conflicts:
        badges.append(Badge("Merge conflicts", Tone.WARNING, pr.url))
    elif found.behind:
        badges.append(Badge("Behind base", Tone.WARNING, pr.url))
    if pr.left_on:
        tip = _left_text(pr.left_on) + ("" if pr.left_on.is_into_deleted else f": merging it would go into {pr.base_ref}, not into {pr.left_on.into}")
        badges.append(Badge(f"Based on merged #{pr.left_on.number}", Tone.WARNING, pr.left_on.url, tip))
    if found.checks_failing and found.checks_optional:
        tip = "GitHub would merge it all the same: none of the failing checks is required"
        badges.append(Badge("Optional checks failing", Tone.WARNING, f"{pr.url}/checks", tip))
    elif found.checks_failing and role is Role.REVIEWER:
        badges.append(Badge("Checks failing", Tone.DANGER, f"{pr.url}/checks"))
    if pr.review_thread_count > len(pr.review_threads):
        # Comments in the threads not read are not counted: say so rather than show a wrong count.
        label = f"Only {len(pr.review_threads)} of {pr.review_thread_count} threads checked"
        badges.append(Badge(label, Tone.WARNING, f"{pr.url}/files"))
    return tuple(badges)


def _merge_status(pr: PullRequest, found: _Findings) -> tuple[MergeStatus, tuple[str, ...]]:
    """The status, and why. Unlike the lane, it counts a re-requested reviewer's "changes requested": GitHub still
    blocks on it."""
    status: MergeStatus
    reasons: list[str]
    if found.queued and pr.merge_queue is not None:
        status, reasons = MergeStatus.PENDING, [_queue_text(pr.merge_queue.position)]
    elif blockers := _blockers(pr, found):
        status, reasons = MergeStatus.BLOCKED, blockers
    elif found.ready:
        details = ["approved"] if found.approved else []
        if found.checks_optional:
            details.append("optional checks not passing")
        elif found.approved:
            details.append("checks green")
        status, reasons = MergeStatus.MERGEABLE, ["Ready to merge" + (f": {', '.join(details)}" if details else "")]
    else:
        status, reasons = MergeStatus.PENDING, _missing(pr, found)
    if pr.stacked_on is not None:
        # GitHub's status is about merging into the base branch, which is that pull request's head branch.
        reasons.append(f"Stacked on #{pr.stacked_on.number}: merge it first")
    if pr.left_on is not None:
        if status is MergeStatus.MERGEABLE:
            status, reasons = MergeStatus.PENDING, []
        reasons.append(_left_text(pr.left_on))
    return status, tuple(reasons)


def _left_text(left_on: LeftOn) -> str:
    text = f"Based on the branch of #{left_on.number}, which was merged"
    return f"{text} into {left_on.into}, deleted since: choose another base branch on GitHub" if left_on.is_into_deleted else text


def _queue_text(position: int) -> str:
    return f"In the merge queue, position {position}: it merges on its own"


def _blockers(pr: PullRequest, found: _Findings) -> list[str]:
    blockers: list[str] = []
    requesters = [r.author or "ghost" for r in pr.verdicts if r.state is ReviewState.CHANGES_REQUESTED]
    if requesters:
        blockers.append("Changes requested by " + ", ".join(f"@{name}" for name in requesters))
    elif pr.review_decision is ReviewDecision.CHANGES_REQUESTED:
        blockers.append("Changes requested")
    if found.conflicts:
        blockers.append("Merge conflicts")
    if found.checks_failing and not found.checks_optional:
        count = len(found.failed_checks)
        text = f"{count} failing check{'s' if count != 1 else ''}" if count else "Checks failing"
        if pr.check_count > len(pr.checks):
            text += f" in the first {len(pr.checks)} of {pr.check_count}"
        blockers.append(text)
    return blockers


def _ask_again(pr: PullRequest, found: _Findings) -> tuple[str, ...]:
    """People (GitHub has no such request for most bots) whose requested changes are followed by commits."""
    return tuple(r.author for r in found.changes_requested_by if r.author and not r.by_bot and r.commit_oid != pr.head_oid)


@dataclass(frozen=True)
class StackEntry:
    item: TriagedPR
    level: int  # 1 for the bottom pull request, 2 for one stacked on it, and so on.
    ready: bool  # Mergeable, and so is everything under it: it can be merged as soon as those are.


@dataclass(frozen=True)
class Stack:
    """Pull requests stacked on one another, shown together. Each one merges after the one it's stacked on."""

    entries: tuple[StackEntry, ...]  # Bottom first; where several are stacked on one, each branch in turn.

    @property
    def lane(self) -> Lane:
        """Where the stack is shown: the first lane, in display order, of any of its pull requests."""
        order = list(Lane)
        return min((entry.item.lane for entry in self.entries), key=order.index)

    @property
    def stacked_on(self) -> StackedOn | None:
        """An open pull request under the bottom one that isn't in the list: the whole stack waits for it."""
        under = self.entries[0].item.pr.stacked_on
        # Branches can point at each other in a loop.
        return None if under is None or any(entry.item.pr.url == under.url for entry in self.entries) else under

    @property
    def ready_count(self) -> int:
        return sum(entry.ready for entry in self.entries)

    @property
    def next_up(self) -> StackEntry | None:
        """The first pull request, bottom first, that can't be merged once the ones under it are."""
        return next((entry for entry in self.entries if not entry.ready), None)

    @property
    def merge_status(self) -> MergeStatus:
        """Green when all of it can be merged, bottom first; otherwise red or gray as the next one up."""
        next_up = self.next_up
        if next_up is None:
            return MergeStatus.MERGEABLE
        return MergeStatus.BLOCKED if next_up.item.merge_status is MergeStatus.BLOCKED else MergeStatus.PENDING


def group_stacks(items: Sequence[TriagedPR]) -> list[TriagedPR | Stack]:
    """Gathers the pull requests stacked on one another, keeping the order of `items`: each stack takes the
    place of the first of its pull requests. Others stay alone, even when stacked on one not in `items`."""
    by_url = {item.pr.url: item for item in items}
    children: dict[str, list[TriagedPR]] = {}
    for item in items:
        parent = item.pr.stacked_on
        if parent is not None and parent.url in by_url:
            children.setdefault(parent.url, []).append(item)

    def bottom(item: TriagedPR) -> TriagedPR:
        seen = {item.pr.url}  # Branches can point at each other in a loop.
        while (parent := item.pr.stacked_on) is not None and parent.url in by_url and parent.url not in seen:
            item = by_url[parent.url]
            seen.add(item.pr.url)
        return item

    result: list[TriagedPR | Stack] = []
    placed: set[str] = set()
    for item in items:
        if item.pr.url in placed:
            continue
        base = bottom(item)
        if base.pr.url not in children:
            result.append(item)
            continue
        entries: list[StackEntry] = []

        def visit(node: TriagedPR, level: int, below_ready: bool) -> None:
            placed.add(node.pr.url)
            ready = below_ready and node.merge_status is MergeStatus.MERGEABLE
            entries.append(StackEntry(node, level, ready))
            for child in sorted(children.get(node.pr.url, []), key=lambda c: c.pr.number):
                if child.pr.url not in placed:
                    visit(child, level + 1, ready)

        visit(base, 1, base.pr.stacked_on is None)
        result.append(Stack(tuple(entries)))
    return result


def _unseen_commits(pr: PullRequest, role: Role) -> UnseenCommits | None:
    """Since your last review of someone else's pull request. Not counted on one you only commented on or were
    mentioned in, until you review it."""
    since = "your last review"
    latest = pr.your_last_review
    if latest is None:
        return None if role is Role.PARTICIPANT else UnseenCommits(pr.commit_count, None, "You haven't reviewed it yet")
    oids = [commit.oid for commit in pr.commits]
    if latest.commit_oid not in oids:
        if pr.commit_count > len(oids):
            # The reviewed commit may simply be older than the commits read.
            hint = f"More than {len(oids)} commits since {since}, or the branch was rewritten"
            return UnseenCommits(len(oids), latest, hint, at_least=True)
        # Force-pushed since: the reviewed commit is gone from the branch, so all of it is new.
        return UnseenCommits(pr.commit_count, latest, f"The branch was rewritten since {since}")
    count = len(oids) - oids.index(latest.commit_oid) - 1
    return UnseenCommits(count, latest, f"Commits pushed since {since}")


def _wait(pr: PullRequest, role: Role, viewer: str, teams: frozenset[str]) -> Wait | None:
    """Since the longest-standing review request still unanswered: yours, else your teams', on others' pull
    requests; every reviewer's on your own, or with nobody asked, since it was opened or marked ready, until a
    first review. None when no review is awaited."""
    if role is Role.AUTHOR:
        asked = [(r, r.user) for r in pr.review_requests if r.user or r.team]
        if not asked and any(r.author != viewer and not r.by_bot for r in pr.latest_reviews):
            return None  # Reviewed by a person, and nobody asked again.
        names = tuple(r.user or r.team or "" for r, _ in asked)
    else:
        # A team request is answered by your review.
        asked = [(r, viewer) for r in pr.review_requests if r.user == viewer] or [(r, viewer) for r in _of_your_teams(pr, teams)]
        names = ()
    readies = [e.at for e in pr.review_timeline if isinstance(e, ReadyForReview)]
    ready = max(readies, default=pr.created_at)
    # No request among the events read (or none you can see): waiting since it was opened or marked ready.
    since = min((_asked_since(pr, request, answered_by, ready) for request, answered_by in asked), default=ready)
    return Wait(since=max(since, ready), on=names)


def _of_your_teams(pr: PullRequest, teams: frozenset[str]) -> list[ReviewRequest]:
    """The review requests to your teams, or to any while yours aren't known."""
    org = pr.repo.split("/")[0]  # Team slugs are within the repository's organization.
    return [r for r in pr.review_requests if r.team and (not teams or f"{org}/{r.team}" in teams)]


def _asks_you(pr: PullRequest, viewer: str, teams: frozenset[str]) -> bool:
    """Whether one of its review requests is to you, or to a team that is known to be yours."""
    return any(r.user == viewer for r in pr.review_requests) or bool(teams and _of_your_teams(pr, teams))


_REQUESTS_READ = 20  # At most: see pulls.graphql.


def _may_ask_you(pr: PullRequest, viewer: str, teams: frozenset[str]) -> bool:
    """Whether one of its review requests can be to you. It can be when there are more than are read. One to a team that isn't known to be yours can be, or to a
    reviewer you can't see, unless you reviewed since: that answers what is asked of your teams."""
    if _asks_you(pr, viewer, teams) or len(pr.review_requests) == _REQUESTS_READ:
        return True
    last = pr.your_last_review
    asked = [e.at for e in pr.review_timeline if isinstance(e, ReviewRequested) and not e.user]
    return any(not r.user for r in pr.review_requests) and (last is None or any(at > last.submitted_at for at in asked))


def _asked_since(pr: PullRequest, request: ReviewRequest, answered_by: str | None, ready: datetime) -> datetime:
    """When the reviewer was first asked since `answered_by`'s last review (any time, for a team whose members
    aren't known); when it was opened or marked ready if no such request was read."""
    reviewed = [r.submitted_at for r in pr.latest_reviews if answered_by and r.author == answered_by]
    last_review = max(reviewed, default=None)
    for event in pr.review_timeline:
        if (
            isinstance(event, ReviewRequested)
            and (last_review is None or event.at > last_review)
            and (event.user == request.user if request.user else (event.team or "").split("/")[-1] == request.team)
        ):
            return event.at
    return max(ready, last_review) if last_review else ready


def _missing(pr: PullRequest, found: _Findings) -> list[str]:
    """What stands between a pull request that has no blocker and the merge button."""
    missing: list[str] = []
    if pr.is_draft:
        missing.append("Draft")
    if not found.approved:
        missing.append("Awaiting approval")
    if found.checks_pending:
        missing.append("Checks running")
    if found.behind:
        missing.append("Behind the base branch")
    if pr.mergeable is Mergeable.UNKNOWN:
        missing.append("GitHub hasn't computed mergeability yet")
    return missing or ["Not mergeable yet"]


def _pending_comments(pr: PullRequest, role: Role, viewer: str) -> list[PendingComment]:
    """Comments where someone else spoke last and you haven't answered.

    Review threads: any unresolved one on your own pull request, only the ones you started on others'.
    Conversation: the latest comment by a person, if it isn't you, you haven't reviewed since, and either it's on
    your own pull request and newer than your last commit, or it's on someone else's and @mentions you.
    """
    result: list[PendingComment] = []
    for thread in pr.review_threads:
        last = thread.last_comment
        if thread.is_resolved or last is None or (last.author is not None and last.author.login == viewer):
            continue
        if role is not Role.AUTHOR and thread.started_by != viewer:
            continue
        location = f"{thread.path}:{thread.line}" if thread.line is not None else thread.path
        result.append(pending_comment(last, thread.can_reply, location, thread.ref))

    last = pr.last_comment
    if last is None or last.author is None or last.author.login == viewer:
        return result
    if role is not Role.AUTHOR and not mentions(last.body, viewer):
        return result
    answers = [commit.at for commit in pr.commits if role is Role.AUTHOR and commit.author == viewer]
    if pr.your_last_review:
        answers.append(pr.your_last_review.submitted_at)
    if not any(at > last.created_at for at in answers):
        result.append(pending_comment(last, pr.can_comment))
    return result


def mentions(text: str, login: str) -> bool:
    return re.search(rf"(?<![\w@])@{re.escape(login)}(?![\w-])", text, re.IGNORECASE) is not None


def pending_comment(comment: Comment, can_answer: bool, location: str | None = None, thread: ThreadRef | None = None) -> PendingComment:
    return PendingComment(
        author=comment.author.login if comment.author else "ghost",
        body=comment.body,
        url=comment.url,
        created_at=comment.created_at,
        location=location,
        thread=thread,
        can_answer=can_answer,
    )


_VERDICTS = {ReviewState.APPROVED: ": approved", ReviewState.CHANGES_REQUESTED: ": changes requested"}


def _events(pr: PullRequest, role: Role, viewer: str, teams: frozenset[str], pending: Sequence[PendingComment]) -> list[Event]:
    def name(url: str) -> str:
        return url.removeprefix(pr.url)

    waiting = {comment.url for comment in pending}
    said = [(f"thread {thread.path} {thread.started_by}", thread.last_comment) for thread in pr.review_threads] + [("conversation", pr.last_comment)]
    events = [
        Event(
            EventKind.COMMENT, name(comment.url), place, comment.created_at,
            is_for_you=comment.url in waiting, by_bot=comment.author is not None and comment.author.is_bot, text=f"Comment by @{comment.author.login if comment.author else 'ghost'}",
        )
        for place, comment in said if comment
    ]
    events += [
        Event(
            EventKind.REVIEW, f"{name(review.url)} {review.submitted_at}", f"review {review.author}", review.submitted_at,
            # GitHub makes a review of an answer in a thread too: the author's are none.
            is_for_you=not review.by_bot and review.author not in (viewer, pr.author_login), by_bot=review.by_bot,
            text=f"Review by @{review.author or 'ghost'}{_VERDICTS.get(review.state, '')}",
        )
        for review in pr.latest_reviews
    ]
    any_team_may_be_yours = role is Role.REVIEWER and not _asks_you(pr, viewer, teams)  # As in _may_ask_you.
    events += [
        Event(
            EventKind.REQUEST, f"requested {event.user or event.team} {event.at}", f"request {event.user or event.team}", event.at,
            is_for_you=role is not Role.AUTHOR and (event.user == viewer or event.team in teams or (any_team_may_be_yours and event.team is not None)), by_bot=False, text="Review requested",
        )
        for event in pr.review_timeline if isinstance(event, ReviewRequested)
    ]
    return events


def triage_all(
    searches: Sequence[tuple[Role, Sequence[PullRequest]]], viewer: str, teams: frozenset[str] = frozenset()
) -> list[TriagedPR]:
    """Triage every search's results, keeping the first role a pull request was found with, then sort by
    lane and least recently updated first. List the searches by priority: author, reviewer, participant.

    Review requested is sorted otherwise: requests to review again, then other requests to you, then to your teams,
    longest wait first; then drafts, and last the ones with failing checks.

    GitHub's search index lags behind: a pull request it still finds may have been closed or merged since.
    Those are left out. One that doesn't ask for your review anymore is one you take part in."""
    seen: set[str] = set()
    result: list[TriagedPR] = []
    for role, prs in searches:
        for pr in prs:
            if pr.state is PullRequestState.OPEN and pr.url not in seen:
                seen.add(pr.url)
                result.append(triage(pr, Role.PARTICIPANT if role is Role.REVIEWER and not _may_ask_you(pr, viewer, teams) else role, viewer, teams))
    result = _with_stacked_counts(result)
    lane_order = list(Lane)

    def order(item: TriagedPR) -> tuple[int, int, datetime]:
        if item.lane is not Lane.REVIEW_REQUESTED:
            return lane_order.index(item.lane), 0, item.pr.updated_at
        if item.checks_failing:
            return lane_order.index(item.lane), 4, item.wait.since if item.wait else item.pr.updated_at
        if item.wait is None:  # A draft: nobody waits on it yet.
            return lane_order.index(item.lane), 3, item.pr.updated_at
        personal = any(r.user == viewer for r in item.pr.review_requests)
        return lane_order.index(item.lane), 0 if _asks_you_again(item.pr, viewer) else 1 if personal else 2, item.wait.since

    return sorted(result, key=order)


def within_window(items: Sequence[TriagedPR], window: FollowWindow, now: datetime) -> list[TriagedPR]:
    """Drops pull requests you only commented on or were mentioned in that nobody updated within the window."""
    cutoff = now - timedelta(days=window)
    return [item for item in items if item.role is not Role.PARTICIPANT or item.pr.updated_at >= cutoff]


def updated_within(pulls: Sequence[UnpickedPull], window: FollowWindow, now: datetime) -> list[UnpickedPull]:
    """Those that somebody updated within the window."""
    cutoff = now - timedelta(days=window)
    return [pull for pull in pulls if pull.updated_at >= cutoff]


def is_gone_quiet(item: TriagedPR, now: datetime) -> bool:
    """Whether it is a review request on a pull request that nobody updated for so long that it doesn't need you."""
    return item.lane is Lane.REVIEW_REQUESTED and item.pr.updated_at < now - _QUIET_AFTER


def set_quiet_aside(items: Sequence[TriagedPR], now: datetime) -> list[TriagedPR]:
    """Moves the review requests gone quiet to their own section. They come last, so that a stack shown in another
    section keeps the place its other pull requests give it."""
    quiet = [replace(item, lane=Lane.REVIEW_QUIET, wait=None) for item in items if is_gone_quiet(item, now)]
    return [*(item for item in items if not is_gone_quiet(item, now)), *quiet]


def in_repositories(items: Sequence[TriagedPR], repos: frozenset[str]) -> list[TriagedPR]:
    """Keeps pull requests in the picked repositories (`owner/name`); all of them when none is picked."""
    return [item for item in items if not repos or item.pr.repo in repos]


def without_authors(items: Sequence[TriagedPR], hidden: frozenset[str]) -> list[TriagedPR]:
    """Drops My Reviews' pull requests opened by those (logins). Yours stay."""
    return [item for item in items if item.lane.view is View.MY_PRS or item.pr.author_login not in hidden]


def without_failing_checks(items: Sequence[TriagedPR]) -> list[TriagedPR]:
    """Drops My Reviews' pull requests with a failing check, optional or not. Yours stay: they're yours to fix."""
    return [item for item in items if item.lane.view is View.MY_PRS or not item.checks_failing]


def _with_stacked_counts(items: list[TriagedPR]) -> list[TriagedPR]:
    """Badges each review request with how many of the listed pull requests are stacked on it, directly or not:
    they merge after it."""
    children: dict[str, list[str]] = {}
    for item in items:
        if item.pr.stacked_on is not None:
            children.setdefault(item.pr.stacked_on.url, []).append(item.pr.url)

    def above(url: str) -> set[str]:
        found: set[str] = set()
        todo = list(children.get(url, []))
        while todo:
            child = todo.pop()
            if child not in found and child != url:  # Branches can point at each other in a loop.
                found.add(child)
                todo.extend(children.get(child, []))
        return found

    result = []
    for item in items:
        count = len(above(item.pr.url)) if item.role is Role.REVIEWER else 0
        if count:
            tip = f"Open pull requests stacked on it, directly or not, that can only merge after it: {count}"
            item = replace(item, badges=(*item.badges, Badge(f"Unblocks {count} stacked", Tone.INFO, None, tip)))
        result.append(item)
    return result


def _approval_unblocks(pr: PullRequest, viewer: str, found: _Findings) -> bool:
    """Whether only a review stands between the pull request and the merge, and others approved already: the
    approval missing is likely yours. Branch protection's required count isn't readable, so this is a guess."""
    others = [r for r in pr.verdicts if r.author != viewer]
    return (
        pr.review_decision is ReviewDecision.REVIEW_REQUIRED
        and any(r.state is ReviewState.APPROVED for r in others)
        and not any(r.state is ReviewState.CHANGES_REQUESTED for r in others)
        and pr.mergeable is Mergeable.MERGEABLE
        and pr.merge_state is MergeState.BLOCKED
        and not found.checks_failing
        and not found.checks_pending
        and not pr.is_draft
    )


def _asks_you_again(pr: PullRequest, viewer: str) -> bool:
    """Whether you reviewed it already and are asked to review it again."""
    return pr.your_last_review is not None and any(r.user == viewer for r in pr.review_requests)


def _review_request_badges(pr: PullRequest, viewer: str, teams: frozenset[str]) -> list[Badge]:
    files_url = f"{pr.url}/files"
    badges: list[Badge] = []
    asked = _of_your_teams(pr, teams) or [r for r in pr.review_requests if r.team]
    if any(r.user == viewer for r in pr.review_requests):
        # A first request needs no badge: its section already says so.
        if _asks_you_again(pr, viewer):
            badges.append(Badge("Re-review requested", Tone.INFO, files_url))
    elif asked:
        badges.append(Badge(f"Via team @{asked[0].team}", Tone.INFO, files_url))
    if pr.is_draft:
        badges.append(Badge("Draft", Tone.NEUTRAL, pr.url))
    return badges


@dataclass(frozen=True)
class Merge:
    """What merging a pull request takes along."""

    pulls: tuple[TriagedPR, ...]  # Those it merges, bottom first: the pull request itself comes last.
    above: tuple[TriagedPR, ...]  # Yours that are left on top of it, bottom first. Where several are stacked on one, the first of them.

    @property
    def is_ready(self) -> bool:
        """They are all yours and can be merged now, and GitHub can stack them if they are several."""
        return (
            self.pulls[0].pr.stacked_on is None  # Otherwise, on one that isn't in the list.
            and all(pull.role is Role.AUTHOR and pull.merge_status is MergeStatus.MERGEABLE for pull in self.pulls)
            and (len(self.pulls) == 1 or not any(pull.pr.is_from_fork for pull in self.pulls))
        )


def merges_by_url(items: Sequence[TriagedPR]) -> dict[str, Merge]:
    """What merging each pull request takes along, ready or not, by its URL. `items` is the whole list."""
    by_url = {item.pr.url: item for item in items}
    on_top: dict[str, TriagedPR] = {}
    for item in sorted(items, key=lambda item: item.pr.number):
        if item.pr.stacked_on and item.role is Role.AUTHOR and not item.pr.is_from_fork:  # GitHub doesn't stack forks'.
            on_top.setdefault(item.pr.stacked_on.url, item)

    def under(item: TriagedPR) -> TriagedPR | None:
        return by_url.get(item.pr.stacked_on.url) if item.pr.stacked_on else None

    def above(item: TriagedPR) -> TriagedPR | None:
        return on_top.get(item.pr.url)

    return {item.pr.url: Merge(tuple(reversed(_followed(item, under))), tuple(_followed(item, above)[1:])) for item in items}


def _followed(item: TriagedPR, following: Callable[[TriagedPR], TriagedPR | None]) -> list[TriagedPR]:
    """From that one on. Branches can point at each other in a loop."""
    found = [item]
    while (after := following(found[-1])) and after not in found:
        found.append(after)
    return found


def rerun_obstacle(runs: Sequence[WorkflowRun]) -> str | None:
    """Why the failed jobs of those workflows can't be re-run now, if they can't."""
    running = sorted({run.workflow for run in runs if run.is_running})
    if not running:
        return None
    one = len(running) == 1
    return f"{', '.join(running)} {'is' if one else 'are'} still running: GitHub only re-runs {'its' if one else 'their'} failed checks once {'it ends' if one else 'they end'}."


def _unique_by_name(checks: list[Check]) -> list[Check]:
    """A re-run check can appear more than once; keep the first of each name, in each workflow."""
    seen: set[tuple[str | None, str]] = set()
    unique: list[Check] = []
    for check in checks:
        name = (check.job.run.workflow if check.job else None, check.name)
        if name not in seen:
            seen.add(name)
            unique.append(check)
    return unique
