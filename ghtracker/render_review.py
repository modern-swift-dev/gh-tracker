"""Renders a pull request's review: the page, and the parts it asks for once shown.

Everything in a pull request is untrusted: it is escaped, except the HTML GitHub made safe (see render_conversation)."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from html import escape
from itertools import groupby, zip_longest
from mimetypes import guess_type
from urllib.parse import quote

from .git.command import shown_path
from .git.contents import has_capitals
from .git.diffs import ChangeKind, FileChange, Hunk, Line, LineKind, Whitespace
from .github.details import DetailedPR
from .model import CheckOutcome, Place, PullRequestDetails, PullRequestState, Side, Span, Thread, ThreadComment
from .moved import Move, Moves
from .render import failed_checks, rerun_button, size_chip, status_icon, status_text
from .render_conversation import conversation, description, github_html, login
from .render_list import people_tags, pick_menu, plural, time_tag
from .render_merge import merge_button, move_button
from .review import Arrangement, Became, CommitStrip, FileDiff, Folder, Found, Gap, Layout, Ranges, ReviewedFile, Shown, SubmoduleUpdate, changed_words, is_image
from .triage import Merge, Role, TriagedPR, review_path
from .whitespace import Language, WhitespaceView


def render_review_page(repo: str, number: int, item: TriagedPR | None, cached: DetailedPR | None, token: str, is_cloning: bool, merge: Merge | None, drafts_problem: str) -> str:
    """The page at once, before its code is read: review.js asks for it, and for its description again. `item` is None
    when nothing is known of the pull request yet, `cached` when its description wasn't read yet. `drafts_problem` is why
    your drafts can't be read, if they can't."""
    details = render_details(cached) if cached else '<p class="loading" role="status">Reading the description…</p>'
    fetching = f"You have no full clone of {repo}, so gh-tracker is making its own, once…" if is_cloning else "Fetching the code…"
    unreadable = f'<p class="error" role="alert"><strong>What you wrote and haven’t sent can’t be read, and nothing you write here is saved.</strong> Repair or delete it in the database, then reload the page. {escape(drafts_problem)}</p>' if drafts_problem else ""
    title = f"{item.pr.title} · {repo}#{number}" if item else f"{repo}#{number}"
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="ght-token" content="{escape(token)}">
<title>{escape(title)}</title>
<link rel="icon" href="/assets/icon.svg" type="image/svg+xml">
<link rel="stylesheet" href="/assets/style.css">
<link rel="stylesheet" href="/assets/review.css">
<link rel="stylesheet" href="/assets/writing.css">
</head>
<body class="review" data-review="{escape(review_path(repo, number))}">
<header id="header">{render_header(repo, number, item, cached.details.state if cached else None, merge)}</header>{unreadable}
<div id="news" class="news" role="status" hidden><span></span><button type="button" class="button">Show them</button></div>
<div class="columns-3">
  <div id="diff" class="diff"><p class="loading" role="status">{escape(fetching)}<span id="elapsed"></span></p></div>
  <aside class="details" aria-label="Description and conversation"><div id="details">{details}</div>
    <form id="general"><textarea rows="3" placeholder="Comment on the pull request, in Markdown" aria-label="General comment"></textarea><p class="saved" role="status"></p><div class="refusal" role="alert" hidden></div>
    <p class="buttons"><button type="submit" class="button primary">Comment on GitHub</button></p></form></aside>
</div>
<p id="writer" class="bar" role="status" hidden></p>
<p id="said" class="bar said" role="status" hidden></p>
<div id="whitespace-menu" class="menu" popover aria-labelledby="whitespace-files">
  <p class="menu-pr">Hide whitespace changes in <span id="whitespace-files"></span></p>
  <label class="pick-option"><input type="checkbox" value="{Whitespace.SPACING.key}"> Spacing and indentation</label>
  <label class="pick-option"><input type="checkbox" value="{Whitespace.BLANK_LINES.key}"> Blank lines</label>
</div>
<dialog id="search" class="search-box" aria-label="Search the pull request">
  <input id="search-text" type="search" placeholder="Search every file it changes" aria-label="Text to search for" autocomplete="off">
  <div id="search-results"></div>
</dialog>
<dialog id="gallery" class="gallery" aria-label="All images"></dialog>
<dialog id="drafts" class="box drafts" aria-label="Unsent comments"></dialog>
<dialog id="finishing" class="box finishing" aria-label="Finish the review"><form>
  <h2>Finish your review</h2>
  <fieldset><legend>Your verdict</legend>
    <label><input type="radio" name="verdict" value="APPROVE" data-send="Approve"> Approve</label>
    <label><input type="radio" name="verdict" value="REQUEST_CHANGES" data-send="Request changes"> Request changes</label>
    <label><input type="radio" name="verdict" value="COMMENT" data-send="Send comment" checked> Only comment</label>
  </fieldset>
  <textarea name="summary" rows="6" placeholder="Summary, in Markdown" aria-label="Summary"></textarea>
  <p class="saved" role="status"></p>
  <p class="with-it" hidden></p>
  <div class="refusal" role="alert" hidden></div>
  <p class="buttons"><button type="button" class="button cancel">Not now</button><button type="submit" class="button primary"></button></p>
</form></dialog>
<dialog id="keys" class="keys" aria-label="Keyboard shortcuts"></dialog>
{pick_menu("reviewer-menu", "Reviewers", "people", applies=True)}
{pick_menu("assignee-menu", "Assignees", "people", applies=True)}
<script src="/assets/requests.js"></script>
<script src="/assets/check-logs.js"></script>
<script src="/assets/reading.js"></script>
<script src="/assets/composing.js"></script>
<script src="/assets/pickers.js"></script>
<script src="/assets/attaching.js"></script>
<script src="/assets/completing.js"></script>
<script src="/assets/writing.js"></script>
<script src="/assets/merge.js"></script>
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


def render_header(repo: str, number: int, item: TriagedPR | None, state: PullRequestState | None, merge: Merge | None) -> str:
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
    <p class="line2"><span class="state state-{state.value.lower()}">{escape(label)}</span><span class="ref">{escape(repo)}#{number}</span>{size_chip(pr)}<span class="author">@{escape(pr.author_login)}</span><span><code>{escape(pr.head_ref)}</code> → <code>{escape(pr.base_ref)}</code></span><span>updated {time_tag(pr.updated_at)}</span></p>
  </div>
  {github}{merge_button(merge, "button") + move_button(item, "button") if state is PullRequestState.OPEN else ""}<button class="button" type="button" id="show-drafts" title="Read over your unsent comments (d)" hidden></button><button class="button primary" type="button" id="finish"{' data-own' if item.role is Role.AUTHOR else ""} title="Finish the review (a)">Review…</button><button class="button" type="button" id="show-keys" title="Keyboard shortcuts">?</button>"""


