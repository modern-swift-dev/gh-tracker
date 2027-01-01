"""What you do to pull requests on GitHub. Each write is done once it returns; otherwise it raises Refused or Unanswered.
When it changes what the list shows, the pull request was read again. None of it is news to you: nothing else posts to
GitHub about them."""

from __future__ import annotations

import json
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from http import HTTPStatus
from typing import Any

from ..drafts import Draft
from ..git.command import shown_path
from ..model import (
    Branch, Job, MergeMethod, MergeProgress, PullRequest, RegisteredStack, ReviewState, Said, Span, Verdict, ViewedState, WorkflowRun, parse_merge_request, runs_of,
)
from ..triage import merges_by_url
from .command import UNREADABLE, FetchError, Gh, unreadable
from .checks import Checks
from .details import Details
from .merging import Merging
from .posting import NotDone, PeopleList, Poster, Refused, Unanswered, Unread, Unreached, change_people, find_said, newly_said, reading_after, said_on, same_words
from .store import Store

_MERGE_READS = 180  # How many times the result of a merge is asked for, at most.
_REBASE_READS = 10  # And whether what is left of a stack was rebased.
_MERGE_WAIT_SECONDS = 1.0  # A merge takes a few seconds, and GitHub then takes another two to rebase what is left of a stack.
_RERUN_READS = 6  # How many times checks that are re-run are read, at most, until they show it.
_RERUN_WAIT_SECONDS = 1.0  # Checks can still show as failed for a moment after they are re-run.


