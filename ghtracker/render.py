"""Renders triaged pull requests into one self-contained HTML page."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from html import escape
from urllib.parse import quote, urlencode, urlsplit
from pathlib import Path

from .config import Action
from .drafts import PullDrafts
from .render_merge import merge_button, move_button
from .runs import Run
from .snooze import Snoozed
from .tips import Tip
from .stats import GOAL_WEEKS, WORKDAY_END, WORKDAY_START, WORKDAYS, Outcome, ReviewStats, Turnaround, p95, working_time
from .triage import Badge, FollowWindow, Lane, Merge, MergeStatus, PendingComment, Role, Stack, Tone, TriagedPR, View, Wait, group_stacks, rerun_obstacle
from .unreadable import Unreadable

ASSETS = Path(__file__).parent / "assets"


@dataclass(frozen=True)
class Controls:
    """What the page needs to talk back to the server."""

    token: str
    stamp: str  # Of what the page shows: another one means that it is behind.
    actions: tuple[Action, ...]
    agents: tuple[str, ...]
    default_agent: str
    error: str | None  # Why the last refresh failed, if it did.
    refreshing: bool  # A fetch runs in the background; the page reloads itself when it ends (see app.js).
    cache_ttl_seconds: int  # How old the data may get before it is fetched again.
    follow_window: FollowWindow
    repositories: tuple[tuple[str, int], ...]  # Each `owner/name` and its pull request count, sorted.
    selected_repos: frozenset[str]  # Empty means all repositories.
    authors: tuple[tuple[str, int], ...]  # On My Reviews, each author's login and pull request count, sorted.
    hidden_authors: frozenset[str]
    view: View
    review_target: timedelta  # Working time a review should wait at most: waits past it are coloured.
    now: datetime  # What waits are measured to.
    needs_you: dict[View, int]  # How many pull requests need you in each view, for the switch.
    hide_failing: bool = False  # Leaves My Reviews' pull requests with failing checks out.
    runs: tuple[Run, ...] = ()  # Agents running, or started lately, on any pull request, oldest first.
    drafts: Mapping[str, PullDrafts] = field(default_factory=dict)  # What you haven't sent yet, by the pull request's URL.
    left_with_drafts: tuple[PullDrafts, ...] = ()  # Those on pull requests that aren't on the page anymore.
    merges: Mapping[str, Merge] = field(default_factory=dict)  # What merging each pull request takes along, by its URL.
    unreadable: tuple[Unreadable, ...] = ()  # Prompts and drafts left out.
    notifications_problem: str = ""  # Why notifications can't be shown; empty when nothing is to be said.


def render_page(items: list[TriagedPR], viewer: str, generated_at: datetime, controls: Controls, stats: ReviewStats | None) -> str:
    """The page for controls.view; items must already be narrowed to that view. stats is None until fetched."""
    lanes_in_view = [lane for lane in Lane if lane.view is controls.view]
    # A stack is shown once, whole, in the first lane of any of its pull requests: lanes count the rows they show.
    by_lane: dict[Lane, list[TriagedPR | Stack]] = {lane: [] for lane in Lane}
    for group in group_stacks(items):
        by_lane[group.lane].append(group)
    needs_you = sum(1 for item in items if item.lane.needs_you)

    headline = (
        f"<strong>{needs_you}</strong> pull request{'s' if needs_you != 1 else ''} need{'s' if needs_you == 1 else ''} you"
        if needs_you
        else "<strong>You're all caught up.</strong> Nothing needs you right now"
    )
    tiles = "".join(_tile(lane, _row_count(by_lane[lane])) for lane in lanes_in_view)
    rows = _RowContext(show_repo=len(controls.selected_repos) != 1, review_target=controls.review_target, now=controls.now, runs=controls.runs, drafts=controls.drafts, merges=controls.merges)
    lanes = "".join(_lane(lane, by_lane[lane], rows) for lane in lanes_in_view if by_lane[lane])
    error = (
        f'<p class="error" role="alert"><strong>Some data could not be refreshed: it is shown as last fetched.</strong> {escape(controls.error)}</p>'
        if controls.error
        else ""
    )
    if controls.unreadable:
        error += f'<p class="error" role="alert"><strong>Some files are left out.</strong> {escape(" ".join(map(str, controls.unreadable)))}</p>'
    if controls.notifications_problem:
        error += f'<p class="error" role="alert"><strong>Notifications can&#x27;t be shown.</strong> {escape(controls.notifications_problem)}</p>'

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="ght-token" content="{escape(controls.token)}">
<title>PR tracker</title>
<style>{(ASSETS / "style.css").read_text()}</style>
</head>
<body{" data-refreshing" if controls.refreshing else ""} data-stamp="{controls.stamp}" data-running="{escape(" ".join(run.id for run in controls.runs if run.is_running))}" data-problem="{escape(controls.notifications_problem)}">
<div class="wrap">
  <header class="top">
    <div>
      <h1>Pull requests</h1>
      <p class="sub">@{escape(viewer)} · data from {time_tag(generated_at, _freshness_attrs(controls))}</p>
    </div>
    <div class="tools">
    {_repo_picker(controls.repositories, controls.selected_repos)}
    {_author_picker(controls.authors, controls.hidden_authors) + _failing_picker(controls.hide_failing) if controls.view is View.MY_REVIEWS else ""}
    {_window_picker(controls.follow_window)}
    <button class="button" id="refresh" type="button">
      <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M13.5 8a5.5 5.5 0 1 1-1.6-3.9M13.5 2.5v3h-3"/></svg>
      <span>Refresh</span>
    </button>
    <label class="search">
      <svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="7" cy="7" r="4.5"/><path d="m10.5 10.5 3 3"/></svg>
      <input id="q" type="search" placeholder="Filter by title, repo, author, branch…" autocomplete="off" aria-label="Filter pull requests">
      <kbd>/</kbd>
    </label>
    </div>
  </header>{error}
  {_stats(stats, controls.refreshing) if stats else _stats_missing(controls.refreshing)}
  {_view_switch(controls)}
  <p class="headline">{headline}.</p>
  <nav class="tiles" aria-label="Lanes">{tiles}</nav>
  <main>{lanes}
    <p class="empty" id="empty" hidden>No pull requests match this filter.</p>
  </main>{_left_with_drafts(controls.left_with_drafts)}
  <footer>Data from GitHub via <code>gh</code>, fetched again every {plural(round(controls.cache_ttl_seconds / 60), "minute")} while this page is open. Click a tile to focus on one lane; press <kbd>/</kbd> to filter, <kbd>Esc</kbd> to clear. Each Markdown file in <code>~/.config/ghtracker/prompts/</code> is an action that starts an agent. <button class="link" id="tips-replay" type="button">Show tips again</button></footer>
</div>
{_run_menu(controls)}
{_tips()}
<div class="toast" id="toast" role="status" hidden></div>
<script>{(ASSETS / "requests.js").read_text()}</script>
<script>{(ASSETS / "check-logs.js").read_text()}</script>
<script>{(ASSETS / "merge.js").read_text()}</script>
<script>{(ASSETS / "app.js").read_text()}</script>
</body>
</html>
"""


