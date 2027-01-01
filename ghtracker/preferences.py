"""The settings that the server uses, and the few of them that the settings page changes in config.env."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from .config import Config, Preference, config_of, env_values, read_env_file, with_value
from .unreadable import reason_of

_MOST = 9999  # Of any number the page takes: far more than makes sense, and far less than a length of time can hold.
_CHANGED = "config.env changed since this page was loaded, so nothing was saved. Reload the page, then try again."


class NotSaved(Exception):
    """Why nothing was written, as a sentence."""


@dataclass(frozen=True)
class Shown:
    """What the settings page is made from."""

    config: Config  # What the server uses.
    fixed: frozenset[Preference]  # Those that environment variables set.
    path: Path
    stamp: str  # Of the file as it is: to be sent back with a change.
    problem: str  # Why the file can't be used as it is; empty when it can.
    is_behind: bool  # The file says something else than what the server uses.


@dataclass(frozen=True)
class Saved:
    value: str  # As the page shows it.
    stamp: str  # Of the file, which has it now.


class Preferences:
    def __init__(self, config: Config, path: Path, on_changed: Callable[[Config, Config], None]) -> None:
        """`on_changed` gets the settings before and after each change."""
        self.config = config  # Replaced whole. Who needs several settings reads it once: they are then all from before a change, or all from after.
        self._path = path
        self._on_changed = on_changed
        self._lock = threading.Lock()  # Around the file and the field above, so that they change together.

    def shown(self) -> Shown:
        with self._lock:
            stamp, problem, is_behind = "", "", False
            try:
                content = read_env_file(self._path)
                stamp = _stamp(content)
                is_behind = config_of(content or b"", self._path) != self.config
            except ValueError as error:
                problem = str(error)
            fixed = frozenset(preference for preference in Preference if _is_fixed(preference))
            return Shown(self.config, fixed, self._path, stamp, problem, is_behind)

    def save(self, preference: Preference, typed: str, stamp: str) -> Saved:
        """Writes what you typed or picked in the file, if it is still the one with that stamp, and uses it from then on.
        What else you changed in the file still waits for a restart. Raises NotSaved."""
        with self._lock:
            if _is_fixed(preference):
                raise NotSaved(f"The environment variable {preference.value} sets it, and wins over config.env.")
            value = _written(preference, typed.strip(), self.config)
            try:
                before = read_env_file(self._path)
                if _stamp(before) != stamp:
                    raise NotSaved(_CHANGED)
                values = env_values(before or b"", self._path)
                after = with_value(before or b"", preference, value)
                if env_values(after, self._path) != values | {preference.value: value}:
                    raise NotSaved(f"“{value}” can’t be written in config.env.")
                read = config_of(after, self._path)  # The server must still start with it.
                _replace(self._path, before, after)
            except ValueError as error:
                raise NotSaved(f"Nothing was saved. {error}") from error
            except OSError as error:
                raise NotSaved(f"{self._path} can’t be written. {reason_of(error)}") from error
            was, self.config = self.config, _with(self.config, preference, read)
            self._on_changed(was, self.config)
            return Saved(shown_value(preference, self.config), _stamp(after))


def shown_value(preference: Preference, config: Config) -> str:
    """As the page shows it, and takes it back: a goal that is worked out is empty."""
    match preference:
        case Preference.NOTIFICATIONS:
            return "on" if config.notifications else "off"
        case Preference.DAILY_GOAL:
            return "" if config.daily_review_goal is None else str(config.daily_review_goal)
        case Preference.WEEKLY_GOAL:
            return "" if config.weekly_review_goal is None else str(config.weekly_review_goal)
        case Preference.REVIEWS_PER_PR:
            return str(config.reviews_per_pr)
        case Preference.REVIEW_TARGET:
            return str(config.review_target_hours)
        case Preference.AGENT:
            return config.default_agent
        case Preference.CACHE_TTL:
            minutes, seconds = divmod(config.cache_ttl_seconds, 60)
            return f"{config.cache_ttl_seconds / 60:.2f}" if seconds else str(minutes)


def _written(preference: Preference, typed: str, config: Config) -> str:
    """What config.env says for it. Raises NotSaved for a wrong value."""
    match preference:
        case Preference.NOTIFICATIONS:
            if typed not in ("on", "off"):
                raise NotSaved("Notifications are on or off.")
            return typed
        case Preference.DAILY_GOAL | Preference.WEEKLY_GOAL:
            return str(_number(typed, 0, ", or nothing to have it worked out")) if typed else ""
        case Preference.REVIEWS_PER_PR | Preference.REVIEW_TARGET:
            return str(_number(typed, 0))
        case Preference.AGENT:
            if config.agent(typed) is None:
                raise NotSaved("No such agent. Agents are added in config.env, and there after a restart.")
            return typed
        case Preference.CACHE_TTL:
            return str(_number(typed, 1) * 60)


def _number(typed: str, least: int, otherwise: str = "") -> int:
    if not re.fullmatch(r"[0-9]{1,9}", typed) or not least <= (number := int(typed)) <= _MOST:
        raise NotSaved(f"Write a whole number from {least} to {_MOST}{otherwise}.")
    return number


def _with(config: Config, preference: Preference, read: Config) -> Config:
    """The same settings, but for that one, which is as `read`."""
    match preference:
        case Preference.NOTIFICATIONS:
            return replace(config, notifications=read.notifications)
        case Preference.DAILY_GOAL:
            return replace(config, daily_review_goal=read.daily_review_goal)
        case Preference.WEEKLY_GOAL:
            return replace(config, weekly_review_goal=read.weekly_review_goal)
        case Preference.REVIEWS_PER_PR:
            return replace(config, reviews_per_pr=read.reviews_per_pr)
        case Preference.REVIEW_TARGET:
            return replace(config, review_target_hours=read.review_target_hours)
        case Preference.AGENT:
            return replace(config, default_agent=read.default_agent)
        case Preference.CACHE_TTL:
            return replace(config, cache_ttl_seconds=read.cache_ttl_seconds)


def _is_fixed(preference: Preference) -> bool:
    return preference.value in os.environ


def _stamp(content: bytes | None) -> str:
    return "none" if content is None else hashlib.sha256(content).hexdigest()


def _replace(path: Path, before: bytes | None, after: bytes) -> None:
    """Whole or not at all: another file, with the same owner and permissions, takes the place of the one that is there,
    or of the one a symbolic link leads to. Raises OSError, or NotSaved when it isn't the one read `before` anymore."""
    path.parent.mkdir(parents=True, exist_ok=True)
    target = os.path.realpath(path)
    descriptor, new = tempfile.mkstemp(prefix=".config.env-", dir=os.path.dirname(target))  # Beside it: only then is the change a single step.
    try:
        with open(descriptor, "wb") as file:
            file.write(after)
            if before is not None:
                with open(target, "r+b") as old:  # One you made read-only is left alone.
                    was = os.fstat(old.fileno())
                os.fchown(file.fileno(), was.st_uid, was.st_gid)
                os.fchmod(file.fileno(), was.st_mode & 0o7777)
            file.flush()
            os.fsync(file.fileno())
        if read_env_file(path) != before:
            raise NotSaved(_CHANGED)
        os.replace(new, target)
    except BaseException:
        os.unlink(new)
        raise