class Writes:
    def __init__(self, gh: Gh, store: Store, details: Details, checks: Checks, merging: Merging, acting_on: Callable[[Collection[str], bool], AbstractContextManager[None]]) -> None:
        """While `acting_on` is open, what changes on the pull requests with those ids stays out of notifications: with True,
        whatever GitHub then says of whether they can be merged too."""
        self._gh = gh
        self._store = store
        self._details = details
        self._checks = checks
        self._merging = merging
        self._acting_on = acting_on

    @contextmanager
    def _silently(self, *pulls: PullRequest, decides_merging: bool = False) -> Iterator[Poster]:
        """The way to post anything: `pulls` are all those it changes on the list. They are to be read again before it
        ends, if they are still there. They are read first too, in two tries: what happened to them since the last fetch
        would pass for what you do. `decides_merging` when it can change whether they can be merged."""
        if pulls and not self._reread(*pulls):
            self._reread(*pulls)
        with self._acting_on([pr.id for pr in pulls], decides_merging):
            yield Poster(self._gh)

    def review(self, pr: PullRequest, verdict: Verdict, summary: str, commit: str, comments: Sequence[Draft]) -> None:
        """Reviews that commit of the pull request, with those comments. Raises NotDone."""
        on_files = [draft for draft in comments if draft.span is None]
        on_lines = [(draft, draft.span) for draft in comments if draft.span]
        with self._silently(pr) as github:
            try:
                if on_files:
                    self._review_in_steps(github, pr, verdict, summary, commit, on_files, on_lines)
                else:
                    self._review_at_once(github, pr, verdict, summary, commit, on_lines)
            except Unanswered:
                self._reread(pr)
                raise
            try:
                self._store.took_part(pr.id)
                self._details.read(pr.repo, pr.number)
            except FetchError:
                pass  # It was sent all the same: the next fetch shows it.

    def reply(self, pr: PullRequest, thread: str, comment: int, body: str) -> None:
        """Answers in that thread, which that comment started. Raises NotDone."""
        self._say(pr, thread, f"repos/{pr.repo}/pulls/{pr.number}/comments/{comment}/replies", body)

    def comment(self, pr: PullRequest, body: str) -> None:
        """Adds a general comment. Raises NotDone."""
        self._say(pr, pr.id, f"repos/{pr.repo}/issues/{pr.number}/comments", body)

    def resolve(self, pr: PullRequest, thread: str, is_resolved: bool) -> None:
        """Marks a thread as resolved or not. Raises NotDone."""
        with self._rereading(pr) as github:
            github.mutate("Resolve" if is_resolved else "Unresolve", thread=thread)

    def mark_viewed(self, pr: PullRequest, path: str, is_viewed: bool) -> None:
        """Only GitHub keeps it: nothing changes on the list. Raises NotDone."""
        with self._silently() as github:
            try:
                github.mutate("MarkViewed" if is_viewed else "UnmarkViewed", pull=pr.id, path=path)
            except Unanswered as lost:
                try:
                    state = self._details.viewed(pr.repo, pr.number).get(path)
                except FetchError as error:
                    raise Unread(str(error)) from lost
                if state is None or (state is ViewedState.VIEWED) is not is_viewed:
                    raise

    def ask_again(self, pr: PullRequest, logins: Sequence[str]) -> None:
        """Asks those reviewers for another review. Raises NotDone."""
        with self._rereading(pr) as github:
            github.post(f"repos/{pr.repo}/pulls/{pr.number}/requested_reviewers", {"reviewers": logins})

    def change_people(self, pr: PullRequest, which: PeopleList, add: Sequence[str], remove: Sequence[str]) -> None:
        """Changes who is assigned, or who is asked to review: adds and removes those, by login, and leaves the others.
        Raises PeopleUnchanged."""

        def listed() -> list[str]:
            details = self._details.read(pr.repo, pr.number).details
            return [person.login for person in (details.assignees if which is PeopleList.ASSIGNEES else details.asked.people)]

        with self._rereading(pr) as github:
            unchanged = change_people(self._gh, github, which, pr.repo, pr.number, add, remove, listed)
        if unchanged:
            raise unchanged

    def rerun(self, pr: PullRequest, failed: Collection[Job]) -> dict[WorkflowRun, NotDone]:
        """Re-runs the failed jobs of each workflow run that those are in. Returns the runs that weren't, or may not be,
        and why."""
        problems: dict[WorkflowRun, NotDone] = {}
        with self._rereading(pr) as github:
            for run in runs_of(failed):
                try:
                    github.post(f"repos/{pr.repo}/actions/runs/{run.id}/rerun-failed-jobs", {})
                except NotDone as error:
                    problems[run] = error
            self._wait_for_rerun(pr, [job for job in failed if not isinstance(problems.get(job.run), Refused)])
        return problems

    def register_stack(self, bottom: PullRequest, others: Sequence[int]) -> int:
        """Makes a stack of that pull request and `others`, on top of it, lowest first. Others see it too, and it changes
        nothing else. Returns its number. Raises NotDone."""
        pulls = (bottom.number, *others)
        with self._silently(bottom) as github:
            try:
                return int(json.loads(github.post(f"repos/{bottom.repo}/stacks", {"pull_requests": pulls}))["number"])
            except (Unanswered, *UNREADABLE):
                stack = self._stack_of(bottom.repo, bottom.number)
                if stack is None or stack.pulls != pulls:
                    raise Unanswered("It can't be found there.") from None
                return stack.number

    def add_to_stack(self, bottom: PullRequest, stack: RegisteredStack, others: Sequence[int]) -> None:
        """Puts `others` on top of that stack, whose lowest open pull request is `bottom`. Raises NotDone."""
        with self._silently(bottom) as github:
            try:
                github.post(f"repos/{bottom.repo}/stacks/{stack.number}/add", {"pull_requests": others})
            except Unanswered:
                now = self._stack_of(bottom.repo, bottom.number)
                if now is None or now.pulls != (*stack.pulls, *others):
                    raise

    def unstack(self, bottom: PullRequest, number: int) -> None:
        """Makes GitHub forget that stack, whose lowest open pull request is `bottom`. They stay as they are. Raises NotDone."""
        with self._silently(bottom) as github:
            try:
                github.post(f"repos/{bottom.repo}/stacks/{number}/unstack", {})
            except Unanswered:
                if self._stack_of(bottom.repo, bottom.number) is not None:
                    raise

    def _stack_of(self, repo: str, pull: int) -> RegisteredStack | None:
        """Raises Unanswered."""
        try:
            return self._merging.registered_stack(repo, pull)
        except FetchError as error:
            raise Unanswered(str(error)) from error

    def merge(self, pr: PullRequest, method: MergeMethod, above: Sequence[int]) -> None:
        """Merges the pull request, with those under it in its registered stack, if its latest commit is still the same.
        GitHub then rebases `above`, what is left of that stack. Raises NotDone, for example when GitHub doesn't say after
        a while."""
        items = self._store.snapshot().items
        merge = merges_by_url(items).get(pr.url)
        merged = {item.pr.url: item.pr for item in merge.pulls} if merge else {pr.url: pr}
        left = [item.pr for item in items if item.pr.url not in merged and ((merge and item in merge.above) or (item.pr.stacked_on and item.pr.stacked_on.url in merged))]
        with self._silently(*merged.values(), *left, decides_merging=True) as github:
            try:
                self._merge(github, pr, method)
            except Unanswered:
                self._reread_settled(*merged.values(), *left)
                raise
            self._wait_for_rebase(pr, above)
            self._store.forget(merged.values())
            self._reread_settled(*merged.values(), *left)

    def _merge(self, github: Poster, pr: PullRequest, method: MergeMethod) -> None:
        address = f"repos/{pr.repo}/pulls/{pr.number}/merge-async"  # The usual way refuses those that are in a stack, even alone.
        try:
            answer = github.post(address, {"sha": pr.head_oid, "merge_method": method.value.lower(), "merge_action": "direct_merge"}, "PUT")
        except Refused as error:
            if error.status != HTTPStatus.CONFLICT:
                raise
            answer = error.answer  # It is being merged already.
        try:
            request = parse_merge_request(answer)
        except UNREADABLE as error:
            raise Unanswered(str(unreadable(error))) from error
        id = request.id
        for _ in range(_MERGE_READS):
            if request.progress is MergeProgress.MERGED:
                return
            if request.progress is MergeProgress.FAILED or id is None:
                raise Refused(request.message)
            self._gh.wait(_MERGE_WAIT_SECONDS)
            try:
                request = parse_merge_request(self._gh.run(("gh", "api", f"{address}/{id}")))
            except (FetchError, *UNREADABLE):
                pass  # It goes on all the same.
        raise Unanswered("It still goes on.")

    def _wait_for_rebase(self, merged: PullRequest, above: Sequence[int]) -> None:
        """Until what is left above isn't based on a merged branch anymore, or for a few seconds."""
        for _ in range(_REBASE_READS if above else 0):
            try:
                if above[0] not in self._merging.merge_options(merged).stacked_on_it:
                    return
            except FetchError:
                pass
            self._gh.wait(_MERGE_WAIT_SECONDS)

    def delete_branch(self, pr: PullRequest, branch: Branch) -> None:
        """The pull request's, if its latest commit is still the same. Raises NotDone."""
        with self._silently(pr) as github:
            try:
                github.mutate("DeleteBranch", repository=branch.repository_id, branch=f"refs/heads/{branch.name}", head=pr.head_oid)
            except Unanswered as lost:
                try:
                    if self._merging.merge_options(pr).deletable is not None:
                        raise
                except FetchError:
                    raise lost from None

    def change_base(self, pr: PullRequest, base: str) -> None:
        """Raises NotDone."""
        with self._silently(pr, decides_merging=True) as github:
            try:
                github.post(f"repos/{pr.repo}/pulls/{pr.number}", {"base": base}, "PATCH")
            except Unanswered:
                self._reread_settled(pr)
                now = self._store.snapshot().find(pr.url)
                if now is None or now.pr.base_ref != base:
                    raise
            else:
                self._reread_settled(pr)

    def _wait_for_rerun(self, pr: PullRequest, failed: Collection[Job]) -> None:
        """Until GitHub shows new jobs in place of those that failed, or for a few seconds: it shows none at first."""
        old, waited_for = {job.id for job in failed}, {(job.run.id, job.name) for job in failed}
        try:
            for _ in range(_RERUN_READS if failed else 0):
                if waited_for <= {(check.job.run.id, check.job.name) for check in self._checks.all(pr.id) if check.job and check.job.id not in old}:
                    return
                self._gh.wait(_RERUN_WAIT_SECONDS)
        except FetchError:
            pass

    def _say(self, pr: PullRequest, where: str, address: str, body: str) -> None:
        """`where` is the pull request, or a thread."""
        is_new = newly_said(self._gh, where)
        with self._rereading(pr) as github:
            try:
                github.post(address, {"body": body})
            except Unanswered:
                find_said(self._gh, where, lambda said: is_new(said) and said.state is None and same_words(said.body, body))

    def _review_at_once(self, github: Poster, pr: PullRequest, verdict: Verdict, summary: str, commit: str, on_lines: Sequence[tuple[Draft, Span]]) -> None:
        lines = [
            {"path": draft.path, "body": draft.body, "side": span.end.side.value, "line": span.end.line}
            | ({"start_side": span.start.side.value, "start_line": span.start.line} if span.start != span.end else {})
            for draft, span in on_lines
        ]
        is_new = newly_said(self._gh, pr.id)
        try:
            github.post(f"repos/{pr.repo}/pulls/{pr.number}/reviews", {"commit_id": commit, "event": verdict.value, "body": summary, "comments": lines})
        except Unanswered:
            find_said(self._gh, pr.id, lambda said: is_new(said) and said.state is verdict.state and same_words(said.body, summary) and _has_comments(said, [draft.body for draft, _ in on_lines]))

    def _review_in_steps(self, github: Poster, pr: PullRequest, verdict: Verdict, summary: str, commit: str, on_files: Sequence[Draft], on_lines: Sequence[tuple[Draft, Span]]) -> None:
        """Through a pending review, which only you see until it is submitted: GitHub takes comments on files no other
        way. It is deleted if a step fails."""
        threads = [
            {"path": draft.path, "body": draft.body, "side": span.end.side.value, "line": span.end.line}
            | ({"startSide": span.start.side.value, "startLine": span.start.line} if span.start != span.end else {})
            for draft, span in on_lines
        ]
        is_new = newly_said(self._gh, pr.id)
        try:
            review = github.mutate("Start", pull=pr.id, commit=commit, threads=threads)["addPullRequestReview"]["pullRequestReview"]["id"]
        except (Unanswered, *UNREADABLE):
            review = find_said(self._gh, pr.id, lambda said: is_new(said) and said.state is ReviewState.PENDING).id
        try:
            for draft in on_files:
                added = github.mutate("CommentOnFile", review=review, path=draft.path, body=draft.body)["addPullRequestReviewThread"]
                if added["thread"] is None:
                    raise Refused(f"It didn't take the comment on {shown_path(draft.path)}.")
            github.mutate("Submit", review=review, event=verdict.value, body=summary)
        except NotDone as error:
            if isinstance(error, Unanswered):
                if self._is_submitted(pr, review):
                    return
                if not self._is_pending(pr, review):
                    raise  # Nobody knows: deleting it could delete what was sent.
            try:
                github.mutate("Discard", review=review)
            except NotDone as also:
                if not isinstance(error, Unreached) and self._is_submitted(pr, review):
                    return  # It was about to be.
                raise type(error)(f"{error} The review it started may still be pending there: {also}") from error
            raise

    def _is_submitted(self, pr: PullRequest, review: str) -> bool:
        try:
            find_said(self._gh, pr.id, lambda said: said.id == review and said.state is not ReviewState.PENDING)
        except Unanswered:
            return False
        return True

    def _is_pending(self, pr: PullRequest, review: str) -> bool:
        try:
            return any(said.id == review and said.state is ReviewState.PENDING for said in said_on(self._gh, pr.id))
        except FetchError:
            return False

    @contextmanager
    def _rereading(self, pr: PullRequest) -> Iterator[Poster]:
        """Like _silently, and reads it again whatever GitHub answers. Raises Unread when neither was answered."""
        with self._silently(pr) as github, reading_after(lambda: self._reread(pr), lambda: self._reread(pr)):
            yield github

    def _reread(self, *pulls: PullRequest) -> bool:
        """Returns whether it could: when that fails, the next fetch does it."""
        try:
            self._store.reread([pr.id for pr in pulls])
        except FetchError:
            return False
        return True

    def _reread_settled(self, *pulls: PullRequest) -> None:
        """Like _reread, for what can change whether they can be merged: GitHub gets time to work it out."""
        try:
            self._store.reread_settled([pr.id for pr in pulls])
        except FetchError:
            pass


def _has_comments(review: Said, bodies: Sequence[str]) -> bool:
    """Whether it is the one with those comments. What you answer in a thread is a review too, without a summary."""
    return review.comment_count == len(bodies) and all(any(same_words(comment, body) for body in bodies) for comment in review.comments)