def _freshness_attrs(controls: Controls) -> str:
    """For app.js, which keeps the data's age current and colours it once it's older than it should be."""
    failed = " data-failed" if controls.error else ""
    return f'data-generated data-ttl="{controls.cache_ttl_seconds}"{failed}'


def _view_switch(controls: Controls) -> str:
    """Links to each view, keeping the filters and the window picked; the count is what needs you there."""
    links = []
    for view in View:
        params = [] if view is View.default() else [("view", view.value)]
        params += [("repo", repo) for repo in sorted(controls.selected_repos)]
        params += [("hide-author", author) for author in sorted(controls.hidden_authors)]
        if controls.hide_failing:
            params.append(("failing", "hide"))
        if controls.follow_window is not FollowWindow.default():
            params.append(("days", str(controls.follow_window.value)))
        href = "?" + urlencode(params) if params else "/"
        current = ' aria-current="page"' if view is controls.view else ""
        count = controls.needs_you.get(view, 0)
        badge = f'<span class="count" title="{count} need you">{count}</span>' if count else ""
        links.append(f'<a class="view" href="{escape(href)}"{current}>{escape(view.title)}{badge}</a>')
    return f'<nav class="views" aria-label="View">{"".join(links)}</nav>'


def _repo_picker(repositories: tuple[tuple[str, int], ...], selected: frozenset[str]) -> str:
    """A button showing the current pick, and a menu of checkboxes applied when it closes (see app.js)."""
    if not selected:
        current = "All"
    elif len(selected) == 1:
        current = next(iter(selected))
    else:
        current = f"{len(selected)} repositories"
    options = "".join(
        f'<label class="pick-option"><input type="checkbox" name="repo" value="{escape(name)}"'
        f'{" checked" if name in selected else ""}><span>{escape(name)}</span><span class="n">{count}</span></label>'
        for name, count in repositories
    )
    total = sum(count for _, count in repositories)
    return f"""<button class="window picker" id="repos" type="button" popovertarget="repo-menu" title="Filter by repository">
      <span>Repositories</span><strong>{escape(current)}</strong>
      <svg viewBox="0 0 16 16" aria-hidden="true"><path d="m4 6 4 4 4-4"/></svg>
    </button>
    <div class="menu pick-menu" id="repo-menu" popover aria-label="Filter by repository">
      <label class="pick-option all"><input type="checkbox" id="repo-all"{"" if selected else " checked"}><span>All repositories</span><span class="n">{total}</span></label>
      <div class="pick-list">{options}</div>
      <button type="button" class="pick-done" id="repo-done">Done</button>
    </div>"""


def _author_picker(authors: tuple[tuple[str, int], ...], hidden: frozenset[str]) -> str:
    """Like the repository picker, but those shown are ticked: untick the ones to hide (see app.js)."""
    if not hidden:
        current = "All"
    elif len(hidden) == 1:
        current = f"All but @{next(iter(hidden))}"
    else:
        current = f"All but {len(hidden)}"
    options = "".join(
        f'<label class="pick-option"><input type="checkbox" name="author" value="{escape(login)}"'
        f'{"" if login in hidden else " checked"}><span>@{escape(login)}</span><span class="n">{count}</span></label>'
        for login, count in authors
    )
    total = sum(count for _, count in authors)
    return f"""<button class="window picker" id="authors" type="button" popovertarget="author-menu" title="Filter by author">
      <span>Authors</span><strong>{escape(current)}</strong>
      <svg viewBox="0 0 16 16" aria-hidden="true"><path d="m4 6 4 4 4-4"/></svg>
    </button>
    <div class="menu pick-menu" id="author-menu" popover aria-label="Filter by author">
      <label class="pick-option all"><input type="checkbox" id="author-all"{"" if hidden else " checked"}><span>All authors</span><span class="n">{total}</span></label>
      <div class="pick-list">{options}</div>
      <button type="button" class="pick-done" id="author-done">Done</button>
    </div>"""


