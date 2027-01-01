"""Renders triaged issues into the list's page."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from datetime import datetime
from html import escape
from urllib.parse import urlencode

from .config import Target
from .drafts import ItemDrafts
from .issues import Issue, IssueSection, SubIssueGroup, TriagedIssue, group_sub_issues
from .render_list import (
    OPEN_ISSUE_SHAPE,
    Controls,
    Listing,
    Section,
    badge_tag,
    comment_item,
    comments_panel,
    comments_toggle,
    label_tags,
    left_with_drafts,
    number_links,
    plural,
    render_list,
    run_badges,
    run_button,
    snoozed_until,
    time_tag,
    unsent_link,
)
from .snooze import SnoozedIssue
from .triage import PendingComment, issue_path

# Both stay at the bottom of the window: what couldn't be labelled, and what to do with the ticked issues (see ticking.js).
TICKED = """
  <div class="dock">
    <section class="not-labelled" id="not-labelled" aria-labelledby="not-labelled-title" hidden>
      <h2 id="not-labelled-title">Not labelled as you asked</h2>
      <ul></ul>
      <button type="button" class="action">Dismiss</button>
    </section>
    <section class="ticked" id="ticked" aria-label="Ticked issues" hidden>
      <strong id="ticked-count" role="status"></strong>
      <select id="ticked-label" aria-label="Triage label"></select>
      <span id="ticked-note" role="status"></span>
      <button type="button" class="action" id="untick">Untick all</button>
    </section>
  </div>"""

_ICON_ISSUE = f'<span class="status status-issue" role="img" aria-label="Open issue" title="Open issue"><svg viewBox="0 0 16 16" aria-hidden="true">{OPEN_ISSUE_SHAPE}</svg></span>'


def render_issues_page(issues: list[TriagedIssue] | None, viewer: str, fetched_at: datetime | None, controls: Controls, has_new_issue: bool) -> str:
    """The Issues view. `issues` are those of the picked repositories; None, like `fetched_at`, until a fetch of them
    succeeds. `has_new_issue` when you started one and haven't created it."""
    if issues is None:
        note = unfetched_note(controls.refreshing)
    elif issues:
        note = ""
    elif any(count for _, count in controls.repositories):  # Some repository has one.
        note = "No issues match this filter."
    else:
        note = f"You have no open issues in the repositories you follow. Elsewhere, none that involves you was updated in the last {controls.follow_window.value} days."
    listing = Listing(
        noun="issue",
        nouns="issues",
        needs_you=None if issues is None else sum(item.section.needs_you for item in issues),
        sections=() if issues is None else tuple(_section(section, [item for item in issues if item.section is section], controls) for section in IssueSection),
        filter_hint="Filter by title, repo, author, label…",
        actions=_new_issue_link(controls.selected_repos, has_new_issue),
        note=note,
        after=left_with_drafts(controls.left_with_drafts) + TICKED,
    )
    return render_list(listing, viewer, fetched_at, controls)


def unfetched_note(refreshing: bool) -> str:
    """In place of your issues, until they are fetched."""
    return "Fetching your issues…" if refreshing else "Your issues could not be fetched."


def _new_issue_link(selected_repos: frozenset[str], is_started: bool) -> str:
    """To the form, for the repository picked when there is just one."""
    address = "/new-issue" + (f"?{urlencode({'repo': next(iter(selected_repos))})}" if len(selected_repos) == 1 else "")
    return f'<a class="button" href="{escape(address)}">{"Continue your new issue" if is_started else "New issue"}</a>'


def _section(section: IssueSection, issues: list[TriagedIssue], controls: Controls) -> Section:
    show_repo = len(controls.selected_repos) != 1  # With one repository picked, every row would repeat it.
    def rows() -> str:
        return issue_rows(issues, section, show_repo, controls)

    return Section(id=section.value, title=section.title, summary=section.summary, needs_you=section.needs_you, is_open=section.is_open, rows=rows, count=len(issues))


def _no_extras(item: TriagedIssue) -> str:
    return ""


def issue_rows(issues: Sequence[TriagedIssue], section: IssueSection, show_repo: bool, controls: Controls, extras: Callable[[TriagedIssue], str] = _no_extras) -> str:
    """Those of one section, as triage_issues sorted them, the sub-issues of each parent together. `extras` gives the HTML
    that a row has first among its badges."""
    return "".join(
        _group(entry, section, show_repo, controls, extras) if isinstance(entry, SubIssueGroup) else issue_row(entry, show_repo, controls, extras(entry))
        for entry in group_sub_issues(issues)
    )


def _waiting(item: TriagedIssue, panel_id: str) -> tuple[str, str]:
    """The toggle for line 3 that says what waits for you, and the panel it opens; both empty when nothing does."""
    if not item.pending_comments:
        return "", ""
    count = len(item.pending_comments)
    of_description = item.pending_comments[0].url == item.issue.url
    text = "Its description mentions you" if of_description else f"{plural(count, 'comment')} {'waits' if count == 1 else 'wait'} for you"
    comments = "".join(_comment(comment, item.issue) for comment in item.pending_comments)
    return comments_toggle(panel_id, text), comments_panel(panel_id, "Waiting for you", comments)


