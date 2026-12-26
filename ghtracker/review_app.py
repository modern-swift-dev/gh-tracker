"""Answers the requests of the review page: puts together the store, the clones, and what to show."""

from __future__ import annotations

import threading
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import lru_cache, partial
from itertools import accumulate
from pathlib import Path
from typing import Any

from .drafts import GENERAL_COMMENT, Draft, Drafts, place_json
from .findings import Finding, FindingsError, mark_handled, read_findings, stamp
from .git.addresses import github_repo
from .git.clones import Clones, PullRef, Tips
from .git.command import Clone, GitError, shown_path
from .git.contents import blob, blob_sizes, file_lines, search
from .git.diffs import ChangeKind, FileChange, Hunk, Whitespace, changes, generated, hunks, without_whitespace
from .git.history import commits, count_commits, is_ancestor, merge_base, touched, writers
from .git.lfs import LfsDownloads, lfs_address, lfs_pointers
from .git.submodules import submodule_addresses
from .git.worktrees import Worktrees
from .github.checks import Checks
from .github.command import FetchError
from .github.details import DetailedPR, Details
from .github.store import Store
from .github.writes import NotDone, Refused, Writes
from .model import Place, PullRequest, PullRequestState, Review, Side, Span, Thread, Verdict, ViewedState, WorkflowRun, failed_jobs, runs_of
from .moved import Move, moved_lines
from .render import review_path
from .render_review import Notice, file_key, render_became, render_details, render_diff, render_file, render_header, render_problem, render_review_page, render_search, render_submodule, render_unchanged
from .review import CommitStrip, Folder, Layout, ReviewedFile, Shown, SubmoduleUpdate, became, changes_differ, commented_lines, found_lines, in_reading_order, left_out, moved_line, noise_of, with_gaps
from .runs import recent_runs, runs_on
from .triage import Merge, Role, TriagedPR, merges_by_url, rerun_obstacle
from .whitespace import WhitespaceView


_MOST_SUBMODULE_LINES = 5000
_UNANSWERED = "GitHub didn’t answer. What you see now is what it has: try again if that isn’t what you asked for."
_NOT_FOUND = "GitHub didn’t answer, and {} can’t be found there. It may still show: look there before you send it again."
_AT_ONCE = 4  # Repositories and descriptions fetched ahead at the same time.


@dataclass(frozen=True)
class PullKey:
    repo: str  # `owner/name`
    number: int

    @property
    def url(self) -> str:
        return f"https://github.com/{self.repo}/pull/{self.number}"


class ReviewError(Exception):
    """Why a part of the page can't be shown, or a comment saved."""


@dataclass
class NotSent(Exception):
    """Why a review wasn't sent to GitHub."""

    reason: str
    pending_url: str | None = None  # The review you started there.
    new_head: str | None = None  # The pull request's latest commit, when that is why.
    is_stale: bool = False  # The page doesn't show all you wrote.