def _failing_picker(hide: bool) -> str:
    return (
        '<label class="window picker" title="Leave out pull requests with a failing check, optional or not">'
        f'<input type="checkbox" id="hide-failing"{" checked" if hide else ""}><span>Hide failing checks</span></label>'
    )


def _window_picker(selected: FollowWindow) -> str:
    options = "".join(
        f'<option value="{w.value}"{" selected" if w is selected else ""}>last {w.value} days</option>' for w in FollowWindow
    )
    return (
        '<label class="window" title="Period of the review statistics, and how far back My Reviews lists '
        'pull requests you only commented on or were mentioned in">'
        f'<span>Period</span><select id="days">{options}</select></label>'
    )


_HOURS = f"{WORKDAY_START.hour}:{WORKDAY_START:%M}–{WORKDAY_END.hour}:{WORKDAY_END:%M}"


def _stats(stats: ReviewStats, refreshing: bool) -> str:
    """Your review goals and times, then reviews per day and their outcomes. Collapsible; app.js remembers the choice."""
    daily, weekly = (stats.goals.per_workday, stats.goals.per_workweek) if stats.goals else (None, None)
    is_share = stats.goals is None or stats.goals.is_share
    return f"""<details class="stats" id="stats" open>
    <summary>
      <h2>Your reviews</h2>
      <span class="hint">last {stats.days} days · times count working hours only ({_HOURS}, Monday to Friday; a day is {_WORKDAY_HOURS}h)</span>
      <svg class="chev" viewBox="0 0 16 16" aria-hidden="true"><path d="m4 6 4 4 4-4"/></svg>
    </summary>
    <div class="kpis">
      {_goal("Reviewed today", stats.today, daily, "today", "daily", is_share, refreshing, _streak(stats))}
      {_goal("Reviewed this week", stats.this_week, weekly, "this week", "weekly", is_share, refreshing)}
      {_turnaround("Your PRs wait for a first review", stats.my_prs, "pull request")}
      {_turnaround("You take to review, once asked", stats.my_reviews, "review")}
      {_given_and_received(stats)}
      {_approved_merges(stats)}
    </div>
    <div class="charts">
      {_per_day_chart(stats)}
      {_outcomes_chart(stats)}
    </div>{_cut_short_note(stats)}
  </details>"""


def _stats_missing(refreshing: bool) -> str:
    """In place of the statistics, until they are fetched. The page reloads itself when the fetch ends."""
    note = "Fetching your review statistics…" if refreshing else "Your review statistics could not be fetched."
    return f"""<details class="stats" id="stats" open>
    <summary>
      <h2>Your reviews</h2>
      <span class="hint">{note}</span>
    </summary>
  </details>"""


def _cut_short_note(stats: ReviewStats) -> str:
    if not stats.cut_short:
        return ""
    prs = plural(stats.cut_short, "pull request")
    return f'\n    <p class="stats-note">{prs} had more than 100 review requests and reviews: only the first 100 were read, so these figures may miss some.</p>'



_ICON_CHECK = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="m3.5 8.5 3 3 6-7"/></svg>'


def _streak(stats: ReviewStats) -> str:
    if not stats.streak:
        return ""
    days = f"{stats.streak}+ workdays" if stats.streak_capped else plural(stats.streak, "workday")
    tip = "Workdays in a row you met the daily goal, back from today. Weekends don't count; today counts once met."
    if stats.streak_capped:
        tip += " The period picked starts there: the streak may be longer."
    return f'<p class="kpi-note streak" title="{escape(tip)}">{days} meeting the goal</p>'


_SHARE_TIP = (
    f"Your goals are your share of the reviews needed by the pull requests other people opened in the repositories you review, "
    f"over the last {GOAL_WEEKS} full weeks, split with those who reviewed others' there in those weeks. Under {len(WORKDAYS)} a week, there is no daily goal."
)


def _goal(title: str, done: int, goal: int | None, when: str, kind: str, is_share: bool, refreshing: bool, extra: str = "") -> str:
    """`goal` is 0 when there is none, and None when it isn't known."""
    tip = f' title="{escape(_SHARE_TIP)}"' if is_share else ""
    if goal is None or goal <= 0:
        missing = f"No {kind} goal" if goal is not None else "Fetching your goals…" if refreshing else "Your goals could not be fetched"
        return f"""<section class="kpi"{tip}>
        <h3>{escape(title)}</h3>
        <p class="kpi-value"><strong>{done}</strong></p>
        <p class="kpi-note">{missing}</p>
      </section>"""
    share = min(done / goal, 1)
    note = (
        f'<span class="met">{_ICON_CHECK}Goal met</span>'
        if done >= goal
        else f"{goal - done} more to reach the goal"
    )
    return f"""<section class="kpi"{tip}>
        <h3>{escape(title)}</h3>
        <p class="kpi-value"><strong>{done}</strong><span>/ {goal}</span></p>
        <div class="meter" role="meter" aria-label="Pull requests reviewed {when}" aria-valuemin="0" aria-valuemax="{goal}" aria-valuenow="{done}"><span style="width:{share * 100:.1f}%"></span></div>
        <p class="kpi-note">{note}</p>{extra}
      </section>"""


