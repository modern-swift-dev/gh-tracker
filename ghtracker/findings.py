"""What an agent found while it reviewed a pull request: read from the file its prompt named, which can hold anything."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from .unreadable import reason_of

_MOST_BYTES = 1_000_000
_MOST_FINDINGS = 500


class Severity(Enum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


@dataclass(frozen=True)
class Finding:
    id: str
    path: str
    line: int | None  # Of the new version. None for the whole file.
    severity: Severity
    text: str
    commit: str  # The one the agent reviewed.


class FindingsError(Exception):
    """Why the file can't be read, or the one beside it at `path`."""

    def __init__(self, reason: str, path: Path | None = None) -> None:
        super().__init__(reason)
        self.path = path


def read_findings(path: Path) -> tuple[Finding, ...]:
    """Those you haven't kept or discarded; none until there is a file. Raises FindingsError."""
    try:
        if not path.is_file():
            return ()
        if path.stat().st_size > _MOST_BYTES:
            raise FindingsError("It is over 1 MB.")
        content = json.loads(path.read_bytes())
    except (OSError, ValueError, RecursionError) as error:
        raise FindingsError(reason_of(error)) from error
    if not isinstance(content, dict) or not isinstance(content.get("findings"), list):
        raise FindingsError("It has no list of findings.")
    commit = content.get("commit")
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise FindingsError("It doesn’t give the full hash of the commit reviewed.")
    if len(content["findings"]) > _MOST_FINDINGS:
        raise FindingsError(f"It has over {_MOST_FINDINGS} findings.")
    handled = _handled(path)
    findings = dict.fromkeys(_finding(number, entry, commit) for number, entry in enumerate(content["findings"], start=1))
    return tuple(finding for finding in findings if finding.id not in handled)


def stamp(path: Path) -> str:
    """Changes when read_findings would."""
    return "-".join(str(file.stat().st_mtime_ns) if file.exists() else "" for file in (path, path.with_suffix(".handled")))


def mark_handled(path: Path, finding: str) -> None:
    """It isn't shown again: you kept or discarded it. Raises FindingsError."""
    file = path.with_suffix(".handled")
    tmp = path.with_suffix(".handled-tmp")
    tmp.write_text(json.dumps(sorted(_handled(path) | {finding})))
    tmp.replace(file)


def _handled(path: Path) -> frozenset[str]:
    file = path.with_suffix(".handled")
    try:
        ids = json.loads(file.read_text())
        if not isinstance(ids, list):
            raise TypeError(ids)
        return frozenset(ids)
    except FileNotFoundError:
        return frozenset()
    except (OSError, ValueError, TypeError, RecursionError) as error:
        raise FindingsError(f"The list of those you kept or discarded is damaged. {reason_of(error)}", file) from error


def _is_path(path: str) -> bool:
    """JSON can hold characters that no file's name has."""
    try:
        return bool(path.encode("utf-8", "surrogateescape"))
    except UnicodeEncodeError:
        return False


def _finding(number: int, entry: object, commit: str) -> Finding:
    if not isinstance(entry, dict):
        raise FindingsError(f"Finding {number} isn’t an object.")
    path, line, severity, text = (entry.get(name) for name in ("file", "line", "severity", "text"))
    if not isinstance(path, str) or not isinstance(text, str) or not text.strip() or not _is_path(path):
        raise FindingsError(f"Finding {number} needs a file and a text.")
    if line is not None and (not isinstance(line, int) or isinstance(line, bool)):
        raise FindingsError(f"The line of finding {number} isn’t a number.")
    if severity not in [known.value for known in Severity]:
        raise FindingsError(f"The severity of finding {number} isn’t high, medium or low.")
    id = hashlib.sha256(json.dumps([commit, path, line, text]).encode()).hexdigest()[:32]
    return Finding(id, path, line, Severity(severity), text, commit)