class Reviews:
    def __init__(self, store: Store, details: Details, writes: Writes, checks: Checks, clones: Clones, worktrees: Worktrees, lfs: LfsDownloads, drafts: Drafts, runs_dir: Path) -> None:
        self._store = store
        self._details = details
        self._writes = writes
        self._checks = checks
        self._clones = clones
        self._worktrees = worktrees
        self._lfs = lfs
        self._drafts = drafts
        self._runs_dir = runs_dir
        self._saving = threading.Lock()  # A page asks for what you wrote right after the last one saved it.
        self._handling = threading.Lock()
        self._prefetching = threading.Lock()
        self._rerunning = threading.Lock()  # Guards the next one.
        self._reran: set[tuple[int, int]] = set()  # Each workflow run re-run, and its attempt then.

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
            now = datetime.now(UTC)
            self._worktrees.forget_old({run.workdir for run in recent_runs(self._runs_dir, now) if run.is_running}, now.timestamp())
            self._clones.forget_others(pulls, now.timestamp())
            self._lfs.forget_old(now.timestamp())
            self._details.prune({item.pr.url for item in items}, now.timestamp())

    def _prefetch_code(self, repo: str, pulls: list[PullRef]) -> None:
        try:
            self._clones.prefetch(repo, pulls)
        except GitError:
            pass  # Opening one tries again, and says why it fails.

    def _prefetch_details(self, item: TriagedPR) -> None:
        cached = self._details.cached(item.pr.repo, item.pr.number)
        if cached is None or cached.details.updated_at < item.pr.updated_at:
            try:
                self._details.read(item.pr.repo, item.pr.number)
            except FetchError:
                pass  # Likewise.

    def workdir(self, item: TriagedPR) -> Path:
        """Where an agent works on it. Raises GitError."""
        return self._worktrees.workdir(item.pr.repo, _pull_ref(item))

    def page(self, key: PullKey, token: str) -> str:
        """The page without its diff, which it asks for next: it shows at once. Its description is as last read."""
        item, cached = self._known(key)
        return render_review_page(key.repo, key.number, item, cached, token, is_cloning=self._clones.is_new(key.repo), merge=self._merge(key))

    def details(self, key: PullKey) -> dict[str, str]:
        """The header, and the description, checks and merge status, as HTML. Raises ReviewError."""
        detailed = self._read(key)
        return {"header": render_header(key.repo, key.number, detailed.item, detailed.details.state, self._merge(key)), "details": render_details(detailed)}

    def _merge(self, key: PullKey) -> Merge | None:
        return merges_by_url(self._store.snapshot().items).get(key.url)

    def news(self, key: PullKey, shown: str) -> dict[str, str | int | None]:
        """Whether the pull request changed since `shown`, the commit the page shows: its latest commit, and how many
        more it has, if they were fetched. Never waits for GitHub."""
        listed, cached = self._store.snapshot().find(key.url), self._details.cached(key.repo, key.number)
        if listed and (cached is None or cached.details.updated_at <= listed.pr.updated_at):
            head = listed.pr.head_oid
        elif cached:
            head = cached.details.head_oid
        else:
            return {"head": shown, "count": 0}
        try:
            clone = self._clones.find(key.repo)
            # The page can show a later commit than the list has, or one that a force-push dropped since.
            if head == shown or (is_ancestor(clone, head, shown) and self._clones.head(clone, key.number) != head):
                return {"head": shown, "count": 0}
            return {"head": head, "count": count_commits(clone, shown, head)}
        except GitError:
            return {"head": head, "count": None}

    def diff(self, key: PullKey, wanted: str | None = None, picked: tuple[str, str] | None = None, *, since_review: bool = False, whitespace: WhitespaceView = WhitespaceView(), split: bool = False, tree: bool = False) -> str:
        """The files, as HTML, and their diffs unless there is too much to read on one page: the page then asks for
        them one at a time, as for submodules, which may need fetching. `wanted` is the commit it ends at, the latest by
        default, and `picked` the first and last commits to narrow it to; `since_review`, to what changed since you last
        reviewed it. Raises ReviewError."""
        try:
            clone, item, tips, base = self._opened(key, wanted)
            whole, problem = Shown(base=base, old=base, new=tips.head), tips.problem
            review = item.unseen_commits.last_review if item.unseen_commits else None
            notices = [Notice("Its latest commits could not be fetched: this is as last fetched.", problem)] if problem else []
            strip = replace(CommitStrip.of(commits(clone, (whole.base,), whole.new)), is_reviewed=review is not None)
            shown = replace(whole, whitespace=whitespace, split=split, tree=tree)
            try:
                if since_review:
                    shown = self._since(clone, key.number, review, tips, shown)
                    strip = replace(strip, is_since_review=True)
                elif picked:
                    strip, shown = _narrowed(clone, shown, strip.pick(*picked))
            except ReviewError as error:
                notices.append(Notice("This is the whole diff.", str(error)))
            if (address := lfs_address(clone, whole.new)) != (used := lfs_address(clone, whole.base)):
                notices.append(Notice("It changes where Git LFS files come from.", f"{used or 'GitHub'} becomes {address or 'GitHub'}, which gh-tracker doesn’t use."))
            before, after = submodule_addresses(clone, whole.base), submodule_addresses(clone, whole.new)
            for path, address in after.items():
                if path not in before:
                    notices.append(Notice("It adds a submodule.", f"{path} comes from {address}, which gh-tracker doesn’t fetch."))
                elif before[path] != address:
                    notices.append(Notice("It changes where a submodule comes from.", f"For {path}, {before[path]} becomes {address}, which gh-tracker doesn’t use."))
            files = _files(clone, shown)
            for change in (file.change for file in files):
                if change.is_submodule and change.old_oid is None and change.path not in after:
                    notices.append(Notice("It adds a submodule.", f"{shown_path(change.path)} doesn’t say where it comes from."))
            layout = Layout.of(files)
            bodies = _bodies(key, clone, shown, [file.change for file in files if file.noise is None and not file.change.is_submodule]) if layout is Layout.SINGLE else {}
            return render_diff(shown, files, layout, bodies, strip, whole.new, notices)
        except GitError as error:
            raise ReviewError(str(error)) from error

    def file(self, key: PullKey, shown: Shown, path: str) -> str | None:
        """One file's diff, as HTML; None when it isn't one of those that differ. Raises ReviewError."""
        try:
            clone = self._clones.find(key.repo)
            file = next((file for file in _changes(clone, shown) if file.path == path), None)
            if file is None:
                return None
            return self._submodule(clone, shown, file) if file.is_submodule else _bodies(key, clone, shown, _counted(clone, shown, [file]))[path]
        except GitError as error:
            raise ReviewError(str(error)) from error

    def _submodule(self, clone: Clone, shown: Shown, file: FileChange) -> str:
        """The commits and the code its new version brings in, as HTML, or why they aren't shown."""
        if file.old_oid is None or file.new_oid is None or file.old_mode != file.new_mode:
            return render_submodule(file, None, "")
        address, latest = (submodule_addresses(clone, commit).get(path) for commit, path in ((shown.base, file.old_path), (shown.new, file.path)))
        if address is None:
            return render_submodule(file, None, "The base branch doesn’t say where it comes from.")
        if latest != address:
            return render_submodule(file, None, "The pull request changes where it comes from, so it isn’t fetched.")
        repo = github_repo(address, clone.repo)
        if repo is None:
            return render_submodule(file, None, f"It isn’t on GitHub, but at {address}.")
        try:
            inner = self._clones.submodule(repo, file.old_oid, file.new_oid)
            files = changes(inner, file.old_oid, file.new_oid, attributes=file.old_oid)
            readable = [inside for inside in files if not inside.is_binary and not inside.is_submodule]
            lines = accumulate(inside.lines for inside in readable)
            its_hunks = hunks(inner, file.old_oid, file.new_oid, [inside for inside, total in zip(readable, lines) if total <= _MOST_SUBMODULE_LINES])
            update = SubmoduleUpdate(repo, commits(inner, (file.old_oid,), file.new_oid), count_commits(inner, file.new_oid, file.old_oid), files, its_hunks)
        except GitError as error:
            return render_submodule(file, None, f"{repo} can’t be read. {error}")
        return render_submodule(file, update, "")

    def lines(self, key: PullKey, shown: Shown, path: str, start: int, count: int) -> str | None:
        """Unchanged lines a file's diff left out, as HTML, from line `start` of the new version on. None when they
        weren't. Raises ReviewError."""
        try:
            clone = self._clones.find(key.repo)
            file = next((file for file in _changes(clone, shown) if file.path == path), None)
            if file is None or not file.has_lines or file.old_oid is None or file.new_oid is None:
                return None
            old_lines, new_lines = file_lines(clone, file.old_oid), file_lines(clone, file.new_oid)
            lines = left_out(with_gaps(_shown_hunks(clone, shown, [file])[path], len(new_lines)), old_lines, new_lines, start, count)
            return None if lines is None else render_unchanged(lines, shown.split)
        except GitError as error:
            raise ReviewError(str(error)) from error

    def content(self, key: PullKey, shown: Shown, path: str, side: Side) -> tuple[str, bytes] | None:
        """One version of a file, and its name. None when it isn't one of those that differ, or has no such version.
        Raises ReviewError."""
        try:
            clone = self._clones.find(key.repo)
            file = next((file for file in _changes(clone, shown) if file.path == path), None)
            if file is None or file.is_submodule:
                return None
            name, oid = (file.old_path, file.old_oid) if side is Side.OLD else (file.path, file.new_oid)
            if oid is None:
                return None
            pointer = lfs_pointers(clone, [oid]).get(oid)
            return name, self._lfs.content(clone, pointer, shown.base) if pointer else blob(clone, oid)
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

    def commits(self, key: PullKey, shown: Shown, path: str) -> dict[str, list[str]]:
        """The commits that touched one file. `shown` is the whole diff. Raises ReviewError."""
        try:
            clone = self._clones.find(key.repo)
            names = {name for file in _changes(clone, shown) if path in (file.path, file.old_path) for name in (file.path, file.old_path)} | {path}
            files = touched(clone, tuple(commit.oid for commit in commits(clone, (shown.base,), shown.new)))
            return {"commits": [commit for commit, its_files in files.items() if names & its_files]}
        except GitError as error:
            raise ReviewError(str(error)) from error

    def writer(self, key: PullKey, shown: Shown, path: str, side: Side, line: int) -> dict[str, str]:
        """The commit of the pull request that wrote a line; empty when the line is older. Raises ReviewError."""
        try:
            clone = self._clones.find(key.repo)
            file = next((file for file in _changes(clone, shown) if file.path == path), None)
            commit, name = (shown.new, path) if side is Side.NEW else (shown.old, file.old_path if file else path)
            base = shown.old_base if side is Side.OLD and shown.old_base else shown.base
            own = {commit.oid: commit for commit in commits(clone, (base,), commit)}
            by_line = writers(clone, base, commit, name) if own else ()
            if not 1 <= line <= len(by_line) or (found := own.get(by_line[line - 1])) is None:
                return {}
            return {"commit": found.oid, "title": found.title, "author": found.author, "date": found.authored_at.isoformat()}
        except GitError as error:
            raise ReviewError(str(error)) from error

    def became(self, key: PullKey, shown: Shown) -> dict[str, str]:
        """What the lines of each outdated thread became in `shown`, the whole diff the page shows, as HTML, by thread.
        Those on the old version of a file, or on a whole file, aren't there. Raises ReviewError."""
        threads = [thread for thread in (self._details.cached(key.repo, key.number) or self._read(key)).details.threads if thread.is_outdated]
        with ThreadPoolExecutor(max_workers=_AT_ONCE) as pool:
            answers = pool.map(partial(self._became, key, shown), threads)
        return {thread.id: html for thread, html in zip(threads, answers) if html is not None}

    def _became(self, key: PullKey, shown: Shown, thread: Thread) -> str | None:
        span, commit = thread.first_span, thread.first_commit
        if span is None or Side.OLD in (span.start.side, span.end.side):
            return None
        gone = "GitHub no longer has the commit it was written on."
        if commit is None:
            return render_became(thread, gone)
        try:
            clone = self._clones.find(key.repo)
            self._clones.fetch_commit(clone, key.number, commit)
        except GitError as error:
            return render_became(thread, gone if "not our ref" in str(error) else f"The commit it was written on could not be fetched: {error}")
        try:
            base = merge_base(clone, commit, shown.base)
            names = frozenset(name for whole in (Shown(base, base, commit), shown) for file in _changes(clone, whole) for name in (file.path, file.old_path))
            # Only among the files it changes: its base branch can have changed many others.
            since = changes(clone, commit, shown.new, attributes=shown.base, among=names)
            file = next((file for file in since if file.old_path == thread.path), None) or next((file for file in since if file.path == thread.path), None)
            if file is None:
                return render_became(thread, "These lines are still the same.") if thread.path in names else None
            if file.kind is ChangeKind.DELETED:
                return render_became(thread, "The file was deleted since.")
            if not file.has_lines:
                return None
            return render_became(thread, became(hunks(clone, commit, shown.new, [file])[file.path], span.start.line, span.end.line))
        except GitError as error:
            return render_became(thread, f"What became of it can’t be read: {error}")

    def viewed(self, key: PullKey) -> dict[str, Any]:
        """The files you marked as viewed on GitHub, and those that changed since you did. Raises ReviewError."""
        try:
            states = self._details.viewed(key.repo, key.number)
        except FetchError as error:
            raise ReviewError(f"Which files you viewed couldn’t be read from GitHub: {error}") from error
        return {name: [file_key(path) for path, state in states.items() if state is wanted] for name, wanted in (("viewed", ViewedState.VIEWED), ("changed", ViewedState.DISMISSED))}

    def mark_viewed(self, key: PullKey, path: str, is_viewed: bool) -> None:
        """Raises NotSent."""
        try:
            self._writes.mark_viewed(self._pull(key), path, is_viewed)
        except NotDone as error:
            raise _not_sent(error, _UNANSWERED) from error

    def drafts(self, key: PullKey, shown: Shown | None) -> dict[str, Any]:
        """What you wrote and haven't sent: with the whole diff the page shows, on its lines, or lost when they changed."""
        with self._saving:
            drafts = self._drafts.of(key.repo, key.number)
        comments = []
        for draft in drafts.comments:
            carried = self._carried(key, draft, shown) if shown else draft
            at = carried or draft
            comments.append({"id": at.id, "file": file_key(at.path), "name": shown_path(at.path), "body": at.body, "isLost": carried is None} | _place_json(at))
        return {"texts": dict(drafts.texts), "comments": comments}

    def _carried(self, key: PullKey, draft: Draft, shown: Shown) -> Draft | None:
        """The comment on another version of the pull request, whose whole diff is `shown`. None when the lines it is on
        changed, or aren't in that diff."""
        if (draft.base, draft.commit) == (shown.base, shown.new):
            return draft
        try:
            clone = self._clones.find(key.repo)
            self._clones.fetch_commit(clone, key.number, draft.commit)  # A force-push can have dropped it.
            then, now = _changes(clone, Shown(draft.base, draft.base, draft.commit)), _changes(clone, shown)
            names = frozenset(name for file in (*then, *now) for name in (file.path, file.old_path))
            in_new, in_old = (changes(clone, old, new, attributes=shown.base, among=names) for old, new in ((draft.commit, shown.new), (draft.base, shown.base)))
            path = next((file.path for file in in_new if file.old_path == draft.path), draft.path)
            file = next((file for file in now if file.path == path), None)
            if file is None:
                return None
            carried = replace(draft, path=path, base=shown.base, commit=shown.new)
            if draft.span is None:
                return carried
            if file.is_binary or file.is_submodule:
                return None
            old_path = next(file.old_path for file in then if file.path == draft.path)

            def moved(place: Place) -> int | None:
                files, name, old, new = (in_new, draft.path, draft.commit, shown.new) if place.side is Side.NEW else (in_old, old_path, draft.base, shown.base)
                change = next((file for file in files if file.old_path == name), None)
                if change is None:
                    return place.line
                return None if change.is_binary else moved_line(hunks(clone, old, new, [change])[change.path], place.line)

            start, end = moved(draft.span.start), moved(draft.span.end)
            if start is None or end is None:
                return None
            span = Span(Place(draft.span.start.side, start), Place(draft.span.end.side, end))
            found = commented_lines(hunks(clone, shown.old, shown.new, [file])[path], span)
            return replace(carried, span=found[0]) if found and found[1] == draft.code else None
        except GitError:
            return None  # Its commit can't be read anymore.

    def save_draft(self, key: PullKey, id: str, shown: Shown, path: str, span: Span | None, body: str) -> dict[str, Any]:
        """Keeps a comment, written on the whole diff `shown`, or deletes it when its text is empty. Returns where it is.
        Once it is there, it only moves with its lines, to `shown`. Raises ReviewError when GitHub wouldn't take one
        there."""
        with self._saving:
            draft = next((draft for draft in self._drafts.of(key.repo, key.number).comments if draft.id == id), None)
            draft = replace(self._carried(key, draft, shown) or draft, body=body) if draft else self._new_draft(key, id, shown, path, span, body)
            if body.strip():
                self._drafts.save(key.repo, key.number, self._title(key), draft)
            else:
                self._drafts.delete(key.repo, key.number, id)
        return _place_json(draft)

    def findings(self, key: PullKey, shown: Shown, seen: str) -> dict[str, Any]:
        """What agents found and you haven't kept or discarded, on the lines of the whole diff the page shows, or lost
        when it doesn't have them. And the files that can't be read. Neither when nothing changed since the answer whose
        stamp is `seen`."""
        runs = runs_on(self._runs_dir, key.url)
        now = " ".join(stamp(run.findings) for run in runs)
        if now == seen:
            return {"stamp": now}
        found, problems = [], []
        for run in runs:
            try:
                findings = read_findings(run.findings)
            except FindingsError as error:
                problems.append({"agent": run.agent, "path": str(run.findings), "reason": str(error)})
                continue
            with ThreadPoolExecutor(max_workers=_AT_ONCE) as pool:
                drafts = pool.map(partial(self._found_on, key, shown), findings)
            for finding, draft in zip(findings, drafts):
                path = draft.path if draft else finding.path
                about = {"id": finding.id, "file": file_key(path), "name": shown_path(path), "body": finding.text, "severity": finding.severity.value, "agent": run.agent}
                found.append(about | {"line": finding.line, "commit": shown.new if draft else finding.commit, "madeOn": finding.commit, "isLost": draft is None} | _lines_json(draft.span if draft else None, ()))
        return {"stamp": now, "findings": found, "problems": problems}

    def handle_finding(self, key: PullKey, id: str) -> None:
        """It isn't shown again: you kept or discarded it."""
        with self._handling:
            for run in runs_on(self._runs_dir, key.url):
                if run.findings.exists():
                    mark_handled(run.findings, id)

    def _found_on(self, key: PullKey, shown: Shown, finding: Finding) -> Draft | None:
        """The comment it makes on what the page shows. None when the diff doesn't have its line, then or now."""
        try:
            clone = self._clones.find(key.repo)
            self._clones.fetch_commit(clone, key.number, finding.commit)
            base = merge_base(clone, finding.commit, shown.base)
            place = Place(Side.NEW, finding.line) if finding.line is not None else None
            draft = self._new_draft(key, finding.id, Shown(base, base, finding.commit), finding.path, Span(place, place) if place else None, finding.text)
        except (GitError, ReviewError):
            return None
        return self._carried(key, draft, shown)

    def _new_draft(self, key: PullKey, id: str, shown: Shown, path: str, span: Span | None, body: str) -> Draft:
        try:
            clone = self._clones.find(key.repo)
            file = next((file for file in _changes(clone, shown) if file.path == path), None)
            if file is None:
                raise ReviewError("The pull request doesn’t change that file.")
            if span is None:
                return Draft(id, path, None, body, shown.base, shown.new, ())
            its_hunks = () if file.is_binary or file.is_submodule else hunks(clone, shown.old, shown.new, [file])[path]
        except GitError as error:
            raise ReviewError(str(error)) from error
        if (found := commented_lines(its_hunks, span)) is None:
            raise ReviewError("GitHub only takes comments on the changed lines and the 3 around them, and not across lines left out.")
        return Draft(id, path, found[0], body, shown.base, shown.new, found[1])

    def save_text(self, key: PullKey, about: str, text: str, was: Collection[str]) -> None:
        """Keeps the summary of your review, a general comment, or a reply, in the place of one of `was`. Raises
        ReviewError when there is another."""
        if not self._drafts.save_text(key.repo, key.number, self._title(key), about, text, was):
            raise ReviewError("You changed this text in another tab. Copy what you need from here, then reload the page.")

    def reply(self, key: PullKey, thread: str, comment: int, body: str) -> None:
        """Sends a reply to the thread that comment started. Raises NotSent, and keeps it."""
        self._say(key, thread, body, partial(self._writes.reply, self._pull(key), thread, comment))

    def comment(self, key: PullKey, body: str) -> None:
        """Sends a general comment. Raises NotSent, and keeps it."""
        self._say(key, GENERAL_COMMENT, body, partial(self._writes.comment, self._pull(key)))

    def _say(self, key: PullKey, about: str, body: str, send: Callable[[str], None]) -> None:
        """Keeps it until it is sent."""
        if not body.strip():
            raise NotSent("Write something first.")
        self._drafts.save_text(key.repo, key.number, self._title(key), about, body)
        try:
            send(body)
        except NotDone as error:
            raise _not_sent(error, _NOT_FOUND.format("what you wrote")) from error
        self._drafts.save_text(key.repo, key.number, "", about, "", was=(body,))

    def resolve(self, key: PullKey, thread: str, is_resolved: bool) -> None:
        """Raises NotSent."""
        try:
            self._writes.resolve(self._pull(key), thread, is_resolved)
        except NotDone as error:
            raise _not_sent(error, _UNANSWERED) from error

    def ask_again(self, item: TriagedPR, logins: Sequence[str]) -> None:
        """Asks those reviewers for another review. Raises NotSent."""
        try:
            self._writes.ask_again(item.pr, logins)
        except NotDone as error:
            raise _not_sent(error, _UNANSWERED) from error

    def log(self, key: PullKey, job: int) -> dict[str, str]:
        """Why a GitHub Actions job of the pull request's repository failed. Raises ReviewError."""
        try:
            return {"log": self._checks.why_it_failed(key.repo, job)}
        except FetchError as error:
            raise ReviewError(str(error)) from error

    def rerun(self, key: PullKey) -> str | None:
        """Re-runs the failed jobs of every GitHub Actions workflow that failed on the latest commit. Returns what GitHub
        refused or didn't answer about, if some of it. Raises NotSent when nothing is known to be re-run."""
        pr = self._pull(key)
        with self._rerunning:
            try:
                jobs = failed_jobs(self._checks.all(pr.id))
            except FetchError as error:
                raise NotSent(f"GitHub can’t be reached: {error}") from error
            failed = runs_of(jobs)
            if not failed:
                raise NotSent("None of its failing checks is from GitHub Actions anymore. Reload the page.")
            if obstacle := rerun_obstacle(failed):
                raise NotSent(obstacle)
            if not (runs := [run for run in failed if (run.id, run.attempt) not in self._reran]):
                raise NotSent("They were re-run already. GitHub is about to show them as running.")
            self._reran |= {(run.id, run.attempt) for run in runs}
        problems = self._writes.rerun(pr, [job for job in jobs if job.run in runs])
        with self._rerunning:
            self._reran -= {(run.id, run.attempt) for run in problems}
        said = [f"GitHub refused to re-run {run.workflow}: {error}" for run, error in problems.items() if isinstance(error, Refused)]
        if unanswered := [run.workflow for run, error in problems.items() if not isinstance(error, Refused)]:
            said.append(f"GitHub didn’t say whether it re-ran {', '.join(unanswered)}: {'its' if len(unanswered) == 1 else 'their'} checks show it.")
        text = " ".join(map(sentence, said)) if len(said) > 1 else "".join(said)
        if len(problems) == len(runs):
            raise NotSent(text)
        return text or None

    def send(self, key: PullKey, verdict: Verdict, summary: str, seen: Mapping[str, str], shown: Shown, despite_new_commits: bool) -> None:
        """Sends your review to GitHub, with the comments you wrote, on the commit that `shown`, the whole diff, ends at.
        `seen` is the text of those the page shows, by id. Raises NotSent, and keeps everything you wrote."""
        try:
            detailed = self._details.read(key.repo, key.number)
        except FetchError as error:
            raise NotSent(f"GitHub can’t be reached: {error}") from error
        details = detailed.details
        if details.pending_review_url:
            raise NotSent("You have a review that isn’t finished on GitHub, which only takes one at a time. Finish or discard it there first.", pending_url=details.pending_review_url)
        if detailed.item.role is Role.AUTHOR and verdict is not Verdict.COMMENT:
            raise NotSent("GitHub doesn’t let you approve your own pull request, or request changes on it.")
        comments = self._drafts.of(key.repo, key.number).comments
        if {draft.id: draft.body for draft in comments} != seen:
            raise NotSent("Your comments changed, maybe in another tab. They are all here now: read them over, then send again.", is_stale=True)
        if not summary.strip() and not comments and verdict is not Verdict.APPROVE:
            raise NotSent("Write a summary or a comment first: only an approval can go without.")
        if details.head_oid != shown.new and not despite_new_commits:
            raise NotSent("It got new commits since the ones you see.", new_head=details.head_oid)
        placed = [carried for draft in comments if (carried := self._carried(key, draft, shown))]
        if lost := len(comments) - len(placed):
            raise NotSent(f"{lost} of your comments {'is' if lost == 1 else 'are'} on lines that changed since. Place them again, move them to the summary or delete them first.")
        try:
            self._writes.review(detailed.item.pr, verdict, summary, shown.new, placed)
        except NotDone as error:
            raise _not_sent(error, _NOT_FOUND.format("your review")) from error
        self._drafts.forget_sent(key.repo, key.number, summary, comments)

    def problem(self, key: PullKey, error: ReviewError) -> str:
        """In place of the diff."""
        return render_problem(str(error), key.url)

    def _known(self, key: PullKey) -> tuple[TriagedPR | None, DetailedPR | None]:
        """What was already read of it, from its own page or the list."""
        cached = self._details.cached(key.repo, key.number)
        return cached.item if cached else self._store.snapshot().find(key.url), cached

    def _pull(self, key: PullKey) -> PullRequest:
        """Raises NotSent."""
        item, _ = self._known(key)
        try:
            return (item or self._read(key).item).pr
        except ReviewError as error:
            raise NotSent(str(error)) from error

    def _title(self, key: PullKey) -> str:
        item, _ = self._known(key)
        return item.pr.title if item else ""

    def _read(self, key: PullKey) -> DetailedPR:
        try:
            return self._details.read(key.repo, key.number)
        except FetchError as error:
            raise ReviewError(f"Could not read it from GitHub: {error}") from error

    def _unlisted(self, key: PullKey) -> DetailedPR:
        """What GitHub says of a pull request that isn't on the list. Once merged, its commits don't change."""
        cached = self._details.cached(key.repo, key.number)
        return cached if cached and cached.details.state is PullRequestState.MERGED else self._read(key)

    def _since(self, clone: Clone, number: int, review: Review | None, tips: Tips, shown: Shown) -> Shown:
        """What the pull request changed since that review. Raises ReviewError when that can't be told."""
        if review is None:
            raise ReviewError("You haven’t reviewed this pull request.")
        gone = "GitHub no longer has the commit you last reviewed."
        if review.commit_oid is None:
            raise ReviewError(gone)
        try:
            self._clones.fetch_commit(clone, number, review.commit_oid)
        except GitError as error:
            raise ReviewError(gone if "not our ref" in str(error) else f"The commit you last reviewed could not be fetched: {error}") from error
        return replace(shown, old=review.commit_oid, old_base=merge_base(clone, review.commit_oid, tips.base))

    def _opened(self, key: PullKey, wanted: str | None) -> tuple[Clone, TriagedPR, Tips, str]:
        """The clone it is in, its commits up to `wanted`, or all of them, and where it starts from its base branch."""
        item = self._store.snapshot().find(key.url)
        if item:
            pull = _pull_ref(item)
        else:
            unlisted = self._unlisted(key)
            item, pull = unlisted.item, _detailed_ref(unlisted)
        clone = self._clones.find_or_make(key.repo)
        tips = self._clones.pull_at(clone, pull, wanted) if wanted else self._clones.pull(clone, pull)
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
        return clone, item, tips, base