def _given_and_received(stats: ReviewStats) -> str:
    given, received = stats.reviews, stats.received
    note = (
        "None in this period" if not given and not received
        else "As many as you received" if given == received
        else f"{given - received} more than you received" if given > received
        else f"{received - given} fewer than you received"
    )
    return f"""<section class="kpi">
        <h3>Reviews given and received</h3>
        <p class="kpi-value"><strong>{given}</strong><span>given</span><strong>{received}</strong><span>received</span></p>
        <p class="kpi-note" title="Given: others' pull requests you reviewed, once per day. Received: reviews of your pull requests, once per reviewer and day. Bots don't count.">{note}</p>
      </section>"""


def _approved_merges(stats: ReviewStats) -> str:
    merges = stats.approved_merges
    refs = ", ".join(_ref(url) for url in merges)
    note = "Pull requests merged after you approved them" if merges else "None in this period"
    tip = f' title="{escape(refs)}"' if merges else ""
    return f"""<section class="kpi">
        <h3>Merged after your approval</h3>
        <p class="kpi-value"><strong>{len(merges)}</strong></p>
        <p class="kpi-note"{tip}>{note}</p>
      </section>"""


def _ref(url: str) -> str:
    """`owner/name#number` from a pull request's URL."""
    owner, name, _, number = (urlsplit(url).path.strip("/").split("/") + ["", "", "", ""])[:4]
    return f"{owner}/{name}#{number}"


def _turnaround(title: str, turnarounds: tuple[Turnaround, ...], noun: str) -> str:
    value = p95(turnarounds)
    if value is None:
        shown, note = "—", f"No {noun}s in this period"
    else:
        count = len(turnarounds)
        shown = _duration(value)
        # Nearest rank: below 20 samples, the 95th percentile is the slowest one.
        note = f"P95 of {plural(count, noun)}" + (" (the slowest)" if count < 20 else "")
    return f"""<section class="kpi">
        <h3>{escape(title)}</h3>
        <p class="kpi-value"><strong>{shown}</strong></p>
        <p class="kpi-note" title="95% of them took this long or less, counting working hours only">{escape(note)}</p>
      </section>"""


_WORKDAY_HOURS = WORKDAY_END.hour - WORKDAY_START.hour


def _duration(value: timedelta) -> str:
    """Working time: minutes and hours, then days of working hours (8h with 9:00–17:00)."""
    minutes = round(value.total_seconds() / 60)
    hours, minutes = divmod(minutes, 60)
    if not hours:
        return f"{minutes}m"
    if hours < _WORKDAY_HOURS:
        return f"{hours}h {minutes:02d}m" if minutes else f"{hours}h"
    days, hours = divmod(hours + round(minutes / 60), _WORKDAY_HOURS)
    return f"{days}d {hours}h" if hours else f"{days}d"


def _per_day_chart(stats: ReviewStats) -> str:
    """One column per day, with the daily goal as a line across."""
    goal = stats.goals.per_workday if stats.goals else 0
    top = max([goal, *(count for _, count in stats.per_day)]) or 1
    columns = "".join(
        f'<div class="col{" weekend" if day.weekday() >= 5 else ""}" tabindex="0" '
        f'data-tip="{day:%a %b} {day.day}: {plural(count, "review")}" aria-label="{day:%A %B} {day.day}: {plural(count, "review")}">'
        f'<span class="bar" style="height:{count / top * 100:.1f}%"></span>'
        + (f'<span class="x">{day:%b} {day.day}</span>' if day.weekday() == 0 else "")
        + "</div>"
        for day, count in stats.per_day
    )
    goal_line = (
        f'<div class="goal-line" style="bottom:{goal / top * 100:.1f}%"><span>Goal {goal}</span></div>' if goal > 0 else ""
    )
    return f"""<figure class="chart">
        <figcaption><h3>Reviews per workday</h3><span>{plural(stats.reviews, "review")} in {stats.days} days</span></figcaption>
        <div class="columns" role="group" aria-label="Pull requests reviewed per day">
          <span class="y-top">{top}</span>{goal_line}{columns}
        </div>
      </figure>"""


def _outcomes_chart(stats: ReviewStats) -> str:
    """How the period's reviews ended: a bar split by outcome, and a legend with each count and share."""
    total = sum(count for _, count in stats.outcomes)
    if not total:
        body = f'<p class="chart-empty">No reviews in the last {stats.days} days.</p>'
    else:
        segments = "".join(
            f'<span class="seg seg-{o.value}" style="flex-grow:{count}" title="{escape(o.label)}: {count}"></span>'
            for o, count in stats.outcomes
        )
        # The legend carries the figures, so the bar stays thin and unlabelled.
        legend = "".join(
            f'<li><span class="swatch seg-{o.value}" aria-hidden="true"></span>{escape(o.label)}'
            f'<span class="n">{count}<span class="share">{round(count / total * 100)}%</span></span></li>'
            for o, count in stats.outcomes
        )
        body = f'<div class="segments" role="img" aria-label="{escape(_outcomes_text(stats.outcomes))}">{segments}</div><ul class="legend">{legend}</ul>'
    return f"""<figure class="chart">
        <figcaption><h3>Outcomes</h3><span>per pull request and day</span></figcaption>
        {body}
      </figure>"""


def _outcomes_text(outcomes: tuple[tuple[Outcome, int], ...]) -> str:
    return ", ".join(f"{o.label}: {count}" for o, count in outcomes)


