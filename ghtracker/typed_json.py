"""Dataclasses as JSON, checked against their types when read back: one whose fields changed isn't taken for the new one."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import fields, is_dataclass
from datetime import datetime
from enum import Enum
from functools import cache
from types import NoneType, UnionType
from typing import Any, TypeVar, cast, get_args, get_origin, get_type_hints

_T = TypeVar("_T")
_hints = cache(get_type_hints)


def to_json(value: object) -> Any:
    """What json.dumps takes, of dataclasses, enums, times with their zone, and what holds them."""
    match value:
        case Enum():
            return value.value
        case datetime():
            return value.isoformat()
        case tuple() | frozenset():
            return [to_json(one) for one in value]
        case Mapping():
            return {to_json(key): to_json(one) for key, one in value.items()}
        case None | bool() | int() | float() | str():
            return value
    if is_dataclass(value):
        return {field.name: to_json(getattr(value, field.name)) for field in fields(value)}
    raise TypeError(value)


def from_json(kind: type[_T], saved: object) -> _T:
    """Raises ValueError when it isn't what to_json gives for one of that type."""
    return cast(_T, _read(kind, saved))


def _read(kind: Any, saved: object) -> Any:
    origin, args = get_origin(kind), get_args(kind)
    if origin is UnionType:  # Of one type and None.
        if saved is None:
            return None
        (kind,) = (arg for arg in args if arg is not NoneType)
        return _read(kind, saved)
    if origin is tuple and isinstance(saved, list):
        kinds = args[:1] * len(saved) if args[-1] is Ellipsis else args
        return tuple(_read(one_kind, one) for one_kind, one in zip(kinds, saved, strict=True))
    if origin is frozenset and isinstance(saved, list):
        return frozenset(_read(args[0], one) for one in saved)
    if origin in (dict, Mapping) and isinstance(saved, dict):
        return {_read(args[0], key): _read(args[1], one) for key, one in saved.items()}
    if isinstance(kind, type) and is_dataclass(kind) and isinstance(saved, dict):
        hints = _hints(kind)
        names = [field.name for field in fields(kind)]
        if saved.keys() == set(names):
            return kind(**{name: _read(hints[name], saved[name]) for name in names})
    elif isinstance(kind, type) and issubclass(kind, Enum):
        return kind(saved)
    elif kind is datetime and isinstance(saved, str):
        at = datetime.fromisoformat(saved)
        if at.tzinfo:  # One without can't be compared with GitHub's.
            return at
    elif kind in (bool, int, float, str) and type(saved) is kind:
        return saved
    raise ValueError(saved)
