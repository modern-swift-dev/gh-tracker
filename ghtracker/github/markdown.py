"""Has GitHub render Markdown, for the preview of a box. It posts nothing."""

from __future__ import annotations

from .command import Gh


def render_markdown(gh: Gh, repo: str, text: str) -> str:
    """The HTML GitHub shows for `text` in that repository, or in none when `repo` is empty. Raises FetchError."""
    context = {"context": repo} if repo else {}
    return gh.post(("markdown",), {"mode": "gfm", "text": text} | context).decode()
