"""Renders the list's page around what a view shows: its header, menus and sections, into one self-contained HTML page."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from html import escape
from pathlib import Path
from typing import assert_never
from urllib.parse import urlencode

from .config import Action, Target
from .drafts import DraftKind, ItemDrafts
from .model import Label, Person
from .runs import Run
from .snooze import LAST_LATER_TODAY, Until
from .stats import WORKDAY_START
from .tips import Tip
from .triage import Badge, FollowWindow, Merge, PendingComment, Tone, View, issue_path, review_path
from .unreadable import Unreadable

ASSETS = Path(__file__).parent / "assets"
_MOST_ROWS_FOLDED = 100  # A section that starts folded with more rows comes without them, until they are asked for.


@dataclass(frozen=True)
class Controls:
    """What the page needs to talk back to the server."""

    token: str
    stamp: str  # Of what the page shows: another one means that it is behind.
    actions: tuple[Action, ...]
    agents: tuple[str, ...]
    default_agent: str
    error: str | None  # Why the last refresh failed, if it did, but for what couldn't reach GitHub.
    refreshing: bool  # A fetch runs in the background; the page reloads itself when it ends (see app.js).
    cache_ttl_seconds: int  # How old the data may get before it is fetched again.
    follow_window: FollowWindow
    repositories: tuple[tuple[str, int], ...]  # Each `owner/name` and how many the view has there, sorted.
    selected_repos: frozenset[str]  # Empty means all repositories.
    authors: tuple[tuple[str, int], ...]  # On My Reviews, each author's login and pull request count, sorted.
    hidden_authors: frozenset[str]
    view: View
    review_target: timedelta  # Working time a review should wait at most: waits past it are coloured.
    now: datetime  # What waits are measured to.
    needs_you: dict[View, int]  # How many pull requests or issues need you in each view, for the switch.
    hide_failing: bool = False  # Leaves My Reviews' pull requests with failing checks out.
    runs: tuple[Run, ...] = ()  # Agents running, or started lately, on any pull request or issue, oldest first.
    drafts: Mapping[str, ItemDrafts] = field(default_factory=dict)  # What you haven't sent yet on what the view lists, by its URL.
    left_with_drafts: tuple[ItemDrafts, ...] = ()  # Those on what isn't on the page anymore.
    merges: Mapping[str, Merge] = field(default_factory=dict)  # What merging each pull request takes along, by its URL.
    unreadable: tuple[Unreadable, ...] = ()  # Prompts, drafts and snoozes left out.
    notifications_problem: str = ""  # Why notifications can't be shown; empty when nothing is to be said.
    is_unreached: bool = False  # The last refresh couldn't reach GitHub.
    rows_stamp: str = ""  # Of the data the rows come from: what is left out is only given to a page that has the same.
    rows_of: str | None = None  # The id of a section, to render only its rows, which the page left out.


@dataclass(frozen=True)
class Section:
    """One of a view's, and its rows. Each row is an `<li>` with its address on GitHub in `data-url`, its name in `data-ref`
    and what the filter looks for in `data-search`. Rows in a `<details>` of their own, in an `<li>`, are a group: it can be
    folded, and the filter shows it whole. Those of a long section that starts folded come later, and app.js sets them up
    then."""

    id: str
    title: str
    summary: str
    needs_you: bool  # Those that don't have a gray count.
    is_open: bool  # Whether it is unfolded.
    rows: Callable[[], str]  # Renders them.
    count: int  # Of rows. A section without any only has a tile.


@dataclass(frozen=True)
class Listing:
    """What a view puts in the page."""

    noun: str  # What it lists one of, for "1 pull request needs you".
    nouns: str  # And several, for "2 pull requests need you".
    needs_you: int | None  # None when it isn't known: there is no headline then.
    sections: tuple[Section, ...]
    filter_hint: str
    filters: str = ""  # HTML after the Repositories menu.
    actions: str = ""  # HTML before Refresh, in the header.
    before: str = ""  # HTML above the headline.
    after: str = ""  # HTML under the sections.
    note: str = ""  # Said under the sections, or in their place when there are none.


def scripts() -> list[str]:
    """Those in the page itself, in order. The others, for writing, are only loaded once you reply: see app.js."""
    return [(ASSETS / name).read_text() for name in ("requests.js", "run.js", "snoozing.js", "check-logs.js", "merge.js", "ticking.js", "app.js")]


def render_list(listing: Listing, viewer: str, generated_at: datetime | None, controls: Controls) -> str:
    """The page for controls.view, or only the rows of the section controls.rows_of names. `generated_at` is when the
    oldest data it shows was fetched; None without any."""
    if controls.rows_of is not None:
        return next(section.rows() for section in listing.sections if section.id == controls.rows_of)
    headline = "" if listing.needs_you is None else f'\n    <p class="headline">{_headline(listing.needs_you, listing.noun, listing.nouns)}.</p>'
    waiting = f"({listing.needs_you}) " if listing.needs_you else ""
    note = f'\n    <p class="empty">{escape(listing.note)}</p>' if listing.note else ""
    age = "" if generated_at is None else f" · data from {time_tag(generated_at, _freshness_attrs(controls))}"
    tiles = "".join(map(_tile, listing.sections))
    sections = "".join(_section(section, controls) for section in listing.sections if section.count)
    error = ""
    if controls.is_unreached:
        since = "" if generated_at is None else f" What you see was fetched {time_tag(generated_at)}."
        error = f'<p class="error" role="alert"><strong>GitHub can’t be reached.</strong>{since}</p>'
    if controls.error:
        error += f'<p class="error" role="alert"><strong>Some data could not be refreshed: it is shown as last fetched.</strong> {escape(controls.error)}</p>'
    if controls.unreadable:
        error += f'<p class="error" role="alert"><strong>Some things are left out.</strong> {escape(" ".join(map(str, controls.unreadable)))}</p>'
    if controls.notifications_problem:
        error += f'<p class="error" role="alert"><strong>Notifications can&#x27;t be shown.</strong> {escape(controls.notifications_problem)}</p>'

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="ght-token" content="{escape(controls.token)}">
<title>{waiting}{escape(controls.view.title)} · gh-tracker</title>
<link rel="icon" href="/assets/icon.svg" type="image/svg+xml">
<style>{(ASSETS / "style.css").read_text()}</style>
</head>
<body{" data-refreshing" if controls.refreshing else ""} data-stamp="{controls.stamp}" data-running="{escape(" ".join(run.id for run in controls.runs if run.is_running))}" data-problem="{escape(controls.notifications_problem)}">
<a class="skip" href="#list">Skip to the list</a>
<div class="wrap">
  <header class="top">
    <h1 class="visually-hidden">{escape(controls.view.title)}</h1>
    {_view_switch(controls)}
    <div class="tools">
    <p class="sub">@{escape(viewer)}{age}</p>
    {listing.actions}
    <button class="button" id="refresh" type="button">
      <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M13.5 8a5.5 5.5 0 1 1-1.6-3.9M13.5 2.5v3h-3"/></svg>
      <span>Refresh</span>
    </button>
    <a class="button" href="/settings" title="Choose the repositories you follow">Settings</a>
    <button class="button help opens-keys" type="button" aria-label="Keyboard shortcuts" title="Keyboard shortcuts (?)">?</button>
    </div>
  </header>{error}
  {listing.before}
  <div class="narrow">{headline}
    <div class="filters">
    <label class="search">
      <svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="7" cy="7" r="4.5"/><path d="m10.5 10.5 3 3"/></svg>
      <input id="q" type="search" placeholder="{escape(listing.filter_hint)}" autocomplete="off" aria-label="Filter {escape(listing.nouns)}">
      <kbd>/</kbd>
    </label>
    {_repo_picker(controls.repositories, controls.selected_repos)}
    {listing.filters}
    {_window_picker(controls.follow_window, controls.view)}
    </div>
  </div>
  <nav class="tiles" aria-label="Sections">{tiles}</nav>
  <main id="list">{sections}{note}
    <div class="empty" id="empty" hidden><p>No {escape(listing.nouns)} match this filter.</p><button type="button" class="button" id="clear-filter">Clear the filter</button></div>
  </main>{listing.after}
  <footer>Fetched from GitHub every {plural(round(controls.cache_ttl_seconds / 60), "minute")} while this page is open. <button class="link opens-keys" type="button">Keyboard shortcuts</button> <button class="link" id="tips-replay" type="button">Show tips again</button></footer>
</div>
{_keys_dialog()}
{run_menu(_targets(controls.view), controls.actions, controls.agents, controls.default_agent)}
{_snooze_menu()}
{_tips()}
<div class="toast" id="toast" role="status" hidden></div>
{"".join(f"<script>{script}</script>{chr(10)}" for script in scripts())}</body>
</html>
"""


