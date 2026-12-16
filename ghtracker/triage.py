"""Decides which lane each pull request belongs to, and which badges explain why."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from .model import Check, CheckOutcome, Mergeable, MergeState, PullRequest, ReviewDecision, ReviewState, RollupState


class Role(Enum):
    AUTHOR = "author"  # You opened the pull request.
    REVIEWER = "reviewer"  # Your review (or your team's) is requested.


class Lane(Enum):
    """Where a pull request is shown. Declaration order is display order; each PR is in exactly one lane."""

    READY_TO_MERGE = "ready"
    REVIEW_REQUESTED = "review"
    CHANGES_REQUESTED = "changes"
    NEEDS_REBASE = "rebase"
    CHECKS_FAILING = "checks"
    AWAITING_REPLY = "reply"
    WAITING = "waiting"
    DRAFT = "draft"

    @property
    def title(self) -> str:
        return _LANE_TEXT[self][0]

    @property
    def summary(self) -> str:
        return _LANE_TEXT[self][1]

    @property
    def needs_you(self) -> bool:
        return self not in (Lane.WAITING, Lane.DRAFT)


_LANE_TEXT: dict[Lane, tuple[str, str]] = {
    Lane.READY_TO_MERGE: ("Ready to merge", "Approved, green and conflict-free. Ship it."),
    Lane.REVIEW_REQUESTED: ("Review requested", "Someone is waiting on your review."),
    Lane.CHANGES_REQUESTED: ("Changes requested", "Reviewers asked for changes on your pull request."),
    Lane.NEEDS_REBASE: ("Needs rebase", "Conflicts with, or is behind, the base branch."),
    Lane.CHECKS_FAILING: ("Checks failing", "CI or other status checks are red."),
    Lane.AWAITING_REPLY: ("Awaiting your reply", "Unresolved review threads or new comments from others."),
    Lane.WAITING: ("Waiting on others", "Reviews or checks still in progress. Nothing to do yet."),
    Lane.DRAFT: ("Drafts", "Your work in progress."),
}


class Tone(Enum):
    DANGER = "danger"
    WARNING = "warning"
    SUCCESS = "success"
    INFO = "info"
    NEUTRAL = "neutral"


@dataclass(frozen=True)
class Badge:
    label: str
    tone: Tone
    url: str | None = None


@dataclass(frozen=True)
class TriagedPR:
    pr: PullRequest
    role: Role
    lane: Lane
    badges: tuple[Badge, ...]


_MAX_LISTED_CHECKS = 3


def triage(pr: PullRequest, role: Role, viewer: str) -> TriagedPR:
    pending_reviewers = {r.user for r in pr.review_requests if r.user}

    # A reviewer who requested changes and was asked to re-review is no longer waiting on you.
    changes_requested_by = [
        r for r in pr.latest_reviews if r.state is ReviewState.CHANGES_REQUESTED and r.author not in pending_reviewers
    ]
    approved = pr.review_decision is ReviewDecision.APPROVED or (
        pr.review_decision is None and any(r.state is ReviewState.APPROVED for r in pr.latest_reviews)
    )
    conflicts = pr.mergeable is Mergeable.CONFLICTING
    behind = pr.merge_state is MergeState.BEHIND
    failed_checks = _unique_by_name([c for c in pr.checks if c.outcome is CheckOutcome.FAILED])
    checks_failing = bool(failed_checks) or pr.rollup in (RollupState.FAILURE, RollupState.ERROR)
    checks_pending = not checks_failing and pr.rollup in (RollupState.PENDING, RollupState.EXPECTED)

    # Threads where someone other than you spoke last.
    open_threads = [
        t
        for t in pr.review_threads
        if not t.is_resolved and t.last_comment and (t.last_comment.author is None or t.last_comment.author.login != viewer)
    ]
    # The latest conversation comment, if a human other than you wrote it after the last commit.
    new_comment = pr.last_comment
    if new_comment and (
        new_comment.author is None
        or new_comment.author.login == viewer
        or new_comment.author.is_bot
        or (pr.last_commit_at is not None and new_comment.created_at < pr.last_commit_at)
    ):
        new_comment = None

    ready = (
        not pr.is_draft
        and pr.merge_state in (MergeState.CLEAN, MergeState.HAS_HOOKS)
        and (approved or not pr.review_requests)
    )

    badges: list[Badge] = []
    if role is Role.REVIEWER:
        badges.extend(_review_request_badges(pr, viewer))
    if ready and role is Role.AUTHOR:
        badges.append(Badge("Ready to merge", Tone.SUCCESS, pr.url))
    elif approved:
        badges.append(Badge("Approved", Tone.SUCCESS, pr.url))
    for review in changes_requested_by:
        badges.append(Badge(f"Changes requested by @{review.author or 'ghost'}", Tone.DANGER, review.url))
    if conflicts:
        badges.append(Badge("Merge conflicts", Tone.WARNING, pr.url))
    elif behind:
        badges.append(Badge("Behind base", Tone.WARNING, pr.url))
    if checks_failing:
        for check in failed_checks[:_MAX_LISTED_CHECKS]:
            badges.append(Badge(f"✕ {check.name}", Tone.DANGER, check.url or f"{pr.url}/checks"))
        hidden = len(failed_checks) - _MAX_LISTED_CHECKS
        if hidden > 0 or not failed_checks:
            label = f"+{hidden} more failing" if hidden > 0 else "Checks failing"
            badges.append(Badge(label, Tone.DANGER, f"{pr.url}/checks"))
    elif checks_pending:
        badges.append(Badge("Checks running", Tone.NEUTRAL, f"{pr.url}/checks"))
    if role is Role.AUTHOR:
        if open_threads:
            first = open_threads[0].last_comment
            noun = "thread" if len(open_threads) == 1 else "threads"
            badges.append(Badge(f"{len(open_threads)} unresolved {noun}", Tone.WARNING, first.url if first else pr.url))
        if new_comment:
            who = new_comment.author.login if new_comment.author else "ghost"
            badges.append(Badge(f"New comment from @{who}", Tone.INFO, new_comment.url))
    if pr.mergeable is Mergeable.UNKNOWN:
        badges.append(Badge("Mergeability not computed yet", Tone.NEUTRAL, pr.url))

    lane: Lane
    if role is Role.REVIEWER:
        lane = Lane.REVIEW_REQUESTED
    elif pr.is_draft:
        lane = Lane.DRAFT
    elif changes_requested_by:
        lane = Lane.CHANGES_REQUESTED
    elif conflicts or behind:
        lane = Lane.NEEDS_REBASE
    elif checks_failing:
        lane = Lane.CHECKS_FAILING
    elif open_threads or new_comment:
        lane = Lane.AWAITING_REPLY
    elif ready:
        lane = Lane.READY_TO_MERGE
    else:
        lane = Lane.WAITING

    return TriagedPR(pr=pr, role=role, lane=lane, badges=tuple(badges))


def triage_all(authored: list[PullRequest], review_requested: list[PullRequest], viewer: str) -> list[TriagedPR]:
    """Triage both searches, drop duplicates, and sort by lane then least recently updated first."""
    seen: set[str] = set()
    result: list[TriagedPR] = []
    for role, prs in ((Role.AUTHOR, authored), (Role.REVIEWER, review_requested)):
        for pr in prs:
            if pr.url not in seen:
                seen.add(pr.url)
                result.append(triage(pr, role, viewer))
    lane_order = list(Lane)
    return sorted(result, key=lambda t: (lane_order.index(t.lane), t.pr.updated_at))


def _review_request_badges(pr: PullRequest, viewer: str) -> list[Badge]:
    files_url = f"{pr.url}/files"
    badges: list[Badge] = []
    teams = [r.team for r in pr.review_requests if r.team]
    if any(r.user == viewer for r in pr.review_requests):
        reviewed_before = any(r.author == viewer for r in pr.latest_reviews)
        badges.append(Badge("Re-review requested" if reviewed_before else "Review requested", Tone.INFO, files_url))
    elif teams:
        badges.append(Badge(f"Via team @{teams[0]}", Tone.INFO, files_url))
    if pr.is_draft:
        badges.append(Badge("Draft", Tone.NEUTRAL, pr.url))
    return badges


def _unique_by_name(checks: list[Check]) -> list[Check]:
    """A re-run check can appear more than once; keep the first of each name."""
    seen: set[str] = set()
    unique: list[Check] = []
    for check in checks:
        if check.name not in seen:
            seen.add(check.name)
            unique.append(check)
    return unique
