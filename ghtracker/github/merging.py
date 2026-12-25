"""Merges pull requests on GitHub, through the stacks that it knows."""

from __future__ import annotations

import json
from collections.abc import Sequence
from http import HTTPStatus

from ..model import Branch, MergeMethod, MergeOptions, MergeProgress, PullRequest, RegisteredStack, parse_merge_options, parse_merge_request, parse_registered_stacks
from .command import UNREADABLE, FetchError, Gh, unreadable

_MERGE_READS = 180  # How many times the result of a merge is asked for, at most.
_MERGE_WAIT_SECONDS = 1.0  # A merge takes a few seconds, and GitHub then takes another two to rebase what is left of a stack.


class Merging:
    def __init__(self, gh: Gh, long_lived_branches: frozenset[str]) -> None:
        self._gh = gh
        self._long_lived_branches = long_lived_branches

    def merge_options(self, pr: PullRequest) -> MergeOptions:
        """Asks GitHub each time. Raises FetchError."""
        data, _ = self._gh.graphql("merge.graphql", "-f", f"id={pr.id}", "-f", f"branch={pr.head_ref}")
        try:
            return parse_merge_options(data["node"], pr.head_ref, self._long_lived_branches)
        except UNREADABLE as error:
            raise unreadable(error) from error

    def registered_stack(self, repo: str, number: int) -> RegisteredStack | None:
        """The stack that GitHub knows with that pull request. Raises FetchError."""
        try:
            return parse_registered_stacks(self._gh.run(("gh", "api", f"repos/{repo}/stacks?pull_request={number}")))
        except FetchError as error:
            if error.status == HTTPStatus.NOT_FOUND:
                return None
            raise
        except UNREADABLE as error:
            raise unreadable(error) from error

    def register_stack(self, repo: str, pulls: Sequence[int]) -> int:
        """Makes a stack of those pull requests, bottom first, which others see too. It takes two at least, and changes
        nothing else. Returns its number. Raises FetchError when GitHub refuses."""
        try:
            return int(json.loads(self._gh.post((f"repos/{repo}/stacks",), {"pull_requests": pulls}))["number"])
        except UNREADABLE as error:
            raise unreadable(error) from error

    def add_to_stack(self, repo: str, stack: int, pulls: Sequence[int]) -> None:
        """On top of it. Raises FetchError when GitHub refuses."""
        self._gh.post((f"repos/{repo}/stacks/{stack}/add",), {"pull_requests": pulls})

    def unstack(self, repo: str, stack: int) -> None:
        """Makes GitHub forget that stack. Its pull requests stay as they are. Raises FetchError when GitHub refuses."""
        self._gh.post((f"repos/{repo}/stacks/{stack}/unstack",), {})

    def merge(self, repo: str, number: int, head: str, method: MergeMethod) -> bool:
        """Merges the pull request, with those under it in its registered stack, if `head` is still its latest commit.
        Whether it is known to be done: False when GitHub didn't say after a while, or its answer was lost. Raises
        FetchError when GitHub refuses: nothing is merged then."""
        address = f"repos/{repo}/pulls/{number}/merge-async"  # The usual way refuses those that are in a stack, even alone.
        try:
            answer = self._gh.post((address,), {"sha": head, "merge_method": method.value.lower(), "merge_action": "direct_merge"}, "PUT")
        except FetchError as error:
            if not error.is_refusal:
                return False
            if error.status != HTTPStatus.CONFLICT:
                raise
            answer = error.output  # It is being merged already.
        try:
            request = parse_merge_request(answer)
        except UNREADABLE:
            return False
        id = request.id
        for _ in range(_MERGE_READS):
            if request.progress is MergeProgress.MERGED:
                return True
            if request.progress is MergeProgress.FAILED or id is None:
                raise FetchError(request.message)
            self._gh.wait(_MERGE_WAIT_SECONDS)
            try:
                request = parse_merge_request(self._gh.run(("gh", "api", f"{address}/{id}")))
            except (FetchError, *UNREADABLE):
                pass  # It goes on all the same.
        return False

    def change_base(self, repo: str, number: int, base: str) -> bool:
        """Whether it is known to be done: False when GitHub's answer was lost. Raises FetchError when it refuses."""
        try:
            self._gh.post((f"repos/{repo}/pulls/{number}",), {"base": base}, "PATCH")
        except FetchError as error:
            if error.is_refusal:
                raise
            return False
        return True

    def delete_branch(self, branch: Branch, head: str) -> None:
        """Only if `head` is still its latest commit. Raises FetchError when GitHub refuses."""
        self._gh.mutate("DeleteBranch", repository=branch.repository_id, branch=f"refs/heads/{branch.name}", head=head)

    def wait(self) -> None:
        """Before asking again what GitHub is working on."""
        self._gh.wait(_MERGE_WAIT_SECONDS)
