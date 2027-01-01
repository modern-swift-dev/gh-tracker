"""Merges your pull requests on GitHub, alone or with those under them in their stack: what to confirm first, then the
merge itself. Also moves those left on a merged branch."""

from __future__ import annotations

from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .drafts import Drafts
from .github.command import FetchError
from .github.merging import Merging
from .github.store import Store
from .github.posting import Refused, Unanswered, Unreached
from .github.writes import Writes
from .model import Branch, MergeMethod, MergeOptions, RegisteredStack
from .render_merge import ToMerge, render_merge_form
from .review_app import PullKey, sentence
from .sending import NotSent
from .runs import recent_runs
from .triage import Merge, MergeStatus, Role, TriagedPR, merges_by_url
from .unreadable import Unreadable

_STACK_CHANGED = "Its stack changed since this page was made. Nothing was merged: reload the page."


@dataclass(frozen=True)
class _Plan:
    """A merge, as GitHub has it now."""

    pulls: tuple[TriagedPR, ...]  # Bottom first.
    options: tuple[MergeOptions, ...]  # Of each.
    above: tuple[int, ...]  # What GitHub rebases once they are merged, bottom first.
    registered: RegisteredStack | None

    @property
    def methods(self) -> tuple[MergeMethod, ...]:
        return self.options[0].methods  # They are all in one repository.

    def stays_on(self, options: MergeOptions) -> list[int]:
        """The pull requests that stay based on that branch, which is kept for them."""
        moved = {*(pull.pr.number for pull in self.pulls), *self.above}
        return [number for number in options.stacked_on_it if number not in moved]

    def deletable(self, options: MergeOptions) -> Branch | None:
        """That branch, when nothing else needs it."""
        return None if self.stays_on(options) or options.also_from_it else options.deletable