def _headline(needs_you: int, noun: str, nouns: str) -> str:
    if not needs_you:
        return "<strong>You're all caught up.</strong> Nothing needs you right now"
    return f"<strong>{needs_you}</strong> {noun} needs you" if needs_you == 1 else f"<strong>{needs_you}</strong> {nouns} need you"


def _targets(view: View) -> tuple[Target, ...]:
    """What the rows of a view are, for their Run menu."""
    match view:
        case View.NEEDS_YOU:
            return (Target.PULL_REQUEST, Target.ISSUE)
        case View.MY_PRS | View.MY_REVIEWS:
            return (Target.PULL_REQUEST,)
        case View.ISSUES:
            return (Target.ISSUE,)


def _freshness_attrs(controls: Controls) -> str:
    """For app.js, which keeps the data's age current and colours it once it's older than it should be."""
    failed = " data-failed" if controls.error or controls.is_unreached else ""
    return f'data-generated data-ttl="{controls.cache_ttl_seconds}"{failed}'


def _view_switch(controls: Controls) -> str:
    """Links to each view, keeping the filters and the window picked; the count is what needs you there."""
    links = []
    for view in View:
        params = _filters(controls, view)
        href = "?" + urlencode(params) if params else "/"
        current = ' aria-current="page"' if view is controls.view else ""
        count = controls.needs_you.get(view, 0)
        badge = f'<span class="count" title="{count} need you">{count}</span>' if count else ""
        links.append(f'<a class="view" href="{escape(href)}"{current}>{escape(view.title)}{badge}</a>')
    return f'<nav class="views" aria-label="View">{"".join(links)}</nav>'