def _comment(comment: PendingComment, issue: Issue) -> str:
    where = " in the description" if comment.url == issue.url else ""
    return comment_item(comment, f"{issue_path(issue.repo, issue.number)}{''.join(comment.url.partition('#')[1:])}", "Read it here", where)


def _group(group: SubIssueGroup, section: IssueSection, show_repo: bool, controls: Controls, extras: Callable[[TriagedIssue], str]) -> str:
    """The parent's title and progress, then its sub-issues of this section. app.js folds them, under Blocked from the start."""
    parent = group.parent
    name = f"{parent.repo}#{parent.number}"
    # A number alone would read as one of the picked repository.
    ref = f"#{parent.number}" if not show_repo and parent.repo in controls.selected_repos else name
    folds = section is IssueSection.BLOCKED
    rows = "".join(issue_row(item, show_repo, controls, extras(item)) for item in group.issues)
    return f"""
        <li class="family{" folds" if folds else ""}" data-parent="{escape(name)}" data-search="{escape(parent.title.lower())}">{_tick("tick-group", parent.title, section)}<details{"" if folds else " open"}>
          <summary class="family-head">
            <a class="title" href="{escape(issue_path(parent.repo, parent.number))}" title="Read it here">{escape(parent.title)}</a>
            {number_links(name, ref, issue_path(parent.repo, parent.number), "Read it here", parent.url)}
            <span class="progress">{parent.sub_issues.completed} of {parent.sub_issues.total} done</span>{_unsent(controls.drafts.get(parent.url))}
            <svg class="chev" viewBox="0 0 16 16" aria-hidden="true"><path d="m4 6 4 4 4-4"/></svg>
          </summary>
          <ul>{rows}
          </ul>
        </details></li>"""


def issue_row(item: TriagedIssue, show_repo: bool, controls: Controls, extras: str = "") -> str:
    """Line 1: title. Line 2: id (with its repository if `show_repo`), author, last update. Line 3: comments that wait for
    you, what you haven't sent, labels, agents, `extras` and badges."""
    issue = item.issue
    name = f"{issue.repo}#{issue.number}"
    status = (issue.shown_status.name,) if issue.shown_status else ()
    search_text = " ".join([issue.title, name, f"@{issue.author_login}", *(label.name for label in issue.labels), *status])
    toggle, panel = _waiting(item, escape(f"issue-{issue.repo}-{issue.number}"))
    line3 = toggle + _unsent(controls.drafts.get(issue.url)) + label_tags(issue.labels) + run_badges(issue.url, controls.runs) + (snoozed_until(item.snoozed_until) if item.section is IssueSection.SNOOZED else "") + extras + "".join(map(badge_tag, item.badges))
    return f"""
        <li class="issue" data-search="{escape(search_text.lower())}" data-url="{escape(issue.url)}" data-ref="{escape(name)}">{_tick("tick", issue.title, item.section)}
          {_ICON_ISSUE}
          <div class="main">
            <div class="line1"><a class="title" href="{escape(issue_path(issue.repo, issue.number))}" title="Read it here">{escape(issue.title)}</a></div>
            <div class="line2">{number_links(name, name if show_repo else f"#{issue.number}", issue_path(issue.repo, issue.number), "Read it here", issue.url)}<span class="sep">·</span><span class="author">@{escape(issue.author_login)}</span><span class="sep">·</span><span>updated {time_tag(issue.updated_at)}</span></div>
            <div class="line3">{line3}</div>
          </div>
          <div class="actions">{_snooze(item)}{run_button(Target.ISSUE, issue.number)}</div>{panel}
        </li>"""


def _tick(kind: str, title: str, section: IssueSection) -> str:
    """The box that ticks an issue to triage, or a parent's sub-issues there; nothing in another section. It isn't kept
    when you come back to the page."""
    if section is not IssueSection.TO_TRIAGE:
        return ""
    return f'<input type="checkbox" class="{kind}" aria-label="{escape(title)}" autocomplete="off">'


def _unsent(drafts: ItemDrafts | None) -> str:
    return unsent_link(drafts) if drafts else ""


def _snooze(item: TriagedIssue) -> str:
    if item.section is IssueSection.SNOOZED:
        return '<button class="action wake" type="button" title="Put it back in its section">Unsnooze</button>'
    if not item.section.needs_you:
        return ""
    tip = "Set it aside until there is something new for you (a comment, another section, or its last blocker closing), or until a time you pick"
    return f'<button class="action snooze" type="button" popovertarget="snooze-menu" aria-haspopup="dialog" data-shown="{escape(json.dumps(SnoozedIssue.of(item).saved()))}" title="{tip}">Snooze</button>'