def render_details(detailed: DetailedPR) -> str:
    """The merge status, the checks, who reviews and is assigned, the description and the conversation."""
    item, state = detailed.item, detailed.details.state
    merge = f'<p class="merge">{status_icon(item)}<span>{escape(status_text(item))}</span></p>' if state is PullRequestState.OPEN else ""
    older = f'<p class="none">Older ones are on GitHub: <a href="{escape(item.pr.url)}" target="_blank" rel="noopener">see them all ↗</a></p>' if detailed.details.has_older_remarks else ""
    return f"""{merge}{_checks(item)}{_reviewers(detailed)}{_assignees(detailed.details)}{_threads(detailed.details, item.pr.url)}
{description(detailed.details.body_html)}
{conversation(detailed.details.conversation, older)}"""


def _reviewers(detailed: DetailedPR) -> str:
    """Who is asked to review now. Its author, whom the picker leaves out, can't be asked."""
    asked = detailed.details.asked
    tags = people_tags(asked.people, (*asked.teams, *asked.bots))
    if asked.unseen:
        tags += f'<span class="none">{"and " if tags else ""}{asked.unseen} you can’t see</span>'
    return _people("reviewers", "Asked to review", tags, "Nobody is asked to review.", "reviewer-menu", "Edit reviewers" if detailed.details.can_request else "", f' data-author="{escape(detailed.item.pr.author_login)}"')


def _assignees(details: PullRequestDetails) -> str:
    return _people("assignees", "Assignees", people_tags(details.assignees), "Nobody is assigned.", "assignee-menu", "Edit assignees" if details.can_assign else "")


def _people(part: str, title: str, tags: str, none: str, menu: str, edit: str, attributes: str = "") -> str:
    """A section of people. `edit` names the button that opens their picker, empty when you may not change them, and `part`
    is where review.js sends the changes, and says why one wasn't made. `attributes` are HTML."""
    shown = f'<p class="tags">{tags}</p>' if tags else f'<p class="none">{none}</p>'
    button = f'<p><button type="button" class="action people-edit" popovertarget="{menu}">{edit}</button></p>' if edit else ""
    return f'\n<section class="{part}"{attributes}><h2>{title}</h2>{shown}{button}<div class="refusal" role="alert" data-of="{part}" hidden></div></section>'