def sentence(text: str) -> str:
    return text if text.endswith(".") else text + "."


def _not_sent(error: NotDone, unanswered: str) -> NotSent:
    """What the page says: GitHub's reason when it refused, or `unanswered`."""
    return NotSent(f"GitHub refused it: {error}" if isinstance(error, Refused) else unanswered)


def _lines_json(span: Span | None, code: Sequence[str]) -> dict[str, Any]:
    return {"start": place_json(span.start) if span else None, "end": place_json(span.end) if span else None, "code": code}


def _place_json(draft: Draft) -> dict[str, Any]:
    return _lines_json(draft.span, draft.code) | {"base": draft.base, "commit": draft.commit}


def _pull_ref(item: TriagedPR) -> PullRef:
    """Of one on the list: they're open."""
    return PullRef(number=item.pr.number, head_oid=item.pr.head_oid, base_branch=item.pr.base_ref, base_oid=None)


def _detailed_ref(detailed: DetailedPR) -> PullRef:
    details = detailed.details
    return PullRef(number=detailed.item.pr.number, head_oid=details.head_oid, base_branch=details.base_ref, base_oid=details.base_oid)


def _narrowed(clone: Clone, shown: Shown, strip: CommitStrip) -> tuple[CommitStrip, Shown]:
    """The diff of the commits picked. Raises ReviewError when they have none."""
    if not strip.picked:
        raise ReviewError("The commits picked are not in the pull request, or no longer.")
    first, last = strip.picked[0], strip.picked[-1]
    if not is_ancestor(clone, first.oid, last.oid):
        raise ReviewError("The commits picked are on two branches merged later, so nothing has the changes of both and no others.")
    return strip, replace(shown, old=first.parents[0] if first.parents else shown.base, new=last.oid)


