"""Answers the requests of the review page: puts together the store, the clones, and what to show."""

from __future__ import annotations

import threading
import time
from collections import defaultdict
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace

from .git import Clone, Clones, FileChange, GitError, PullRef, changes, count_commits, file_lines, generated, hunks, is_ancestor, merge_base, search
from .github import DetailedPR, FetchError, Store
from .model import PullRequestState
from .render_review import render_details, render_diff, render_file, render_header, render_problem, render_review_page, render_search, render_unchanged
from .review import Layout, ReviewedFile, Shown, found_lines, in_reading_order, noise_of, with_gaps, within_gap
from .triage import TriagedPR


_AT_ONCE = 4  # Repositories and descriptions fetched ahead at the same time.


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
        self._prefetching = threading.Lock()

    def prefetch_in_background(self) -> None:
        """Fetches the code and the description of every pull request on the list that changed."""
        threading.Thread(target=self._prefetch, name="prefetch", daemon=True).start()

    def _prefetch(self) -> None:
        with self._prefetching:  # The last one to start sees the latest list, so it can't be skipped.
            items = self._store.snapshot().items
            pulls: defaultdict[str, list[PullRef]] = defaultdict(list)
            for item in items:
                pulls[item.pr.repo].append(_pull_ref(item))
            with ThreadPoolExecutor(max_workers=_AT_ONCE) as pool:
                for repo, its_pulls in pulls.items():
                    pool.submit(self._prefetch_code, repo, its_pulls)
                for item in items:
                    pool.submit(self._prefetch_details, item)
            self._clones.forget_others(pulls)
            self._store.prune_details({item.pr.url for item in items}, time.time())

    def _prefetch_code(self, repo: str, pulls: list[PullRef]) -> None:
        try:
            self._clones.prefetch(repo, pulls)
        except GitError:
            pass  # Opening one tries again, and says why it fails.

    def _prefetch_details(self, item: TriagedPR) -> None:
        cached = self._store.cached_details(item.pr.repo, item.pr.number)
        if cached is None or cached.details.updated_at < item.pr.updated_at:
            try:
                self._store.read_details(item.pr.repo, item.pr.number)
            except FetchError:
                pass  # Likewise.

    def page(self, key: PullKey, token: str) -> str:
        """The page without its diff, which it asks for next: it shows at once. Its description is as last read."""
        cached = self._store.cached_details(key.repo, key.number)
        item = cached.item if cached else self._store.snapshot().find(key.url)
        return render_review_page(key.repo, key.number, item, cached, token)

    def details(self, key: PullKey) -> dict[str, str]:
        """The header, and the description, checks and merge status, as HTML. Raises ReviewError."""
        detailed = self._read(key)
        return {"header": render_header(key.repo, key.number, detailed.item, detailed.details.state), "details": render_details(detailed)}

    def news(self, key: PullKey, shown: str) -> dict[str, str | int | None]:
        """Whether the pull request has commits since `shown`, the one the page shows: its latest commit, and how many
        there are, if they were fetched. Never waits for GitHub."""
        listed, cached = self._store.snapshot().find(key.url), self._store.cached_details(key.repo, key.number)
        if listed and (cached is None or cached.details.updated_at <= listed.pr.updated_at):
            head = listed.pr.head_oid
        elif cached:
            head = cached.details.head_oid
        else:
            return {"head": shown, "count": 0}
        try:
            clone = self._clones.find(key.repo)
            if is_ancestor(clone, head, shown):
                return {"head": shown, "count": 0}
            return {"head": head, "count": count_commits(clone, shown, head)}
        except GitError:
            return {"head": head, "count": None}

    def diff(self, key: PullKey, wanted: str | None = None, ignore_space: bool = False, split: bool = False) -> str:
        """The files, as HTML, and their diffs unless there is too much to read on one page: the page then asks for
        them one at a time. `wanted` is a commit it must at least have, when GitHub gave a later one than the list.
        Raises ReviewError."""
        try:
            clone, shown, problem = self._shown(key, wanted)
            shown = replace(shown, ignore_space=ignore_space, split=split)
            files = _files(clone, shown)
            layout = Layout.of(files)
            bodies = _bodies(clone, shown, [file.change for file in files if file.noise is None]) if layout is Layout.SINGLE else {}
            return render_diff(shown, files, layout, bodies, problem)
        except GitError as error:
            raise ReviewError(str(error)) from error

    def file(self, key: PullKey, shown: Shown, path: str) -> str | None:
        """One file's diff, as HTML; None when it isn't one of those that differ. Raises ReviewError."""
        try:
            clone = self._clones.find(key.repo)
            file = next((file for file in _changes(clone, shown) if file.path == path), None)
            return _bodies(clone, shown, [file])[path] if file else None
        except GitError as error:
            raise ReviewError(str(error)) from error

    def lines(self, key: PullKey, shown: Shown, path: str, start: int, count: int) -> str | None:
        """Unchanged lines a file's diff left out, as HTML, from line `start` of the new version on. None when they
        weren't. Raises ReviewError."""
        try:
            clone = self._clones.find(key.repo)
            file = next((file for file in _changes(clone, shown) if file.path == path), None)
            if file is None or file.new_oid is None:
                return None
            parts = with_gaps(hunks(clone, shown.old, shown.new, [file], shown.ignore_space)[path], _line_count(clone, file))
            gap = within_gap(parts, start, count)
            return render_unchanged(gap, file_lines(clone, file.new_oid)[start - 1 : start - 1 + gap.count], shown.split) if gap else None
        except GitError as error:
            raise ReviewError(str(error)) from error

    def search(self, key: PullKey, shown: Shown, text: str) -> str:
        """Every line of the files that differ that contains the text, on screen or not, as HTML. Raises ReviewError."""
        try:
            clone = self._clones.find(key.repo)
            files = [file.change for file in _files(clone, shown) if not file.change.is_binary and not file.change.is_submodule]
            in_new = search(clone, shown.new, [file.path for file in files if file.new_oid], text)
            in_old = search(clone, shown.old, [file.old_path for file in files if file.old_oid], text)
            named = {match.path for match in (*in_new, *in_old)}
            matching = [file for file in files if file.path in named or file.old_path in named]
            return render_search(text, found_lines(files, in_new, in_old, hunks(clone, shown.old, shown.new, matching)))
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

    def _unlisted(self, key: PullKey) -> DetailedPR:
        """What GitHub says of a pull request that isn't on the list. Once merged, its commits don't change."""
        cached = self._store.cached_details(key.repo, key.number)
        return cached if cached and cached.details.state is PullRequestState.MERGED else self._read(key)

    def _shown(self, key: PullKey, wanted: str | None) -> tuple[Clone, Shown, str | None]:
        """What to show, where it is, and why it may not be the latest."""
        clone = self._clones.find(key.repo)
        item = self._store.snapshot().find(key.url)
        pull = _pull_ref(item) if item else _detailed_ref(self._unlisted(key))
        tips = self._clones.pull(clone, replace(pull, head_oid=wanted) if wanted else pull)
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
        return clone, Shown(base=base, old=base, new=tips.head), tips.problem