def _threads(details: PullRequestDetails, url: str) -> str:
    """The threads, which review.js puts on their lines, and how many there are."""
    if not details.thread_count:
        return ""
    unresolved = sum(not thread.is_resolved for thread in details.threads)
    unread = details.thread_count - len(details.threads)
    note = f' Only the first {len(details.threads)} were read: <a href="{escape(url)}/files" target="_blank" rel="noopener">the others are on GitHub ↗</a>' if unread > 0 else ""
    count = f'{plural(details.thread_count, "thread")}, ' + (f'<button type="button" class="link" id="next-thread" title="Go to the next one">{unresolved} unresolved</button>' if unresolved else "all resolved")
    return f"""
<section><h2>Threads</h2><p>{count}.{note}</p><div id="threads" data-head="{details.head_oid}" hidden>{"".join(_thread(thread) for thread in details.threads)}</div></section>"""


_HUNK_LINES = 4  # Shown above an outdated thread, up to the line it was on.


def _thread(thread: Thread) -> str:
    """Folded when resolved. An outdated one shows the code it was about."""
    first, last = thread.comments[0], thread.comments[-1]
    end = thread.span.end if thread.span else None
    place = f' data-side="{end.side.value}" data-line="{end.line}"' if end else ""
    was = f"Was on line {thread.first_span.end.line}" if thread.first_span and end is None else _where(thread.span)
    tags = "".join(f'<span class="tag">{tag}</span>' for tag, is_so in (("Resolved", thread.is_resolved), ("Outdated", thread.is_outdated)) if is_so)
    code = _old_code(thread) if thread.is_outdated else ""
    unread = thread.comment_count - len(thread.comments)
    more = f'<p class="none">{plural(unread, "more comment")} on GitHub.</p>' if unread > 0 else ""
    reply = '<button type="button" class="link reply" title="Reply to this thread (r)">Reply</button>' if thread.can_reply else ""
    resolve = f'<button type="button" class="link resolve" data-resolved="{str(not thread.is_resolved).lower()}">{"Unresolve" if thread.is_resolved else "Resolve"} on GitHub</button>' if thread.can_resolve else ""
    form = (
        f"""<form hidden><textarea rows="3" placeholder="Reply, in Markdown" aria-label="Reply to @{escape(login(first.author))}"></textarea><p class="saved" role="status"></p><p class="buttons">"""
        '<button type="button" class="button cancel">Cancel</button><button type="submit" class="button primary">Reply on GitHub</button></p></form>'
    )
    return f"""<details class="thread" data-thread="{escape(thread.id)}" data-first="{first.id}" data-file="{file_key(thread.path)}"{place}{"" if thread.is_resolved else " open"}>
<summary><strong>@{escape(login(first.author))}</strong><span>{was}</span>{tags}<span class="by">{plural(thread.comment_count, "comment")}, latest {time_tag(last.created_at)}</span></summary>
{f'<div class="became">{code}</div>' if code else ""}<ol>{"".join(_thread_comment(comment) for comment in thread.comments)}</ol>{more}
<p class="actions">{reply}{resolve}<a href="{escape(first.url)}" target="_blank" rel="noopener">On GitHub ↗</a></p><div class="refusal" role="alert" hidden></div>{form if thread.can_reply else ""}</details>"""


def _old_code(thread: Thread) -> str:
    code = "\n".join(thread.code.splitlines()[1:][-_HUNK_LINES:])
    return f"<pre>{escape(code)}</pre>" if code else ""


_TAG = {LineKind.ADDED: "ins", LineKind.DELETED: "del", LineKind.CONTEXT: "span"}


def render_became(thread: Thread, became: Became | str) -> str:
    """What the lines of an outdated thread became, in place of its old code. Or that code, and why there is nothing else.
    Its lines aren't marked as the diff's are: review.js takes those for lines to go to."""
    if isinstance(became, str) or not became.parts:
        return f'{_old_code(thread)}<p class="none">{escape(became) if isinstance(became, str) else "These lines are still the same."}</p>'
    now = next((line.new for part in became.parts for line in part if line.kind is LineKind.ADDED), None)
    code = '<span>⋯</span>'.join("".join(f"<{_TAG[line.kind]}>{line.kind.value}{_text(line.text)}</{_TAG[line.kind]}>" for line in part) for part in became.parts)
    cut = f'<p class="none">{plural(became.left_out, "more line")} changed there.</p>' if became.left_out else ""
    return f'<p class="none">What changed there since{f", now from line {now}" if now else ""}:</p><pre>{code}</pre>{cut}'


def _where(span: Span | None) -> str:
    if span is None:
        return "On the whole file"
    lines = f"lines {span.start.line} to {span.end.line}" if span.start != span.end else f"line {span.end.line}"
    return f"On {lines}{' of the old version' if span.end.side is Side.OLD else ''}"


def _thread_comment(comment: ThreadComment) -> str:
    return f"""<li id="discussion_r{comment.id}"><p class="by"><strong>@{escape(login(comment.author))}</strong> {time_tag(comment.created_at)}</p>{github_html(comment.body_html)}</li>"""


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
    return f"""<section><h2>Checks <a href="{escape(item.checks_url)}" target="_blank" rel="noopener">All ↗</a></h2>
<p>{escape(", ".join(counts))}</p>{failed_checks(item)}{f'<p class="rerunning">{rerun}</p><div class="refusal" role="alert" hidden></div>' if (rerun := rerun_button(item)) else ""}</section>"""


