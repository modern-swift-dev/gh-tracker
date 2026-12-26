"""What GitHub says of a merge before it: how it can be done, and the stack that it knows."""

from __future__ import annotations

from http import HTTPStatus

from ..model import MergeOptions, PullRequest, RegisteredStack, parse_merge_options, parse_registered_stacks
from .command import UNREADABLE, FetchError, Gh, unreadable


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
