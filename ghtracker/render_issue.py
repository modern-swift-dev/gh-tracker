"""Renders the page of one issue, whole, and the form for a new one.

Everything in an issue is untrusted: it is escaped, except the HTML GitHub made safe (see render_conversation)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from html import escape

from .config import Action, Target
from .drafts import GENERAL_COMMENT, Edit, Edited, Field, ItemDrafts, NewIssue, Wording, edit_json, wording_json
from .github.issue import IssueDetails, IssueLink
from .github.issue_writes import CloseReason
from .github.saved_issues import SavedCopy
from .issues import ClosingPull, IssueStatus, LinkedIssue, TriageLabel, named, work_badges
from .model import Label, PullRequestState, StateReason, StatusKey
from .render_conversation import EditParts, conversation, description, login
from .render_list import OPEN_ISSUE_SHAPE, badge_tag, people_tags, pick_menu, plural, run_badges, run_button, run_menu, time_tag
from .runs import Run
from .triage import issue_path, review_path
from .unreadable import Unreadable


class _Colour(Enum):
    """Of the badge by the title, as classes of review.css."""

    GRAY = "state-neutral"
    BLUE = "state-planned"
    GREEN = "state-open"
    PURPLE = "state-closed"  # As GitHub shows a closed issue.


# Those of other categories go by whether they are open.
_STATUS_COLOURS: dict[StatusKey, _Colour] = {
    StatusKey.BACKLOG: _Colour.GRAY,
    StatusKey.PLANNED: _Colour.BLUE,
    StatusKey.STARTED: _Colour.GREEN,
    StatusKey.COMPLETED: _Colour.PURPLE,
    StatusKey.NOT_PLANNED: _Colour.GRAY,
    StatusKey.DUPLICATE: _Colour.GRAY,
}
# What the badge of a closed issue without a status says, by why it is closed.
_CLOSED_AS: dict[StateReason, tuple[str, _Colour]] = {
    StateReason.COMPLETED: ("Done", _Colour.PURPLE),
    StateReason.NOT_PLANNED: ("Not planned", _Colour.GRAY),
    StateReason.DUPLICATE: ("Duplicate", _Colour.GRAY),
}
_ICON_MENU = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="m4 6 4 4 4-4"/></svg>'
_ICON_CURRENT = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="m3 8.5 3.2 3.2L13 5"/></svg>'


@dataclass(frozen=True)
class AgentControls:
    """What an issue's page needs to talk back to the server, to start agents, and to say which run."""

    token: str
    actions: tuple[Action, ...]
    unreadable: tuple[Unreadable, ...]  # Prompts left out.
    agents: tuple[str, ...]
    default_agent: str
    runs: tuple[Run, ...]  # Running, or started lately, on anything, oldest first.