def render_problem(message: str, url: str) -> str:
    """In place of the diff, when it can't be shown."""
    return f"""<div class="problem" role="alert"><p><strong>The code can't be shown.</strong></p><p class="reason">{escape(message)}</p>
<p><a href="{escape(url)}" target="_blank" rel="noopener">Review it on GitHub ↗</a></p></div>"""


@dataclass(frozen=True)
class Notice:
    """Why the diff isn't the one asked for."""

    what: str
    reason: str


def render_diff(shown: Shown, arrangement: Arrangement, files: Sequence[ReviewedFile], layout: Layout, bodies: Mapping[str, str], strip: CommitStrip, head: str, notices: Sequence[Notice]) -> str:
    """The commits, the list of files, then a place for each one's diff: review.js asks for those not in `bodies`.
    `head` is the pull request's latest commit, wherever the diff ends."""
    warnings = "".join(f'<p class="problem reason" role="alert"><strong>{escape(notice.what)}</strong> {escape(notice.reason)}</p>' for notice in notices)
    above = f'<div class="above" data-base="{shown.base}" data-head="{head}">{warnings}{_commit_strip(strip)}</div>'
    if not files:
        none = "Nothing changed since your last review." if strip.is_since_review else "They change no file." if len(strip.picked) > 1 else "It changes no file."
        return f'{above}<p class="loading">{none}</p>'
    articles = "".join(_file(file, bodies.get(file.change.path), shown.whitespace) for file in files)
    count = sum(is_image(file.change) for file in files)
    images = f'<button type="button" class="link" id="show-images" title="See them all on one screen (i)">{plural(count, "image")}</button>' if count else ""
    return f"""{above}<nav class="files" aria-label="Files"><h2><span>{plural(len(files), "file")}<span id="files-left"></span></span>{images}<button type="button" class="link" id="switch-files" title="Switch between list and tree (t)">{"List" if arrangement.tree else "Tree"}</button></h2>
<input id="file-filter" type="search" placeholder="Filter files" aria-label="Filter files by name" autocomplete="off">{_file_tree(Folder.tree(files)) if arrangement.tree else _file_list(files)}</nav>
<main class="diffs" data-layout="{layout.value}" data-query="{escape(_query(shown, arrangement))}">{articles}</main>"""


def _query(shown: Shown, arrangement: Arrangement) -> str:
    """What asks for a part of that diff."""
    query = f"base={shown.base}&old={shown.old}&new={shown.new}" + (f"&was={shown.old_base}" if shown.old_base else "") + "".join(f"&parent={parent}" for parent in shown.parents)
    query += (f"&hide={shown.whitespace.choices}" if shown.whitespace.chosen else "") + ("&whitespace=all" if shown.whitespace.is_all_shown else "")
    return query + ("&view=split" if arrangement.split else "") + ("&files=tree" if arrangement.tree else "")


def _commit_strip(strip: CommitStrip) -> str:
    """One line until it is opened."""
    if not strip.listed:
        return ""
    picked = strip.picked
    items = "".join(
        f'<li data-commit="{commit.oid}"{" class=picked" if commit in picked else ""}><button type="button"><code>{commit.oid[:7]}</code><span>{escape(commit.title)}</span>'
        f'<span class="by">{escape(commit.author)}, {time_tag(commit.authored_at)}</span></button></li>'
        for commit in strip.listed
    )
    which = message = ""
    if picked:
        first, last = (strip.listed.index(commit) + 1 for commit in (picked[0], picked[-1]))
        which = f"<strong>{f'Commit {first}' if first == last else f'Commits {first} to {last}'} of {len(strip.listed)}</strong>"
        which += f"<span>{escape(picked[0].title)}</span>" if first == last else ""
        message = f'<p class="message">{escape(picked[0].body)}</p>' if first == last and picked[0].body else ""
    if strip.is_since_review:
        which = "<strong>Changes since your last review</strong>"
    elif strip.is_reviewed:
        which += '<button type="button" class="link" id="since-review" title="Show only what changed since (u)">Since your last review</button>'
    if picked or strip.is_since_review:
        which += '<button type="button" class="link" id="whole-diff">Show the whole diff</button>'
    hidden = f'<p class="none">{plural(strip.hidden, "merge")} of the base branch {"isn’t" if strip.hidden == 1 else "aren’t"} listed.</p>' if strip.hidden else ""
    return f"""<section class="commits" aria-label="Commits"><p class="summary"><button type="button" class="link" id="show-commits" aria-expanded="false" title="List the commits (o)">{plural(len(strip.listed), "commit")}</button>{which}</p>{message}
<div id="commit-list" hidden><p class="none">Click one to see only its changes, then Shift-click another for all those between them.</p>
<p id="touching" hidden>Only those that touched <code></code>. <button type="button" class="link">List them all</button></p><ol>{items}</ol>{hidden}</div></section>"""


