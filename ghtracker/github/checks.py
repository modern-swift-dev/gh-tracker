"""The checks of a pull request: which there are, and why one failed."""

from __future__ import annotations

import json
import re
from http import HTTPStatus

from ..logs import end_of_step, failed_step
from ..model import Check, parse_checks
from .command import UNREADABLE, FetchError, Gh, refusal, unreadable


class Checks:
    def __init__(self, gh: Gh) -> None:
        self._gh = gh

    def all(self, pr_id: str) -> tuple[Check, ...]:
        """Every check of the pull request's latest commit. Asks GitHub each time. Raises FetchError."""
        checks: list[Check] = []
        after: tuple[str, ...] = ()
        while True:
            data, _ = self._gh.graphql("checks.graphql", "-f", f"id={pr_id}", *after)
            try:
                checks += parse_checks(data["node"])
                rollup = data["node"]["commits"]["nodes"][0]["commit"]["statusCheckRollup"]
                if rollup is None or not rollup["contexts"]["pageInfo"]["hasNextPage"]:
                    return tuple(checks)
                after = ("-f", f"after={rollup['contexts']['pageInfo']['endCursor']}")
            except UNREADABLE as error:
                raise unreadable(error) from error

    def why_it_failed(self, repo: str, job_id: int) -> str:
        """The end of the log of a GitHub Actions job's failed step. Raises FetchError, which says why there is none."""
        no_step = FetchError("None of its steps failed, so no log says why it did.")
        try:
            job = json.loads(self._gh.run(("gh", "api", f"repos/{repo}/actions/jobs/{job_id}")))
            step, has_steps = failed_step(job), bool(job["steps"])
        except FetchError as error:
            raise FetchError(f"GitHub doesn’t let you read this check: {refusal(error)}" if error.status else str(error)) from error
        except UNREADABLE as error:
            raise unreadable(error) from error
        if step is None and has_steps:
            raise no_step
        try:
            log = self._gh.run(("gh", "api", "--allow-escape-sequences", f"repos/{repo}/actions/jobs/{job_id}/logs"))
        except FetchError as error:
            if error.status is None:
                raise _not_downloaded(error) from error
            if error.status == HTTPStatus.GONE:  # GitHub forgets its steps too.
                raise FetchError("GitHub deleted this log: it only keeps them for some time.") from error
            raise no_step if step is None else FetchError(f"GitHub doesn’t let you read this log: {refusal(error)}") from error
        if step is None:
            raise no_step
        return end_of_step(log, step)


def _not_downloaded(error: FetchError) -> FetchError:
    """GitHub sends logs from another address, which gh gives with a key to the log: only its host is shown."""
    if "unknown flag" in str(error):
        return FetchError("Reading why a check failed takes gh 2.97 or later: update it, then try again.")
    match = re.match(r'\w+ "https://([\w.-]+)[^"]*": (.*)', str(error), re.DOTALL)
    host, reason = (match[1], match[2]) if match else ("*.blob.core.windows.net", str(error))
    return FetchError(
        f"The log couldn’t be downloaded from {host}: {reason.rstrip('.')}. A firewall such as Little Snitch can block that address while the rest of GitHub works: "
        "allow *.blob.core.windows.net."
    )