def section_address(controls: Controls, view: View, section: str) -> str:
    """To a section of `view`, keeping the filters and the window picked."""
    return "/?" + urlencode([*_filters(controls, view), ("section", section)])


def _filters(controls: Controls, view: View) -> list[tuple[str, str]]:
    """The address's parameters for `view` with the filters and the window picked."""
    params = [] if view is View.default() else [("view", view.value)]
    params += [("repo", repo) for repo in sorted(controls.selected_repos)]
    params += [("hide-author", author) for author in sorted(controls.hidden_authors)]
    if controls.hide_failing:
        params.append(("failing", "hide"))
    if controls.follow_window is not FollowWindow.default():
        params.append(("days", str(controls.follow_window.value)))
    return params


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


def _window_picker(selected: FollowWindow, view: View) -> str:
    options = "".join(
        f'<option value="{w.value}"{" selected" if w is selected else ""}>last {w.value} days</option>' for w in FollowWindow
    )
    match view:
        case View.NEEDS_YOU:
            title = "Period of the review statistics, and how far back pull requests you only commented on or were mentioned in, and issues outside the repositories you follow, are listed, by their last update"
        case View.MY_PRS | View.MY_REVIEWS:
            title = "Period of the review statistics, and how far back My Reviews lists pull requests you only commented on or were mentioned in, and those nobody is reviewing"
        case View.ISSUES:
            title = "How far back the issues outside the repositories you follow are listed, by their last update"
        case _:
            assert_never(view)
    return f'<label class="window" title="{title}"><span>Period</span><select id="days">{options}</select></label>'


def _tile(section: Section) -> str:
    classes = "tile" + ("" if section.needs_you else " quiet")
    disabled = " disabled" if section.count == 0 else ""
    return (
        f'<button class="{classes}" data-lane="{section.id}" aria-pressed="false"{disabled}>'
        f'<span class="count">{section.count}</span><span class="name">{escape(section.title)}</span></button>'
    )