def _changes(clone: Clone, shown: Shown) -> tuple[FileChange, ...]:
    """The files that differ. Between two of its commits, those only changed by merging the base branch are left out."""
    if shown.is_whole:
        return changes(clone, shown.old, shown.new, attributes=shown.base)
    if shown.old_base:
        return _changed_since(clone, shown, shown.old_base)
    by_commit = touched(clone, tuple(commit.oid for commit in commits(clone, (shown.old, shown.base), shown.new)))
    return changes(clone, shown.old, shown.new, attributes=shown.base, among=frozenset[str]().union(*by_commit.values()))


@lru_cache(maxsize=16)
def _changed_since(clone: Clone, shown: Shown, old_base: str) -> tuple[FileChange, ...]:
    """The files that differ because the pull request changes them otherwise than it did, not because its base branch did."""
    then, now = (changes(clone, base, commit, attributes=shown.base) for base, commit in ((old_base, shown.old), (shown.base, shown.new)))
    by_path_then, by_path_now = ({file.path: file for file in files} for files in (then, now))
    names = frozenset(path for file in (*then, *now) for path in (file.path, file.old_path))
    differing = changes(clone, shown.old, shown.new, attributes=shown.base, among=names)
    hunks_then = hunks(clone, old_base, shown.old, [by_path_then[file.old_path] for file in differing if file.old_path in by_path_then])
    hunks_now = hunks(clone, shown.base, shown.new, [by_path_now[file.path] for file in differing if file.path in by_path_now])
    return tuple(
        file for file in differing
        if changes_differ(by_path_then.get(file.old_path), by_path_now.get(file.path), hunks_then.get(file.old_path, ()), hunks_now.get(file.path, ()))
    )