def _pull_ref(item: TriagedPR) -> PullRef:
    """Of one on the list: they're open."""
    return PullRef(number=item.pr.number, head_oid=item.pr.head_oid, base_branch=item.pr.base_ref, base_oid=None)


def _detailed_ref(detailed: DetailedPR) -> PullRef:
    details = detailed.details
    return PullRef(number=detailed.item.pr.number, head_oid=details.head_oid, base_branch=details.base_ref, base_oid=details.base_oid)


def _changes(clone: Clone, shown: Shown) -> tuple[FileChange, ...]:
    return changes(clone, shown.old, shown.new, attributes=shown.base, ignore_space=shown.ignore_space)


def _files(clone: Clone, shown: Shown) -> list[ReviewedFile]:
    files = _changes(clone, shown)
    marked = generated(clone, tuple(file.path for file in files), attributes=shown.base)
    return in_reading_order([ReviewedFile(file, noise_of(file, marked.get(file.path))) for file in files])


def _bodies(clone: Clone, shown: Shown, files: Sequence[FileChange]) -> dict[str, str]:
    """The diff of each file, as HTML, by path."""
    by_path = hunks(clone, shown.old, shown.new, [file for file in files if not file.is_binary and not file.is_submodule], shown.ignore_space)
    return {file.path: render_file(file, with_gaps(by_path.get(file.path, ()), _line_count(clone, file)), shown) for file in files}


def _line_count(clone: Clone, file: FileChange) -> int:
    if file.new_oid is None or file.is_binary or file.is_submodule or not file.lines:
        return 0
    return len(file_lines(clone, file.new_oid))
