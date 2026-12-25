"""Merges your pull requests on GitHub: what to confirm first, then the merge itself."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from .drafts import Drafts
from .github import FetchError, Store
from .model import MergeMethod, MergeOptions
from .render_merge import render_merge_form
from .review_app import NotSent, PullKey
from .runs import recent_runs
from .triage import MergeStatus, TriagedPR, to_merge


class Merges:
    def __init__(self, store: Store, drafts: Drafts, runs_dir: Path) -> None:
        self._store = store
        self._drafts = drafts
        self._runs_dir = runs_dir

    def form(self, key: PullKey, head: str) -> str:
        """What to confirm, as HTML. `head` is the latest commit the page shows. Raises NotSent when it can't be merged."""
        item, options = self._read(key, head)
        return render_merge_form(item, options, self._warnings(key, item))

    def merge(self, key: PullKey, head: str, method: MergeMethod, delete_branch: bool) -> str | None:
        """Merges it, then deletes its branch if asked and it still makes sense. Returns what went wrong after the
        merge, if anything. Raises NotSent when nothing was merged."""
        item, options = self._read(key, head)
        if method not in options.methods:
            raise NotSent(f"{key.repo} doesn’t allow “{method.title}” anymore. Nothing was merged.")
        try:
            self._store.merge(item.pr.id, head, method)
        except FetchError as error:
            raise NotSent(f"GitHub refused to merge it: {error}") from error
        if delete_branch and options.deletable:
            try:
                self._store.delete_branch(options.deletable, head)
            except FetchError as error:
                return f"It was merged, but its branch {options.deletable.name} couldn’t be deleted: {str(error).rstrip('.')}."
        return None

    def _read(self, key: PullKey, head: str) -> tuple[TriagedPR, MergeOptions]:
        """The pull request as it is now on GitHub. Raises NotSent when it isn't the one you saw, or can't be merged."""
        listed = self._store.snapshot().find(key.url)
        if listed is None:
            raise NotSent("It isn’t on your list anymore. Reload the page.")
        try:
            self._store.reread_settled([listed.pr.id])
            items = self._store.snapshot().items
            item = next((item for item in items if item.pr.url == key.url), None)
            if item is None:
                raise NotSent("It was merged or closed since this page was made. Reload the page.")
            if item.pr.head_oid != head:
                raise NotSent("It has new commits since this page was made. Nothing was merged: reload the page to see them.")
            if item.pr.has_merge_queue:
                raise NotSent(f"{item.pr.base_ref} has a merge queue: merge it on GitHub.")
            if key.url not in to_merge(items):
                raise NotSent(f"It isn’t ready to be merged anymore: {_obstacle(item)}. Nothing was merged.")
            options = self._store.merge_options(item.pr)
        except FetchError as error:
            raise NotSent(f"GitHub can’t be reached: {error}") from error
        if options.stacked_on_it:
            above = " and ".join(f"#{number}" for number in options.stacked_on_it)
            raise NotSent(f"{above} {'is' if len(options.stacked_on_it) == 1 else 'are'} stacked on it: merge it on GitHub.")
        return item, options

    def _warnings(self, key: PullKey, item: TriagedPR) -> list[str]:
        warnings = []
        if item.checks_failing:
            names = ", ".join(check.name for check in item.failed_checks)
            warnings.append(f"An optional check fails{f': {names}' if names else ''}." if len(item.failed_checks) < 2 else f"Optional checks fail: {names}.")
        for run in recent_runs(self._runs_dir, datetime.now(UTC)):
            if run.is_running and run.url == key.url:
                warnings.append(f"{run.action}, by {run.agent}, is still running on it.")
        if not self._drafts.of(key.repo, key.number).is_empty:
            warnings.append("You have unsent comments on it. They are kept.")
        return warnings


def _obstacle(item: TriagedPR) -> str:
    return "another pull request is stacked on it, or it on another" if item.merge_status is MergeStatus.MERGEABLE else "; ".join(item.merge_reasons)
