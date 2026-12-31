"""Renders triaged issues into the list's page."""

from __future__ import annotations

from datetime import datetime
from html import escape

from .issues import IssueSection, TriagedIssue
from .render_list import Controls, Listing, Section, badge_tag, label_tags, render_list, time_tag
from .triage import issue_path

_ICON_ISSUE = '<span class="status status-issue" role="img" aria-label="Open issue" title="Open issue"><svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="6.3"/><circle class="mark" cx="8" cy="8" r="1.8"/></svg></span>'


def render_issues_page(issues: list[TriagedIssue] | None, viewer: str, fetched_at: datetime | None, controls: Controls) -> str:
    """The Issues view. `issues` are those of the picked repositories; None, like `fetched_at`, until a fetch of them
    succeeds."""
    if issues is None:
        note = "Fetching your issues…" if controls.refreshing else "Your issues could not be fetched."
    elif issues:
        note = ""
    elif any(count for _, count in controls.repositories):  # Some repository has one.
        note = "No issues match this filter."
    else:
        note = "You have no open issues in the repositories you administer."
    listing = Listing(
        title="Issues",
        noun="issue",
        needs_you=None if issues is None else sum(item.section.needs_you for item in issues),
        sections=() if issues is None else tuple(_section(section, [item for item in issues if item.section is section], controls) for section in IssueSection),
        filter_hint="Filter by title, repo, author, label…",
        note=note,
        has_period=False,
    )
    return render_list(listing, viewer, fetched_at, controls)


def _section(section: IssueSection, issues: list[TriagedIssue], controls: Controls) -> Section:
    show_repo = len(controls.selected_repos) != 1  # With one repository picked, every row would repeat it.
    rows = "".join(_row(item, show_repo) for item in issues)
    return Section(id=section.value, title=section.title, summary=section.summary, needs_you=section.needs_you, is_open=section.is_open, rows=rows, count=len(issues))


def _row(item: TriagedIssue, show_repo: bool) -> str:
    """Line 1: title. Line 2: id (with its repository if `show_repo`), author, last update. Line 3: labels and badges."""
    issue = item.issue
    name = f"{issue.repo}#{issue.number}"
    search_text = " ".join([issue.title, name, f"@{issue.author_login}", *(label.name for label in issue.labels)])
    line3 = label_tags(issue.labels) + "".join(map(badge_tag, item.badges))
    return f"""
        <li class="issue" data-search="{escape(search_text.lower())}" data-url="{escape(issue.url)}" data-ref="{escape(name)}">
          {_ICON_ISSUE}
          <div class="main">
            <div class="line1"><a class="title" href="{escape(issue_path(issue.repo, issue.number))}" title="Read it here">{escape(issue.title)}</a></div>
            <div class="line2"><a class="ref" href="{escape(issue.url)}" target="_blank" rel="noopener" title="Open {escape(name)} on GitHub">{escape(name if show_repo else f"#{issue.number}")}</a><span class="sep">·</span><span class="author">@{escape(issue.author_login)}</span><span class="sep">·</span><span>updated {time_tag(issue.updated_at)}</span></div>
            {f'<div class="line3">{line3}</div>' if line3 else ""}
          </div>
        </li>"""
