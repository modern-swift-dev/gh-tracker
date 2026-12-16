"""Renders triaged pull requests into one self-contained HTML page."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from html import escape
from pathlib import Path

from .config import Action
from .model import PullRequest
from .triage import Badge, Lane, TriagedPR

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
    pr = item.pr
    author = pr.author.login if pr.author else "ghost"
    avatar = pr.author.avatar_url if pr.author and pr.author.avatar_url else ""
    search_text = " ".join([pr.title, pr.repo, f"#{pr.number}", author, pr.head_ref, *(lbl.name for lbl in pr.labels)])
    labels = "".join(
        f'<span class="label" style="--c:#{escape(lbl.color)}">{escape(lbl.name)}</span>' for lbl in pr.labels[:3]
    )
    badges = "".join(_badge(b) for b in item.badges)
    size_name, size_title = _size(pr)
    run = (
        f'<button class="run" type="button" title="Run an action on #{pr.number}">'
        '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M5 3.5v9l7-4.5z"/></svg>Run</button>'
        if has_actions
        else ""
    )
    return f"""
        <li class="pr" data-search="{escape(search_text.lower())}" data-url="{escape(pr.url)}" data-ref="{escape(f"{pr.repo}#{pr.number}")}">
          <img class="avatar" src="{escape(avatar)}" alt="" loading="lazy" width="32" height="32">
          <div class="main">
            <div class="title-line"><a class="title" href="{escape(pr.url)}" target="_blank" rel="noopener">{escape(pr.title)}</a>{labels}</div>
            <div class="meta">
              <span class="repo">{escape(pr.repo)}</span><span class="num">#{pr.number}</span>
              <span class="sep">·</span><span class="branch" title="{escape(pr.head_ref)} → {escape(pr.base_ref)}">{escape(pr.head_ref)}</span>
              <span class="sep">·</span><span>@{escape(author)}</span>
              <span class="sep">·</span><span>updated {_time(pr.updated_at)}</span>
              <span class="sep">·</span><span class="size" title="{size_title}">{size_name}</span>
            </div>
          </div>
          <div class="badges">{badges}</div>
          {run}
        </li>"""


def _badge(badge: Badge) -> str:
    attrs = f'class="badge tone-{badge.tone.value}" title="{escape(badge.label)}"'
    if badge.url:
        return f'<a {attrs} href="{escape(badge.url)}" target="_blank" rel="noopener">{escape(badge.label)}</a>'
    return f"<span {attrs}>{escape(badge.label)}</span>"


def _time(value: datetime, extra_attr: str = "") -> str:
    iso = value.isoformat()
    attr = f" {extra_attr}" if extra_attr else ""
    return f'<time class="rel" datetime="{iso}"{attr}>{value:%Y-%m-%d %H:%M}</time>'


def _size(pr: PullRequest) -> tuple[str, str]:
    changed = pr.additions + pr.deletions
    name = next(n for limit, n in ((10, "XS"), (50, "S"), (250, "M"), (1000, "L"), (float("inf"), "XL")) if changed < limit)
    return name, f"+{pr.additions} −{pr.deletions}"
