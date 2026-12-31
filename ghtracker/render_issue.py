"""Renders the page of one issue, whole, and the form for a new one.

Everything in an issue is untrusted: it is escaped, except the HTML GitHub made safe (see render_conversation)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from html import escape

from .config import Action, Target
from .drafts import NewIssue
from .github.issue import IssueDetails, IssueLink
from .issues import ClosingPull, LinkedIssue, TriageLabel
from .model import Label, PullRequestState
from .render_conversation import conversation, description, login
from .render_list import plural, run_badges, run_button, run_menu, time_tag
from .runs import Run
from .triage import issue_path, review_path
from .unreadable import Unreadable


@dataclass(frozen=True)
class AgentControls:
    """What an issue's page needs to talk back to the server, to start agents, and to say which run."""

    token: str
    actions: tuple[Action, ...]
    unreadable: tuple[Unreadable, ...]  # Prompts left out.
    agents: tuple[str, ...]
    default_agent: str
    runs: tuple[Run, ...]  # Running, or started lately, on anything, oldest first.


def render_issue_page(issue: IssueDetails, is_listed: bool | None, controls: AgentControls, written: str, drafts_problem: str) -> str:
    """`is_listed` is None until your issues were fetched. `written` is the comment you haven't sent, and `drafts_problem`
    why it can't be read, if it can't."""
    name = f"{issue.repo}#{issue.number}"
    state = "open" if issue.is_open else "closed"
    header = f"""<div class="heading">
    <h1><span>{escape(issue.title)}</span></h1>
    <p class="line2"><span class="state state-{state}">{state.title()}</span><span class="ref">{escape(name)}</span><span class="author">@{escape(login(issue.author))}</span><span>opened {time_tag(issue.created_at)}</span><span>updated {time_tag(issue.updated_at)}</span></p>
    <div class="line3" id="runs">{run_badges(issue.url, controls.runs)}</div>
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
    assignees = "".join(f'<span class="author">@{escape(assignee)}</span>' for assignee in issue.assignees)
    links = "".join((
        _section("Parent", _issue_items((issue.parent,), issue) if issue.parent else "", 0, issue),
        _section("Sub-issues", _issue_items(issue.sub_issues.read, issue), issue.sub_issues.unread, issue),
        _section("Blocked by", _issue_items(issue.blockers.read, issue), issue.blockers.unread, issue),
        _section("Pull requests", "".join(_pull_item(pull, issue) for pull in issue.pulls.read), issue.pulls.unread, issue),
    ))
    unreadable = f'<p class="error" role="alert"><strong>What you wrote and haven’t sent can’t be read, and nothing you write here is saved.</strong> Repair or delete the file, then reload the page. {escape(drafts_problem)}</p>' if drafts_problem else ""
    body = f"""<div class="columns-issue">
  <main>{note}{unreadable}
<div id="thread">
{description(issue.body_html)}
{conversation(issue.comments, older)}
</div>
{_answer(issue, written)}
  </main>
  <aside class="about" aria-label="About the issue">
    <section><h2>Labels</h2>{f'<p class="tags">{"".join(map(_label, issue.labels))}</p>' if issue.labels else '<p class="none">No labels.</p>'}{_triage_menu(issue)}{_refusal("triage")}</section>
    <section><h2>Assignees</h2>{f'<p class="tags">{assignees}</p>' if assignees else '<p class="none">Nobody is assigned.</p>'}{_assign_button(issue)}{_refusal("assign")}</section>
    {links}
  </aside>
