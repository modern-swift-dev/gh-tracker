"""What was said and asked on a pull request or an issue already, to tell what is new, and what is then told."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime

from .triage import Event, View


@dataclass(frozen=True)
class News:
    """One pull request or issue that newly needs you, as a notification tells it."""

    title: str
    reason: str
    repo: str
    number: int
    path: str  # Its page, on this server.
    view: View


@dataclass(frozen=True)
class Seen:
    """The events there were on a pull request or an issue."""

    names: frozenset[str]
    last: Mapping[str, datetime]  # When the last one was, in each place.

    @classmethod
    def of(cls, events: Iterable[Event]) -> Seen:
        last: dict[str, datetime] = {}
        names: set[str] = set()
        for event in events:
            names.add(event.name)
            last[event.place] = max(event.at, last.get(event.place, event.at))
        return cls(frozenset(names), last)

    def __or__(self, later: Seen) -> Seen:
        return Seen(self.names | later.names, {**self.last, **{place: max(at, self.last.get(place, at)) for place, at in later.last.items()}})

    def has(self, event: Event) -> bool:
        """One from before the last one in its place was there too, under one that was deleted since."""
        return event.name in self.names or (event.place in self.last and event.at < self.last[event.place])
