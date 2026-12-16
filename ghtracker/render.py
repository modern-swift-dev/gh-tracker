"""Renders triaged pull requests into one self-contained HTML page."""

from __future__ import annotations

from datetime import datetime
from html import escape
from pathlib import Path

from .model import PullRequest
from .triage import Badge, Lane, TriagedPR

_ASSETS = Path(__file__).parent / "assets"


def render_page(items: list[TriagedPR], viewer: str, generated_at: datetime) -> str:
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
    lanes = "".join(_lane(lane, by_lane[lane]) for lane in Lane if by_lane[lane])

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>PR tracker</title>
<style>{(_ASSETS / "style.css").read_text()}</style>
</head>
<body>
<div class="wrap">
  <header class="top">
    <div>
      <h1>Pull requests</h1>
      <p class="sub">@{escape(viewer)} · refreshed {_time(generated_at, "data-generated")} · run <code>make</code> to refresh</p>
    </div>
    <label class="search">
      <svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="7" cy="7" r="4.5"/><path d="m10.5 10.5 3 3"/></svg>
      <input id="q" type="search" placeholder="Filter by title, repo, author, branch…" autocomplete="off" aria-label="Filter pull requests">
      <kbd>/</kbd>
    </label>
  </header>
  <p class="headline">{headline}.</p>
  <nav class="tiles" aria-label="Lanes">{tiles}</nav>
  <main>{lanes}
    <p class="empty" id="empty" hidden>No pull requests match this filter.</p>
  </main>
  <footer>Generated from GitHub with <code>gh</code>. Click a tile to focus on one lane; press <kbd>/</kbd> to filter, <kbd>Esc</kbd> to clear.</footer>
</div>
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


def _lane(lane: Lane, items: list[TriagedPR]) -> str:
    rows = "".join(_row(item) for item in items)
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


def _row(item: TriagedPR) -> str:
    pr = item.pr
    author = pr.author.login if pr.author else "ghost"
    avatar = pr.author.avatar_url if pr.author and pr.author.avatar_url else ""
    search_text = " ".join([pr.title, pr.repo, f"#{pr.number}", author, pr.head_ref, *(lbl.name for lbl in pr.labels)])
    labels = "".join(
        f'<span class="label" style="--c:#{escape(lbl.color)}">{escape(lbl.name)}</span>' for lbl in pr.labels[:3]
    )
    badges = "".join(_badge(b) for b in item.badges)
    size_name, size_title = _size(pr)
    return f"""
        <li class="pr" data-search="{escape(search_text.lower())}">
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
