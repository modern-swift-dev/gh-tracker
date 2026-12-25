"""Renders what merging a pull request takes: its button, and what to confirm."""

from __future__ import annotations

from collections.abc import Sequence
from html import escape

from .model import MergeMethod, MergeOptions
from .triage import TriagedPR


def merge_button(item: TriagedPR, style: str) -> str:
    """For a pull request that can be merged now. `style` is the CSS class of the page's buttons."""
    pr = item.pr
    if pr.has_merge_queue:
        return f'<a class="{style}" href="{escape(pr.url)}" target="_blank" rel="noopener" title="{escape(pr.base_ref)} has a merge queue, which gh-tracker doesn’t use">Merge on GitHub ↗</a>'
    return f'<button type="button" class="{style} merge-button" data-head="{escape(pr.head_oid)}" title="Merge #{pr.number} into {escape(pr.base_ref)}, on GitHub">Merge…</button>'


def render_merge_form(item: TriagedPR, options: MergeOptions, warnings: Sequence[str]) -> str:
    """What to confirm. merge.js shows and sends it."""
    pr = item.pr
    warned = f'<ul class="warnings">{"".join(f"<li>{escape(warning)}</li>" for warning in warnings)}</ul>' if warnings else ""
    delete = f'<p><label><input type="checkbox" name="deleteBranch" checked> Delete the branch <code>{escape(options.deletable.name)}</code> on GitHub</label></p>' if options.deletable else ""
    return f"""<form data-head="{escape(pr.head_oid)}">
  <h2>Merge #{pr.number} into <code>{escape(pr.base_ref)}</code></h2>
  <p class="merged-title">{escape(pr.title)}</p>{warned}
  <fieldset><legend>How to merge it</legend>{"".join(_method(method, method is options.preferred) for method in options.methods)}</fieldset>{delete}
  <div class="refusal" role="alert" hidden></div>
  <p class="buttons"><button type="button" class="button cancel">Not now</button><button type="submit" class="button primary">Merge on GitHub</button></p>
</form>"""


def _method(method: MergeMethod, is_picked: bool) -> str:
    return f'<label><input type="radio" name="method" value="{method.value}"{" checked" if is_picked else ""}> {method.title}</label>'
