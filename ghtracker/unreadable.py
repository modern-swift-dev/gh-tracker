"""Why one of the files that you can edit, or damage, can't be read. The pages say so, and show everything else."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Unreadable(Exception):
    path: Path
    reason: str  # A sentence.

    def __str__(self) -> str:
        return f"{self.path} can’t be read. {self.reason}"


def reason_of(error: Exception) -> str:
    """What reading or parsing the file raised, as a sentence."""
    match error:
        case OSError():
            return f"{error.strerror}."
        case UnicodeDecodeError():
            return "It isn’t UTF-8."
        case json.JSONDecodeError() | RecursionError():
            return f"It isn’t JSON: {error}."
        case _:
            return "It isn’t what gh-tracker saves."