def _file_list(files: Sequence[ReviewedFile]) -> str:
    """By folder. A test listed beside its source keeps its own folder's name in front."""
    groups: list[tuple[str, list[str]]] = []
    for file in files:
        folder = shown_path(file.change.path).rpartition("/")[0]
        if not groups or (groups[-1][0] != folder and not file.beside_source):
            groups.append((folder, []))
        groups[-1][1].append(_file_link(file))
    return "".join(f'<section>{f"<h3>{escape(folder)}/</h3>" if folder else ""}<ul>{"".join(links)}</ul></section>' for folder, links in groups)


def _file_tree(folder: Folder) -> str:
    """Folders first, each with what is in it."""
    folders = "".join(
        f"<details open><summary>{escape(shown_path(inner.name)).replace('/', '/<wbr>')}/</summary>{_file_tree(inner)}</details>" for inner in folder.folders
    )
    return folders + (f'<ul>{"".join(_file_link(file) for file in folder.files)}</ul>' if folder.files else "")


def _file_link(file: ReviewedFile) -> str:
    path = shown_path(file.change.path)
    folder, _, name = path.rpartition("/")
    shown = f'<span class="folder">{escape(folder)}/</span>{escape(name)}' if file.beside_source else escape(name)
    return (
        f'<li{" class=beside" if file.beside_source else ""}><a href="#{file_key(file.change.path)}" title="{escape(path)}"{" class=noise" if file.noise else ""}>{shown}</a>'
        f"{_line_counts(file.change)}</li>"
    )


def file_key(path: str) -> str:
    """How the page and its requests name a file: percent-encoded, as a name can be any bytes."""
    return quote(path, safe="", errors="surrogateescape")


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


_FOLD_CHEVRON = '<svg class="chev" viewBox="0 0 16 16" aria-hidden="true"><path d="m4 6 4 4 4-4"/></svg>'  # Turned right when folded, as on the list.


def _file(reviewed: ReviewedFile, body: str | None, whitespace: WhitespaceView) -> str:
    file = reviewed.change
    kind = _KIND_TEXT[file.kind]
    tag = f'<span class="kind kind-{file.kind.name.lower()}">{kind}</span>' if kind else ""
    renamed = f'<span class="old-name">{escape(shown_path(file.old_path))} → </span>' if file.kind is ChangeKind.RENAMED else ""
    waiting = f' data-waiting="{file.lines}"' if body is None else ""
    noise = f"{reviewed.noise.value}: {_changed_lines(file)}" if reviewed.noise else _changed_lines(file).capitalize()
    return f"""<article class="file{" folded" if reviewed.noise else ""}" data-file="{file_key(file.path)}" data-lines="{file.lines}"{_image_sides(file)}>
<header><h3>{renamed}<span class="name">{escape(shown_path(file.path))}</span></h3><div class="controls">{tag}{_mode(file)}{_line_counts(file)}{_whitespace(file, whitespace)}<button type="button" class="link touched-by" title="List the commits that touched it">Commits</button><button type="button" class="link comment-on" title="Comment on the whole file (C)">Comment</button><label class="viewed" title="Mark it as viewed on GitHub, and fold it (v)"><input type="checkbox"> Viewed</label></div><button type="button" class="fold" title="Fold or unfold (e)" aria-label="Fold or unfold" aria-expanded="{str(not reviewed.noise).lower()}">{_FOLD_CHEVRON}</button></header>
<p class="fold-note">{escape(noise)}. <button type="button" class="link unfold">Show it</button></p>
<div class="body"{waiting}>{body or ""}</div></article>"""


def _whitespace(file: FileChange, whitespace: WhitespaceView) -> str:
    """Opens the menu with what is hidden in the file's language, and says when it hides something here."""
    if not file.has_lines:
        return ""
    language = Language.of(file.path)
    hidden = " ".join(kind.key for kind in whitespace.preferred(language))
    its_files = "files of other languages" if language is Language.OTHER else f"{language.title} files"
    return (f'<button type="button" class="link whitespace{" hides" if file.hides_whitespace else ""}" popovertarget="whitespace-menu" data-language="{language.key}" data-files="{escape(its_files)}" data-hidden="{hidden}"'
            f' title="Choose which whitespace changes to hide">{"Whitespace changes hidden" if file.hides_whitespace else "Whitespace"}</button>')


