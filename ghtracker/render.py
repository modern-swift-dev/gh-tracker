"""Renders triaged pull requests into one self-contained HTML page."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from html import escape
from pathlib import Path

from .config import Action
from .triage import Badge, Lane, MergeStatus, PendingComment, TriagedPR

_ASSETS = Path(__file__).parent / "assets"


@dataclass(frozen=True)
class Controls:
    """What the page needs to talk back to the server."""

    token: str
    actions: tuple[Action, ...]
    agents: tuple[str, ...]
    default_agent: str
    error: str | None  # Why the last refresh failed, if it did.


def render_page(items: list[TriagedPR], viewer: str, generated_at: datetime, controls: Controls) -> str:
    by_lane: dict[Lane, list[TriagedPR]] = {lane: [] for lane in Lane}
    for item in items:
        by_lane[item.lane].append(item)
    needs_you = sum(len(v) for lane, v in by_lane.items() if lane.needs_you)

    headline = (
        f"<strong>{needs_you}</strong> pull request{'s' if needs_you != 1 else ''} need{'s' if needs_you == 1 else ''} you"
        if needs_you
        else "<strong>You're all caught up.</strong> Nothing needs you right now"
    )
    tiles = "".join(_tile(lane, len(by_lane[lane])) for lane in Lane)
    has_actions = bool(controls.actions)
    lanes = "".join(_lane(lane, by_lane[lane], has_actions) for lane in Lane if by_lane[lane])
    error = (
        f'<p class="error" role="alert"><strong>Refresh failed, showing cached data.</strong> {escape(controls.error)}</p>'
        if controls.error
        else ""
    )

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="ght-token" content="{escape(controls.token)}">
<title>PR tracker</title>
<style>{(_ASSETS / "style.css").read_text()}</style>
</head>
<body>
<div class="wrap">
  <header class="top">
    <div>
      <h1>Pull requests</h1>
      <p class="sub">@{escape(viewer)} · refreshed {_time(generated_at, "data-generated")}</p>
    </div>
    <div class="tools">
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
  <p class="headline">{headline}.</p>
  <nav class="tiles" aria-label="Lanes">{tiles}</nav>
  <main>{lanes}
    <p class="empty" id="empty" hidden>No pull requests match this filter.</p>
  </main>
  <footer>Data from GitHub via <code>gh</code>, cached for a few minutes. Click a tile to focus on one lane; press <kbd>/</kbd> to filter, <kbd>Esc</kbd> to clear. Actions are the prompt files in <code>prompts/</code>.</footer>
</div>
{_run_menu(controls) if has_actions else ""}
<div class="toast" id="toast" role="status" hidden></div>
<script>{(_ASSETS / "app.js").read_text()}</script>
</body>
</html>
"""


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
        f'<button type="button" data-action="{escape(a.id)}">{escape(a.label)}</button>' for a in controls.actions
    )
    return f"""<div class="menu" id="run-menu" popover aria-label="Run an action">
  <p class="menu-pr" id="run-menu-pr"></p>
  <label class="menu-agent">Agent <select id="agent">{agents}</select></label>
  {actions}
</div>"""


def _lane(lane: Lane, items: list[TriagedPR], has_actions: bool) -> str:
    rows = "".join(_row(item, has_actions) for item in items)
    is_open = " open" if lane.needs_you else ""
    return f"""
    <details class="lane" data-lane="{lane.value}" id="lane-{lane.value}"{is_open}>
      <summary>
        <span class="dot" aria-hidden="true"></span>
        <h2>{escape(lane.title)}</h2>
        <span class="pill">{len(items)}</span>
        <span class="hint">{escape(lane.summary)}</span>
        <svg class="chev" viewBox="0 0 16 16" aria-hidden="true"><path d="m4 6 4 4 4-4"/></svg>
      </summary>
      <ul>{rows}</ul>
    </details>"""


def _row(item: TriagedPR, has_actions: bool) -> str:
    """Line 1: merge status, id, title. Line 2: author, last update. Line 3: comments, commits, labels, extras."""
    pr = item.pr
    author = pr.author.login if pr.author else "ghost"
    search_text = " ".join([pr.title, pr.repo, f"#{pr.number}", author, pr.head_ref, *(lbl.name for lbl in pr.labels)])
    panel_id = "pr-" + re.sub(r"[^A-Za-z0-9]+", "-", f"{pr.repo}-{pr.number}")
    labels = "".join(
        f'<span class="label" style="--c:#{escape(lbl.color)}">{escape(lbl.name)}</span>' for lbl in pr.labels
    )
    line3 = "".join(
        [
            _comments_stat(item, panel_id),
            _commits_stat(item),
            labels,
            _checks_toggle(item, panel_id),
            *(_badge(b) for b in item.badges),
        ]
    )
    run = (
        f'<button class="run" type="button" title="Run an action on #{pr.number}">'
        '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M5 3.5v9l7-4.5z"/></svg>Run</button>'
        if has_actions
        else ""
    )
    return f"""
        <li class="pr" data-search="{escape(search_text.lower())}" data-url="{escape(pr.url)}" data-ref="{escape(f"{pr.repo}#{pr.number}")}">
          {_status_icon(item)}
          <div class="main">
            <div class="line1"><span class="ref">{escape(pr.repo)}#{pr.number}</span><a class="title" href="{escape(pr.url)}" target="_blank" rel="noopener">{escape(pr.title)}</a></div>
            <div class="line2"><span class="author">@{escape(author)}</span><span class="sep">·</span><span>updated {_time(pr.updated_at)}</span></div>
            <div class="line3">{line3}</div>
          </div>
          {run}{_panels(item, panel_id)}
        </li>"""