def render_issue_page(issue: IssueDetails, is_listed: bool | None, controls: AgentControls, drafts: ItemDrafts, drafts_problem: str, copy: SavedCopy | None) -> str:
    """`is_listed` is None until your issues were fetched. `drafts` is what you haven't sent, and `drafts_problem` why it
    can't be read, if it can't. `copy` is the saved copy that `issue` is from, if it is."""
    name = f"{issue.repo}#{issue.number}"
    header = f"""<div class="heading">
    <h1><span>{escape(issue.title)}</span></h1>
    <p class="line2">{_status(issue)}{_work(issue)}<span class="ref">{escape(name)}</span><span class="author">@{escape(login(issue.author))}</span><span>opened {time_tag(issue.created_at)}</span><span>updated {time_tag(issue.updated_at)}</span></p>
    <div class="line3" id="runs">{run_badges(issue.url, controls.runs)}</div>
    {_status_menu(issue)}{_refusal("status")}
  </div>
  {run_button(issue.number)}
  <a class="on-github" href="{escape(issue.url)}" target="_blank" rel="noopener">On GitHub ↗</a>"""
    note = '<p class="unlisted">This issue isn’t on your list.</p>' if is_listed is False else ""
    if controls.unreadable:
        note = f'<p class="error" role="alert"><strong>Some files are left out.</strong> {escape(" ".join(map(str, controls.unreadable)))}</p>{note}'
    older = ""
    if issue.older_comments:
        unread = f"{plural(issue.older_comments, 'older comment')} {'isn’t' if issue.older_comments == 1 else 'aren’t'} shown"
        older = f'<p class="none">{unread}: <a href="{escape(issue.url)}" target="_blank" rel="noopener">see them all on GitHub ↗</a></p>'
    assignees = people_tags(issue.assignees)
    links = "".join((
        _section("Parent", _issue_items((issue.parent,), issue) if issue.parent else "", 0, issue),
        _section("Sub-issues", _issue_items(issue.sub_issues.read, issue), issue.sub_issues.unread, issue),
        _section("Blocked by", _issue_items(issue.blockers.read, issue), issue.blockers.unread, issue),
        _section("Pull requests", "".join(_pull_item(pull, issue) for pull in issue.pulls.read), issue.pulls.unread, issue),
    ))
    unreadable = f'<p class="error" role="alert"><strong>What you wrote and haven’t sent can’t be read, and nothing you write here is saved.</strong> Repair or delete it in the database, then reload the page. {escape(drafts_problem)}</p>' if drafts_problem else ""
    body = f"""<div class="columns-issue">
  <main><div id="saved-copy">{_saved_copy(copy)}</div>{note}{unreadable}
<div id="thread">
{description(issue.body_html, _issue_edit(issue, drafts.edits.get(None)))}
{conversation(issue.comments, older, _comment_edits(issue, drafts))}
{_lost_edits(issue, drafts)}</div>
{_answer(issue, drafts.texts.get(GENERAL_COMMENT, ""))}
  </main>
  <aside class="about" aria-label="About the issue">
    <section><h2>Labels</h2>{f'<p class="tags">{"".join(map(_label, issue.labels))}</p>' if issue.labels else '<p class="none">No labels.</p>'}{_labels_button(issue)}{_refusal("labels")}</section>
    <section class="assignees"><h2>Assignees</h2>{f'<p class="tags">{assignees}</p>' if assignees else '<p class="none">Nobody is assigned.</p>'}{_assign_buttons(issue)}{_refusal("assign")}{_refusal("assignees")}</section>
    {links}
  </aside>
</div>
{run_menu(Target.ISSUE, controls.actions, controls.agents, controls.default_agent)}
{pick_menu("label-menu", "Labels", "labels", applies=True)}
{pick_menu("assignee-menu", "Assignees", "people", applies=True)}
<div class="toast" id="toast" role="status" hidden></div>"""
    return _page(
        f"{issue.title} · {name}", header, body, scripts=("requests.js", "reading.js", "run.js", "composing.js", "pickers.js", "attaching.js", "completing.js", "writing.js", "issue.js"),
        head=f'\n<meta name="ght-token" content="{escape(controls.token)}">', header_attrs=f' data-url="{escape(issue.url)}" data-ref="{escape(name)}"',
    )


def _saved_copy(copy: SavedCopy | None) -> str:
    """That what is shown is a saved copy, from when, and why."""
    if copy is None:
        return ""
    return f'<p class="error" role="status"><strong>Saved copy,</strong> read {time_tag(copy.read_at)}. {escape(copy.why)}</p>'


def _status(issue: IssueDetails) -> str:
    """The badge by the title, which opens the menu of statuses when you may set one. A duplicate names the other issue."""
    open_or_closed = _Colour.GREEN if issue.is_open else _Colour.PURPLE
    if status := issue.status:
        text, colour = status.name, _STATUS_COLOURS.get(status.key, _Colour.GREEN if status.is_open else _Colour.PURPLE)
    elif issue.is_open or issue.state_reason is None:
        text, colour = "Open" if issue.is_open else "Closed", open_or_closed
    else:
        text, colour = _CLOSED_AS.get(issue.state_reason, ("Closed", open_or_closed))
    if _has_menu(issue):
        badge = f'<button type="button" class="state {colour.value} status-button" popovertarget="status-menu" aria-haspopup="dialog" title="Change its status"><span>{escape(text)}</span>{_ICON_MENU}</button>'
    else:
        badge = f'<span class="state {colour.value}">{escape(text)}</span>'
    original = _original(issue)
    return f'<span class="status-of">{badge}{original}</span>' if original else badge


