"""What you do in a review, on GitHub: comment, resolve threads, mark files as viewed, ask for another."""

from __future__ import annotations

from collections.abc import Sequence

from ..model import PullRequest, ViewedState
from .command import UNREADABLE, FetchError, Gh, unreadable
from .store import Store


class Reviewing:
    def __init__(self, gh: Gh, store: Store) -> None:
        self._gh = gh
        self._store = store

    def ask_to_review_again(self, pr: PullRequest, logins: Sequence[str]) -> None:
        """Asks those reviewers for another review of the pull request, on GitHub. Raises FetchError."""
        reviewers = (arg for login in logins for arg in ("-f", f"reviewers[]={login}"))
        self._gh.run(("gh", "api", "--method", "POST", f"repos/{pr.repo}/pulls/{pr.number}/requested_reviewers", *reviewers))
        try:
            self._store.reread([pr.id])
        except FetchError:
            pass  # They were asked all the same: the next fetch shows it.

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
