"""Runs `gh`."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import time
from collections.abc import Collection
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from typing import Any

from .. import commands

# What reading an answer of another shape than expected raises, such as an error page instead of JSON.
UNREADABLE = (ValueError, KeyError, TypeError, IndexError, AttributeError)

_TOO_MUCH = "Resource limits for this query exceeded"  # GitHub left out what is beyond them.
_TIMED_OUT = "Something went wrong while executing your query"  # GitHub's GraphQL API gave up waiting, and may go on.
# What gh prints when no connection to GitHub could be made: its own words when the name can't be looked up, else Go's.
# Nothing was sent then. A connection lost or left unanswered afterwards isn't among them.
_UNREACHED = re.compile(r"\berror connecting to |\bdial (?:tcp|udp)\b|\bTLS handshake timeout\b")


class FetchError(Exception):
    def __init__(self, message: str, output: bytes = b"", status: int | None = None) -> None:
        """`status` is the HTTP status of GitHub's refusal, which gh's own messages give; None when it wasn't reached."""
        super().__init__(message)
        self.output = output  # What gh printed all the same: GitHub can answer in part.
        self.status = int(match[1]) if status is None and (match := re.search(r"\bHTTP (\d{3})\b", message)) else status

    @property
    def is_unreached(self) -> bool:
        """Whether GitHub couldn't be reached at all, which an error of its servers and a refusal aren't."""
        return self.status is None and _UNREACHED.search(str(self)) is not None

    @property
    def is_refusal(self) -> bool:
        """Whether GitHub said no. Otherwise the answer was lost, and what was asked may be done all the same."""
        if self.status is not None:
            return self.status < HTTPStatus.INTERNAL_SERVER_ERROR
        try:  # Of its GraphQL API, gh gives the errors but no status.
            answer = json.loads(self.output)
            reasons = [str(error["message"]) for error in answer["errors"]]
            is_done = any((answer.get("data") or {}).values())
        except UNREADABLE:
            return False
        return bool(reasons) and not is_done and not any(reason.startswith(_TIMED_OUT) for reason in reasons)

    @property
    def is_given_up(self) -> bool:
        """Whether GitHub gave up on what was asked, as it does of too much at once: something smaller may work."""
        if self.status is not None:
            return self.status >= HTTPStatus.INTERNAL_SERVER_ERROR
        try:
            return any(str(error["message"]).startswith((_TIMED_OUT, _TOO_MUCH)) for error in json.loads(self.output)["errors"])
        except UNREADABLE:
            return False


@dataclass(frozen=True)
class Problem:
    """Why GitHub left something out of an answer."""

    message: str
    path: tuple[str | int, ...]  # From the answer's data to what is missing; empty when GitHub doesn't say.
    is_not_found: bool = False  # There is no such thing, as once it was deleted: GitHub didn't refuse it.

    @property
    def is_too_much(self) -> bool:
        """Whether that is only because too much was asked for at once."""
        return self.message.startswith(_TOO_MUCH)


class Gh:
    def __init__(self, queries_dir: Path) -> None:
        # Read once: the code that reads the answers stays the same until a restart too, whatever `git pull` changes.
        self._queries = {path.name: path.read_bytes().decode() for path in queries_dir.glob("*.graphql")}

    def digest(self, *queries: str) -> str:
        """Of those of queries/; empty when they are missing."""
        return "".join(hashlib.sha256(self._queries[name].encode()).hexdigest() for name in queries if name in self._queries)

    def _query(self, name: str) -> str:
        return self._queries.get(name, "")  # GitHub refuses an empty one, and says so.

    def graphql(self, query: str, *variables: str) -> tuple[dict[str, Any], list[Problem]]:
        """The data of one of queries/, and GitHub's errors about what it left out: one organization requiring single sign-on
        doesn't hide the others' pull requests. Raises FetchError when there is nothing to use."""
        try:
            output = self.run(("gh", "api", "graphql", "--raw-field", f"query={self._query(query)}", *variables))
        except FetchError as error:
            try:
                answer = json.loads(error.output)
                data, problems = answer["data"], [Problem(str(e["message"]), tuple(e.get("path") or ()), e.get("type") == "NOT_FOUND") for e in answer["errors"]]
            except UNREADABLE:
                raise error from None
            if not data or None in data.values():
                raise
            return data, problems
        data = json.loads(output)["data"]
        return data, []

    def mutate(self, operation: str, **variables: Any) -> dict[str, Any]:
        """Runs one of the operations of queries/send.graphql. Raises FetchError."""
        answer: dict[str, Any] = json.loads(self.post(("graphql",), {"query": self._query("send.graphql"), "operationName": operation, "variables": variables}))["data"]
        return answer

    def post(self, address: tuple[str, ...], body: dict[str, Any], method: str = "POST") -> bytes:
        """Raises FetchError, with GitHub's reason."""
        try:
            return self.run(("gh", "api", "--method", method, *address, "--input", "-"), json.dumps(body).encode())
        except FetchError as error:
            raise FetchError(refusal(error), error.output, error.status) from error

    def run(self, command: tuple[str, ...], stdin: bytes | None = None, timeout: float = 120) -> bytes:
        """`timeout` is in seconds."""
        try:
            result = commands.run(command, stdin or b"", timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise FetchError(f"Could not run gh: {error}") from error
        if result.returncode != 0:
            message = result.stderr.decode(errors="replace").strip() or f"gh exited with {result.returncode}"
            raise FetchError(message, result.stdout)
        return result.stdout

    def wait(self, seconds: float) -> None:
        """Gives GitHub time to work something out."""
        time.sleep(seconds)


def refusal(error: FetchError) -> str:
    """Why GitHub refused what was sent, which gh only says in part."""
    try:
        answer = json.loads(error.output)
        reasons = [reason if isinstance(reason, str) else str(reason["message"]) for reason in answer.get("errors", ())]
        return ". ".join(reasons) or str(answer.get("message") or answer["details"]["message"])
    except UNREADABLE:
        return str(error).removeprefix("gh: ") if error.is_refusal else str(error)


def unreadable(error: Exception) -> FetchError:
    return FetchError(f"GitHub's answer could not be read ({type(error).__name__}: {error})")


def incomplete(problems: Collection[Problem], *where: str) -> set[int]:
    """The positions, in the answer's list that is there, of the items that lack something."""
    return {at for problem in problems if problem.path[: len(where)] == where and len(problem.path) > len(where) and isinstance(at := problem.path[len(where)], int)}


def joined(problems: list[str]) -> str | None:
    """Each problem once, and only the first few: a whole batch can fail for the same reason."""
    return "; ".join(list(dict.fromkeys(problems))[:3]) or None
