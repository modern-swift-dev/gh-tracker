"""Answers the requests of the review page: puts together the store, the clones, and what to show."""

from __future__ import annotations

import threading
from collections import defaultdict
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

from .diff import CommitGone, Diff, Diffs, ReviewError
from .drafts import GENERAL_COMMENT, SUMMARY, Draft, Drafts, is_known_text, place_json
from .findings import FindingsError, mark_handled, read_findings, stamp
from .git.clones import Clones, PullRef, Tips
from .git.command import GitError, shown_path
from .git.diffs import ChangeKind
from .git.history import count_commits, is_ancestor
from .git.lfs import LfsDownloads
from .git.worktrees import Worktrees
from .github.checks import Checks
from .github.command import FetchError
from .github.details import DetailedPR, Details
from .github.store import Store
from .github.writes import NotDone, Refused, Unread, Writes
from .model import MergedPull, PullRequest, PullRequestState, Side, Span, Thread, Verdict, ViewedState, failed_jobs, runs_of
from .placing import Placing
from .render import review_path
from .render_review import Notice, file_key, render_became, render_details, render_diff, render_file, render_header, render_problem, render_review_page, render_search, render_submodule, render_unchanged
from .review import Arrangement, CommitStrip, Layout, Shown, became
from .runs import recent_runs, runs_on
from .triage import Merge, Role, TriagedPR, merges_by_url, rerun_obstacle
from .unreadable import Unreadable
from .whitespace import WhitespaceView


_UNANSWERED = "GitHub didn’t answer. What you see now is what it has: try again if that isn’t what you asked for."
_UNREAD = "GitHub didn’t answer, and the pull request couldn’t be read again. Look there before you try again."
_NOT_FOUND = "GitHub didn’t answer, and {} can’t be found there. It may still show: look there before you send it again."
_OTHER_TAB = "You changed or sent this text in another tab. Copy what you need from here, then reload the page."
_AT_ONCE = 4  # Repositories and descriptions fetched ahead at the same time.