class Merges:
    def __init__(self, store: Store, merging: Merging, writes: Writes, drafts: Drafts, runs_dir: Path) -> None:
        self._store = store
        self._merging = merging
        self._writes = writes
        self._drafts = drafts
        self._runs_dir = runs_dir

    def form(self, key: PullKey, heads: Sequence[str]) -> str:
        """What to confirm, as HTML. `heads` is the latest commit of each pull request to merge, bottom first, as the page
        shows them. Raises NotSent when they can't be merged."""
        plan = self._read(key, heads)
        steps = [ToMerge(pull, branch.name if (branch := plan.deletable(options)) else None) for pull, options in zip(plan.pulls, plan.options, strict=True)]
        titles = {item.pr.number: item.pr.title for item in self._store.snapshot().items if item.pr.repo == key.repo}
        return render_merge_form(steps, plan.methods, plan.options[0].preferred, [(number, titles.get(number, "")) for number in plan.above], self._warnings(key, plan))

    def merge(self, key: PullKey, heads: Sequence[str], above: Sequence[int], base: str, method: MergeMethod, delete_branches: bool) -> str | None:
        """Merges them into `base` in one operation, then deletes their branches if asked and it still makes sense. `above` is what
        you were told is left on top of them, bottom first. Returns what went wrong after the merge, if anything.
        Raises NotSent when nothing was merged, or GitHub didn't say in time."""
        plan = self._read(key, heads)
        if method not in plan.methods:
            raise NotSent(f"{key.repo} doesn’t allow “{method.title}” anymore. Nothing was merged.")
        if (now := plan.pulls[0].pr.base_ref) != base:
            raise NotSent(f"{'It' if len(plan.pulls) == 1 else 'They'} would now be merged into {now}, not {base}. Nothing was merged: reload the page.")
        if plan.above != tuple(above):
            raise NotSent(_STACK_CHANGED)
        registered = self._register(plan)
        try:
            self._writes.merge(plan.pulls[-1].pr, method, plan.above)
        except Unreached as error:
            raise NotSent(f"GitHub can’t be reached: {sentence(str(error))} Nothing was merged.{self._forget(plan, registered)}") from error
        except Refused as error:
            raise NotSent(f"GitHub refused to merge {_those(plan)}: {sentence(str(error))}{self._forget(plan, registered)}") from error
        except Unanswered as error:
            raise NotSent(f"GitHub didn’t say whether it merged {_those(plan)}, and may still be merging. Look there before you try again.") from error
        problems = self._delete_branches(plan) if delete_branches else []
        return f"{'It was' if len(plan.pulls) == 1 else 'They were'} merged, but {' '.join(problems)}" if problems else None

    def change_base(self, key: PullKey, old: str, new: str) -> None:
        """Moves a pull request off the branch of a merged one, `old`, to the one that went into, `new`. Raises NotSent when
        it isn't moved, or GitHub didn't say."""
        item = self._store.snapshot().find(key.url)
        try:
            if item:
                self._store.reread_settled([item.pr.id])
                item = self._store.snapshot().find(key.url)
            if item is None:
                raise NotSent("It was merged or closed since this page was made. Nothing was done: reload the page.")
            if item.role is not Role.AUTHOR or item.pr.left_on is None or item.pr.left_on.is_into_deleted or (item.pr.base_ref, item.pr.left_on.into) != (old, new):
                raise NotSent("Its base branch changed since this page was made. Nothing was done: reload the page.")
        except FetchError as error:
            raise NotSent(f"GitHub can’t be reached: {error}") from error
        try:
            self._writes.change_base(item.pr, new)
        except Unreached as error:
            raise NotSent(f"GitHub can’t be reached: {error}") from error
        except Refused as error:
            raise NotSent(f"GitHub refused to change its base branch: {sentence(str(error))}") from error
        except Unanswered as error:
            raise NotSent("GitHub didn’t say whether it changed its base branch. Look there before you try again.") from error

    def _read(self, key: PullKey, heads: Sequence[str]) -> _Plan:
        """What there is to merge now on GitHub. Raises NotSent when it isn't what you saw, or can't be merged."""
        seen = merges_by_url(self._store.snapshot().items).get(key.url)
        if seen is None:
            raise NotSent("It was merged or closed since this page was made. Nothing was merged now: reload the page.")
        if len(seen.pulls) != len(heads):
            raise NotSent(_STACK_CHANGED)
        try:
            self._reread(key, seen)
            merge = self._as_seen(key, seen, heads)
            with ThreadPoolExecutor() as pool:
                options = tuple(pool.map(self._merging.merge_options, (pull.pr for pull in merge.pulls)))
            return _plan(merge, options, self._merging.registered_stack(key.repo, merge.pulls[0].pr.number))
        except FetchError as error:
            raise NotSent(f"GitHub can’t be reached: {error}") from error

    def _reread(self, key: PullKey, seen: Merge) -> None:
        """Those to merge, and those above. Without one that was closed or moved since, others can come above: they are too."""
        merge: Merge | None = seen
        known: set[str] = set()
        while merge and (unread := [item.pr.id for item in (*merge.pulls, *merge.above) if item.pr.id not in known]):
            self._store.reread_settled(unread)
            known.update(unread)
            merge = merges_by_url(self._store.snapshot().items).get(key.url)

    def _as_seen(self, key: PullKey, seen: Merge, heads: Sequence[str]) -> Merge:
        """What there is to merge, now that it was read again. Raises NotSent when it changed."""
        items = self._store.snapshot().items
        by_url = {item.pr.url: item for item in items}
        for pull, head in zip(seen.pulls, heads, strict=True):
            name, item = f"#{pull.pr.number}" if len(heads) > 1 else "It", by_url.get(pull.pr.url)
            if item is None:
                raise NotSent(f"{name} was merged or closed since this page was made. Nothing was merged now: reload the page.")
            if item.pr.head_oid != head:
                raise NotSent(f"{name} has new commits since this page was made. Nothing was merged: reload the page to see them.")
            if item.merge_status is not MergeStatus.MERGEABLE:
                raise NotSent(f"{name} isn’t ready to be merged anymore: {'; '.join(item.merge_reasons)}. Nothing was merged.")
        merge = merges_by_url(items)[key.url]
        if not merge.is_ready or [pull.pr.url for pull in merge.pulls] != [pull.pr.url for pull in seen.pulls]:
            raise NotSent(_STACK_CHANGED)
        if (bottom := merge.pulls[0].pr).has_merge_queue:
            raise NotSent(f"{bottom.base_ref} has a merge queue: merge it on GitHub.")
        return merge

    def _register(self, plan: _Plan) -> int | None:
        """Has GitHub know them as a stack, if they are one and it doesn't yet. Returns the number of the stack it made,
        if any. Raises NotSent."""
        bottom, known = plan.pulls[0].pr, plan.registered
        others = [*(pull.pr.number for pull in plan.pulls[1:]), *plan.above]
        try:
            if known is None:
                return self._writes.register_stack(bottom, others) if others else None
            if missing := [number for number in others if number not in known.pulls]:
                self._writes.add_to_stack(bottom, known, missing)
        except Unreached as error:
            raise NotSent(f"GitHub can’t be reached: {sentence(str(error))} Nothing was merged.") from error
        except Refused as error:
            raise NotSent(f"GitHub refused to stack them: {sentence(str(error))} Nothing was merged.") from error
        except Unanswered as error:
            raise NotSent("GitHub didn’t say whether it stacked them. Nothing was merged: try again.") from error
        return None

    def _forget(self, plan: _Plan, stack: int | None) -> str:
        """Removes the stack just made, if one was. Returns what to add when that fails."""
        try:
            if stack is not None:
                self._writes.unstack(plan.pulls[0].pr, stack)
        except Refused as error:
            return f" The stack made for it on GitHub couldn’t be removed: {sentence(str(error))}"
        except Unanswered:
            return " GitHub didn’t say whether it removed the stack made for it."
        return ""

    def _delete_branches(self, plan: _Plan) -> list[str]:
        """Returns why some couldn't be."""
        problems = []
        for pull, before in zip(plan.pulls, plan.options, strict=True):
            if before.deletable is None or plan.stays_on(before):
                continue  # It wasn't offered. One that another comes from since you ticked it is said below.
            try:
                now = self._merging.merge_options(pull.pr)
                if now.deletable is None:
                    continue  # GitHub did it.
                if now.stacked_on_it:
                    problems.append(f"the branch {pull.pr.head_ref} was kept: {_numbers(now.stacked_on_it)} {_is(now.stacked_on_it)} based on it.")
                elif now.also_from_it:
                    problems.append(f"the branch {pull.pr.head_ref} was kept: {_joined(now.also_from_it)} {_come(now.also_from_it)} from it too.")
                else:
                    self._writes.delete_branch(pull.pr, now.deletable)
            except Unanswered:
                problems.append(f"the branch {pull.pr.head_ref} may still be there: GitHub didn’t answer when it was to be deleted.")
            except (FetchError, Refused) as error:
                problems.append(f"the branch {pull.pr.head_ref} couldn’t be deleted: {sentence(str(error))}")
        return problems

    def _warnings(self, key: PullKey, plan: _Plan) -> list[str]:
        warnings = []
        running = [run for run in recent_runs(self._runs_dir, datetime.now(UTC)) if run.is_running]
        for pull, options in zip(plan.pulls, plan.options, strict=True):
            pr = pull.pr
            it = f"#{pr.number}" if len(plan.pulls) > 1 else "it"
            if pull.checks_failing:
                names = ", ".join(check.name for check in pull.failed_checks)
                warnings.append(f"Optional checks fail on {it}{f': {names}' if names else ''}.")
            warnings += [f"{run.action}, by {run.agent}, is still running on {it}." for run in running if run.url == pr.url]
            try:
                if not self._drafts.of(key.repo, pr.number).is_empty:
                    warnings.append(f"You have unsent comments on {it}. They are kept.")
            except Unreadable as error:
                warnings.append(f"What you wrote on {it} is kept. {error}")
            if options.also_from_it and (options.deletable or options.is_deleted_by_github):
                others = _joined(options.also_from_it)
                after = f"GitHub can delete by itself after the merge. That would close {others}" if options.is_deleted_by_github else "is kept"
                warnings.append(f"{others} {_come(options.also_from_it)} from {pr.head_ref} too, which {after}.")
            if staying := plan.stays_on(options):
                after = f"{_is(staying)} based on {pr.head_ref}, which GitHub deletes by itself after the merge. GitHub then moves {'it' if len(staying) == 1 else 'them'} to the branch merged into" if options.is_deleted_by_github else f"will still be based on {pr.head_ref}, which is kept"
                warnings.append(f"{_numbers(staying)} {_is(staying)} not merged, and {after}.")
        return warnings


def _plan(merge: Merge, options: tuple[MergeOptions, ...], registered: RegisteredStack | None) -> _Plan:
    """Raises NotSent when GitHub would merge others with them."""
    numbers = tuple(pull.pr.number for pull in merge.pulls)
    above = tuple(item.pr.number for item in merge.above)
    if registered:
        common = min(len(numbers), len(registered.pulls))
        if registered.pulls[:common] != numbers[:common]:
            raise NotSent(f"GitHub has another stack with them: {_numbers(registered.pulls)}. Merge it there.")
        left = registered.pulls[common:]
        if above[: len(left)] != left:
            above = left
    return _Plan(merge.pulls, options, above, registered)


def _those(plan: _Plan) -> str:
    return "it" if len(plan.pulls) == 1 else "them"


def _numbers(numbers: Sequence[int]) -> str:
    return _joined([f"#{number}" for number in numbers])


def _joined(names: Sequence[str]) -> str:
    return " and ".join(filter(None, (", ".join(names[:-1]), names[-1])))


def _is(numbers: Sequence[int]) -> str:
    return "is" if len(numbers) == 1 else "are"


def _come(names: Sequence[str]) -> str:
    return "comes" if len(names) == 1 else "come"
