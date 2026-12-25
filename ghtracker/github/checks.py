"""The checks of a pull request: which there are, why one failed, and running them again."""

from __future__ import annotations

import json
import re
from collections.abc import Collection
from http import HTTPStatus

from ..logs import end_of_step, failed_step
from ..model import Check, Job, WorkflowRun, parse_checks
from .command import UNREADABLE, FetchError, Gh, refusal, unreadable
from .store import Store

_RERUN_READS = 6  # How many times checks that are re-run are read, at most, until they show it.
_RERUN_WAIT_SECONDS = 1.0  # Checks can still show as failed for a moment after they are re-run.


class Checks:
    def __init__(self, gh: Gh, store: Store) -> None:
        self._gh = gh
        self._store = store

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

    def rerun_failed_jobs(self, repo: str, run: WorkflowRun) -> None:
        """Raises FetchError when GitHub refuses."""
        self._gh.post((f"repos/{repo}/actions/runs/{run.id}/rerun-failed-jobs",), {})

    def reread_after_rerun(self, pr_id: str, failed: Collection[Job]) -> None:
        """Reads the pull request again once GitHub shows new jobs in place of those that failed, or after a few seconds:
        it shows none at first. When that fails, the next fetch does it."""
        old, waited_for = {job.id for job in failed}, {(job.run.id, job.name) for job in failed}
        try:
            for _ in range(_RERUN_READS):
                if waited_for <= {(check.job.run.id, check.job.name) for check in self.all(pr_id) if check.job and check.job.id not in old}:
                    break
                self._gh.wait(_RERUN_WAIT_SECONDS)
            self._store.reread([pr_id])
        except FetchError:
            pass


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