def run_menu(targets: tuple[Target, ...], actions: tuple[Action, ...], agents: tuple[str, ...], default_agent: str) -> str:
    """The menu that every Run button of a page opens (see run.js), with the actions for what the page shows. With several
    `targets`, it only offers those for what the button is on."""
    options = "".join(
        f'<option value="{escape(name)}"{" selected" if name == default_agent else ""}>{escape(name)}</option>'
        for name in agents
    )
    items = "".join(
        f'<button type="button" data-for="{a.target.value}" data-action="{escape(a.id)}">{escape(a.label)}{f"<small>{escape(a.description)}</small>" if a.description else ""}</button>'
        for a in actions if a.target in targets
    )
    return f"""<div class="menu" id="run-menu" popover aria-label="Run an action">
  <p class="menu-pr" id="run-menu-pr"></p>
  <label class="menu-agent">Agent <select id="agent">{options}</select></label>
  {items}
  <div class="menu-new"><button type="button" id="new-action">New action…</button></div>
</div>"""


def _snooze_menu() -> str:
    """The menu that every Snooze button opens (see snoozing.js), and the day to pick, which takes its place. What each
    choice means is decided in snooze.py, once it is sent."""
    last = {Until.LATER_TODAY: f' data-last="{LAST_LATER_TODAY:%H:%M}"'}  # The time of day it isn't offered after.
    first = {Until.SOMETHING_NEW: " autofocus"}
    items = "".join(
        f'<button type="button" role="menuitem" data-until="{until.value}"{last.get(until, "")}{first.get(until, "")}>{escape(until.title)} <small>{escape(until.meaning)}</small></button>'
        for until in Until
    )
    return f"""<div class="menu" id="snooze-menu" popover role="dialog" aria-label="Snooze">
  <p class="menu-pr"></p>
  <div role="menu" aria-label="Snooze" aria-describedby="snooze-note">{items}</div>
  <form data-start="{WORKDAY_START:%H:%M}" aria-describedby="snooze-note" hidden>
    <label>Until {WORKDAY_START.hour}:{WORKDAY_START:%M} on <input type="date" required></label>
    <button>Snooze</button>
  </form>
  <p class="menu-note" id="snooze-note">Something new for you always brings it back sooner.</p>
</div>"""


def snoozed_until(until: datetime | None) -> str:
    """When a snoozed one comes back, for its row. snoozing.js writes the day and the time."""
    when = "when something is new" if until is None else f'<time class="back" datetime="{until.isoformat()}">{until.astimezone():%Y-%m-%d %H:%M}</time>'
    return f'<span class="comes-back">Back {when}</span>'


def pick_menu(id: str, name: str, noun: str, *, applies: bool) -> str:
    """The picker that pickers.js fills, opened by the buttons that name its `id`. With `applies`, your ticks are sent with
    a button; otherwise each counts at once."""
    button = '\n  <button type="button" class="pick-apply" disabled>Apply</button>' if applies else ""
    return f"""<div class="menu pick-menu choose-menu" id="{id}" popover role="dialog" aria-label="{name}">
  <input type="text" aria-label="Filter {noun}" placeholder="Filter {noun}" autocomplete="off" spellcheck="false" maxlength="100" autofocus>
  <p class="none" role="status"></p>
  <div class="pick-list"></div>{button}
</div>"""


def people_tags(people: Sequence[Person], others: Sequence[str] = ()) -> str:
    """Each as @login. pickers.js ticks those with a `data-login`; `others` are teams and bots, which it doesn't offer."""
    tags = [f'<span class="author" data-login="{escape(person.login)}" data-name="{escape(person.name)}">@{escape(person.login)}</span>' for person in people]
    tags += [f'<span class="author">@{escape(other)}</span>' for other in others]
    return "".join(tags)


def run_button(target: Target, number: int) -> str:
    return (
        f'<button class="action run" type="button" data-for="{target.value}" title="Run an action on #{number}">'
        '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M5 3.5v9l7-4.5z"/></svg>Run</button>'
    )


def run_badges(url: str, runs: tuple[Run, ...]) -> str:
    """Every agent still running on the pull request or issue at `url`, or failing that the last one that ended."""
    its_runs = [run for run in runs if run.url == url]
    shown = [run for run in its_runs if run.is_running] or its_runs[-1:]
    return "".join(
        f'<span class="badge agent-run tone-{(Tone.INFO if run.is_running else Tone.NEUTRAL).value}" title="{escape(run.agent)}, in a terminal window">'
        f'{escape(run.action)} {"running" if run.is_running else "ended"} · started {time_tag(run.started_at)}</span>'
        for run in shown
    )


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


