"""Renders a pull request's review: the page, and the parts it asks for once shown.

Everything in a pull request is untrusted: it is escaped, except the HTML GitHub made safe (see _github_html)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from html import escape
from urllib.parse import quote

from .git import ChangeKind, FileChange, Hunk, Line, LineKind, shown_path
from .github import DetailedPR
from .model import CheckOutcome, PullRequestState
from .render import plural, review_path, size_chip, status_icon, status_text, time_tag
from .review import Gap, Layout, Shown
from .triage import TriagedPR


def render_review_page(repo: str, number: int, item: TriagedPR | None, cached: DetailedPR | None, token: str) -> str:
    """The page at once, before its code is read: review.js asks for it, and for its description again. `item` is None
    when nothing is known of the pull request yet, `cached` when its description wasn't read yet."""
    details = render_details(cached) if cached else '<p class="loading" role="status">Reading the description…</p>'
    title = f"{item.pr.title} · {repo}#{number}" if item else f"{repo}#{number}"
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="ght-token" content="{escape(token)}">
<title>{escape(title)}</title>
<link rel="stylesheet" href="/assets/style.css">
<link rel="stylesheet" href="/assets/review.css">
</head>
<body class="review" data-review="{escape(review_path(repo, number))}">
<header id="header">{render_header(repo, number, item, cached.details.state if cached else None)}</header>
<div id="news" class="news" role="status" hidden><span></span><button type="button" class="button">Show them</button></div>
<div class="columns-3">
  <div id="diff" class="diff"><p class="loading" role="status">Fetching the code…<span id="elapsed"></span></p></div>
  <aside id="details" class="details" aria-label="Description">{details}</aside>
</div>
<dialog id="keys" class="keys" aria-label="Keyboard shortcuts"></dialog>
<script src="/assets/review.js"></script>
</body>
</html>
"""


_STATE_TEXT: dict[PullRequestState, str] = {
    PullRequestState.OPEN: "Open",
    PullRequestState.MERGED: "Merged",
    PullRequestState.CLOSED: "Closed",
    PullRequestState.UNRECOGNIZED: "Unknown state",
}


def render_header(repo: str, number: int, item: TriagedPR | None, state: PullRequestState | None = None) -> str:
    """`state` is the pull request's, when read since the list was."""
    url = f"https://github.com/{repo}/pull/{number}"
    back = '<a class="back" href="/" title="Back to the list">← Pull requests</a>'
    github = f'<a class="on-github" href="{escape(url)}" target="_blank" rel="noopener">On GitHub ↗</a>'
    if item is None:
        return f"{back}<h1>{escape(repo)}#{number}</h1>{github}"
    pr = item.pr
    state = state or pr.state
    label = "Draft" if state is PullRequestState.OPEN and pr.is_draft else _STATE_TEXT[state]
    icon = status_icon(item) if state is PullRequestState.OPEN else ""  # Merging is over for the others.
    return f"""{back}
  <div class="heading">
    <h1>{icon}<span>{escape(pr.title)}</span></h1>
    <p class="line2"><span class="state state-{state.value.lower()}">{escape(label)}</span><span class="ref">{escape(repo)}#{number}</span>{size_chip(item)}<span class="author">@{escape(pr.author_login)}</span><span><code>{escape(pr.head_ref)}</code> → <code>{escape(pr.base_ref)}</code></span><span>updated {time_tag(pr.updated_at)}</span></p>
  </div>
  {github}<button class="button" type="button" id="show-keys" title="Keyboard shortcuts">?</button>"""


def render_details(detailed: DetailedPR) -> str:
    """The merge status, the checks and the description."""
    item, state = detailed.item, detailed.details.state
    merge = f'<p class="merge">{status_icon(item)}<span>{escape(status_text(item))}</span></p>' if state is PullRequestState.OPEN else ""
    body = _github_html(detailed.details.body_html) if detailed.details.body_html.strip() else '<p class="none">No description.</p>'
    return f"""{merge}{_checks(item)}
<section><h2>Description</h2>{body}</section>"""


def _github_html(html: str) -> str:
    """What GitHub rendered from Markdown, the one thing that isn't escaped: GitHub took scripts out of it, and the
    page's content security policy wouldn't run them. review.js ignores what is in there but links."""
    return f'<div class="markdown">{html}</div>'


def _checks(item: TriagedPR) -> str:
    checks = item.pr.checks
    if not checks:
        return ""
    counts = [
        f"{count} {word}"
        for outcome, word in ((CheckOutcome.FAILED, "failing"), (CheckOutcome.PENDING, "running"), (CheckOutcome.PASSED, "passed"), (CheckOutcome.SKIPPED, "skipped"))
        if (count := sum(check.outcome is outcome for check in checks))
    ]
    if item.unlisted_checks:
        counts.append(f"{item.unlisted_checks} not read")
    failed = "".join(
        f'<li><a href="{escape(check.url or item.checks_url)}" target="_blank" rel="noopener">{escape(check.name)}</a></li>' for check in item.failed_checks
    )
    return f"""<section><h2>Checks <a href="{escape(item.checks_url)}" target="_blank" rel="noopener">All ↗</a></h2>
<p>{escape(", ".join(counts))}</p>{f'<ul class="failed-checks">{failed}</ul>' if failed else ""}</section>"""


def render_problem(message: str, url: str) -> str:
    """In place of the diff, when it can't be shown."""
    return f"""<div class="problem" role="alert"><p><strong>The code can't be shown.</strong></p><p class="reason">{escape(message)}</p>
<p><a href="{escape(url)}" target="_blank" rel="noopener">Review it on GitHub ↗</a></p></div>"""


