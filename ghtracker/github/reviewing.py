"""What you do in a review, on GitHub: send it, comment, resolve threads, mark files as viewed, ask for another."""

from __future__ import annotations

from collections.abc import Sequence

from ..drafts import Draft
from ..git.command import shown_path
from ..model import PullRequest, Span, Verdict, ViewedState
from .command import UNREADABLE, FetchError, Gh, unreadable
from .details import Details
from .store import Store


class Reviewing:
    def __init__(self, gh: Gh, store: Store, details: Details) -> None:
        self._gh = gh
        self._store = store
        self._details = details

    def ask_to_review_again(self, pr: PullRequest, logins: Sequence[str]) -> None:
        """Asks those reviewers for another review of the pull request, on GitHub. Raises FetchError."""
        reviewers = (arg for login in logins for arg in ("-f", f"reviewers[]={login}"))
        self._gh.run(("gh", "api", "--method", "POST", f"repos/{pr.repo}/pulls/{pr.number}/requested_reviewers", *reviewers))
        try:
            self._store.reread([pr.id])
        except FetchError:
            pass  # They were asked all the same: the next fetch shows it.

    def send_review(self, repo: str, number: int, pr_id: str, verdict: Verdict, summary: str, commit: str, comments: Sequence[Draft]) -> None:
        """Reviews that commit of the pull request, on GitHub, with those comments. Raises FetchError when nothing was sent."""
        on_files = [draft for draft in comments if draft.span is None]
        on_lines = [(draft, draft.span) for draft in comments if draft.span]
        if on_files:
            self._send_in_steps(pr_id, verdict, summary, commit, on_files, on_lines)
        else:
            lines = [
                {"path": draft.path, "body": draft.body, "side": span.end.side.value, "line": span.end.line}
                | ({"start_side": span.start.side.value, "start_line": span.start.line} if span.start != span.end else {})
                for draft, span in on_lines
            ]
            review = {"commit_id": commit, "event": verdict.value, "body": summary, "comments": lines}
            self._gh.post((f"repos/{repo}/pulls/{number}/reviews",), review)
        try:
            self._store.took_part(pr_id)
            self._details.read(repo, number)
        except FetchError:
            pass  # It was sent all the same: the next fetch shows it.

    def _send_in_steps(self, pr_id: str, verdict: Verdict, summary: str, commit: str, on_files: Sequence[Draft], on_lines: Sequence[tuple[Draft, Span]]) -> None:
        """Through a pending review, which only you see until it is submitted. It is deleted if a step fails."""
        threads = [
            {"path": draft.path, "body": draft.body, "side": span.end.side.value, "line": span.end.line}
            | ({"startSide": span.start.side.value, "startLine": span.start.line} if span.start != span.end else {})
            for draft, span in on_lines
        ]
        review = self._gh.mutate("Start", pull=pr_id, commit=commit, threads=threads)["addPullRequestReview"]["pullRequestReview"]["id"]
        try:
            for draft in on_files:
                added = self._gh.mutate("CommentOnFile", review=review, path=draft.path, body=draft.body)["addPullRequestReviewThread"]
                if added["thread"] is None:
                    raise FetchError(f"It didn't take the comment on {shown_path(draft.path)}.")
            self._gh.mutate("Submit", review=review, event=verdict.value, body=summary)
        except FetchError as error:
            try:
                self._gh.mutate("Discard", review=review)
            except FetchError as also:
                raise FetchError(f"{error} The review it started is still pending there, as it couldn't be deleted: {also}") from error
            raise

    def reply(self, repo: str, number: int, pr_id: str, comment: int, body: str) -> None:
        """Answers in the thread that comment started. Raises FetchError when GitHub refuses."""
        self._gh.post((f"repos/{repo}/pulls/{number}/comments/{comment}/replies",), {"body": body})
        self._reread_after_change(pr_id)

    def comment(self, repo: str, number: int, pr_id: str, body: str) -> None:
        """Adds a general comment. Raises FetchError when GitHub refuses."""
        self._gh.post((f"repos/{repo}/issues/{number}/comments",), {"body": body})
        self._reread_after_change(pr_id)

    def resolve(self, pr_id: str, thread: str, is_resolved: bool) -> None:
        """Marks a thread as resolved or not. Raises FetchError when GitHub refuses."""
        self._gh.mutate("Resolve" if is_resolved else "Unresolve", thread=thread)
        self._reread_after_change(pr_id)

    def viewed(self, repo: str, number: int) -> dict[str, ViewedState]:
        """Whether you marked each file of the pull request as viewed, by path. Asks GitHub each time. Raises FetchError."""
        owner, name = repo.split("/")
        states: dict[str, ViewedState] = {}
        after: tuple[str, ...] = ()
        while True:
            data, _ = self._gh.graphql("viewed.graphql", "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={number}", *after)
            try:
                files = data["repository"]["pullRequest"]["files"]
                states |= {node["path"]: ViewedState(node["viewerViewedState"]) for node in files["nodes"]}
                if not files["pageInfo"]["hasNextPage"]:
                    return states
                after = ("-f", f"after={files['pageInfo']['endCursor']}")
            except UNREADABLE as error:
                raise unreadable(error) from error

    def mark_viewed(self, pr_id: str, path: str, is_viewed: bool) -> None:
        """Raises FetchError when GitHub refuses."""
        self._gh.mutate("MarkViewed" if is_viewed else "UnmarkViewed", pull=pr_id, path=path)

    def _reread_after_change(self, pr_id: str) -> None:
        """For its row on the list. When that fails, the next fetch does it."""
        try:
            self._store.reread([pr_id])
        except FetchError:
            pass