</div>
{run_menu(Target.ISSUE, controls.actions, controls.agents, controls.default_agent)}
<div class="toast" id="toast" role="status" hidden></div>"""
    return _page(
        f"{issue.title} · {name}", header, body, scripts=("requests.js", "reading.js", "run.js", "composing.js", "issue.js"),
        head=f'\n<meta name="ght-token" content="{escape(controls.token)}">', header_attrs=f' data-url="{escape(issue.url)}" data-ref="{escape(name)}"',
    )


def _answer(issue: IssueDetails, written: str) -> str:
    """The form to comment, close and reopen: only with what GitHub lets you do. What you wrote before it stopped taking
    your comments is kept, and shown so that you can delete it."""
    buttons = []
    if issue.is_open and issue.can_close:
        buttons = [("completed", "Close as completed"), ("not_planned", "Close as not planned")]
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


def _triage_menu(issue: IssueDetails) -> str:
    """Sets the triage label: nothing when GitHub doesn't let you, or the repository has none of them."""
    if not issue.can_label or not issue.triage_labels:
        return ""
    current = TriageLabel.of(issue.labels)
    none = "" if current else '<option value="" selected disabled>No triage label</option>'
    options = "".join(
        f'<option value="{label.value}"{" selected" if label is current else ""}>{escape(found.name)}</option>' for label, found in issue.triage_labels.items()
    )
    return f'<p><select class="triage" aria-label="Triage label" autocomplete="off">{none}{options}</select></p>'


def _assign_button(issue: IssueDetails) -> str:
    """Assigns it to you or unassigns you: nothing when GitHub doesn't let you."""
    if not issue.can_assign:
        return ""
    mine = issue.viewer in issue.assignees
    return f'<p><button type="button" class="button assign" data-assigned="{"false" if mine else "true"}">{"Unassign me" if mine else "Assign to me"}</button></p>'


def render_new_issue_page(token: str, repositories: list[str], picked: str, written: NewIssue | None, drafts_problem: str) -> str:
    """The form for a new issue. `picked` is one of the `repositories`, or empty. `written` is what you haven't created
    yet, and `drafts_problem` why it can't be read, if it can't. new-issue.js reads the labels of the repository."""
    choose = "" if picked else '<option value="" selected disabled>Choose a repository</option>'
    options = "".join(f'<option value="{escape(name)}"{" selected" if name == picked else ""}>{escape(name)}</option>' for name in repositories)
    # The label to pick once they are read.
    label = (written.label.value if written.label else "") if written else TriageLabel.NEEDS_TRIAGE.value
    title, body = (written.title, written.body) if written else ("", "")
    unreadable = f'<p class="error" role="alert"><strong>What you wrote and haven’t created can’t be read, and nothing you write here is saved.</strong> Repair or delete the file, then reload the page. {escape(drafts_problem)}</p>' if drafts_problem else ""
    none = "" if repositories else '<p class="none">No repository to choose yet: your issues haven’t been fetched, or you have none.</p>'
    # A line break right after the tag isn't part of the text, so that one that starts it is.
    content = f"""<main class="new-issue">{unreadable}
<form id="new-issue" autocomplete="off" data-label="{escape(label)}">
<label class="field">Repository <select name="repository">{choose}{options}</select></label>{none}
<label class="field">Title <input name="title" type="text" value="{escape(title)}"></label>
<label class="field">Description <textarea name="description" rows="12" placeholder="Describe the issue, in Markdown">\n{escape(body)}</textarea></label>
<p class="saved" role="status"></p>
<label class="field">Triage label <select name="label" disabled><option value="">No triage label</option></select></label>
<p class="none labels-status" role="status" hidden></p>
<div class="refusal" role="alert" hidden></div>
<p class="buttons"><button type="button" class="button discard">Discard</button><button type="button" class="button primary create">Create issue</button></p>
</form>
</main>"""
    return _page(
        "New issue", '<div class="heading"><h1>New issue</h1></div>', content, scripts=("requests.js", "reading.js", "composing.js", "new-issue.js"),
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


_OPEN_ISSUE = '<circle cx="8" cy="8" r="6.3"/><circle class="dot" cx="8" cy="8" r="1.8"/>'
_CLOSED_ISSUE = '<circle cx="8" cy="8" r="6.3"/><path d="m5 8.2 2.1 2.1L11 6.2"/>'
_PULL = '<circle cx="4.5" cy="3.8" r="1.8"/><circle cx="4.5" cy="12.2" r="1.8"/><circle cx="11.5" cy="12.2" r="1.8"/><path d="M4.5 5.6v4.8M11.5 10.4V6.5c0-1.5-1-2.5-2.5-2.5H8"/>'
_ISSUE_ICONS: dict[bool, _Icon] = {  # By whether it is open.
    True: _Icon("Open issue", "is-open", _OPEN_ISSUE),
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
