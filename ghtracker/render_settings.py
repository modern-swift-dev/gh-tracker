"""Renders the settings page, where you choose the repositories you follow. settings.js saves what you choose."""

from __future__ import annotations

from dataclasses import dataclass
from html import escape

from .followed import Choices
from .github.repositories import Offered
from .render_list import plural


@dataclass(frozen=True)
class _Row:
    id: str  # GitHub's.
    repo: str  # `owner/name`.
    is_followed: bool
    says: str  # HTML: what is known of it.


def render_settings_page(token: str, choices: Choices, offered: Offered | None, problem: str) -> str:
    """`offered` is None when GitHub couldn't say which repositories there are, and `problem` why."""
    errors = _error("The list of repositories couldn’t be read.", problem) if problem else ""
    if offered and offered.problems:
        errors += _error("Some repositories couldn’t be read.", "; ".join(offered.problems))
    if choices.unreadable:
        errors += _error("Some things are left out.", " ".join(map(str, choices.unreadable)))
    repositories = "" if offered is None else _repositories(choices, offered)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="ght-token" content="{escape(token)}">
<title>Settings</title>
<link rel="stylesheet" href="/assets/style.css">
<link rel="stylesheet" href="/assets/review.css">
</head>
<body class="review">
<header id="header"><a class="back" href="/" title="Back to the list">← List</a>
  <div class="heading"><h1>Settings</h1></div></header>
<main class="settings">{errors}
<h2>Followed repositories</h2>
<p class="none">Every open issue of a followed repository is on the page. Until you say otherwise of one, you follow it when you administer it.</p>
<form id="add-repository" autocomplete="off">
<label for="repository">Follow another</label>
<input id="repository" type="text" placeholder="owner/name, or its address on GitHub" spellcheck="false">
<button type="submit" class="button">Follow</button>
</form>
<p class="refusal" role="alert" hidden></p>{repositories}
</main>
<script src="/assets/requests.js"></script>
<script src="/assets/reading.js"></script>
<script src="/assets/settings.js"></script>
</body>
</html>
"""


def _error(title: str, reason: str) -> str:
    return f'<p class="error" role="alert"><strong>{title}</strong> {escape(reason)}</p>'


def _repositories(choices: Choices, offered: Offered) -> str:
    rows = [
        _Row(
            repository.id, repository.name, choices.follows(repository.id, repository.permission),
            f'<span>{repository.permission.value.title()}</span><span>{plural(repository.open_issues, "open issue")}</span>',
        )
        for repository in offered.repositories
    ]
    # Those you follow that GitHub doesn't give: you can still stop following them.
    rows += [_Row(id, choices.by_id[id].repo, True, "<span>Can’t be read</span>") for id in offered.missing]
    if not rows:
        return '\n<p class="none">No repository to follow yet.</p>'
    items = "".join(map(_item, sorted(rows, key=lambda row: row.repo.lower())))
    return f"""
<input id="filter" type="search" aria-label="Filter repositories by name" placeholder="Filter by name" autocomplete="off">
<ul class="repositories">{items}
</ul>
<p class="none" id="no-match" role="status" hidden>No repository matches this filter.</p>"""


def _item(row: _Row) -> str:
    repo = escape(row.repo)
    url = escape(f"https://github.com/{row.repo}")
    return (
        f'\n<li data-repo="{repo}"><label><input type="checkbox" data-id="{escape(row.id)}"{" checked" if row.is_followed else ""}>{repo}</label>'
        f'{row.says}<a class="out" href="{url}" target="_blank" rel="noopener" aria-label="Open {repo} on GitHub">↗</a></li>'
    )