def _by_whitespace(shown: Shown, files: Sequence[FileChange]) -> dict[Whitespace, tuple[FileChange, ...]]:
    """Those with lines to show, by what is hidden in them: Git takes one choice at a time. One that became another kind
    of file shows everything: all of it was removed, then added."""
    result: defaultdict[Whitespace, list[FileChange]] = defaultdict(list)
    for file in files:
        if file.has_lines:
            result[Whitespace(0) if file.kind is ChangeKind.TYPE_CHANGED else shown.whitespace.hidden_in(file.path)].append(file)
    return {hidden: tuple(its_files) for hidden, its_files in result.items()}


def _counted(clone: Clone, shown: Shown, files: Sequence[FileChange]) -> list[FileChange]:
    """The same files, with the lines that are shown counted, and no others."""
    hidden_in = tuple((hidden, its_files) for hidden, its_files in _by_whitespace(shown, files).items() if hidden)
    counted = without_whitespace(clone, shown.old, shown.new, hidden_in) if hidden_in else {}
    return [counted.get(file.path, file) for file in files]


def _shown_hunks(clone: Clone, shown: Shown, files: Sequence[FileChange]) -> dict[str, tuple[Hunk, ...]]:
    return {path: its_hunks for hidden, its_files in _by_whitespace(shown, files).items() for path, its_hunks in hunks(clone, shown.old, shown.new, its_files, hidden).items()}