@dataclass(frozen=True)
class PullKey:
    repo: str  # `owner/name`
    number: int

    @property
    def url(self) -> str:
        return f"https://github.com/{self.repo}/pull/{self.number}"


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
        self._diffs = Diffs(clones, lfs)
        self._worktrees = worktrees
        self._lfs = lfs
        self._drafts = drafts
        self._runs_dir = runs_dir
        self._saving = threading.Lock()  # A page asks for what you wrote right after the last one saved it, and one sent meanwhile must not be saved again.
        self._handling = threading.Lock()
        self._sending = threading.Lock()  # Guards the next one.
        self._being_sent: set[tuple[str, str]] = set()  # The pull request's address, and what it is, as for the drafts: a review is its summary.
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

    def discard_workdir(self, workdir: Path) -> None:
        """When no agent started there. Your clones are left alone."""
        self._worktrees.discard(workdir)

    def page(self, key: PullKey, token: str) -> str:
        """The page without its diff, which it asks for next: it shows at once. Its description is as last read."""
        item, cached = self._known(key)
        try:
            self._drafts.of(key.repo, key.number)
            drafts_problem = ""
        except Unreadable as error:
            drafts_problem = str(error)
        return render_review_page(key.repo, key.number, item, cached, token, is_cloning=self._clones.is_new(key.repo), merge=self._merge(key), drafts_problem=drafts_problem)

    def details(self, key: PullKey) -> dict[str, str]:
        """The header, and the description, checks and merge status, as HTML. Raises ReviewError."""
        detailed = self._read(key)
        return {"header": render_header(key.repo, key.number, detailed.item, detailed.details.state, self._merge(key)), "details": render_details(detailed)}

    def _merge(self, key: PullKey) -> Merge | None:
        return merges_by_url(self._store.snapshot().items).get(key.url)

    def news(self, key: PullKey, shown: str) -> dict[str, str | int | None]:
        """Whether the pull request changed since `shown`, the commit the page shows: its latest commit, and how many
        more it has, if they were fetched. Never waits for GitHub."""
        listed = self._store.snapshot().find(key.url)
        later = self._read_since(key, listed)
        if later:
            head = later.details.head_oid
        elif listed:
            head = listed.pr.head_oid
        else:
            return {"head": shown, "count": 0}
        try:
            clone = self._clones.find(key.repo)
            # The page can show a later commit than the list has, or one that a force-push dropped since.
            if head == shown or (later is None and is_ancestor(clone, head, shown) and self._clones.head(clone, key.number) != head):
                return {"head": shown, "count": 0}
            return {"head": head, "count": count_commits(clone, shown, head)}
        except GitError:
            return {"head": head, "count": None}

    def diff(self, key: PullKey, wanted: str | None = None, picked: tuple[str, str] | None = None, *, since_review: bool = False, whitespace: WhitespaceView = WhitespaceView(), arrangement: Arrangement = Arrangement()) -> str:
        """The files, as HTML, and their diffs unless there is too much to read on one page: the page then asks for
        them one at a time, as for submodules, which may need fetching. `wanted` is the commit it ends at, the latest by
        default, and `picked` the first and last commits to narrow it to; `since_review`, to what changed since you last
        reviewed it. Raises ReviewError."""
        item, tips, base = self._opened(key, wanted)
        review = item.unseen_commits.last_review if item.unseen_commits else None
        notices = [Notice("Its latest commits could not be fetched: this is as last fetched.", tips.problem)] if tips.problem else []
        with self._open(key, Shown(base=base, old=base, new=tips.head, whitespace=whitespace)) as whole:
            strip = replace(CommitStrip.of(whole.commits()), is_reviewed=review is not None)
            diff = whole
            try:
                if since_review:
                    if review is None:
                        raise ReviewError("You haven’t reviewed this pull request.")
                    diff = whole.since(review.commit_oid, "the commit you last reviewed", tips.base, *self._old_bases(key, item))
                    strip = replace(strip, is_since_review=True)
                elif picked:
                    narrowed = strip.pick(*picked)
                    if not narrowed.picked:
                        raise ReviewError("The commits picked are not in the pull request, or no longer.")
                    diff = whole.of_commits(narrowed.picked[0], narrowed.picked[-1])
                    strip = narrowed
            except ReviewError as error:
                notices.append(Notice("This is the whole diff.", str(error)))
            before, after = whole.sources(Side.OLD), whole.sources(Side.NEW)
            if after.lfs != before.lfs:
                notices.append(Notice("It changes where Git LFS files come from.", f"{before.lfs or 'GitHub'} becomes {after.lfs or 'GitHub'}, which gh-tracker doesn’t use."))
            for path, address in after.submodules.items():
                if path not in before.submodules:
                    notices.append(Notice("It adds a submodule.", f"{path} comes from {address}, which gh-tracker doesn’t fetch."))
                elif before.submodules[path] != address:
                    notices.append(Notice("It changes where a submodule comes from.", f"For {path}, {before.submodules[path]} becomes {address}, which gh-tracker doesn’t use."))
            files = diff.files(arrangement.tree)
            for change in (file.change for file in files):
                if change.is_submodule and change.old_oid is None and change.path not in after.submodules:
                    notices.append(Notice("It adds a submodule.", f"{shown_path(change.path)} doesn’t say where it comes from."))
            layout = Layout.of(files)
            read = diff.read([file.change for file in files if file.noise is None and not file.change.is_submodule]) if layout is Layout.SINGLE else []
            bodies = {file.change.path: render_file(file, diff.shown, arrangement, review_path(key.repo, key.number)) for file in read}
            return render_diff(diff.shown, arrangement, files, layout, bodies, strip, tips.head, notices)

    def file(self, key: PullKey, shown: Shown, arrangement: Arrangement, path: str) -> str | None:
        """One file's diff, as HTML; None when it isn't one of those that differ. Raises ReviewError."""
        with self._open(key, shown) as diff:
            change = diff.on_github(path)
            if change and change.is_submodule:
                return render_submodule(change, diff.submodule(change))
            file = diff.file(path)
            return render_file(file, shown, arrangement, review_path(key.repo, key.number)) if file else None

    def lines(self, key: PullKey, shown: Shown, arrangement: Arrangement, path: str, start: int, count: int) -> str | None:
        """Unchanged lines a file's diff left out, as HTML, from line `start` of the new version on. None when they
        weren't. Raises ReviewError."""
        with self._open(key, shown) as diff:
            lines = diff.left_out(path, start, count)
        return None if lines is None else render_unchanged(lines, arrangement.split)

    def content(self, key: PullKey, shown: Shown, path: str, side: Side) -> tuple[str, bytes] | None:
        """One version of a file, and its name. None when it isn't one of those that differ, or has no such version.
        Raises ReviewError."""
        with self._open(key, shown) as diff:
            return diff.content(path, side)

    def search(self, key: PullKey, shown: Shown, arrangement: Arrangement, text: str) -> str:
        """Every line of the files that differ that contains the text, on screen or not, as HTML. Raises ReviewError."""
        with self._open(key, shown) as diff:
            return render_search(text, diff.search(text, arrangement.tree))

    def commits(self, key: PullKey, shown: Shown, path: str) -> dict[str, list[str]]:
        """The commits that touched one file. `shown` is the whole diff. Raises ReviewError."""
        with self._open(key, shown) as diff:
            return {"commits": diff.commits_on(path)}

    def writer(self, key: PullKey, shown: Shown, path: str, side: Side, line: int) -> dict[str, str]:
        """The commit of the pull request that wrote a line; empty when the line is older. Raises ReviewError."""
        with self._open(key, shown) as diff:
            commit = diff.writer(path, side, line)
        return {"commit": commit.oid, "title": commit.title, "author": commit.author, "date": commit.authored_at.isoformat()} if commit else {}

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
        try:
            with self._open(key, shown) as now:
                then = now.at(commit, "the commit it was written on")
                since = now.between(then, Side.NEW)
                file = since.once(thread.path) or next((file for file in since.files if file.path == thread.path), None)
                if file is None:
                    is_known = thread.path in then.names_on_github() | now.names_on_github()
                    return render_became(thread, "These lines are still the same.") if is_known else None
                if file.kind is ChangeKind.DELETED:
                    return render_became(thread, "The file was deleted since.")
                if not file.has_lines:
                    return None
                return render_became(thread, became(since.hunks(file), span.start.line, span.end.line))
        except CommitGone as error:
            return render_became(thread, str(error))
        except ReviewError as error:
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
            raise _not_done(error) from error

    def drafts(self, key: PullKey, shown: Shown | None) -> dict[str, Any]:
        """What you wrote and haven't sent: with the whole diff the page shows, on its lines, or lost when they changed.
        Raises Unreadable, as does everything here that saves or sends what you write."""
        with self._saving:
            drafts = self._drafts.of(key.repo, key.number)
        comments = []
        for draft in drafts.comments:
            carried = self._placing(key, shown).now(draft) if shown else draft
            at = carried or draft
            comments.append({"id": at.id, "file": file_key(at.path), "name": shown_path(at.path), "body": at.body, "isLost": carried is None} | _place_json(at))
        return {"texts": dict(drafts.texts), "comments": comments}

    def save_draft(self, key: PullKey, id: str, shown: Shown, path: str, span: Span | None, body: str, was: Collection[str]) -> dict[str, Any]:
        """Keeps a comment, written on the whole diff `shown`, or deletes it when its text is empty, in the place of one
        of `was`. Returns where it is. Once it is there, it only moves with its lines, to `shown`. Raises ReviewError when
        there is another text, or when GitHub wouldn't take one there."""
        with self._saving:
            placing = self._placing(key, shown)
            draft = next((draft for draft in self._drafts.of(key.repo, key.number).comments if draft.id == id), None)
            if not is_known_text(draft.body if draft else "", was, body):
                raise ReviewError(_OTHER_TAB)
            draft = replace(placing.now(draft) or draft, body=body) if draft else placing.written(id, path, span, body)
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
                problems.append({"agent": run.agent, "path": str(error.path or run.findings), "reason": str(error)})
                continue
            with ThreadPoolExecutor(max_workers=_AT_ONCE) as pool:
                drafts = pool.map(self._placing(key, shown).found, findings)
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
                    with suppress(FindingsError):  # The page shows none of that run's, and says why.
                        mark_handled(run.findings, id)

    def save_text(self, key: PullKey, about: str, text: str, was: Collection[str]) -> None:
        """Keeps the summary of your review, a general comment, or a reply, in the place of one of `was`. Raises
        ReviewError when there is another."""
        if not self._drafts.save_text(key.repo, key.number, self._title(key), about, text, was):
            raise ReviewError(_OTHER_TAB)

    def reply(self, key: PullKey, thread: str, comment: int, body: str, was: Collection[str]) -> None:
        """Sends a reply to the thread that comment started, saved in the place of one of `was`. Raises NotSent, and keeps
        it."""
        self._say(key, thread, body, was, partial(self._writes.reply, self._pull(key), thread, comment))

    def comment(self, key: PullKey, body: str, was: Collection[str]) -> None:
        """Sends a general comment, likewise."""
        self._say(key, GENERAL_COMMENT, body, was, partial(self._writes.comment, self._pull(key)))

    def _say(self, key: PullKey, about: str, body: str, was: Collection[str], send: Callable[[str], None]) -> None:
        """Keeps it until it is sent. When another text is there, or none since it was sent, nothing is."""
        if not body.strip():
            raise NotSent("Write something first.")
        with self._once_at_a_time(key, about):
            if not self._drafts.save_text(key.repo, key.number, self._title(key), about, body, was):
                raise NotSent(_OTHER_TAB)
            try:
                send(body)
            except NotDone as error:
                raise _not_sent(error, _NOT_FOUND.format("what you wrote")) from error
            with suppress(Unreadable):  # It was sent: only what is saved got damaged meanwhile, and the page says so.
                self._drafts.save_text(key.repo, key.number, "", about, "", was=(body,))

    @contextmanager
    def _once_at_a_time(self, key: PullKey, about: str) -> Iterator[None]:
        """While that is being sent. GitHub can take minutes to answer, and the page has it all meanwhile. Raises NotSent
        when it is already."""
        sent = key.url.lower(), about  # GitHub ignores capitals.
        with self._sending:
            if sent in self._being_sent:
                raise NotSent("It is being sent already, maybe from another tab. Wait until that ends.")
            self._being_sent.add(sent)
        try:
            yield
        finally:
            with self._sending:
                self._being_sent.remove(sent)

    def resolve(self, key: PullKey, thread: str, is_resolved: bool) -> None:
        """Raises NotSent."""
        try:
            self._writes.resolve(self._pull(key), thread, is_resolved)
        except NotDone as error:
            raise _not_done(error) from error

    def ask_again(self, item: TriagedPR, logins: Sequence[str]) -> None:
        """Asks those reviewers for another review. Raises NotSent."""
        try:
            self._writes.ask_again(item.pr, logins)
        except NotDone as error:
            raise _not_done(error) from error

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

    def send(self, key: PullKey, verdict: Verdict, summary: str, seen: Mapping[str, str], was: Collection[str], shown: Shown, despite_new_commits: bool) -> None:
        """Sends your review to GitHub, with the comments you wrote, on the commit that `shown`, the whole diff, ends at.
        `seen` is the text of those the page shows, by id, and `was` the summaries it can have saved. Raises NotSent, and
        keeps everything you wrote."""
        with self._once_at_a_time(key, SUMMARY):
            self._send(key, verdict, summary, seen, was, shown, despite_new_commits)

    def _send(self, key: PullKey, verdict: Verdict, summary: str, seen: Mapping[str, str], was: Collection[str], shown: Shown, despite_new_commits: bool) -> None:
        try:
            detailed = self._details.read(key.repo, key.number)
        except FetchError as error:
            raise NotSent(f"GitHub can’t be reached: {error}") from error
        details = detailed.details
        if details.pending_review_url:
            raise NotSent("You have a review that isn’t finished on GitHub, which only takes one at a time. Finish or discard it there first.", pending_url=details.pending_review_url)
        if detailed.item.role is Role.AUTHOR and verdict is not Verdict.COMMENT:
            raise NotSent("GitHub doesn’t let you approve your own pull request, or request changes on it.")
        drafts = self._drafts.of(key.repo, key.number)
        comments = drafts.comments
        if {draft.id: draft.body for draft in comments} != seen or not is_known_text(drafts.texts.get(SUMMARY, ""), was, summary):
            raise NotSent("What you wrote changed or was sent, maybe in another tab. It is all here now: read it over, then send again.", is_stale=True)
        if not summary.strip() and not comments and verdict is not Verdict.APPROVE:
            raise NotSent("Write a summary or a comment first: only an approval can go without.")
        if details.head_oid != shown.new and not despite_new_commits:
            raise NotSent("It got new commits since the ones you see.", new_head=details.head_oid)
        placed = [now for now in map(self._placing(key, shown).now, comments) if now]
        if lost := len(comments) - len(placed):
            raise NotSent(f"{lost} of your comments {'is' if lost == 1 else 'are'} on lines that changed since. Place them again, move them to the summary or delete them first.")
        try:
            self._writes.review(detailed.item.pr, verdict, summary, shown.new, placed)
        except NotDone as error:
            raise _not_sent(error, _NOT_FOUND.format("your review")) from error
        with self._saving, suppress(Unreadable):  # It was sent, as above.
            self._drafts.forget_sent(key.repo, key.number, summary, comments)

    def problem(self, key: PullKey, error: ReviewError) -> str:
        """In place of the diff."""
        return render_problem(str(error), key.url)

    def _known(self, key: PullKey) -> tuple[TriagedPR | None, DetailedPR | None]:
        """What was already read of it, from its own page or the list."""
        cached = self._details.cached(key.repo, key.number)
        return cached.item if cached else self._store.snapshot().find(key.url), cached

    def _read_since(self, key: PullKey, listed: TriagedPR | None) -> DetailedPR | None:
        """What its own page read of it, if that is later than what the list has."""
        cached = self._details.cached(key.repo, key.number)
        return cached if cached and (listed is None or cached.details.updated_at > listed.pr.updated_at) else None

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

    def _old_bases(self, key: PullKey, item: TriagedPR) -> tuple[tuple[str, ...], tuple[MergedPull, ...]]:
        """The commits its base branch was at before each force-push, and the merged pull requests it was based on. As last
        read when GitHub can't say, and without those it can't say anything of."""
        detailed = self._details.cached(key.repo, key.number)
        if detailed is None or detailed.details.updated_at < item.pr.updated_at:
            try:
                detailed = self._read(key)
            except ReviewError:
                pass
        if detailed is None:
            return (), ()
        merged = []
        for base in detailed.details.previous_bases:
            with suppress(FetchError):
                merged.append(self._details.merged_from(key.repo, base))
        return detailed.details.dropped_bases, tuple(filter(None, merged))

    def _open(self, key: PullKey, shown: Shown) -> AbstractContextManager[Diff]:
        """Raises ReviewError, also for what fails while it is open."""
        return self._diffs.open(key.repo, key.number, shown)

    def _placing(self, key: PullKey, shown: Shown) -> Placing:
        return Placing(self._diffs, key.repo, key.number, shown)

    def _opened(self, key: PullKey, wanted: str | None) -> tuple[TriagedPR, Tips, str]:
        """Its commits up to `wanted`, or all of them, and where it starts from its base branch. Raises ReviewError."""
        item = self._store.snapshot().find(key.url)
        if item:
            later = self._read_since(key, item)
            pull = _detailed_ref(later) if later else _pull_ref(item)
        else:
            unlisted = self._unlisted(key)
            item, pull = unlisted.item, _detailed_ref(unlisted)
        base, tips = self._diffs.fetch(key.repo, pull, wanted)
        if base == tips.head and pull.base_oid is None:
            # The base branch has it all: it was probably merged since the list was fetched.
            try:
                detailed = self._read(key)
            except ReviewError:
                detailed = None  # It is shown as changing nothing.
            if detailed is not None and detailed.details.state is not PullRequestState.OPEN:
                base, tips = self._diffs.fetch(key.repo, _detailed_ref(detailed), None)
        return item, tips, base


def sentence(text: str) -> str:
    return text if text.endswith(".") else text + "."


def _not_sent(error: NotDone, unanswered: str) -> NotSent:
    """What the page says: GitHub's reason when it refused, or `unanswered`."""
    return NotSent(f"GitHub refused it: {error}" if isinstance(error, Refused) else unanswered)


def _not_done(error: NotDone) -> NotSent:
    """The same, for what the page shows once the pull request was read again."""
    return _not_sent(error, _UNREAD if isinstance(error, Unread) else _UNANSWERED)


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