def _original(issue: IssueDetails) -> str:
    """The link to the issue that a duplicate duplicates."""
    is_duplicate = issue.state_reason is StateReason.DUPLICATE or issue.status is not None and issue.status.key is StatusKey.DUPLICATE
    if issue.is_open or not is_duplicate or issue.duplicate_of is None:
        return ""
    original = issue.duplicate_of.issue
    number = named(issue.repo, original.repo, original.number)
    return f'<span class="duplicate-of">of <a href="{escape(issue_path(original.repo, original.number))}" title="{escape(original.title)}">{escape(number)}</a></span>'


def _work(issue: IssueDetails) -> str:
    """Where the work on an open one is, as its row says it."""
    if not issue.is_open:
        return ""
    blockers = tuple(link.issue for link in issue.blockers.read if link.is_open)
    return "".join(map(badge_tag, work_badges(issue.repo, issue.url, issue.pulls.read, blockers, issue.open_blockers)))


def _has_menu(issue: IssueDetails) -> bool:
    return issue.can_set_status and bool(issue.statuses)


def _status_menu(issue: IssueDetails) -> str:
    """The statuses to pick from, open ones first; nothing when you can't."""
    if not _has_menu(issue):
        return ""
    groups = ""
    for is_open, title in ((True, "Open"), (False, "Closed")):
        if options := "".join(_status_option(status, issue) for status in issue.statuses if status.is_open is is_open):
            groups += f'<div role="group" aria-label="{title}"><p class="menu-pr" aria-hidden="true">{title}</p>{options}</div>'
    return f'<div class="menu status-menu" id="status-menu" popover role="dialog" aria-label="Status">{groups}</div>'


def _status_option(status: IssueStatus, issue: IssueDetails) -> str:
    """The duplicate one has a field for the other issue, which issue.js shows when it is picked."""
    is_current = issue.status is not None and issue.status.id == status.id
    asks = status.key is StatusKey.DUPLICATE and not is_current
    current = ' aria-current="true"' if is_current else ""
    expands = ' aria-expanded="false"' if asks else ""
    option = f'<button type="button" class="status-option" data-status="{escape(status.id)}"{current}{expands}>{_ICON_CURRENT}{escape(status.name)}</button>'
    if not asks:
        return option
    return option + f"""<form class="duplicate-form" data-status="{escape(status.id)}" autocomplete="off" hidden><input name="duplicate" type="text" aria-label="The issue it duplicates" placeholder="12, owner/name#12 or URL" spellcheck="false" required><button type="submit">Apply</button></form>"""


def _issue_edit(issue: IssueDetails, saved: Edit | None) -> EditParts:
    if not issue.can_update:
        return EditParts()
    return _edit_parts(None, Wording(issue.title, issue.body), saved, "Edit the title and description")


def _comment_edits(issue: IssueDetails, drafts: ItemDrafts) -> dict[str, EditParts]:
    """By the comment's address."""
    said_at = {comment.url: comment.at for comment in issue.comments}
    return {
        own.url: _edit_parts(own.id, Wording(None, own.body), drafts.edits.get(own.id), f"Edit your comment of {said_at[own.url]:%Y-%m-%d %H:%M}")
        for own in issue.own_comments
    }


def _edit_parts(about: Edited, now: Wording, saved: Edit | None, name: str) -> EditParts:
    """The button and the form of one edit, which is open when it is saved. issue.js shows the form in the place of the
    text. `now` is what GitHub has."""
    edit = saved or Edit(now, now)
    of = "issue" if about is None else str(about)
    title = "" if edit.new.title is None else f'<input name="title" type="text" aria-label="Title" value="{escape(edit.new.title)}">\n'
    label = "Description" if about is None else "Comment"
    # A line break right after the tag isn't part of the text, so that one that starts it is.
    form = f"""<form class="edit-form" data-of="{of}" data-since="{escape(json.dumps(wording_json(edit.since)))}" data-now="{escape(json.dumps(wording_json(now)))}" autocomplete="off"{"" if saved else " hidden"}>
{title}<textarea name="body" rows="4" aria-label="{label}">\n{escape(edit.new.body)}</textarea><p class="saved" role="status"></p>
<div class="refusal" role="alert" hidden></div><div class="now" hidden></div>
<p class="buttons"><button type="button" class="button cancel">Cancel</button><button type="submit" class="button primary">Save</button></p></form>"""
    return EditParts(f'<button type="button" class="link edit-button" aria-label="{escape(name)}">Edit</button>', form)