def _tile(lane: Lane, count: int) -> str:
    classes = "tile" + ("" if lane.needs_you else " quiet")
    disabled = " disabled" if count == 0 else ""
    return (
        f'<button class="{classes}" data-lane="{lane.value}" aria-pressed="false"{disabled}>'
        f'<span class="count">{count}</span><span class="name">{escape(lane.title)}</span></button>'
    )


def _run_menu(controls: Controls) -> str:
    agents = "".join(
        f'<option value="{escape(name)}"{" selected" if name == controls.default_agent else ""}>{escape(name)}</option>'
        for name in controls.agents
    )
    actions = "".join(
        f'<button type="button" data-action="{escape(a.id)}">{escape(a.label)}{f"<small>{escape(a.description)}</small>" if a.description else ""}</button>'
        for a in controls.actions
    )
    return f"""<div class="menu" id="run-menu" popover aria-label="Run an action">
  <p class="menu-pr" id="run-menu-pr"></p>
  <label class="menu-agent">Agent <select id="agent">{agents}</select></label>
  {actions}
  <div class="menu-new"><button type="button" id="new-action">New action…</button></div>
</div>"""


def _tips() -> str:
    """The tip popover, and every tip in a template for app.js to pick from, in the order they're shown."""
    tips = "".join(
        f'<section data-id="{tip.value}" data-anchor="{escape(tip.anchor)}"><h3>{escape(tip.title)}</h3><p>{tip.body}</p></section>'
        for tip in Tip
    )
    return f"""<div class="tip" id="tip" popover="manual" role="dialog" aria-labelledby="tip-title">
  <h3 id="tip-title"></h3>
  <p id="tip-body"></p>
  <div class="tip-actions">
    <button type="button" id="tip-off">Hide tips</button>
    <button type="button" id="tip-next" class="primary">Next tip</button>
  </div>
</div>
<template id="tips">{tips}</template>"""


def _row_count(groups: list[TriagedPR | Stack]) -> int:
    return sum(len(group.entries) if isinstance(group, Stack) else 1 for group in groups)


@dataclass(frozen=True)
class _RowContext:
    """How every row is drawn."""

    show_repo: bool  # With one repository picked, every row would repeat it.
    review_target: timedelta
    now: datetime
    runs: tuple[Run, ...]
    drafts: Mapping[str, PullDrafts]
    merges: Mapping[str, Merge]


def _lane(lane: Lane, groups: list[TriagedPR | Stack], rows: _RowContext) -> str:
    items = "".join(
        _stack(group, rows) if isinstance(group, Stack) else _row(group, rows, _stacked_on_badge(group))
        for group in groups
    )
    is_open = " open" if lane.needs_you else ""
    return f"""
    <details class="lane" data-lane="{lane.value}" id="lane-{lane.value}"{is_open}>
      <summary>
        <span class="dot" aria-hidden="true"></span>
        <h2>{escape(lane.title)}</h2>
        <span class="pill">{_row_count(groups)}</span>
        <span class="hint">{escape(lane.summary)}</span>
        <svg class="chev" viewBox="0 0 16 16" aria-hidden="true"><path d="m4 6 4 4 4-4"/></svg>
      </summary>
      <ul>{items}</ul>
    </details>"""


_ICON_STACK = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="m8 2 6 3-6 3-6-3z"/><path d="m2 8 6 3 6-3M2 11l6 3 6-3"/></svg>'


def _stack(stack: Stack, rows: _RowContext) -> str:
    """A header with the stack's merge order, then its pull requests, bottom first. Each row says its own
    section when it isn't the one the stack is shown in. The header folds the rows away; app.js remembers it."""
    lane = stack.lane
    steps = "".join(
        f'<li class="step status-{e.item.merge_status.value}" title="{escape(status_text(e.item))}">'
        f'<svg viewBox="0 0 16 16" aria-hidden="true">{_STATUS_GLYPH[e.item.merge_status]}</svg>#{e.item.pr.number}</li>'
        for e in stack.entries
    )
    items = "".join(
        _row(
            e.item,
            rows,
            ("" if e.item.lane is lane else f'<span class="lane-tag" data-lane="{e.item.lane.value}">{escape(e.item.lane.title)}</span>')
            + (_stacked_on_badge(e.item) if e.level == 1 else ""),
            level=e.level,
        )
        for e in stack.entries
    )
    summary = _stack_summary(stack)
    status = f"Stack: {summary}"
    return f"""
        <li class="stack"><details open>
          <summary class="stack-head">
            <span class="status status-{stack.merge_status.value}" role="img" aria-label="{escape(status)}" title="{escape(status)}">
              <svg viewBox="0 0 16 16" aria-hidden="true">{_STATUS_GLYPH[stack.merge_status]}</svg></span>
            <span class="stack-title">{_ICON_STACK}Stack of {len(stack.entries)}</span>
            <ol class="merge-order" aria-label="Merge order, bottom first">{steps}</ol>
            <svg class="chev" viewBox="0 0 16 16" aria-hidden="true"><path d="m4 6 4 4 4-4"/></svg>
            <span class="stack-summary">{escape(summary)}</span>
          </summary>
          <ul class="stack-prs">{items}
          </ul>
        </details></li>"""


