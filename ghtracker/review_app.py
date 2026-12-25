"""Answers the requests of the review page: puts together the store, the clones, and what to show."""

from __future__ import annotations

from dataclasses import dataclass

from .git import Clone, Clones, FileChange, GitError, PullRef, changes, file_lines, hunks, merge_base
from .github import DetailedPR, FetchError, Store
from .model import PullRequestState
from .render_review import render_details, render_diff, render_header, render_problem, render_review_page
from .review import Shown, with_gaps
from .triage import TriagedPR


@dataclass(frozen=True)
class PullKey:
    repo: str  # `owner/name`
    number: int

    @property
    def url(self) -> str:
        return f"https://github.com/{self.repo}/pull/{self.number}"


class ReviewError(Exception):
    """Why a part of the page can't be shown."""


class Reviews:
    def __init__(self, store: Store, clones: Clones) -> None:
        self._store = store
        self._clones = clones

    def page(self, key: PullKey, token: str) -> str:
        """The page without its diff nor description, which it asks for next: it shows at once."""
        item = self._store.snapshot().find(key.url)
        if item is None:
            cached = self._store.cached_details(key.repo, key.number)
            item = cached.item if cached else None
        return render_review_page(key.repo, key.number, item, token)

    def details(self, key: PullKey) -> dict[str, str]:
        """The header, and the description, checks and merge status, as HTML. Raises ReviewError."""
        detailed = self._read(key)
        return {"header": render_header(key.repo, key.number, detailed.item, detailed.details.state), "details": render_details(detailed)}

    def diff(self, key: PullKey) -> str:
        """The files and their diffs, as HTML. Raises ReviewError."""
        try:
            clone, shown = self._shown(key)
            files = changes(clone, shown.old, shown.new, attributes=shown.base)
            in_text = [file for file in files if not file.is_binary and not file.is_submodule]
            by_path = hunks(clone, shown.old, shown.new, in_text)
            return render_diff(shown, [(file, with_gaps(by_path.get(file.path, ()), _line_count(clone, file))) for file in files])
        except GitError as error:
            raise ReviewError(str(error)) from error

    def problem(self, key: PullKey, error: ReviewError) -> str:
        """In place of the diff."""
        return render_problem(str(error), key.url)

    def _read(self, key: PullKey) -> DetailedPR:
        try:
            return self._store.read_details(key.repo, key.number)
        except FetchError as error:
            raise ReviewError(f"Could not read it from GitHub: {error}") from error

    def _shown(self, key: PullKey) -> tuple[Clone, Shown]:
        clone = self._clones.find(key.repo)
        item = self._store.snapshot().find(key.url)
        pull = _pull_ref(item) if item else _detailed_ref(self._read(key))
        tips = self._clones.pull(clone, pull)
        base = merge_base(clone, tips.head, tips.base)
        if base == tips.head and pull.base_oid is None:
            # The base branch has it all: it was probably merged since the list was fetched.
            try:
                detailed = self._read(key)
            except ReviewError:
                detailed = None  # It is shown as changing nothing.
            if detailed is not None and detailed.details.state is not PullRequestState.OPEN:
                tips = self._clones.pull(clone, _detailed_ref(detailed))
                base = merge_base(clone, tips.head, tips.base)
        return clone, Shown(base=base, old=base, new=tips.head)


def _pull_ref(item: TriagedPR) -> PullRef:
    """Of one on the list: they're open."""
    return PullRef(number=item.pr.number, head_oid=item.pr.head_oid, base_branch=item.pr.base_ref, base_oid=None)


def _detailed_ref(detailed: DetailedPR) -> PullRef:
    details = detailed.details
    return PullRef(number=detailed.item.pr.number, head_oid=details.head_oid, base_branch=details.base_ref, base_oid=details.base_oid)


def _line_count(clone: Clone, file: FileChange) -> int:
    if file.new_oid is None or file.is_binary or file.is_submodule or not file.lines:
        return 0
    return len(file_lines(clone, file.new_oid))