def _image_sides(file: FileChange) -> str:
    """For the page of all images, the versions there are."""
    return f' data-image="{" ".join(side.value for side, oid in ((Side.OLD, file.old_oid), (Side.NEW, file.new_oid)) if oid)}"' if is_image(file) else ""


def _changed_lines(file: FileChange) -> str:
    if file.is_binary:
        return "binary file"
    return f"{plural(file.lines, 'line')} changed" if file.lines else "only whitespace changed" if file.hides_whitespace else "no line changed"


def _mode(file: FileChange) -> str:
    if file.kind in (ChangeKind.ADDED, ChangeKind.DELETED) or file.old_mode == file.new_mode:
        return '<span class="kind">Symbolic link</span>' if file.is_symlink else ""
    return f'<span class="kind">Mode {file.old_mode} → {file.new_mode}</span>'


def render_file(diff: FileDiff, shown: Shown, arrangement: Arrangement, review: str) -> str:
    """One file's diff. `review` is the address of the review."""
    file = diff.change
    image = _versions(diff, shown, arrangement, review) if file.is_binary or diff.is_in_lfs or is_image(file) else ""
    if file.is_binary or diff.is_in_lfs:
        return image
    note = ""
    has_changes = any(isinstance(part, Hunk) for part in diff.parts)
    if not has_changes and (not image or file.hides_whitespace):
        same = file.old_oid == file.new_oid
        text = "Renamed without changes." if same and file.kind is ChangeKind.RENAMED else "Only whitespace changed." if file.hides_whitespace else "No line changed."
        note = f'<p class="note">{text}</p>'
    if not diff.parts:
        return image + note
    rows = [row for part in diff.parts for row in ([_gap(part)] if isinstance(part, Gap) else _rows(part.lines, arrangement.split, diff.moves))]
    return f'{image}{note}<div class="code{" split" if arrangement.split else ""}">{_chunks(rows)}</div>'


def _submodule_versions(file: FileChange) -> str:
    old, new = (f"<code>{oid[:12]}</code>" if oid else "none" for oid in (file.old_oid, file.new_oid))
    return f"Submodule: {old} → {new}"


def render_submodule(file: FileChange, update: SubmoduleUpdate | str) -> str:
    """A submodule's new version, and what it brings in, or why that isn't shown. Its own submodules only show their
    versions."""
    if isinstance(update, str):
        return f'<p class="note">{_submodule_versions(file)}{f". {escape(update)}" if update else ""}</p>'
    link = escape(f"https://github.com/{update.repo}/compare/{file.old_oid}...{file.new_oid}")
    items = "".join(f'<li><code>{commit.oid[:7]}</code><span>{escape(commit.title)}</span><span class="by">{escape(commit.author)}, {time_tag(commit.authored_at)}</span></li>' for commit in update.commits)
    dropped = f' and drops {plural(update.dropped, "commit")} of the old version' if update.dropped else ""
    files = "".join(_submodule_file(inside, update) for inside in update.files)
    return f"""<div class="submodule"><p class="note">{_submodule_versions(file)} of {escape(update.repo)}. It brings in {plural(len(update.commits), "commit")}{dropped}, and changes {plural(len(update.files), "file")}. <a href="{link}" target="_blank" rel="noopener">Compare on GitHub ↗</a></p>
<ol>{items}</ol>{files}</div>"""


def _submodule_file(file: FileChange, update: SubmoduleUpdate) -> str:
    if file.is_submodule:
        body = f'<p class="note">{_submodule_versions(file)}</p>'
    elif file.is_binary:
        body = '<p class="note">Binary file.</p>'
    elif file.path not in update.hunks:
        body = '<p class="note">Not shown: the update is too big. It is on GitHub.</p>'
    else:
        rows = [row for hunk in update.hunks[file.path] for row in ('<div class="gap">⋯</div>', *_rows(hunk.lines, split=False, moves={}))]
        body = f'<div class="code">{_chunks(rows)}</div>' if rows else '<p class="note">No line changed.</p>'
    return f'<h4><span class="name">{escape(shown_path(file.path))}</span>{_line_counts(file)}</h4>{body}'


_MODES = (("side", "Side by side"), ("swipe", "Swipe"), ("overlay", "Overlay"), ("changes", "Changed pixels"))