def _lost_edits(issue: IssueDetails, drafts: ItemDrafts) -> str:
    """Those you can't save anymore, to read and delete: empty without any."""
    editable = {comment.id for comment in issue.own_comments} | ({None} if issue.can_update else set())
    listed = {comment.url.rpartition("-")[2] for comment in issue.comments}
    lost = []
    for about, edit in drafts.edits.items():
        if about in editable:
            continue
        if about is None:
            why = "GitHub doesn’t let you edit this issue anymore."
        elif str(about) in listed:
            why = "GitHub doesn’t let you edit this comment anymore."
        else:
            why = "This comment isn’t here anymore: it was deleted, or is older than the last 100."
        title = f'<p><strong>{escape(edit.changes[Field.TITLE])}</strong></p>' if Field.TITLE in edit.changes else ""
        body = f"<pre>{escape(edit.changes[Field.BODY])}</pre>" if Field.BODY in edit.changes else ""
        lost.append(f"""<div class="lost-edit" data-of="{"issue" if about is None else about}" data-saved="{escape(json.dumps(edit_json(edit)))}"><p>{why}</p>{title}{body}
<div class="refusal" role="alert" hidden></div><p class="buttons"><button type="button" class="button delete">Delete this edit</button></p></div>""")
    return f'<section><h2>Edits that can’t be saved</h2>{"".join(lost)}</section>\n' if lost else ""


def _answer(issue: IssueDetails, written: str) -> str:
    """The form to comment, close and reopen: only with what GitHub lets you do. What you wrote before it stopped taking
    your comments is kept, and shown so that you can delete it."""
    buttons = []
    if issue.is_open and issue.can_close:
        buttons = [(CloseReason.COMPLETED.value, "Close as completed"), (CloseReason.NOT_PLANNED.value, "Close as not planned")]
    elif not issue.is_open and issue.can_reopen:
        buttons = [("reopen", "Reopen")]
    if issue.obstacle is None:
        buttons.append(("comment", "Comment"))
    why = ""
    if issue.obstacle:
        kept = " What you wrote is kept until you empty the box." if written else ""
        why = f'<p class="none obstacle">{escape(issue.obstacle.value)}{kept}</p>'
    area = ""
    if issue.obstacle is None or written:
        # A line break right after the tag isn't part of the text, so that one that starts it is.
        area = f'<textarea rows="4" placeholder="Comment on the issue, in Markdown" aria-label="Comment">\n{escape(written)}</textarea><p class="saved" role="status"></p>'
    if not area and not buttons:
        return why
    shown = "".join(
        f'<button type="submit" class="button{" primary" if value == "comment" else ""}" value="{value}">{label}</button>' for value, label in buttons
    )
    commentable = " data-commentable" if issue.obstacle is None else ""
    return f"""{why}<form id="answer" autocomplete="off" data-address="{escape(issue_path(issue.repo, issue.number))}" data-title="{escape(issue.title)}"{commentable}>
{area}<div class="refusal" role="alert" hidden></div>
<p class="buttons">{shown}</p></form>"""


def _refusal(of: str) -> str:
    """Where issue.js says why that wasn't done. There without its control too, which GitHub may have taken away."""
    return f'<div class="refusal" role="alert" data-of="{of}" hidden></div>'


def _labels_button(issue: IssueDetails) -> str:
    """Opens the picker: nothing when GitHub doesn't let you label it."""
    if not issue.can_label:
        return ""
    return '<p><button type="button" class="action labels-edit" popovertarget="label-menu">Edit labels</button></p>'


