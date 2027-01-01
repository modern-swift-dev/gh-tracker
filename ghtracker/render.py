"""Renders triaged pull requests into the list's page."""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from html import escape
from urllib.parse import urlsplit

from .config import Target
from .drafts import ItemDrafts
from .github.issues import in_words
from .github.unpicked import NO_UNPICKED, UnpickedPulls
from .model import PullRequest, UnpickedPull
from .render_list import (
    CHEVRON,
    ICON_COMMENT,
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
from .render_merge import merge_button, move_button
from .runs import Run
from .snooze import Snoozed
from .stats import GOAL_WEEKS, WORKDAY_END, WORKDAY_START, WORKDAYS, Outcome, ReviewStats, Turnaround, p95, working_time
from .triage import Lane, Merge, MergeStatus, PendingComment, Role, Size, Stack, Tone, TriagedPR, View, Wait, group_stacks, pull_path, rerun_obstacle, review_path


def render_page(items: list[TriagedPR], viewer: str, generated_at: datetime, controls: Controls, stats: ReviewStats | None, unpicked: UnpickedPulls = NO_UNPICKED) -> str:
    """The page for controls.view; items and unpicked must already be narrowed to that view. stats is None until
    fetched."""
    # A stack is shown once, whole, in the first lane of any of its pull requests: lanes count the rows they show.
    by_lane: dict[Lane, list[TriagedPR | Stack | UnpickedPull]] = {lane: [] for lane in Lane}
    for group in sorted(group_stacks(items), key=_back_at):
        by_lane[group.lane].append(group)
    by_lane[Lane.NOBODY_REVIEWING] += unpicked.pulls
    rows = RowContext.of(controls)
    listing = Listing(
        noun="pull request",
        nouns="pull requests",
        needs_you=sum(1 for item in items if item.lane.needs_you),
        sections=tuple(_section(lane, by_lane[lane], rows, unpicked.more) for lane in Lane if lane.view is controls.view),
        filter_hint="Filter by title, repo, author, branch…",
        filters=_author_picker(controls.authors, controls.hidden_authors) + _failing_picker(controls.hide_failing) if controls.view is View.MY_REVIEWS else "",
        before=reviews_line(stats, controls.refreshing),
        after=left_with_drafts(controls.left_with_drafts),
    )
    return render_list(listing, viewer, generated_at, controls)


def _back_at(group: TriagedPR | Stack) -> float:
    """To sort Snoozed by: those that come back at a time first, soonest first. The other sections keep their order."""
    lane, items = (group.lane, [entry.item for entry in group.entries]) if isinstance(group, Stack) else (group.lane, [group])
    return min((item.snoozed_until.timestamp() for item in items if item.snoozed_until and lane.is_snoozed), default=math.inf)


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


_HOURS = f"{WORKDAY_START.hour}:{WORKDAY_START:%M}–{WORKDAY_END.hour}:{WORKDAY_END:%M}"


def reviews_line(stats: ReviewStats | None, refreshing: bool) -> str:
    """"Your reviews": the statistics, or a note until they are fetched."""
    return _stats(stats, refreshing) if stats else _stats_missing(refreshing)


def _stats(stats: ReviewStats, refreshing: bool) -> str:
    """Today's and this week's reviews in one line, which unfolds into your goals and times, then reviews per day and their
    outcomes. app.js remembers whether you unfolded it."""
    daily, weekly = (stats.goals.per_workday, stats.goals.per_workweek) if stats.goals else (None, None)
    is_share = stats.goals is None or stats.goals.is_share
    unknown = "" if stats.goals else f'\n      <span class="hint">{_unknown_goals(refreshing)}</span>'
    return f"""<details class="stats" id="stats">
    <summary>
      <h2>Your reviews</h2>
      {_glance("Today", stats.today, daily)}
      {_glance("This week", stats.this_week, weekly)}{unknown}
      <svg class="chev" viewBox="0 0 16 16" aria-hidden="true"><path d="m4 6 4 4 4-4"/></svg>
    </summary>
    <p class="stats-hint">Last {stats.days} days · times count working hours only ({_HOURS}, Monday to Friday; a day is {_WORKDAY_HOURS}h)</p>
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
    return f"""<details class="stats" id="stats">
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


def _unknown_goals(refreshing: bool) -> str:
    return "Fetching your goals…" if refreshing else "Your goals could not be fetched"


def _meter_fill(done: int, goal: int) -> str:
    return f'<span style="width:{min(done / goal, 1) * 100:.1f}%"></span>'


def _glance(when: str, done: int, goal: int | None) -> str:
    """In the folded line: what you reviewed, and of what goal when there is one."""
    if not goal:
        return f'<span class="glance">{when} <strong>{done}</strong></span>'
    return f'<span class="glance">{when} <strong>{done}/{goal}</strong><span class="meter" aria-hidden="true">{_meter_fill(done, goal)}</span></span>'


def _goal(title: str, done: int, goal: int | None, when: str, kind: str, is_share: bool, refreshing: bool, extra: str = "") -> str:
    """`goal` is 0 when there is none, and None when it isn't known."""
    tip = f' title="{escape(_SHARE_TIP)}"' if is_share else ""
    if goal is None or goal <= 0:
        missing = f"No {kind} goal" if goal is not None else _unknown_goals(refreshing)
        return f"""<section class="kpi"{tip}>
        <h3>{escape(title)}</h3>
        <p class="kpi-value"><strong>{done}</strong></p>
        <p class="kpi-note">{missing}</p>
      </section>"""
    note = (
        f'<span class="met">{_ICON_CHECK}Goal met</span>'
        if done >= goal
        else f"{goal - done} more to reach the goal"
    )
    return f"""<section class="kpi"{tip}>
        <h3>{escape(title)}</h3>
        <p class="kpi-value"><strong>{done}</strong><span>/ {goal}</span></p>
        <div class="meter" role="meter" aria-label="Pull requests reviewed {when}" aria-valuemin="0" aria-valuemax="{goal}" aria-valuenow="{done}">{_meter_fill(done, goal)}</div>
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
        <p class="kpi-value"><span class="kpi-pair"><strong>{given}</strong><span>given</span></span><span class="kpi-pair"><strong>{received}</strong><span>received</span></span></p>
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


def _section(lane: Lane, groups: list[TriagedPR | Stack | UnpickedPull], rows: RowContext, more: frozenset[str]) -> Section:
    """`more` are the repositories that have more open pull requests than were read for Nobody is reviewing."""
    def items() -> str:
        return "".join(
            _stack(group, rows) if isinstance(group, Stack)
            else _unpicked_row(group, rows) if isinstance(group, UnpickedPull)
            else pull_row(group, rows, stacked_on_badge(group))
            for group in groups
        )

    summary = lane.summary
    if lane is Lane.NOBODY_REVIEWING and more:
        summary += f" Only the 100 updated last of each repository are read: there are more in {in_words(sorted(more, key=str.lower))}."
    return Section(id=lane.value, title=lane.title, summary=summary, needs_you=lane.needs_you, is_open=lane.needs_you, rows=items, count=_row_count(groups))


def _row_count(groups: list[TriagedPR | Stack | UnpickedPull]) -> int:
    return sum(len(group.entries) if isinstance(group, Stack) else 1 for group in groups)


@dataclass(frozen=True)
class RowContext:
    """How every pull request's row is drawn."""

    show_repo: bool  # With one repository picked, every row would repeat it.
    review_target: timedelta
    now: datetime
    runs: tuple[Run, ...]
    drafts: Mapping[str, ItemDrafts]
    merges: Mapping[str, Merge]

    @classmethod
    def of(cls, controls: Controls) -> RowContext:
        return cls(show_repo=len(controls.selected_repos) != 1, review_target=controls.review_target, now=controls.now, runs=controls.runs, drafts=controls.drafts, merges=controls.merges)


_ICON_STACK = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="m8 2 6 3-6 3-6-3z"/><path d="m2 8 6 3 6-3M2 11l6 3 6-3"/></svg>'


def _stack(stack: Stack, rows: RowContext) -> str:
    """A header with the stack's merge order, then its pull requests, bottom first. Each row says its own
    section when it isn't the one the stack is shown in. The header folds the rows away; app.js remembers it."""
    lane = stack.lane
    steps = "".join(
        f'<li class="step status-{e.item.merge_status.value}" title="{escape(status_text(e.item))}">'
        f'<svg viewBox="0 0 16 16" aria-hidden="true">{_STATUS_GLYPH[e.item.merge_status]}</svg>#{e.item.pr.number}</li>'
        for e in stack.entries
    )
    items = "".join(
        pull_row(
            e.item,
            rows,
            ("" if e.item.lane is lane else f'<span class="lane-tag" data-lane="{e.item.lane.value}">{escape(e.item.lane.title)}</span>')
            + (stacked_on_badge(e.item) if e.level == 1 else ""),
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


def stacked_on_badge(item: TriagedPR) -> str:
    """Links the pull request this one is stacked on, for rows with none of their stack above them."""
    parent = item.pr.stacked_on
    if parent is None:
        return ""
    tip = f"Stacked on #{parent.number} {parent.title}: merge it first"
    return f'<a class="badge tone-info" href="{escape(review_path(item.pr.repo, parent.number))}" title="{escape(tip)}">Stacked on #{parent.number}</a>'


def pull_row(item: TriagedPR, rows: RowContext, extras: str = "", level: int | None = None) -> str:
    """Line 1: merge status, title. Line 2: id (with its repository if rows.show_repo), size, author, last update.
    Line 3: comments, commits, labels, extras.

    `extras` is HTML put first among the badges; `level` is the row's place in its stack, if it's in one."""
    pr = item.pr
    ref = f"{pr.repo}#{pr.number}" if rows.show_repo else f"#{pr.number}"
    author = pr.author_login
    search_text = " ".join([pr.title, f"{pr.repo}#{pr.number}", f"@{author}", pr.head_ref, *(lbl.name for lbl in pr.labels)])
    panel_id = escape(f"pr-{pr.repo}-{pr.number}")
    mine = item.role is Role.AUTHOR
    author_tag = "" if mine else f'<span class="sep">·</span><span class="author">@{escape(author)}</span>'  # Yours say who in the filter's text only.
    line3 = "".join(
        [
            _comments_stat(item, panel_id),
            "" if mine else _commits_stat(item),
            unsent_link(drafts) if (drafts := rows.drafts.get(pr.url)) else "",
            label_tags(pr.labels),
            _checks_toggle(item, panel_id) + (rerun_button(item) if _is_rerun_off(item) else "") if mine else "",
            run_badges(pr.url, rows.runs),
            _wait(item, item.wait, rows) if item.wait else "",
            snoozed_until(item.snoozed_until) if item.lane.is_snoozed else "",
            extras,
            *(badge_tag(b) for b in item.badges),
        ]
    )
    return f"""
        <li class="pr" data-search="{escape(search_text.lower())}" data-url="{escape(pr.url)}" data-ref="{escape(f"{pr.repo}#{pr.number}")}" data-review="{escape(review_path(pr.repo, pr.number))}">
          {status_icon(item)}
          <div class="main">
            <div class="line1">{_level(level)}<a class="title" href="{escape(review_path(pr.repo, pr.number))}" title="Review it here">{escape(pr.title)}</a></div>
            <div class="line2">{number_links(f"{pr.repo}#{pr.number}", ref, review_path(pr.repo, pr.number), "Review it here", pr.url)}{size_chip(pr)}{author_tag}<span class="sep">·</span><span>updated {time_tag(pr.updated_at)}</span></div>
            <div class="line3">{line3}</div>
          </div>
          <div class="actions">{_next_steps(item, rows)}{_snooze(item)}{run_button(Target.PULL_REQUEST, pr.number)}</div>{_panels(item, panel_id)}
        </li>"""


def _unpicked_row(pull: UnpickedPull, rows: RowContext) -> str:
    """Like pull_row, with what is read of one that nobody has picked up: no merge status, and nothing to do on it here. Its
    title goes where a link to it does."""
    ref = f"{pull.repo}#{pull.number}" if rows.show_repo else f"#{pull.number}"
    search_text = " ".join([pull.title, f"{pull.repo}#{pull.number}", f"@{pull.author_login}", pull.head_ref, *(lbl.name for lbl in pull.labels)])
    address = pull_path(pull.repo, pull.number)
    new = '<span class="badge tone-info" title="GitHub knows of no commit of theirs in this repository">New to the project</span>' if pull.association.is_new else ""
    line3 = "".join(
        [
            unsent_link(drafts) if (drafts := rows.drafts.get(pull.url)) else "",
            label_tags(pull.labels),
            run_badges(pull.url, rows.runs),
            new,
        ]
    )
    return f"""
        <li class="pr" data-search="{escape(search_text.lower())}" data-url="{escape(pull.url)}" data-ref="{escape(f"{pull.repo}#{pull.number}")}">
          <span></span>
          <div class="main">
            <div class="line1"><a class="title" href="{escape(address)}">{escape(pull.title)}</a></div>
            <div class="line2">{number_links(f"{pull.repo}#{pull.number}", ref, address, "Open it", pull.url)}{size_chip(pull)}<span class="sep">·</span><span class="author">@{escape(pull.author_login)}</span><span class="sep">·</span><span>updated {time_tag(pull.updated_at)}</span></div>
            <div class="line3">{line3}</div>
          </div>
        </li>"""


_ICON_COMMIT = '<svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="2.5"/><path d="M1.5 8h4m5 0h4"/></svg>'
_ICON_AGAIN = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M13.5 8a5.5 5.5 0 1 1-1.6-3.9M13.5 2.5v3h-3"/></svg>'
_ICON_CROSS = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="m5 5 6 6m0-6-6 6"/></svg>'


def _snooze(item: TriagedPR) -> str:
    if item.lane.is_snoozed:
        return '<button class="action wake" type="button" title="Put it back in its section">Unsnooze</button>'
    if not item.lane.needs_you:
        return ""
    tip = "Set it aside until there is something new for you (a push, a comment, a review, or another section), or until a time you pick"
    return f'<button class="action snooze" type="button" popovertarget="snooze-menu" aria-haspopup="dialog" data-shown="{escape(json.dumps(Snoozed.of(item).saved()))}" title="{tip}">Snooze</button>'


def _is_rerun_off(item: TriagedPR) -> bool:
    return bool(item.failed_runs and rerun_obstacle(item.failed_runs))


def _next_steps(item: TriagedPR, rows: RowContext) -> str:
    """The buttons that move it forward. The first stands out, the others look like those after them."""
    steps: list[Callable[[str], str]] = [
        partial(merge_button, rows.merges.get(item.pr.url)),
        partial(move_button, item),
        partial(_ask_again, item),
    ]
    if item.role is Role.AUTHOR and not _is_rerun_off(item):  # One that is off says why on line 3.
        steps.append(partial(rerun_button, item))
    buttons, style = "", "action next"
    for step in steps:
        if button := step(style):
            buttons, style = buttons + button, "action"
    return buttons


def _ask_again(item: TriagedPR, style: str) -> str:
    if not item.ask_again:
        return ""
    names = ", ".join(f"@{login}" for login in item.ask_again)
    tip = f"You pushed commits since {names} requested changes. Requests another review on GitHub"
    return f'<button type="button" class="{style} ask-again" data-shown="{escape(json.dumps(item.ask_again))}" title="{escape(tip)}">{_ICON_AGAIN}Ask {escape(names)} to review again</button>'


def _wait(item: TriagedPR, wait: Wait, rows: RowContext) -> str:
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


def size_chip(pr: PullRequest | UnpickedPull) -> str:
    size = Size.of_lines(pr.additions + pr.deletions)
    tip = f"{size.title}: +{pr.additions} −{pr.deletions} lines"
    return f'<span class="size size-{size.value}" title="{escape(tip)}">{size.value}</span>'


def _comments_stat(item: TriagedPR, panel_id: str) -> str:
    count = len(item.pending_comments)
    if not count:
        return ""
    text = plural(count, "unanswered comment") if item.role is Role.AUTHOR else f"{count} {'reply' if count == 1 else 'replies'} to you"
    return comments_toggle(panel_id, text)


def _commits_stat(item: TriagedPR) -> str:
    """Those pushed since your last review; nothing when there are none, or you never reviewed it."""
    unseen = item.unseen_commits
    if unseen is None or unseen.last_review is None or not unseen.count:
        return ""
    text = f"{unseen.count}+ unseen commits" if unseen.at_least else plural(unseen.count, "unseen commit")
    url = review_path(item.pr.repo, item.pr.number) + "?since=review"
    return f'<a class="stat unseen" href="{escape(url)}" title="{escape(unseen.hint)}">{_ICON_COMMIT}{text}</a>'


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
        f"{CHEVRON}{_ICON_CROSS}{text}</button>"
    )


def failed_checks(item: TriagedPR) -> str:
    """Those of GitHub Actions open to show why they failed (see check-logs.js); the others are links."""
    items = "".join(
        f'<li><details class="check-log" data-job="{check.job.id}"><summary class="check">{CHEVRON}<span>{escape(check.name)}</span></summary><pre tabindex="0" hidden></pre><p role="status"></p></details>'
        f'<a class="whole-log" href="{escape(check.url or item.checks_url)}" target="_blank" rel="noopener">Whole log ↗</a></li>'
        if check.job
        else f'<li><a class="check" href="{escape(check.url or item.checks_url)}" target="_blank" rel="noopener">{_ICON_CROSS}<span>{escape(check.name)}</span></a></li>'
        for check in item.failed_checks
    )
    return f'<ul class="checks">{items}</ul>' if items else ""


def rerun_button(item: TriagedPR, style: str = "toggle") -> str:
    """Off, and saying why, while one of the workflows that failed still runs. None when no failing check can be re-run.
    `style` is the CSS class of the page's buttons."""
    if not item.failed_runs:
        return ""
    obstacle = rerun_obstacle(item.failed_runs)
    names = ", ".join(sorted({run.workflow for run in item.failed_runs}))
    off = f' disabled title="{escape(obstacle)}"' if obstacle else f' title="Re-runs, on GitHub, the jobs that failed in {escape(names)}"'
    return f'<button type="button" class="{style} rerun"{off}>{_ICON_AGAIN}Re-run failed checks</button>' + (f'<span class="rerun-off">{escape(obstacle)}</span>' if obstacle else "")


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
        panels.append(comments_panel(panel_id, heading, comments))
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
    where = (
        f' on <code>{escape(comment.location)}</code>' if comment.location else " in the conversation"
    )
    # The review page has it, on its line or in the conversation, and a link to GitHub.
    return comment_item(comment, f"{review}#{comment.url.partition('#')[2]}", "Open it in its review", where)
