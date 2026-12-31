"""What a review's page and an issue's both show: what GitHub rendered from Markdown, and what was said.

It is all untrusted: escaped, except the HTML GitHub made safe (see github_html)."""

from __future__ import annotations

from collections.abc import Sequence
from html import escape

from .model import Actor, Remark, ReviewState
from .render_list import time_tag

_VERDICT_TEXT: dict[ReviewState | None, str] = {
    None: "",
    ReviewState.APPROVED: "approved",
    ReviewState.CHANGES_REQUESTED: "requested changes",
    ReviewState.DISMISSED: "reviewed, since dismissed",
}


def github_html(html: str) -> str:
    """What GitHub rendered from Markdown, the one thing that isn't escaped: GitHub took scripts out of it, and the
    page's content security policy wouldn't run them. The page's scripts ignore what is in there but links."""
    return f'<div class="markdown">{html}</div>'


def login(author: Actor | None) -> str:
    return author.login if author else "ghost"  # As GitHub calls deleted accounts.


def description(body_html: str) -> str:
    body = github_html(body_html) if body_html.strip() else '<p class="none">No description.</p>'
    return f"<section><h2>Description</h2>{body}</section>"


def conversation(said: Sequence[Remark], older: str) -> str:
    """`older` is the HTML that says what of it wasn't read; empty when it all was."""
    if not said:
        return '<section><h2>Conversation</h2><p class="none">Nobody said anything yet.</p></section>'
    bots = sum(_is_by_bot(remark) for remark in said)
    toggle = f'<button type="button" class="link" id="toggle-bots"><span class="when-shown">Hide</span><span class="when-hidden">Show</span> {bots} from {"a bot" if bots == 1 else "bots"}</button>' if bots else ""
    return f"""<section><h2>Conversation {toggle}</h2>{older}<ol class="conversation">{"".join(_remark(remark) for remark in said)}</ol></section>"""


def _is_by_bot(remark: Remark) -> bool:
    return remark.author is not None and remark.author.is_bot


def _remark(remark: Remark) -> str:
    """Its place in the page is named as on GitHub's."""
    is_bot = _is_by_bot(remark)
    verdict = _VERDICT_TEXT.get(remark.verdict, "reviewed")
    shown = f' <span class="verdict verdict-{remark.verdict.value.lower()}">{verdict}</span>' if remark.verdict else ""
    return f"""<li id="{escape(remark.url.partition("#")[2])}"{' class="by-bot"' if is_bot else ""}><p class="by"><strong>@{escape(login(remark.author))}</strong>{shown}{' <span class="tag">Bot</span>' if is_bot else ""} {time_tag(remark.at)}<a href="{escape(remark.url)}" target="_blank" rel="noopener" title="Open it on GitHub">↗</a></p>{github_html(remark.body_html) if remark.body_html.strip() else ""}</li>"""