def _assign_buttons(issue: IssueDetails) -> str:
    """Assigns it to you or unassigns you, and opens the picker of assignees: nothing when GitHub doesn't let you."""
    if not issue.can_assign:
        return ""
    mine = any(person.login == issue.viewer for person in issue.assignees)
    return (
        f'<p class="people-buttons"><button type="button" class="action assign" data-assigned="{"false" if mine else "true"}">{"Unassign me" if mine else "Assign to me"}</button>'
        '<button type="button" class="action people-edit" popovertarget="assignee-menu">Edit assignees</button></p>'
    )


def render_new_issue_page(token: str, repositories: list[str], picked: str, written: NewIssue | None, drafts_problem: str) -> str:
    """The form for a new issue. `picked` is one of the `repositories`, or empty. `written` is what you haven't created
    yet, and `drafts_problem` why it can't be read, if it can't. new-issue.js reads the labels of the repository."""
    choose = "" if picked else '<option value="" selected disabled>Choose a repository</option>'
    options = "".join(f'<option value="{escape(name)}"{" selected" if name == picked else ""}>{escape(name)}</option>' for name in repositories)
    # The labels to tick among those of the repository, once they are read.
    labels = written.labels if written else (TriageLabel.NEEDS_TRIAGE.value,)
    assignees = written.assignees if written else ()
    title, body = (written.title, written.body) if written else ("", "")
    unreadable = f'<p class="error" role="alert"><strong>What you wrote and haven’t created can’t be read, and nothing you write here is saved.</strong> Repair or delete it in the database, then reload the page. {escape(drafts_problem)}</p>' if drafts_problem else ""
    none = "" if repositories else '<p class="none">No repository to choose yet: your issues haven’t been fetched, or you have none.</p>'
    # A line break right after the tag isn't part of the text, so that one that starts it is.
    content = f"""<main class="new-issue">{unreadable}
<form id="new-issue" autocomplete="off" data-labels="{escape(json.dumps(labels))}" data-assignees="{escape(json.dumps(assignees))}">
<label class="field">Repository <select name="repository">{choose}{options}</select></label>{none}
<label class="field">Title <input name="title" type="text" value="{escape(title)}"></label>
<div class="field"><label for="description">Description</label> <textarea name="description" id="description" rows="12" placeholder="Describe the issue, in Markdown">\n{escape(body)}</textarea></div>
<p class="saved" role="status"></p>
<div class="field labels-field">Labels<div class="labels-row"><button type="button" class="action labels-edit" popovertarget="label-menu" disabled>Choose labels</button></div></div>
<p class="none labels-status" role="status" hidden></p>
<div class="field assignees-field">Assignees<div class="people-row"><button type="button" class="action people-edit" popovertarget="assignee-menu" disabled>Choose assignees</button></div></div>
<div class="refusal" role="alert" hidden></div>
<p class="buttons"><button type="button" class="button discard">Discard</button><button type="button" class="button primary create">Create issue</button></p>
</form>
</main>
{pick_menu("label-menu", "Labels", "labels", applies=False)}
{pick_menu("assignee-menu", "Assignees", "people", applies=False)}"""
    return _page(
        "New issue", '<div class="heading"><h1>New issue</h1></div>', content, scripts=("requests.js", "reading.js", "composing.js", "pickers.js", "attaching.js", "completing.js", "writing.js", "new-issue.js"),
        head=f'\n<meta name="ght-token" content="{escape(token)}">',
    )


def render_issue_problem(repo: str, number: int, reason: str) -> str:
    """The page when the issue can't be read."""
    url = escape(f"https://github.com/{repo}/issues/{number}")
    name = escape(f"{repo}#{number}")
    header = f'<div class="heading"><h1>{name}</h1></div>\n  <a class="on-github" href="{url}" target="_blank" rel="noopener">On GitHub ↗</a>'
    body = f"""<main class="unreadable">
  <div class="problem" role="alert"><p><strong>The issue can’t be shown.</strong></p><p class="reason">{escape(reason)}</p>
  <p><a href="{escape(issue_path(repo, number))}">Try again</a> · <a href="{url}" target="_blank" rel="noopener">Read it on GitHub ↗</a></p></div>
</main>"""
    return _page(f"{repo}#{number}", header, body)