def render_diff(shown: Shown, files: Sequence[FileChange], layout: Layout, bodies: Mapping[str, str], problem: str | None) -> str:
    """The list of files, then a place for each one's diff: review.js asks for those not in `bodies`. `problem` is why
    these may not be the latest commits."""
    warning = f'<p class="problem reason" role="alert"><strong>Its latest commits could not be fetched: this is as last fetched.</strong> {escape(problem)}</p>' if problem else ""
    if not files:
        return f'{warning}<p class="loading" data-new="{shown.new}">It changes no file.</p>'
    links = "".join(f'<li><a href="#{file_key(file.path)}" title="{escape(shown_path(file.path))}">{_file_name(file)}</a>{_line_counts(file)}</li>' for file in files)
    articles = "".join(_file(file, bodies.get(file.path)) for file in files)
    return f"""{warning}<nav class="files" aria-label="Files"><h2>{plural(len(files), "file")}</h2>
<input id="file-filter" type="search" placeholder="Filter files" aria-label="Filter files by name" autocomplete="off"><ul>{links}</ul></nav>
<main class="diffs" data-layout="{layout.value}" data-base="{shown.base}" data-old="{shown.old}" data-new="{shown.new}">{articles}</main>"""


def file_key(path: str) -> str:
    """How the page and its requests name a file: percent-encoded, as a name can be any bytes."""
    return quote(path, safe="", errors="surrogateescape")


def _file_name(file: FileChange) -> str:
    folder, _, name = shown_path(file.path).rpartition("/")
    return f'<span class="folder">{escape(folder)}/</span>{escape(name)}' if folder else escape(name)


def _line_counts(file: FileChange) -> str:
    if file.is_binary:
        return '<span class="counts">binary</span>'
    return f'<span class="counts"><span class="plus">+{file.added}</span> <span class="minus">−{file.deleted}</span></span>'


_KIND_TEXT: dict[ChangeKind, str] = {
    ChangeKind.ADDED: "Added",
    ChangeKind.DELETED: "Deleted",
    ChangeKind.MODIFIED: "",
    ChangeKind.RENAMED: "Renamed",
    ChangeKind.TYPE_CHANGED: "Type changed",
}


def _file(file: FileChange, body: str | None) -> str:
    kind = _KIND_TEXT[file.kind]
    tag = f'<span class="kind kind-{file.kind.name.lower()}">{kind}</span>' if kind else ""
    renamed = f'<span class="old-name">{escape(shown_path(file.old_path))} → </span>' if file.kind is ChangeKind.RENAMED else ""
    waiting = f' data-waiting="{file.lines}"' if body is None else ""
    return f"""<article class="file" data-file="{file_key(file.path)}" data-lines="{file.lines}">
<header><h3>{renamed}<span class="name">{escape(shown_path(file.path))}</span></h3>{tag}{_mode(file)}{_line_counts(file)}</header>
<div class="body"{waiting}>{body or ""}</div></article>"""


def _mode(file: FileChange) -> str:
    if file.kind in (ChangeKind.ADDED, ChangeKind.DELETED) or file.old_mode == file.new_mode:
        return '<span class="kind">Symbolic link</span>' if file.is_symlink else ""
    return f'<span class="kind">Mode {file.old_mode} → {file.new_mode}</span>'


def render_file(file: FileChange, parts: Sequence[Hunk | Gap]) -> str:
    """One file's diff."""
    if file.is_submodule:
        old, new = (f"<code>{oid[:12]}</code>" if oid else "none" for oid in (file.old_oid, file.new_oid))
        return f'<p class="note">Submodule: {old} → {new}</p>'
    if file.is_binary:
        return '<p class="note">Binary file.</p>'
    if not parts:
        return f'<p class="note">{"Renamed without changes." if file.kind is ChangeKind.RENAMED else "No line changed."}</p>'
    return f'<div class="code">{_chunks([row for part in parts for row in ([_gap(part)] if isinstance(part, Gap) else _lines(part.lines))])}</div>'


_CHUNK = 100


def _chunks(rows: Sequence[str]) -> str:
    """Rows in groups, which the browser doesn't draw while they are off screen."""
    groups = [rows[start : start + _CHUNK] for start in range(0, len(rows), _CHUNK)]
    return "".join(f'<div class="chunk" data-rows="{len(group)}">{"".join(group)}</div>' for group in groups)


def _gap(gap: Gap) -> str:
    return f'<div class="gap" data-old="{gap.old_start}" data-new="{gap.new_start}" data-count="{gap.count}">⋯ {plural(gap.count, "unchanged line")}</div>'


_LINE_CLASS: dict[LineKind, str] = {LineKind.CONTEXT: "line", LineKind.ADDED: "line added", LineKind.DELETED: "line deleted"}


def _lines(lines: Sequence[Line]) -> list[str]:
    before = LineKind.CONTEXT
    rows = []
    for line in lines:
        rows.append(_line(line, starts_change=before is LineKind.CONTEXT and line.kind is not LineKind.CONTEXT))
        before = line.kind
    return rows


def _line(line: Line, starts_change: bool = False) -> str:
    """The numbers are drawn by the stylesheet, so that copying code leaves them out."""
    numbers = f'<i data-n="{line.old or ""}"></i><i data-n="{line.new or ""}"></i>'
    end = '<span class="no-newline" title="No newline at the end of the file">⦸</span>' if line.ends_file else ""
    return f'<div class="{_LINE_CLASS[line.kind]}{" first" if starts_change else ""}">{numbers}<code>{_code(line.text)}{end}</code></div>'


def _code(text: str) -> str:
    # HTML reads a carriage return as a new line.
    shown = escape(text.removesuffix("\r"), quote=False).replace("\r", "␍")
    return shown + ('<span class="cr" title="Carriage return">␍</span>' if text.endswith("\r") else "")
