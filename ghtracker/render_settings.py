"""Renders the settings page, where you choose the repositories you follow and say what their labels mean. settings.js
reads the labels of one when you unfold them, and saves what you choose."""

from __future__ import annotations

from dataclasses import dataclass
from html import escape

from .followed import Choices
from .github.repositories import Offered
from .github.saved_labels import SavedLabels
from .issues import Meaning
from .render_list import plural


@dataclass(frozen=True)
class _Row:
    id: str  # GitHub's.
    repo: str  # `owner/name`.
    is_followed: bool
    says: str  # HTML: what is known of it.


def render_settings_page(token: str, choices: Choices, offered: Offered | None, problem: str, read: list[SavedLabels]) -> str:
    """`offered` is None when GitHub couldn't say which repositories there are, `problem` why, and `read` are the labels
    that were read of any."""
    errors = _error("The list of repositories couldn’t be read.", problem) if problem else ""
    if offered and offered.problems:
        errors += _error("Some repositories couldn’t be read.", "; ".join(offered.problems))
    if choices.unreadable:
        errors += _error("Some things are left out.", " ".join(map(str, choices.unreadable)))
    repositories = _saved_repositories(choices, read) if offered is None else _repositories(choices, offered)
    meanings = "".join(f'<option value="{meaning.value}">{escape(meaning.title)}</option>' for meaning in Meaning)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="ght-token" content="{escape(token)}">
<title>Settings</title>
<link rel="icon" href="/assets/icon.svg" type="image/svg+xml">
<link rel="stylesheet" href="/assets/style.css">
<link rel="stylesheet" href="/assets/review.css">
</head>
<body class="review">
<header id="header"><a class="back" href="/" title="Back to the list">← List</a>
  <div class="heading"><h1>Settings</h1></div></header>
<main class="settings">{errors}
<h2>Followed repositories</h2>
<p class="none">Issues and unreviewed pull requests of the repositories you follow are on your lists. You follow those you administer from the start: untick any you don’t want.</p>
<p class="none">Unfold a repository’s <strong>Labels</strong> to say what each one means. That decides which section its issues go in.</p>
<form id="add-repository" autocomplete="off">
<label for="repository">Follow another repository</label>
<input id="repository" type="text" placeholder="owner/name, or a link to it on GitHub" spellcheck="false">
<button type="submit" class="button">Follow</button>
</form>
<p class="refusal" role="alert" hidden></p>{repositories}
</main>
<template id="meanings"><option value="">No meaning</option>{meanings}</template>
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
    return _list(rows) if rows else '\n<p class="none">No repository to follow yet.</p>'


def _saved_repositories(choices: Choices, read: list[SavedLabels]) -> str:
    """Without GitHub's list: those you follow whose labels were read, which can then be said the meaning of."""
    rows = [
        _Row(saved.labels.repo_id, saved.repo, True, f"<span>{saved.labels.permission.value.title()}</span>")
        for saved in read if choices.follows(saved.labels.repo_id, saved.labels.permission)
    ]
    return f'\n<p class="none">GitHub’s list can’t be read, so only the repositories you follow whose labels were read before are listed.</p>{_list(rows)}' if rows else ""


def _list(rows: list[_Row]) -> str:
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
        f'{row.says}<a class="out" href="{url}" target="_blank" rel="noopener" aria-label="Open {repo} on GitHub">↗</a>'
        f'<details class="meanings"><summary aria-label="Labels of {repo}">Labels</summary><div></div></details></li>'
    )