def _page(title: str, header: str, body: str, scripts: tuple[str, ...] = ("reading.js", "issue.js"), head: str = "", header_attrs: str = "") -> str:
    """`head` and `header_attrs` are HTML."""
    loaded = "".join(f'<script src="/assets/{script}"></script>\n' for script in scripts)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">{head}
<title>{escape(title)}</title>
<link rel="stylesheet" href="/assets/style.css">
<link rel="stylesheet" href="/assets/review.css">
</head>
<body class="review one-issue">
<header id="header"{header_attrs}><a class="back" href="/?view=issues" title="Back to the list">← Issues</a>
  {header}</header>
{body}
{loaded}</body>
</html>
"""


@dataclass(frozen=True)
class _Icon:
    """What stands before a link to an issue or a pull request, for its state."""

    label: str
    colour: str  # A class of review.css.
    shape: str


_CLOSED_ISSUE = '<circle cx="8" cy="8" r="6.3"/><path d="m5 8.2 2.1 2.1L11 6.2"/>'
_PULL = '<circle cx="4.5" cy="3.8" r="1.8"/><circle cx="4.5" cy="12.2" r="1.8"/><circle cx="11.5" cy="12.2" r="1.8"/><path d="M4.5 5.6v4.8M11.5 10.4V6.5c0-1.5-1-2.5-2.5-2.5H8"/>'
_ISSUE_ICONS: dict[bool, _Icon] = {  # By whether it is open.
    True: _Icon("Open issue", "is-open", OPEN_ISSUE_SHAPE),
    False: _Icon("Closed issue", "is-done", _CLOSED_ISSUE),
}
_PULL_ICONS: dict[PullRequestState, _Icon] = {
    PullRequestState.OPEN: _Icon("Open pull request", "is-open", _PULL),
    PullRequestState.MERGED: _Icon("Merged pull request", "is-done", _PULL),
    PullRequestState.CLOSED: _Icon("Closed pull request", "is-dropped", _PULL),
    PullRequestState.UNRECOGNIZED: _Icon("Pull request in an unknown state", "is-unknown", _PULL),
}


def _label(label: Label) -> str:
    """As on the list, but its colour is set by issue.js: the page's content security policy allows no `style` attribute."""
    return f'<span class="label" data-color="{escape(label.color)}">{escape(label.name)}</span>'


def _section(title: str, items: str, unread: int, issue: IssueDetails) -> str:
    """Nothing when there is nothing to link to. `unread` are those GitHub has besides `items`."""
    if not items and not unread:
        return ""
    more = f'<p class="none"><a href="{escape(issue.url)}" target="_blank" rel="noopener">{unread} more on GitHub ↗</a></p>' if unread else ""
    return f'<section><h2>{title}</h2><ul class="links">{items}</ul>{more}</section>'


def _issue_items(links: Sequence[IssueLink], issue: IssueDetails) -> str:
    return "".join(_item(_ISSUE_ICONS[link.is_open], issue_path(link.issue.repo, link.issue.number), link.issue, issue) for link in links)


def _pull_item(pull: ClosingPull, issue: IssueDetails) -> str:
    return _item(_PULL_ICONS[pull.state], review_path(pull.repo, pull.number), pull, issue)


def _item(icon: _Icon, address: str, linked: LinkedIssue | ClosingPull, issue: IssueDetails) -> str:
    """A link to `linked`, named as GitHub would on `issue`, after its icon."""
    number = f"{'' if linked.repo == issue.repo else linked.repo}#{linked.number}"
    return (
        f'<li><span class="status {icon.colour}" role="img" aria-label="{icon.label}" title="{icon.label}"><svg viewBox="0 0 16 16" aria-hidden="true">{icon.shape}</svg></span>'
        f'<a href="{escape(address)}"><span class="ref">{escape(number)}</span> {escape(linked.title)}</a></li>'
    )