# The keys of the list, which app.js acts on, and what each does.
_KEYS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("j", "k"), "Next or previous row"),
    (("Enter",), "Open it"),
    (("s",), "Snooze it until something new or a time, or unsnooze it"),
    (("m",), "Merge…, when the row has it"),
    (tuple(str(key) for key, _ in enumerate(View, 1)), ", ".join(view.title for view in View)),
    (("/",), "Filter"),
    (("Esc",), "Clear the filter"),
    (("?",), "Show these shortcuts"),
)


def _keys_dialog() -> str:
    listed = "".join(f'<dt>{" ".join(f"<kbd>{escape(key)}</kbd>" for key in keys)}</dt><dd>{escape(does)}</dd>' for keys, does in _KEYS)
    return f"""<dialog class="box shortcuts" id="shortcuts" aria-labelledby="shortcuts-title">
  <h2 id="shortcuts-title">Keyboard shortcuts</h2>
  <dl>{listed}</dl>
  <form method="dialog" class="buttons"><button class="button">Close</button></form>
</dialog>"""


def _section(section: Section, controls: Controls) -> str:
    is_open = " open" if section.is_open else ""
    if section.is_open or section.count <= _MOST_ROWS_FOLDED:
        address, content = "", f"<ul>{section.rows()}</ul>"
    else:  # app.js asks for them at that address, which has what the page was made with.
        params = [*_filters(controls, controls.view), ("section", section.id), ("stamp", controls.rows_stamp), ("at", str(int(controls.now.timestamp())))]
        address = f' data-rows="{escape("/rows?" + urlencode(params))}"'
        content = '<ul></ul>\n      <div class="left-out"><p role="status">Loading…</p><button type="button" class="action" hidden></button></div>'
    return f"""
    <details class="lane" data-lane="{section.id}" id="lane-{section.id}"{is_open}{address}>
      <summary>
        <span class="dot" aria-hidden="true"></span>
        <h2>{escape(section.title)}</h2>
        <span class="pill">{section.count}</span>
        <span class="hint">{escape(section.summary)}</span>
        <svg class="chev" viewBox="0 0 16 16" aria-hidden="true"><path d="m4 6 4 4 4-4"/></svg>
      </summary>
      {content}
    </details>"""