def _stack_summary(stack: Stack) -> str:
    next_up = stack.next_up
    if next_up is None:
        return "All ready: merge them bottom first"
    if stack.stacked_on is not None:
        return f"Waits for #{stack.stacked_on.number}, under it and not in this list, to be merged"
    ready = f"{stack.ready_count} of {len(stack.entries)} ready to merge, bottom first. " if stack.ready_count else ""
    return f"{ready}Next up, #{next_up.item.pr.number}: {'; '.join(next_up.item.merge_reasons)}"


def _stacked_on_badge(item: TriagedPR) -> str:
    """Links the pull request this one is stacked on, for rows with none of their stack above them."""
    parent = item.pr.stacked_on
    if parent is None:
        return ""
    tip = f"Stacked on #{parent.number} {parent.title}: merge it first"
    return f'<a class="badge tone-info" href="{escape(parent.url)}" target="_blank" rel="noopener" title="{escape(tip)}">Stacked on #{parent.number}</a>'


def _row(item: TriagedPR, rows: _RowContext, extras: str = "", level: int | None = None) -> str:
    """Line 1: merge status, title. Line 2: id (with its repository if rows.show_repo), size, author, last update.
    Line 3: comments, commits, labels, extras.

    `extras` is HTML put first among the badges; `level` is the row's place in its stack, if it's in one."""
    pr = item.pr
    ref = f"{pr.repo}#{pr.number}" if rows.show_repo else f"#{pr.number}"
    author = pr.author_login
    search_text = " ".join([pr.title, f"{pr.repo}#{pr.number}", f"@{author}", pr.head_ref, *(lbl.name for lbl in pr.labels)])
    panel_id = escape(f"pr-{pr.repo}-{pr.number}")
    labels = "".join(
        f'<span class="label" style="--c:#{escape(lbl.color)}">{escape(lbl.name)}</span>' for lbl in pr.labels
    )
    mine = item.role is Role.AUTHOR
    line3 = "".join(
        [
            _comments_stat(item, panel_id),
            "" if mine else _commits_stat(item),
            _unsent_link(drafts) if (drafts := rows.drafts.get(pr.url)) else "",
            labels,
            _checks_toggle(item, panel_id) + rerun_button(item) if mine else "",
            _ask_again(item),
            _run_badges(item, rows),
            _wait(item, item.wait, rows) if item.wait else "",
            extras,
            *(_badge(b) for b in item.badges),
        ]
    )
    run = (
        f'<button class="action run" type="button" title="Run an action on #{pr.number}">'
        '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M5 3.5v9l7-4.5z"/></svg>Run</button>'
    )
    return f"""
        <li class="pr" data-search="{escape(search_text.lower())}" data-url="{escape(pr.url)}" data-ref="{escape(f"{pr.repo}#{pr.number}")}" data-review="{escape(review_path(pr.repo, pr.number))}">
          {status_icon(item)}
          <div class="main">
            <div class="line1">{_level(level)}<a class="title" href="{escape(review_path(pr.repo, pr.number))}" title="Review it here">{escape(pr.title)}</a></div>
            <div class="line2"><a class="ref" href="{escape(pr.url)}" target="_blank" rel="noopener" title="Open {escape(pr.repo)}#{pr.number} on GitHub">{escape(ref)}</a>{size_chip(item)}<span class="sep">·</span><span class="author">@{escape(author)}</span><span class="sep">·</span><span>updated {time_tag(pr.updated_at)}</span></div>
            <div class="line3">{line3}</div>
          </div>
          <div class="actions">{merge_button(rows.merges.get(pr.url), "action")}{move_button(item, "action")}{_snooze(item)}{run}</div>{_panels(item, panel_id)}
        </li>"""


def review_path(repo: str, number: int) -> str:
    """The address of a pull request's review page."""
    return f"/review/{quote(repo)}/{number}"


_CHEVRON = '<svg class="chev" viewBox="0 0 16 16" aria-hidden="true"><path d="m6 4 4 4-4 4"/></svg>'
_ICON_COMMENT = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M2.5 3.5h11v7h-6l-3 2.5v-2.5h-2z"/></svg>'
_ICON_COMMIT = '<svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="2.5"/><path d="M1.5 8h4m5 0h4"/></svg>'
_ICON_AGAIN = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M13.5 8a5.5 5.5 0 1 1-1.6-3.9M13.5 2.5v3h-3"/></svg>'
_ICON_CROSS = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="m5 5 6 6m0-6-6 6"/></svg>'


def _snooze(item: TriagedPR) -> str:
    if item.lane.is_snoozed:
        return '<button class="action wake" type="button" title="Put it back in its section">Unsnooze</button>'
    if not item.lane.needs_you:
        return ""
    tip = "Set it aside until there is something new for you: a push, a comment, a review, or another section"
    return f'<button class="action snooze" type="button" data-shown="{escape(json.dumps(Snoozed.of(item).saved()))}" title="{tip}">Snooze</button>'


def _ask_again(item: TriagedPR) -> str:
    if not item.ask_again:
        return ""
    names = ", ".join(f"@{login}" for login in item.ask_again)
    tip = f"You pushed commits since {names} requested changes. Requests another review on GitHub"
    return f'<button type="button" class="toggle ask-again" data-shown="{escape(json.dumps(item.ask_again))}" title="{escape(tip)}">{_ICON_AGAIN}Ask {escape(names)} to review again</button>'


