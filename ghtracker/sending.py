"""Sends what you wrote, on a pull request or an issue: never twice at the same time, and kept until it is sent."""

from __future__ import annotations

import threading
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass

from .github.posting import NotDone, Refused
from .unreadable import Unreadable

OTHER_TAB = "You changed or sent this text in another tab. Copy what you need from here, then reload the page."
UNANSWERED = "GitHub didn’t answer. What you see now is what it has: try again if that isn’t what you asked for."
NOT_FOUND = "GitHub didn’t answer, and {} can’t be found there. It may still show: look there before you send it again."

# Saves a text in the place of one of the others, as Drafts.save_text does: an empty one is deleted. Returns whether it
# is there now.
type Keep = Callable[[str, Collection[str]], bool]


@dataclass
class NotSent(Exception):
    """Why something wasn't sent to GitHub."""

    reason: str
    pending_url: str | None = None  # The review you started there.
    new_head: str | None = None  # The pull request's latest commit, when that is why.
    is_stale: bool = False  # The page doesn't show all you wrote.


class Sending:
    """What is being sent. GitHub can take minutes to answer, and every tab has it all meanwhile."""

    def __init__(self) -> None:
        self._lock = threading.Lock()  # Guards the next one.
        self._being_sent: set[tuple[str, str]] = set()  # The address of what it is about, and what it is.

    @contextmanager
    def once_at_a_time(self, address: str, what: str) -> Iterator[None]:
        """While that is being sent. Raises NotSent when it is already."""
        sent = address.lower(), what  # GitHub ignores capitals.
        with self._lock:
            if sent in self._being_sent:
                raise NotSent("It is being sent already, maybe from another tab. Wait until that ends.")
            self._being_sent.add(sent)
        try:
            yield
        finally:
            with self._lock:
                self._being_sent.remove(sent)

    def say(self, address: str, about: str, body: str, was: Collection[str], keep: Keep, send: Callable[[str], None]) -> None:
        """Sends that text, saved in the place of one of `was`, and forgets it once it is sent. When another one is there,
        or none since it was sent, nothing is. `about` is what it is for, as for the drafts. Raises NotSent, and keeps
        it."""
        if not body.strip():
            raise NotSent("Write something first.")
        with self.once_at_a_time(address, about):
            if not keep(body, was):
                raise NotSent(OTHER_TAB)
            try:
                send(body)
            except NotDone as error:
                raise not_sent(error, NOT_FOUND.format("what you wrote")) from error
            with suppress(Unreadable):  # It was sent: only what is saved got damaged meanwhile, and the page says so.
                keep("", (body,))


def not_sent(error: NotDone, unanswered: str) -> NotSent:
    """What the page says: GitHub's reason when it refused, or `unanswered`."""
    return NotSent(f"GitHub refused it: {error}" if isinstance(error, Refused) else unanswered)