def _versions(diff: FileDiff, shown: Shown, arrangement: Arrangement, review: str) -> str:
    """Both versions of an image, which review.js compares, or the facts about another binary file."""
    file, sizes = diff.change, diff.sizes
    sides = [(side, name, oid) for side, name, oid in ((Side.OLD, "Before", file.old_oid), (Side.NEW, "After", file.new_oid)) if oid]
    address = {side: escape(f"{review}/content?{_query(shown, arrangement)}&path={file_key(file.path)}&side={side.value}") for side, _, _ in sides}
    if not is_image(file):
        kind = guess_type(shown_path(file.path))[0] or "Unknown type"
        facts = " → ".join(f'{name}: {_size(sizes[oid])} (<a href="{address[side]}" download>download</a>)' for side, name, oid in sides)
        return f'<p class="note versions">{"In Git LFS" if diff.is_in_lfs else "Binary file"}, {escape(kind)}. {facts}</p>'
    facts = ("<span>In Git LFS</span>" if diff.is_in_lfs else "") + "".join(
        f'<span><a href="{address[side]}" target="_blank" title="Open it">{name}</a> <span class="dimensions" data-side="{side.value}"></span> {_size(sizes[oid])}</span>' for side, name, oid in sides
    )
    images = "".join(f'<img src="{address[side]}" data-side="{side.value}" alt="{name}" loading="lazy" decoding="async">' for side, name, _ in sides)
    modes = "".join(f'<button type="button" data-mode="{mode}" aria-pressed="{str(mode == "side").lower()}">{text}</button>' for mode, text in _MODES) if len(sides) == 2 else ""
    at = '<input type="range" class="at" min="0" max="100" value="50" aria-label="How much of the new version shows" hidden>' if modes else ""
    return f'<div class="images" data-mode="side"><p class="modes">{modes}{at}<span class="facts">{facts}</span></p><div class="stage">{images}</div></div>'


def _size(size: int) -> str:
    if size < 1000:
        return plural(size, "byte")
    return f"{size / 1e3:,.1f} KB" if size < 1e6 else f"{size / 1e6:,.1f} MB"


def render_unchanged(lines: Sequence[Line], split: bool) -> str:
    """The lines a gap left out."""
    return _chunks(_rows(lines, split, moves={}))


_CHUNK = 100


def _chunks(rows: Sequence[str]) -> str:
    """Rows in groups, which the browser doesn't draw while they are off screen."""
    groups = [rows[start : start + _CHUNK] for start in range(0, len(rows), _CHUNK)]
    return "".join(f'<div class="chunk" data-rows="{len(group)}">{"".join(group)}</div>' for group in groups)


_STEP = 20  # Lines shown at a time around a change.


def _gap(gap: Gap) -> str:
    """In place of unchanged lines, with buttons to show the first ones, all, or the last ones (see review.js)."""
    whole = f'<button type="button" class="more" data-show="all" title="Show them all">⋯ {plural(gap.count, "unchanged line")}</button>'
    if gap.count > _STEP:
        after = f'<button type="button" class="more" data-show="first" title="Show {_STEP} more lines (m)">↓ {_STEP}</button>' if gap.new_start > 1 else ""
        whole = f'{after}{whole}<button type="button" class="more" data-show="last" title="Show {_STEP} more lines (m)">↑ {_STEP}</button>'
    return f'<div class="gap" data-new="{gap.new_start}" data-count="{gap.count}">{whole}</div>'


def _rows(lines: Sequence[Line], split: bool, moves: Moves) -> list[str]:
    """Each line, or in two columns, each pair of lines. Removed lines are compared with the added ones that follow,
    unless they moved. A row above those that moved says where."""
    rows: list[str] = []
    for is_change, group in groupby(lines, key=lambda line: line.kind is not LineKind.CONTEXT):
        block = list(group)
        if not is_change:
            rows += [_pair(line if line.old else None, line) if split else _line(line) for line in block]
            continue
        deleted = [line for line in block if line.kind is LineKind.DELETED]
        added = [line for line in block if line.kind is LineKind.ADDED]
        words = [((), ()) if _move(old, moves) or _move(new, moves) else changed_words(old.text, new.text) for old, new in zip(deleted, added, strict=False)]
        old_words, new_words = [pair[0] for pair in words], [pair[1] for pair in words]
        if split:
            pairs = zip_longest(deleted, added, old_words, new_words)
            for index, (old, new, in_old, in_new) in enumerate(pairs):
                its_moves = _move(old, moves), _move(new, moves)
                rows += [_moved_note(move) for move in its_moves if move and move.starts]
                rows.append(_pair(old, new, in_old or (), in_new or (), starts_change=index == 0, moved=(its_moves[0] is not None, its_moves[1] is not None)))
        else:
            marked = [*zip_longest(deleted, old_words[: len(deleted)]), *zip_longest(added, new_words[: len(added)])]
            for index, (line, ranges) in enumerate(marked):
                if line is None:
                    continue
                move = _move(line, moves)
                if move and move.starts:
                    rows.append(_moved_note(move))
                rows.append(_line(line, ranges or (), starts_change=index == 0, moved=move is not None))
    return rows