def _run_badges(item: TriagedPR, rows: _RowContext) -> str:
    """Every agent still running on the pull request, or failing that the last one that ended."""
    runs = [run for run in rows.runs if run.url == item.pr.url]
    shown = [run for run in runs if run.is_running] or runs[-1:]
    return "".join(
        f'<span class="badge agent-run tone-{(Tone.INFO if run.is_running else Tone.NEUTRAL).value}" title="{escape(run.agent)}, in a terminal window">'
        f'{escape(run.action)} {"running" if run.is_running else "ended"} · started {time_tag(run.started_at)}</span>'
        for run in shown
    )


def _wait(item: TriagedPR, wait: Wait, rows: _RowContext) -> str:
    """How long the review has waited, in working time: amber past the target, red past twice it."""
    waited = working_time(wait.since, rows.now)
    tone = Tone.DANGER if waited >= 2 * rows.review_target else Tone.WARNING if waited >= rows.review_target else Tone.NEUTRAL
    shown, target = _duration(waited), _duration(rows.review_target)
    if item.role is Role.AUTHOR and not wait.on:
        label = f"No reviewer asked · {shown}"
        tip = f"Nobody reviewed it or was asked to, for {shown}, counting working hours only. Target: {target}"
    elif item.role is Role.AUTHOR:
        label = f"Waiting on {', '.join(f'@{name}' for name in wait.on)} · {shown}"
        tip = f"Waiting for a review for {shown}, counting working hours only. Target: {target}"
    else:
        label = f"Waiting {shown}"
        tip = f"Waiting for your review for {shown}, counting working hours only. Target: {target}"
    return f'<span class="badge wait tone-{tone.value}" title="{escape(tip)}">{escape(label)}</span>'


def size_chip(item: TriagedPR) -> str:
    size, pr = item.size, item.pr
    tip = f"{size.title}: +{pr.additions} −{pr.deletions} lines"
    return f'<span class="size size-{size.value}" title="{escape(tip)}">{size.value}</span>'


