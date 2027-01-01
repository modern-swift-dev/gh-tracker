"""Renders what needs you in the other views into the list's page."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from html import escape

from .issues import IssueSection, TriagedIssue
from .needs import NeedsSection, gather_needs
from .render import RowContext, pull_row, reviews_line, stacked_on_badge
from .render_issues import TICKED, issue_row, issue_rows, unfetched_note
from .render_list import Controls, Listing, Section, badge_tag, plural, render_list, section_address
from .stats import ReviewStats
from .triage import Badge, Lane, Stack, Tone, TriagedPR, View, group_stacks


def render_needs_page(pulls: list[TriagedPR], issues: list[TriagedIssue] | None, viewer: str, fetched_at: datetime | None, controls: Controls, stats: ReviewStats | None) -> str:
    """The Needs you view. `pulls` are those of the other views, also the ones that don't need you: their stacks say
    which section each row is in there. `issues` are those of the picked repositories; None until a fetch of them
    succeeds."""
    needs = gather_needs(pulls, issues or ())
    rows = RowContext.of(controls)
    shown_in = _shown_in(pulls)

    def pull_tag(item: TriagedPR) -> str:
        """Names why it needs you. It opens the section its row is in, which is another one for some of a stack."""
        return _tag(controls, item.lane.view, shown_in[item.pr.url].value, item.lane.title)

    def issue_tag(item: TriagedIssue) -> str:
        return _tag(controls, View.ISSUES, item.section.value, item.section.title)

    def row(item: TriagedPR | TriagedIssue) -> str:
        if isinstance(item, TriagedPR):
            return pull_row(item, rows, pull_tag(item) + stacked_on_badge(item))
        return issue_row(item, rows.show_repo, controls, issue_tag(item))

    def others_wait() -> str:
        return "".join(map(row, needs.others_wait))  # Each alone, whatever its parent: the wait orders them.

    def yours() -> str:
        pull_rows = "".join(row(item) for item in needs.yours if isinstance(item, TriagedPR))
        return pull_rows + "".join(
            issue_rows([item for item in needs.yours if isinstance(item, TriagedIssue) and item.section is section], section, rows.show_repo, controls, issue_tag)
            for section in IssueSection
        )

    def to_triage() -> str:
        return issue_rows(needs.to_triage, IssueSection.TO_TRIAGE, rows.show_repo, controls, issue_tag)

    def section(which: NeedsSection) -> Section:
        match which:
            case NeedsSection.OTHERS_WAIT:
                render, count = others_wait, len(needs.others_wait)
            case NeedsSection.YOURS:
                render, count = yours, len(needs.yours)
            case NeedsSection.TO_TRIAGE:
                render, count = to_triage, len(needs.to_triage)
        return Section(id=which.value, title=which.title, summary=which.summary, needs_you=True, is_open=which.is_open, rows=render, count=count)

    nouns = "pull requests" if issues is None else "pull requests and issues"
    only = (*needs.others_wait, *needs.yours, *needs.to_triage)[0] if len(needs) == 1 else None
    listing = Listing(
        noun="issue" if isinstance(only, TriagedIssue) else "pull request",
        nouns=nouns,
        # Without the issues, nothing here doesn't mean that nothing needs you.
        needs_you=None if issues is None and not needs else len(needs),
        sections=tuple(map(section, NeedsSection)),
        filter_hint="Filter by title, repo, author, label, branch…",
        before=reviews_line(stats, controls.refreshing),
        note=unfetched_note(controls.refreshing) if issues is None else "",
        after=("" if needs else _waiting_on_others(pulls, issues or (), shown_in, controls)) + TICKED,
    )
    return render_list(listing, viewer, fetched_at, controls)


def _shown_in(pulls: Sequence[TriagedPR]) -> dict[str, Lane]:
    """The section that each pull request's row is in, on its view, by URL: a stack is shown whole, in one."""
    return {
        item.pr.url: group.lane
        for view in View
        for group in group_stacks([item for item in pulls if item.lane.view is view])
        for item in ([entry.item for entry in group.entries] if isinstance(group, Stack) else [group])
    }


def _tag(controls: Controls, view: View, section: str, title: str) -> str:
    return badge_tag(Badge(title, Tone.NEUTRAL, section_address(controls, view, section), f"Open it on {view.title}"))


def _waiting_on_others(pulls: Sequence[TriagedPR], issues: Sequence[TriagedIssue], shown_in: dict[str, Lane], controls: Controls) -> str:
    """Where to look next, when nothing needs you."""
    counted = (
        (sum(shown_in[item.pr.url] is Lane.WAITING for item in pulls), "pull request", View.MY_PRS, Lane.WAITING.value),
        (sum(item.section is IssueSection.WAITING for item in issues), "issue", View.ISSUES, IssueSection.WAITING.value),
    )
    links = " · ".join(
        f'<a href="{escape(section_address(controls, view, section))}">{plural(count, noun)}</a>'
        for count, noun, view, section in counted if count
    )
    return f'\n  <p class="empty">{f"Waiting on others: {links}" if links else "Nothing waits on others either."}</p>'