def _move(line: Line | None, moves: Moves) -> Move | None:
    """None too for an unchanged line."""
    if line is None or line.kind is LineKind.CONTEXT:
        return None
    return moves.get(Place(Side.OLD, line.old) if line.old is not None else Place(Side.NEW, line.new or 0))


def _moved_note(move: Move) -> str:
    """Goes to where the lines are in the other version: see review.js."""
    side, number = move.place.side, move.place.line
    where = f'<a href="#{file_key(move.path)}" data-side="{side.value}" data-line="{number}">{escape(shown_path(move.path))}, line {number}</a>'
    return f'<div class="moved-note">Moved {"from" if side is Side.OLD else "to"} {where}{", with another indentation" if move.is_reindented else ""}</div>'


_LINE_CLASS: dict[LineKind, str] = {LineKind.CONTEXT: "line", LineKind.ADDED: "line added", LineKind.DELETED: "line deleted"}


def _line(line: Line, words: Ranges = (), starts_change: bool = False, moved: bool = False) -> str:
    """The numbers are drawn by the stylesheet, so that copying code leaves them out."""
    numbers = f'<i data-n="{line.old or ""}"></i><i data-n="{line.new or ""}"></i>'
    return f'<div class="{_LINE_CLASS[line.kind]}{" first" if starts_change else ""}{" moved" if moved else ""}">{numbers}<code>{_code(line, words)}</code></div>'


def _pair(old: Line | None, new: Line | None, old_words: Ranges = (), new_words: Ranges = (), starts_change: bool = False, moved: tuple[bool, bool] = (False, False)) -> str:
    """The old version on the left and the new one on the right; either can be missing."""

    def side(line: Line | None, number: int | None, words: Ranges, moved: bool) -> str:
        if line is None:
            return '<i data-n="" class="none"></i><code class="none"></code>'
        kind = f' class="{line.kind.name.lower()}{" moved" if moved else ""}"' if line.kind is not LineKind.CONTEXT else ""
        return f'<i data-n="{number}"{kind}></i><code{kind}>{_code(line, words)}</code>'

    return f'<div class="line pair{" first" if starts_change else ""}">{side(old, old.old if old else None, old_words, moved[0])}{side(new, new.new if new else None, new_words, moved[1])}</div>'


def _code(line: Line, words: Ranges) -> str:
    text = line.text.removesuffix("\r")
    parts, position = [], 0
    for start, end in words:
        parts.append(f"{_text(text[position:start])}<mark>{_text(text[start:end])}</mark>")
        position = end
    ending = '<span class="cr" title="Carriage return">␍</span>' if line.text.endswith("\r") else ""
    if line.ends_file:
        ending += '<span class="no-newline" title="No newline at the end of the file">⦸</span>'
    return "".join(parts) + _text(text[position:]) + ending


def _text(text: str) -> str:
    return escape(text, quote=False).replace("\r", "␍")  # HTML reads a carriage return as a new line.


_MOST_RESULTS = 500
_BEFORE_MATCH = 60  # Characters of the line shown before the text found.


def render_search(text: str, found: Sequence[Found]) -> str:
    """The lines found, by file. review.js goes to them."""
    if not found:
        return '<p class="none">No match in the files it changes.</p>'
    shown = found[:_MOST_RESULTS]
    files = len({match.path for match in found})
    sections = []
    for path, matches in groupby(shown, key=lambda match: match.path):
        items = "".join(
            f'<li><a href="#{file_key(path)}" data-side="{match.side.value}" data-line="{match.line}"><i data-n="{match.line}"></i><code>{_excerpt(match.text, text)}</code>'
            f"{_match_tag(match)}</a></li>"
            for match in matches
        )
        sections.append(f"<section><h3>{escape(shown_path(path))}</h3><ul>{items}</ul></section>")
    cut = f" Only the first {_MOST_RESULTS} are listed." if len(found) > _MOST_RESULTS else ""
    return f'<p class="none">{len(found)} {"match" if len(found) == 1 else "matches"} in {plural(files, "file")}.{cut}</p>{"".join(sections)}'


def _match_tag(match: Found) -> str:
    if not match.is_changed:
        return ""
    return '<span class="minus">removed</span>' if match.side is Side.OLD else '<span class="plus">changed</span>'


def _excerpt(line: str, text: str) -> str:
    """The line from a little before the text found, which is marked. With the same capitals as `search`."""
    match = re.search(re.escape(text), line, re.NOFLAG if has_capitals(text) else re.IGNORECASE | (re.ASCII if text.isascii() else re.NOFLAG))
    at, end = match.span() if match else (0, 0)
    start = max(at - _BEFORE_MATCH, 0) if at > _BEFORE_MATCH else len(line) - len(line.lstrip())
    return f"{'…' if at > _BEFORE_MATCH else ''}{_text(line[start:at])}<mark>{_text(line[at:end])}</mark>{_text(line[end : end + 200])}"
