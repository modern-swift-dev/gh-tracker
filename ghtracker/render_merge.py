"""Renders what merging pull requests takes: the button, and what to confirm. Also the one that moves a pull request off
a merged branch."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from html import escape

from .model import MergeMethod
from .triage import Merge, Role, TriagedPR


@dataclass(frozen=True)
class ToMerge:
    pull: TriagedPR
    branch: str | None  # That can be deleted once it is merged.


def merge_button(merge: Merge | None, style: str) -> str:
    """Nothing when it can't be merged now. `style` is the CSS class of the page's buttons."""
    if merge is None or not merge.is_ready:
        return ""
    bottom, pr, count = merge.pulls[0].pr, merge.pulls[-1].pr, len(merge.pulls)
    if bottom.has_merge_queue:
        return f'<a class="{style}" href="{escape(pr.url)}" target="_blank" rel="noopener" title="{escape(bottom.base_ref)} has a merge queue, which gh-tracker doesn’t use">Merge on GitHub ↗</a>'
    text = f"Merge {count} PRs…" if count > 1 else "Merge…"
    those = f"#{pr.number} and everything under it" if count > 1 else f"#{pr.number}"
    heads = ",".join(pull.pr.head_oid for pull in merge.pulls)
    return f'<button type="button" class="{style} merge-button" data-heads="{escape(heads)}" title="Merge {those} into {escape(bottom.base_ref)}, on GitHub">{text}</button>'


def move_button(item: TriagedPR, style: str) -> str:
    """For one of yours left on the branch of a merged one, if the branch that one went into is still there."""
    pr = item.pr
    if item.role is not Role.AUTHOR or pr.left_on is None or pr.left_on.is_into_deleted:
        return ""
    base, into = escape(pr.base_ref), escape(pr.left_on.into)
    return f'<button type="button" class="{style} move-button" data-from="{base}" data-to="{into}" title="#{pr.left_on.number} was merged: changes the base branch of this one from {base} to {into}, on GitHub">Move to {into}…</button>'


def render_merge_form(steps: Sequence[ToMerge], methods: Sequence[MergeMethod], preferred: MergeMethod, above: Sequence[tuple[int, str]], warnings: Sequence[str]) -> str:
    """What to confirm: `steps`, bottom first, are merged; `above`, by number and title, are left. merge.js shows and
    sends it."""
    bottom, count = steps[0].pull.pr, len(steps)
    what = f"{count} pull requests" if count > 1 else f"#{bottom.number}"
    heads = ",".join(step.pull.pr.head_oid for step in steps)
    pulls = "".join(f"<li><span>#{step.pull.pr.number}</span> {escape(step.pull.pr.title)}</li>" for step in steps) if count > 1 else ""
    listed = f'<ol class="to-merge">{pulls}</ol>' if pulls else f'<p class="merged-title">{escape(bottom.title)}</p>'
    said = [*([_left(above)] if above else []), *(escape(warning) for warning in warnings)]
    warned = f'<ul class="warnings">{"".join(f"<li>{warning}</li>" for warning in said)}</ul>' if said else ""
    branches = [f"<code>{escape(step.branch)}</code>" for step in steps if step.branch]
    delete = f'<p><label><input type="checkbox" name="deleteBranches" checked> Delete the branch{"es" if len(branches) > 1 else ""} {", ".join(branches)} on GitHub</label></p>' if branches else ""
    return f"""<form data-heads="{escape(heads)}" data-above="{",".join(str(number) for number, _ in above)}" data-base="{escape(bottom.base_ref)}">
  <h2>Merge {what} into <code>{escape(bottom.base_ref)}</code></h2>
  {listed}{warned}
  <fieldset><legend>How to merge</legend>{"".join(_method(method, method is preferred) for method in methods)}</fieldset>{delete}
  <div class="refusal" role="alert" hidden></div>
  <p class="buttons"><button type="button" class="button cancel">Not now</button><button type="submit" class="button primary">Merge on GitHub</button></p>
</form>"""


def _left(above: Sequence[tuple[int, str]]) -> str:
    names = ", ".join(f"#{number}{f' {escape(title)}' if title else ''}" for number, title in above)
    one = len(above) == 1
    return (
        f"Left above: {names}. GitHub rebases {'it' if one else 'them'}, which rewrites {'its branch' if one else 'their branches'} there: "
        f"your local {'copy' if one else 'copies'} will be out of date, and {'its' if one else 'their'} checks start again."
    )


def _method(method: MergeMethod, is_picked: bool) -> str:
    return f'<label><input type="radio" name="method" value="{method.value}"{" checked" if is_picked else ""}> {method.title}</label>'
