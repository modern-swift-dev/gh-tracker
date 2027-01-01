"""What needs you in the other views, as the view of that gathers it: the sections there, and their order. What needs you
is decided by triage.Lane and issues.IssueSection alone."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import Enum

from .issues import IssueSection, TriagedIssue
from .triage import Lane, TriagedPR


class NeedsSection(Enum):
    """Declaration order is display order."""

    OTHERS_WAIT = "need-others"
    YOURS = "need-yours"
    TO_TRIAGE = "need-triage"

    @property
    def title(self) -> str:
        return _SECTION_TEXT[self][0]

    @property
    def summary(self) -> str:
        return _SECTION_TEXT[self][1]

    @property
    def is_open(self) -> bool:
        """Whether it is unfolded. There can be hundreds to triage."""
        return self is not NeedsSection.TO_TRIAGE


_SECTION_TEXT: dict[NeedsSection, tuple[str, str]] = {
    NeedsSection.OTHERS_WAIT: ("Others wait for you", "Reviews, replies and comments that somebody waits for, longest wait first."),
    NeedsSection.YOURS: ("Yours to move on", "Nobody is waiting, but the next step is yours."),
    NeedsSection.TO_TRIAGE: ("To triage", IssueSection.TO_TRIAGE.summary),
}


def needs_section(status: Lane | IssueSection) -> NeedsSection | None:
    """Where what is in that section of its view goes; None when it doesn't need you."""
    if not status.needs_you:
        return None
    match status:
        case Lane.REVIEW_REQUESTED | Lane.REPLIES | Lane.NEW_COMMITS | Lane.AWAITING_REPLY | IssueSection.AWAITING_REPLY:
            return NeedsSection.OTHERS_WAIT
        case IssueSection.TO_TRIAGE:
            return NeedsSection.TO_TRIAGE
        case _:
            return NeedsSection.YOURS


def waiting_since(item: TriagedPR | TriagedIssue) -> datetime | None:
    """Since when somebody has waited on one of Others wait for you: since the review request, the push or the oldest
    comment that waits. None when that isn't known."""
    if isinstance(item, TriagedPR):
        match item.lane:
            case Lane.REVIEW_REQUESTED:
                return item.wait.since if item.wait else None  # No wait is counted on a draft, say.
            case Lane.NEW_COMMITS:
                # GitHub doesn't say when a commit was pushed: the first one made since your review stands for it.
                review = item.pr.your_last_review
                return min((commit.at for commit in item.pr.commits if review and commit.at > review.submitted_at), default=None)
    return min((comment.created_at for comment in item.pending_comments), default=None)


@dataclass(frozen=True)
class Needs:
    """What needs you, each once, by section and in its order there."""

    others_wait: tuple[TriagedPR | TriagedIssue, ...]  # Longest wait first, those of an unknown wait last.
    yours: tuple[TriagedPR | TriagedIssue, ...]  # In the order of the views and their sections, then as there.
    to_triage: tuple[TriagedIssue, ...]  # As on Issues.

    def __len__(self) -> int:
        return len(self.others_wait) + len(self.yours) + len(self.to_triage)


def gather_needs(pulls: Sequence[TriagedPR], issues: Sequence[TriagedIssue]) -> Needs:
    """Those of the pull requests and issues that need you. Each is given in its view's order."""

    def in_section(section: NeedsSection) -> list[TriagedPR | TriagedIssue]:
        """Pull requests first, as their views come first, each by section there, then as given."""
        found_pulls = sorted((item for item in pulls if needs_section(item.lane) is section), key=lambda item: list(Lane).index(item.lane))
        found_issues = sorted((item for item in issues if needs_section(item.section) is section), key=lambda item: list(IssueSection).index(item.section))
        return [*found_pulls, *found_issues]

    def longest_wait_first(item: TriagedPR | TriagedIssue) -> tuple[bool, float]:
        since = waiting_since(item)
        return (True, 0) if since is None else (False, since.timestamp())

    return Needs(
        others_wait=tuple(sorted(in_section(NeedsSection.OTHERS_WAIT), key=longest_wait_first)),
        yours=tuple(in_section(NeedsSection.YOURS)),
        to_triage=tuple(item for item in issues if needs_section(item.section) is NeedsSection.TO_TRIAGE),
    )