@lru_cache(maxsize=16)
def _moves(clone: Clone, shown: Shown) -> dict[str, dict[Place, Move]]:
    """The lines that only moved, by file. It takes the whole diff, even to show one file."""
    return moved_lines(_shown_hunks(clone, shown, [file.change for file in _files(clone, shown) if file.noise is None]))


def _files(clone: Clone, shown: Shown) -> list[ReviewedFile]:
    files = _counted(clone, shown, _changes(clone, shown))
    marked = generated(clone, tuple(file.path for file in files), attributes=shown.base)
    reviewed = [ReviewedFile(file, noise_of(file, marked.get(file.path))) for file in files]
    return Folder.tree(reviewed).in_order() if shown.tree else in_reading_order(reviewed)


def _bodies(key: PullKey, clone: Clone, shown: Shown, files: Sequence[FileChange]) -> dict[str, str]:
    """The diff of each file, as HTML, by path."""
    by_path = _shown_hunks(clone, shown, files)
    contents = {oid for file in files if not file.is_submodule for oid in (file.old_oid, file.new_oid) if oid}
    pointers = lfs_pointers(clone, contents)
    sizes = blob_sizes(clone, contents) | {oid: pointer.size for oid, pointer in pointers.items()}
    review = review_path(key.repo, key.number)
    moves = _moves(clone, replace(shown, split=False, tree=False))  # The same however it is laid out.
    return {file.path: render_file(file, with_gaps(by_path.get(file.path, ()), _line_count(clone, file)), shown, review, sizes, frozenset(pointers), moves.get(file.path, {})) for file in files}


def _line_count(clone: Clone, file: FileChange) -> int:
    if file.new_oid is None or file.is_binary or file.is_submodule or not file.lines:
        return 0
    return len(file_lines(clone, file.new_oid))
