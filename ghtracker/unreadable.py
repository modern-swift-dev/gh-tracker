"""Why a file that you edit, or something you wrote, can't be read. The pages say so, and show everything else."""

from __future__ import annotations

import json
from dataclasses import dataclass


@dataclass
class Unreadable(Exception):
    what: str  # A file's path, or what it is and the database it is in.
    reason: str  # A sentence.

    def __str__(self) -> str:
        return f"{self.what} can’t be read. {self.reason}"


def reason_of(error: Exception) -> str:
    """What reading or parsing it raised, as a sentence."""
    match error:
        case OSError():
            return f"{error.strerror}."
        case UnicodeDecodeError():
            return "It isn’t UTF-8."
        case json.JSONDecodeError() | RecursionError():
            return f"It isn’t JSON: {error}."
        case _:
            return "It isn’t what gh-tracker saves."
