"""Picks why a GitHub Actions job failed out of its log."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from io import BytesIO
from typing import Any

_LINES = 100  # Shown at most.
_LONGEST = 2000  # Characters of a line.
_SECOND = 19  # A log's times are finer than those of its steps: this much of `2026-12-20T10:00:05.1234567Z` is the second.
_TIME = re.compile(rb"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[.\d]*Z ?")
# Colours, links and other terminal codes, then the control characters left.
_CODES = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?|[@-Z\\-_])|[\x00-\x08\x0b-\x1f\x7f]")
_ERROR, _STEP = b"##[error]", b"##[group]Run "
_AFTER = (_STEP, b"Post job cleanup.", b"Cleaning up orphan processes")  # How what comes after a failed step starts.


@dataclass(frozen=True)
class FailedStep:
    name: str
    first_second: bytes
    last_second: bytes
    shared: int  # How many steps before it started in its first second.
    together: int  # How many did in all, itself included.


def failed_step(job: Mapping[str, Any]) -> FailedStep | None:
    """The first step that failed, or else that was stopped, of a job as GitHub's REST API gives it."""
    steps = job["steps"]
    for conclusion in ("failure", "timed_out", "cancelled"):
        for index, step in enumerate(steps):
            if step["conclusion"] == conclusion and step["started_at"]:
                same = [at for at, other in enumerate(steps) if other["started_at"] == step["started_at"] and other["conclusion"] != "skipped" and other["name"] != "Set up job" and at != index]
                return FailedStep(step["name"], _second(step["started_at"]), _second(step["completed_at"] or "9999"), shared=sum(at < index for at in same), together=len(same) + 1)
    return None


def end_of_step(log: bytes, step: FailedStep) -> str:
    """The step's last lines, with the last error among them, as plain text. A log doesn't say which step a line is from:
    its time does, to the second, then how steps start. Some leave no line: when fewer starts show than steps started in
    its first second, which one is its own isn't known. When in doubt, lines of the steps before are kept."""
    lines: list[bytes] = []
    starts: list[int] = []  # Where steps start in its first second.
    second = b""
    for line in BytesIO(log.removeprefix(b"\xef\xbb\xbf")):
        if time := _TIME.match(line):
            second = line[:_SECOND]
            line = line[time.end() :]
        if step.first_second <= second <= step.last_second:
            if second == step.first_second and line.startswith(_AFTER):
                starts.append(len(lines))
            lines.append(line)
    if step.together <= len(starts) and lines[starts[step.shared]].startswith(_STEP):
        own = lines[starts[step.shared] :]
        if any(line.startswith(_ERROR) for line in own):  # Without one, a step started others, which count as many.
            lines = own
    error = max((index for index, line in enumerate(lines) if line.startswith(_ERROR)), default=None)
    if error is not None:
        end = next((index for index in range(error + 1, len(lines)) if lines[index].startswith(_AFTER)), len(lines))
        lines = lines[: min(end, error + _LINES - 20)]  # Some lines before it are kept: they often say more.
    return "\n".join(_plain(line) for line in lines[-_LINES:])


def _second(time: str) -> bytes:
    return time[:_SECOND].encode()


def _plain(line: bytes) -> str:
    """What a terminal would show of it in the end: a progress bar is written over again and again."""
    shown = line.rstrip(b"\r\n").rpartition(b"\r")[2]
    text = _CODES.sub("", shown[: 4 * _LONGEST].decode(errors="replace"))
    return text if len(text) <= _LONGEST and len(shown) <= 4 * _LONGEST else text[:_LONGEST] + "…"