def plural(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def saved_copy_note(read_at: datetime, why: str) -> str:
    """That what is shown is a saved copy, from when, and why."""
    return f'<p class="error" role="status"><strong>Saved copy,</strong> read {time_tag(read_at)}. {escape(why)}</p>'


def time_tag(value: datetime, extra_attr: str = "") -> str:
    iso = value.isoformat()
    attr = f" {extra_attr}" if extra_attr else ""
    return f'<time class="rel" datetime="{iso}"{attr}>{value:%Y-%m-%d %H:%M}</time>'


def label_tags(labels: tuple[Label, ...]) -> str:
    return "".join(f'<span class="label" style="--c:#{escape(label.color)}">{escape(label.name)}</span>' for label in labels)


def unsent_link(drafts: ItemDrafts) -> str:
    """To where you wrote what you haven't sent: one for comments, or a review's summary, and one for edits."""
    is_issue = drafts.kind is DraftKind.ISSUE
    sent = f"Only you see what you wrote until you send {'it' if is_issue else 'your review'}"
    links = []
    if drafts.unsent_comments or not drafts.unsent_edits:
        links.append((plural(drafts.unsent_comments, "unsent comment") if drafts.unsent_comments else "Unsent summary", sent))
    if drafts.unsent_edits:
        links.append((plural(drafts.unsent_edits, "unsent edit"), "Only you see your edit until you save it"))
    return "".join(f'<a class="stat" href="{escape(_drafts_address(drafts))}" title="{tip}">{ICON_COMMENT}{text}</a>' for text, tip in links)


@dataclass(frozen=True)
class _Left:
    """How the drafts of one kind are named, once what they are on left the page."""

    noun: str
    untitled: str
    why: str


_LEFT: dict[DraftKind, _Left] = {
    DraftKind.PULL: _Left("pull requests", "Pull request", "They were merged or closed, or you don’t take part in them anymore."),
    DraftKind.ISSUE: _Left("issues", "Issue", "They were closed, or nothing involves you in them within the Period anymore."),
}


def left_with_drafts(left: Sequence[ItemDrafts]) -> str:
    """Names what left the page with something of yours unsent, all of one kind."""
    if not left:
        return ""
    words = _LEFT[left[0].kind]
    items = "".join(
        f'<li><a class="title" href="{escape(_drafts_address(drafts))}">{escape(drafts.title or words.untitled)}</a> <span class="ref">{escape(drafts.repo)}#{drafts.number}</span> {unsent_link(drafts)}</li>'
        for drafts in sorted(left, key=lambda drafts: (drafts.repo, drafts.number))
    )
    return f"""
  <section class="left-with-drafts"><h2>Unsent, on {words.noun} that left this page</h2>
    <p>{words.why} What you wrote is kept until you send or delete it.</p><ul>{items}</ul></section>"""


def _drafts_address(drafts: ItemDrafts) -> str:
    return (issue_path if drafts.kind is DraftKind.ISSUE else review_path)(drafts.repo, drafts.number)


OPEN_ISSUE_SHAPE = '<circle cx="8" cy="8" r="6.3"/><circle class="mark" cx="8" cy="8" r="1.8"/>'  # On the list, and before a link to one.
CHEVRON = '<svg class="chev" viewBox="0 0 16 16" aria-hidden="true"><path d="m6 4 4 4-4 4"/></svg>'
ICON_COMMENT = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M2.5 3.5h11v7h-6l-3 2.5v-2.5h-2z"/></svg>'
_MAX_COMMENT_CHARS = 600


def comments_toggle(panel_id: str, text: str) -> str:
    """Opens the row's panel of comments that wait for you (see app.js)."""
    return (
        f'<button type="button" class="toggle comments-toggle" aria-expanded="false" aria-controls="{panel_id}-comments">'
        f"{CHEVRON}{ICON_COMMENT}{text}</button>"
    )


def comments_panel(panel_id: str, heading: str, comments: str) -> str:
    """Hidden until its toggle opens it. `comments` are comment_item's."""
    return (
        f'<div class="panel" id="{panel_id}-comments" hidden><h3>{heading}</h3>'
        f'<ul class="comments">{comments}</ul></div>'
    )


def comment_item(comment: PendingComment, url: str, tip: str, where: str) -> str:
    """One that waits for you, linking to `url`, where replying.js sends your reply. `where` is HTML: the place it was written in."""
    body = comment.body.strip() or "(no text)"
    if len(body) > _MAX_COMMENT_CHARS:
        body = body[:_MAX_COMMENT_CHARS].rstrip() + "…"
    thread = f' data-thread="{escape(comment.thread.id)}" data-first="{comment.thread.first_comment}"' if comment.thread else ""
    reply = f'<button type="button" class="action reply"{thread} aria-label="Reply to @{escape(comment.author)}">Reply</button>' if comment.can_answer else ""
    return (
        f'<li><a class="comment" href="{escape(url)}" title="{tip}">'
        f'<span class="comment-head"><strong>@{escape(comment.author)}</strong>{where}'
        f'<span class="sep">·</span>{time_tag(comment.created_at)}</span>'
        f'<span class="comment-body">{escape(body)}</span></a>{reply}</li>'
    )


def number_links(name: str, shown: str, here: str, tip: str, github: str) -> str:
    """Its number, which opens its page here, and the way to GitHub."""
    return (
        f'<span class="number"><a class="ref" href="{escape(here)}" title="{tip}">{escape(shown)}</a>'
        f'<a class="out" href="{escape(github)}" target="_blank" rel="noopener" title="Open {escape(name)} on GitHub" aria-label="Open {escape(name)} on GitHub">↗</a></span>'
    )


def badge_tag(badge: Badge) -> str:
    """A link to GitHub opens in a tab of its own, one to a page of gh-tracker's doesn't."""
    attrs = f'class="badge tone-{badge.tone.value}" title="{escape(badge.tip or badge.label)}"'
    if badge.url:
        tab = "" if badge.url.startswith("/") else ' target="_blank" rel="noopener"'
        return f'<a {attrs} href="{escape(badge.url)}"{tab}>{escape(badge.label)}</a>'
    return f"<span {attrs}>{escape(badge.label)}</span>"
