"""What you do on GitHub. Each write is done once it returns; otherwise it raises Refused or Unanswered. The pull request
is then read again."""

from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
from typing import Any

from ..drafts import Draft
from ..git.command import shown_path
from ..model import Job, PullRequest, ReviewState, Said, Span, Verdict, WorkflowRun, parse_said, runs_of
from .command import UNREADABLE, FetchError, Gh, unreadable
from .checks import Checks
from .details import Details
from .store import Store

_SENT_READS = 3  # How many times what was sent is looked for, at most.
_SENT_WAIT_SECONDS = 1.0  # GitHub can take a moment to show it.
_RERUN_READS = 6  # How many times checks that are re-run are read, at most, until they show it.
_RERUN_WAIT_SECONDS = 1.0  # Checks can still show as failed for a moment after they are re-run.


class NotDone(Exception):
    """Why GitHub didn't do something, as far as can be told."""


class Refused(NotDone):
    """GitHub said no, for that reason: nothing was done."""


class Unanswered(NotDone):
    """GitHub's answer was lost, and what was asked for can't be found there. It may be done all the same."""


class Writes:
    def __init__(self, gh: Gh, store: Store, details: Details, checks: Checks) -> None:
        self._gh = gh
        self._store = store
        self._details = details
        self._checks = checks

    def review(self, pr: PullRequest, verdict: Verdict, summary: str, commit: str, comments: Sequence[Draft]) -> None:
        """Reviews that commit of the pull request, with those comments. Raises NotDone."""
        on_files = [draft for draft in comments if draft.span is None]
        on_lines = [(draft, draft.span) for draft in comments if draft.span]
        try:
            if on_files:
                self._review_in_steps(pr, verdict, summary, commit, on_files, on_lines)
            else:
                self._review_at_once(pr, verdict, summary, commit, on_lines)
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
        try:
            self._mutate("Resolve" if is_resolved else "Unresolve", thread=thread)
        finally:
            self._reread(pr)

    def mark_viewed(self, pr: PullRequest, path: str, is_viewed: bool) -> None:
        """Nothing else is read again: only GitHub keeps it. Raises NotDone."""
        self._mutate("MarkViewed" if is_viewed else "UnmarkViewed", pull=pr.id, path=path)

    def ask_again(self, pr: PullRequest, logins: Sequence[str]) -> None:
        """Asks those reviewers for another review. Raises NotDone."""
        try:
            self._post(f"repos/{pr.repo}/pulls/{pr.number}/requested_reviewers", {"reviewers": logins})
        finally:
            self._reread(pr)

    def rerun(self, pr: PullRequest, failed: Collection[Job]) -> dict[WorkflowRun, NotDone]:
        """Re-runs the failed jobs of each workflow run that those are in. Returns the runs that weren't, or may not be,
        and why."""
        problems: dict[WorkflowRun, NotDone] = {}
        for run in runs_of(failed):
            try:
                self._post(f"repos/{pr.repo}/actions/runs/{run.id}/rerun-failed-jobs", {})
            except NotDone as error:
                problems[run] = error
        self._wait_for_rerun(pr, [job for job in failed if not isinstance(problems.get(job.run), Refused)])
        self._reread(pr)
        return problems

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
        is_new = self._newly_said(where)
        try:
            self._post(address, {"body": body})
        except Unanswered:
            self._find(where, lambda said: is_new(said) and said.state is None and _same_words(said.body, body))
        finally:
            self._reread(pr)

    def _review_at_once(self, pr: PullRequest, verdict: Verdict, summary: str, commit: str, on_lines: Sequence[tuple[Draft, Span]]) -> None:
        lines = [
            {"path": draft.path, "body": draft.body, "side": span.end.side.value, "line": span.end.line}
            | ({"start_side": span.start.side.value, "start_line": span.start.line} if span.start != span.end else {})
            for draft, span in on_lines
        ]
        is_new = self._newly_said(pr.id)
        try:
            self._post(f"repos/{pr.repo}/pulls/{pr.number}/reviews", {"commit_id": commit, "event": verdict.value, "body": summary, "comments": lines})
        except Unanswered:
            self._find(pr.id, lambda said: is_new(said) and said.state is verdict.state and _same_words(said.body, summary))

    def _review_in_steps(self, pr: PullRequest, verdict: Verdict, summary: str, commit: str, on_files: Sequence[Draft], on_lines: Sequence[tuple[Draft, Span]]) -> None:
        """Through a pending review, which only you see until it is submitted: GitHub takes comments on files no other
        way. It is deleted if a step fails."""
        threads = [
            {"path": draft.path, "body": draft.body, "side": span.end.side.value, "line": span.end.line}
            | ({"startSide": span.start.side.value, "startLine": span.start.line} if span.start != span.end else {})
            for draft, span in on_lines
        ]
        is_new = self._newly_said(pr.id)
        try:
            review = self._mutate("Start", pull=pr.id, commit=commit, threads=threads)["addPullRequestReview"]["pullRequestReview"]["id"]
        except (Unanswered, *UNREADABLE):
            review = self._find(pr.id, lambda said: is_new(said) and said.state is ReviewState.PENDING).id
        try:
            for draft in on_files:
                added = self._mutate("CommentOnFile", review=review, path=draft.path, body=draft.body)["addPullRequestReviewThread"]
                if added["thread"] is None:
                    raise Refused(f"It didn't take the comment on {shown_path(draft.path)}.")
            self._mutate("Submit", review=review, event=verdict.value, body=summary)
        except NotDone as error:
            if isinstance(error, Unanswered):
                if self._is_submitted(pr, review):
                    return
                if not self._is_pending(pr, review):
                    raise  # Nobody knows: deleting it could delete what was sent.
            try:
                self._mutate("Discard", review=review)
            except NotDone as also:
                if self._is_submitted(pr, review):
                    return  # It was about to be.
                raise type(error)(f"{error} The review it started may still be pending there: {also}") from error
            raise

    def _is_submitted(self, pr: PullRequest, review: str) -> bool:
        try:
            self._find(pr.id, lambda said: said.id == review and said.state is not ReviewState.PENDING)
        except Unanswered:
            return False
        return True

    def _is_pending(self, pr: PullRequest, review: str) -> bool:
        try:
            return any(said.id == review and said.state is ReviewState.PENDING for said in self._said(pr.id))
        except FetchError:
            return False

    def _newly_said(self, about: str) -> Callable[[Said], bool]:
        """Tells what you say from now on, on that pull request or in that thread, from what you said before. Nothing is
        new when GitHub can't be read now: it couldn't be told apart."""
        try:
            before = {said.id for said in self._said(about)}
        except FetchError:
            return lambda said: False
        return lambda said: said.id not in before

    def _find(self, about: str, fits: Callable[[Said], bool]) -> Said:
        """What you said there and GitHub's answer was lost about. Raises Unanswered when it can't be found."""
        for attempt in range(_SENT_READS):
            if attempt:
                self._gh.wait(_SENT_WAIT_SECONDS)
            try:
                if found := next(filter(fits, self._said(about)), None):
                    return found
            except FetchError:
                pass
        raise Unanswered("It can't be found there.")

    def _said(self, about: str) -> tuple[Said, ...]:
        """What you said last on that pull request, or in that thread. Raises FetchError."""
        data, _ = self._gh.graphql("sent.graphql", "-f", f"id={about}")
        try:
            return parse_said(data["node"])
        except UNREADABLE as error:
            raise unreadable(error) from error

    def _reread(self, pr: PullRequest) -> None:
        """When that fails, the next fetch does it."""
        try:
            self._store.reread([pr.id])
        except FetchError:
            pass

    def _post(self, address: str, body: dict[str, Any]) -> bytes:
        """Raises NotDone."""
        try:
            return self._gh.post((address,), body)
        except FetchError as error:
            raise _not_done(error) from error

    def _mutate(self, operation: str, **variables: Any) -> dict[str, Any]:
        """Runs one of the operations of queries/send.graphql. Raises NotDone."""
        try:
            return self._gh.mutate(operation, **variables)
        except FetchError as error:
            raise _not_done(error) from error
        except UNREADABLE as error:
            raise Unanswered(str(unreadable(error))) from error


def _not_done(error: FetchError) -> NotDone:
    return (Refused if error.is_refusal else Unanswered)(str(error))


def _same_words(one: str, other: str) -> bool:
    """GitHub can change the spaces around a text."""
    return one.split() == other.split()