def plural(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def _comments_text(item: TriagedPR) -> str:
    count = len(item.pending_comments)
    if item.role is Role.AUTHOR:
        return plural(count, "unanswered comment")
    return f"{count} {'reply' if count == 1 else 'replies'} to you"


def _comments_stat(item: TriagedPR, panel_id: str) -> str:
    count = len(item.pending_comments)
    text = _comments_text(item)
    if not count:
        return f'<span class="stat zero">{_ICON_COMMENT}{text}</span>'
    return (
        f'<button type="button" class="toggle comments-toggle" aria-expanded="false" aria-controls="{panel_id}-comments">'
        f"{_CHEVRON}{_ICON_COMMENT}{text}</button>"
    )


def _commits_stat(item: TriagedPR) -> str:
    unseen = item.unseen_commits
    if unseen is None:
        return ""
    text = f"{unseen.count}+ unseen commits" if unseen.at_least else plural(unseen.count, "unseen commit")
    if not unseen.count:
        return f'<span class="stat zero" title="{escape(unseen.hint)}">{_ICON_COMMIT}{text}</span>'
    url = review_path(item.pr.repo, item.pr.number) + ("?since=review" if unseen.last_review else "")
    return (
        f'<a class="stat unseen" href="{escape(url)}" title="{escape(unseen.hint)}">'
        f"{_ICON_COMMIT}{text}</a>"
    )


def _unsent_link(drafts: PullDrafts) -> str:
    text = plural(drafts.unsent_comments, "unsent comment") if drafts.unsent_comments else "Unsent summary"
    return f'<a class="stat" href="{escape(review_path(drafts.repo, drafts.number))}" title="Only you see what you wrote until you send your review">{_ICON_COMMENT}{text}</a>'


def _left_with_drafts(left: Sequence[PullDrafts]) -> str:
    if not left:
        return ""
    items = "".join(
        f'<li><a class="title" href="{escape(review_path(drafts.repo, drafts.number))}">{escape(drafts.title or "Pull request")}</a> <span class="ref">{escape(drafts.repo)}#{drafts.number}</span> {_unsent_link(drafts)}</li>'
        for drafts in sorted(left, key=lambda drafts: (drafts.repo, drafts.number))
    )
    return f"""
  <section class="left-with-drafts"><h2>Unsent, on pull requests that left this page</h2>
    <p>They were merged or closed, or you don’t take part in them anymore. What you wrote is kept until you send or delete it.</p><ul>{items}</ul></section>"""


def _checks_toggle(item: TriagedPR, panel_id: str) -> str:
    if not item.checks_failing:
        return ""
    count = len(item.failed_checks)
    if not count:
        text = "Checks failing"
    elif item.unlisted_checks:
        text = f"{count}+ failing checks"  # Some checks were not read.
    else:
        text = plural(count, "failing check")
    return (
        f'<button type="button" class="toggle checks-toggle" aria-expanded="false" aria-controls="{panel_id}-checks">'
        f"{_CHEVRON}{_ICON_CROSS}{text}</button>"
    )


def failed_checks(item: TriagedPR) -> str:
    """Those of GitHub Actions open to show why they failed (see check-logs.js); the others are links."""
    items = "".join(
        f'<li><details class="check-log" data-job="{check.job.id}"><summary class="check">{_CHEVRON}<span>{escape(check.name)}</span></summary><pre tabindex="0" hidden></pre><p role="status"></p></details>'
        f'<a class="whole-log" href="{escape(check.url or item.checks_url)}" target="_blank" rel="noopener">Whole log ↗</a></li>'
        if check.job
        else f'<li><a class="check" href="{escape(check.url or item.checks_url)}" target="_blank" rel="noopener">{_ICON_CROSS}<span>{escape(check.name)}</span></a></li>'
        for check in item.failed_checks
    )
    return f'<ul class="checks">{items}</ul>' if items else ""


def rerun_button(item: TriagedPR) -> str:
    """Off, and saying why, while one of the workflows that failed still runs. None when no failing check can be re-run."""
    if not item.failed_runs:
        return ""
    obstacle = rerun_obstacle(item.failed_runs)
    names = ", ".join(sorted({run.workflow for run in item.failed_runs}))
    off = f' disabled title="{escape(obstacle)}"' if obstacle else f' title="Re-runs, on GitHub, the jobs that failed in {escape(names)}"'
    return f'<button type="button" class="toggle rerun"{off}>{_ICON_AGAIN}Re-run failed checks</button>' + (f'<span class="rerun-off">{escape(obstacle)}</span>' if obstacle else "")


_STATUS_TEXT: dict[MergeStatus, str] = {
    MergeStatus.MERGEABLE: "Can be merged",
    MergeStatus.BLOCKED: "Cannot be merged",
    MergeStatus.PENDING: "Not mergeable yet",
}
_STATUS_GLYPH: dict[MergeStatus, str] = {
    MergeStatus.MERGEABLE: '<circle cx="8" cy="8" r="7"/><path class="mark" d="m5 8.2 2 2 4-4.4"/>',
    MergeStatus.BLOCKED: '<circle cx="8" cy="8" r="7"/><path class="mark" d="m5.6 5.6 4.8 4.8m0-4.8-4.8 4.8"/>',
    MergeStatus.PENDING: '<circle cx="8" cy="8" r="7"/><path class="mark" d="M8 4.8V8l2.2 1.5"/>',
}


def _level(level: int | None) -> str:
    if level is None:
        return ""
    return f'<span class="level" title="Level {level} of its stack, from the bottom">{level}</span>'


def status_text(item: TriagedPR) -> str:
    return f"{_STATUS_TEXT[item.merge_status]}: {'; '.join(item.merge_reasons)}"


def status_icon(item: TriagedPR) -> str:
    text = status_text(item)
    return (
        f'<span class="status status-{item.merge_status.value}" role="img" aria-label="{escape(text)}" title="{escape(text)}">'
        f'<svg viewBox="0 0 16 16" aria-hidden="true">{_STATUS_GLYPH[item.merge_status]}</svg></span>'
    )


_MAX_COMMENT_CHARS = 600


def _panels(item: TriagedPR, panel_id: str) -> str:
    """Hidden panels, opened by the toggles on line 3: each failing check and each unanswered comment."""
    panels: list[str] = []
    if item.checks_failing and item.role is Role.AUTHOR:
        panels.append(
            f'<div class="panel" id="{panel_id}-checks" hidden><h3>Failing checks '
            f'<a href="{escape(item.checks_url)}" target="_blank" rel="noopener">All checks ↗</a></h3>'
            f'{failed_checks(item)}{_unlisted_checks_note(item)}</div>'
        )
    if item.pending_comments:
        comments = "".join(_comment(c, review_path(item.pr.repo, item.pr.number)) for c in item.pending_comments)
        heading = "Unanswered comments" if item.role is Role.AUTHOR else "Replies to you"
        panels.append(
            f'<div class="panel" id="{panel_id}-comments" hidden><h3>{heading}</h3>'
            f'<ul class="comments">{comments}</ul></div>'
        )
    return "".join(panels)


def _unlisted_checks_note(item: TriagedPR) -> str:
    if not item.unlisted_checks:
        return ""
    listed = item.pr.check_count - item.unlisted_checks
    return (
        f'<p class="panel-note">Only the first {listed} of {item.pr.check_count} checks were read: '
        f'others may fail too. <a href="{escape(item.checks_url)}" target="_blank" rel="noopener">See them all ↗</a></p>'
    )


def _comment(comment: PendingComment, review: str) -> str:
    """`review` is the address of its pull request's review."""
    body = comment.body.strip() or "(no text)"
    if len(body) > _MAX_COMMENT_CHARS:
        body = body[:_MAX_COMMENT_CHARS].rstrip() + "…"
    where = (
        f' on <code>{escape(comment.location)}</code>' if comment.location else " in the conversation"
    )
    # The review page has it, on its line or in the conversation, and a link to GitHub.
    return (
        f'<li><a class="comment" href="{escape(review)}#{escape(comment.url.partition("#")[2])}" title="Open it in its review">'
        f'<span class="comment-head"><strong>@{escape(comment.author)}</strong>{where}'
        f'<span class="sep">·</span>{time_tag(comment.created_at)}</span>'
        f'<span class="comment-body">{escape(body)}</span></a></li>'
    )


def _badge(badge: Badge) -> str:
    attrs = f'class="badge tone-{badge.tone.value}" title="{escape(badge.tip or badge.label)}"'
    if badge.url:
        return f'<a {attrs} href="{escape(badge.url)}" target="_blank" rel="noopener">{escape(badge.label)}</a>'
    return f"<span {attrs}>{escape(badge.label)}</span>"


def time_tag(value: datetime, extra_attr: str = "") -> str:
    iso = value.isoformat()
    attr = f" {extra_attr}" if extra_attr else ""
    return f'<time class="rel" datetime="{iso}"{attr}>{value:%Y-%m-%d %H:%M}</time>'