_CHEVRON = '<svg class="chev" viewBox="0 0 16 16" aria-hidden="true"><path d="m6 4 4 4-4 4"/></svg>'
_ICON_COMMENT = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M2.5 3.5h11v7h-6l-3 2.5v-2.5h-2z"/></svg>'
_ICON_COMMIT = '<svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="2.5"/><path d="M1.5 8h4m5 0h4"/></svg>'
_ICON_CROSS = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="m5 5 6 6m0-6-6 6"/></svg>'


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def _comments_stat(item: TriagedPR, panel_id: str) -> str:
    count = len(item.pending_comments)
    text = _plural(count, "unanswered comment")
    if not count:
        return f'<span class="stat zero">{_ICON_COMMENT}{text}</span>'
    return (
        f'<button type="button" class="toggle comments-toggle" aria-expanded="false" aria-controls="{panel_id}-comments">'
        f"{_CHEVRON}{_ICON_COMMENT}{text}</button>"
    )


def _commits_stat(item: TriagedPR) -> str:
    unseen = item.unseen_commits
    text = _plural(unseen.count, "unseen commit")
    if not unseen.count:
        return f'<span class="stat zero" title="{escape(unseen.hint)}">{_ICON_COMMIT}{text}</span>'
    return (
        f'<a class="stat unseen" href="{escape(unseen.url)}" target="_blank" rel="noopener" title="{escape(unseen.hint)}">'
        f"{_ICON_COMMIT}{text}</a>"
    )


def _checks_toggle(item: TriagedPR, panel_id: str) -> str:
    if not item.checks_failing:
        return ""
    count = len(item.failed_checks)
    text = _plural(count, "failing check") if count else "Checks failing"
    return (
        f'<button type="button" class="toggle checks-toggle" aria-expanded="false" aria-controls="{panel_id}-checks">'
        f"{_CHEVRON}{_ICON_CROSS}{text}</button>"
    )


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


def _status_icon(item: TriagedPR) -> str:
    text = f"{_STATUS_TEXT[item.merge_status]}: {'; '.join(item.merge_reasons)}"
    return (
        f'<span class="status status-{item.merge_status.value}" role="img" aria-label="{escape(text)}" title="{escape(text)}">'
        f'<svg viewBox="0 0 16 16" aria-hidden="true">{_STATUS_GLYPH[item.merge_status]}</svg></span>'
    )


_MAX_COMMENT_CHARS = 600


def _panels(item: TriagedPR, panel_id: str) -> str:
    """Hidden panels, opened by the toggles on line 3: each failing check and each unanswered comment."""
    panels: list[str] = []
    if item.checks_failing:
        links = "".join(
            f'<li><a class="check" href="{escape(c.url or item.checks_url)}" target="_blank" rel="noopener">'
            f"{_ICON_CROSS}<span>{escape(c.name)}</span></a></li>"
            for c in item.failed_checks
        )
        panels.append(
            f'<div class="panel" id="{panel_id}-checks" hidden><h3>Failing checks '
            f'<a href="{escape(item.checks_url)}" target="_blank" rel="noopener">All checks ↗</a></h3>'
            f'<ul class="checks">{links}</ul></div>'
        )
    if item.pending_comments:
        comments = "".join(_comment(c) for c in item.pending_comments)
        panels.append(
            f'<div class="panel" id="{panel_id}-comments" hidden><h3>Unanswered comments</h3>'
            f'<ul class="comments">{comments}</ul></div>'
        )
    return "".join(panels)


def _comment(comment: PendingComment) -> str:
    body = comment.body.strip() or "(no text)"
    if len(body) > _MAX_COMMENT_CHARS:
        body = body[:_MAX_COMMENT_CHARS].rstrip() + "…"
    where = (
        f' on <code>{escape(comment.location)}</code>' if comment.location else " in the conversation"
    )
    return (
        f'<li><a class="comment" href="{escape(comment.url)}" target="_blank" rel="noopener" title="Open this comment on GitHub">'
        f'<span class="comment-head"><strong>@{escape(comment.author)}</strong>{where}'
        f'<span class="sep">·</span>{_time(comment.created_at)}<span class="go">↗</span></span>'
        f'<span class="comment-body">{escape(body)}</span></a></li>'
    )


def _badge(badge: Badge) -> str:
    attrs = f'class="badge tone-{badge.tone.value}" title="{escape(badge.label)}"'
    if badge.url:
        return f'<a {attrs} href="{escape(badge.url)}" target="_blank" rel="noopener">{escape(badge.label)}</a>'
    return f"<span {attrs}>{escape(badge.label)}</span>"


def _time(value: datetime, extra_attr: str = "") -> str:
    iso = value.isoformat()
    attr = f" {extra_attr}" if extra_attr else ""
    return f'<time class="rel" datetime="{iso}"{attr}>{value:%Y-%m-%d %H:%M}</time>'
