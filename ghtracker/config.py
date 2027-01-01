"""What you set in `~/.config/ghtracker/`: settings in `config.env` (real environment variables win), agents, and the actions in `prompts/`."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum, StrEnum
from pathlib import Path

from .unreadable import Unreadable, reason_of

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = Path.home() / ".config" / "ghtracker"  # Yours: gh-tracker only adds the actions you create from the page, and changes the preferences you change there.
CONFIG_FILE = CONFIG_DIR / "config.env"
PROMPTS_DIR = CONFIG_DIR / "prompts"

# Shell commands run in the PR's working directory. $GHT_PROMPT holds the prompt text,
# $GHT_PROMPT_FILE the path of a file containing it.
_BUILTIN_AGENTS = {
    "claude": 'claude "$GHT_PROMPT"',
    "codex": 'codex "$GHT_PROMPT"',
    "copilot": 'copilot -i "$GHT_PROMPT"',
}
_AGENT_PREFIX = "GHT_AGENT_"


class Preference(StrEnum):
    """The settings of config.env that the settings page can change, in its order. It can't change any other: some say
    what is run on your Mac."""

    NOTIFICATIONS = "GHT_NOTIFICATIONS"
    DAILY_GOAL = "GHT_DAILY_REVIEW_GOAL"
    WEEKLY_GOAL = "GHT_WEEKLY_REVIEW_GOAL"
    REVIEWS_PER_PR = "GHT_REVIEWS_PER_PR"
    REVIEW_TARGET = "GHT_REVIEW_TARGET_HOURS"
    AGENT = "GHT_AGENT"
    CACHE_TTL = "GHT_CACHE_TTL"


@dataclass(frozen=True)
class Agent:
    name: str
    command: str


class Target(Enum):
    """What an action runs on, as `for:` in its front matter says."""

    PULL_REQUEST = "pull request"
    ISSUE = "issue"


@dataclass(frozen=True)
class Action:
    """One prompt file in prompts/. The label shown in the page is the name in its front matter, or its first `# ` heading."""

    id: str
    label: str
    description: str  # From the front matter; empty without one.
    path: Path
    prompt: str  # Without the front matter.
    target: Target


class NotCreated(Exception):
    """Why an action can't be created."""


@dataclass(frozen=True)
class Config:
    port: int
    cache_ttl_seconds: int
    workdir_template: str
    agents: tuple[Agent, ...]
    default_agent: str
    daily_review_goal: int | None  # None: worked out, see stats.review_goals. 0: no goal.
    weekly_review_goal: int | None
    reviews_per_pr: int  # Reviews a pull request needs, to work out the goals.
    review_target_hours: int  # Working hours a review should wait at most.
    long_lived_branches: frozenset[str]  # Nothing is stacked on a pull request from one of them.
    notifications: bool  # On your Mac, about pull requests and issues that newly need you. The server then fetches with no page open.

    def agent(self, name: str) -> Agent | None:
        return next((a for a in self.agents if a.name == name), None)


def load_config(env_file: Path = CONFIG_FILE) -> Config:
    """Raises ValueError for a setting that is wrong, and says which."""
    return config_of(read_env_file(env_file) or b"", env_file)


def config_of(content: bytes, env_file: Path) -> Config:
    """What load_config gives when that is in the file. Raises ValueError as it does."""
    return _config(env_values(content, env_file) | {k: v for k, v in os.environ.items() if k.startswith("GHT_")})


def _config(values: Mapping[str, str]) -> Config:
    """Raises ValueError for a setting that is wrong, and says which."""
    commands = dict(_BUILTIN_AGENTS)
    for key, value in values.items():
        if key.startswith(_AGENT_PREFIX) and value:
            commands[key.removeprefix(_AGENT_PREFIX).lower()] = value
    agents = tuple(Agent(name, command) for name, command in commands.items())

    default_agent = values.get("GHT_AGENT", "claude").lower()
    if default_agent not in commands:
        raise ValueError(f"GHT_AGENT={default_agent} but no such agent; known: {', '.join(commands)}")

    return Config(
        port=_number(values, "GHT_PORT", 8765, least=1, most=65535),
        cache_ttl_seconds=_number(values, "GHT_CACHE_TTL", 900, least=60),  # Under the time a fetch takes, an open page would fetch without end.
        workdir_template=values.get("GHT_WORKDIR", "~/dev/{owner}/{name}"),
        agents=agents,
        default_agent=default_agent,
        daily_review_goal=_goal(values, "GHT_DAILY_REVIEW_GOAL"),
        weekly_review_goal=_goal(values, "GHT_WEEKLY_REVIEW_GOAL"),
        reviews_per_pr=_number(values, "GHT_REVIEWS_PER_PR", 2),
        review_target_hours=_number(values, "GHT_REVIEW_TARGET_HOURS", 8),
        long_lived_branches=frozenset(
            name for part in values.get("GHT_LONG_LIVED_BRANCHES", "main,master,develop").split(",") if (name := part.strip())
        ),
        notifications=_is_on("GHT_NOTIFICATIONS", values.get("GHT_NOTIFICATIONS", "on")),
    )


def load_actions(prompts_dir: Path) -> tuple[tuple[Action, ...], tuple[Unreadable, ...]]:
    """The actions, and the files that can't be read. None without the folder. Read on every request, so new or renamed
    prompt files show up without a restart."""
    actions: list[Action] = []
    problems: list[Unreadable] = []
    for path in sorted(prompts_dir.glob("*.md")):
        if path.name.startswith("."):
            continue  # An editor's: Emacs makes a broken link beside a file with unsaved changes.
        try:
            actions.append(_read_action(path))
        except Unreadable as error:
            problems.append(error)
        except (OSError, UnicodeDecodeError) as error:
            problems.append(Unreadable(str(path), reason_of(error)))
    return tuple(actions), tuple(problems)


# The comment is in the front matter so that agents don't get it.
_NEW_ACTIONS: dict[Target, str] = {
    Target.PULL_REQUEST: """---
name: {name}
description:
# Write the prompt under this header, which agents don't get. These are filled in:
# {{{{url}}}} {{{{repo}}}} {{{{number}}}} {{{{title}}}} {{{{head_ref}}}} {{{{base_ref}}}} {{{{lane}}}} {{{{workdir}}}} {{{{findings}}}}
---

The pull request is {{{{url}}}}, and you are in {{{{workdir}}}}.
""",
    Target.ISSUE: """---
name: {name}
description:
for: issue
# Write the prompt under this header, which agents don't get. These are filled in:
# {{{{url}}}} {{{{repo}}}} {{{{number}}}} {{{{title}}}} {{{{lane}}}} {{{{workdir}}}}
---

The issue is {{{{url}}}}, and you are in {{{{workdir}}}}.
""",
}


def create_action(name: str, prompts_dir: Path, target: Target = Target.PULL_REQUEST) -> Action:
    """Makes a prompt file to fill in, named after the action. Raises NotCreated."""
    name = " ".join(name.split())
    stem = re.sub(r"[\W_]+", "-", name.lower()).strip("-")
    if not stem:
        raise NotCreated("The name needs a letter or a digit.")
    path = prompts_dir / f"{stem}.md"
    try:
        prompts_dir.mkdir(parents=True, exist_ok=True)
        with path.open("x") as file:
            file.write(_NEW_ACTIONS[target].format(name=name))
    except FileExistsError as error:
        raise NotCreated(f"{path} already exists: pick another name.") from error
    except OSError as error:
        raise NotCreated(f"Could not create {path}: {error.strerror}.") from error
    return _read_action(path)


_FRONT_MATTER = re.compile(r"\A---\n(.*?)^---[ \t]*(?:\n|\Z)", re.DOTALL | re.MULTILINE)


def _read_action(path: Path) -> Action:
    """Raises OSError, UnicodeDecodeError, or Unreadable for a `for:` that isn't known."""
    prompt = path.read_text()
    name = description = ""
    target = Target.PULL_REQUEST
    if header := _FRONT_MATTER.match(prompt):
        name, description = _field("name", header[1]) or "", _field("description", header[1]) or ""
        if (value := _field("for", header[1])) is not None:
            target = _target(path, value)
        prompt = prompt[header.end():].lstrip("\n")
    heading = next((line[2:].strip() for line in prompt.splitlines() if line.startswith("# ")), "")
    return Action(id=path.stem, label=name or heading or path.stem, description=description, path=path, prompt=prompt, target=target)


def _target(path: Path, value: str) -> Target:
    try:
        return Target(value)
    except ValueError as error:
        known = " or ".join(f"“for: {target.value}”" for target in (Target.ISSUE, Target.PULL_REQUEST))
        raise Unreadable(str(path), f"Its “for:” line says “{value}”: write {known}.") from error


def _field(name: str, front_matter: str) -> str | None:
    """Its value, on one line; None without that line."""
    match = re.search(rf"^{name}:[ \t]*(.*?)[ \t]*$", front_matter, re.MULTILINE)
    return _unquoted(match[1]) if match else None


def _is_on(name: str, value: str) -> bool:
    match value.lower():
        case "on":
            return True
        case "off":
            return False
        case _:
            raise ValueError(f"{name}={value}, instead of on or off")


def _number(values: Mapping[str, str], name: str, default: int, least: int = 0, most: int | None = None) -> int:
    value = values.get(name, str(default))
    if not re.fullmatch(r"[0-9]{1,18}", value) or not least <= (number := int(value)) <= (most or number):
        raise ValueError(f"{name}={value}, instead of a whole number " + (f"from {least} to {most}" if most else f"of {least} or more"))
    return number


def _goal(values: Mapping[str, str], name: str) -> int | None:
    return _number(values, name, 0) if values.get(name) else None


_QUOTED = re.compile(r"""'([^']*)'|"((?:[^"\\]|\\.)*)\"""")


def _unquoted(value: str) -> str:
    """Without the quotes around it, if those are one pair: a command can start and end with two others."""
    match = _QUOTED.fullmatch(value)
    return value if match is None else match[1] if match[1] is not None else match[2]


_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")


def read_env_file(path: Path) -> bytes | None:
    """None when there is none. Raises ValueError when it can't be read."""
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise ValueError(str(Unreadable(str(path), reason_of(error)))) from error


def env_values(content: bytes, path: Path) -> dict[str, str]:
    """KEY=VALUE lines. One pair of surrounding quotes is removed; nothing is expanded. Raises ValueError for anything
    else."""
    values: dict[str, str] = {}
    try:
        text = content.decode()
    except UnicodeDecodeError as error:
        raise ValueError(str(Unreadable(str(path), reason_of(error)))) from error
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = _LINE.match(line)
        if not match:
            raise ValueError(f"{path}: cannot parse line: {line!r}")
        key, value = match.groups()
        values[key] = _unquoted(value)
    return values


def with_value(content: bytes, preference: Preference, value: str) -> bytes:
    """A file that env_values reads, with that value in the line that counts, the last one with that name, or in a new
    one. All the rest is the same, byte for byte."""
    lines = content.decode().splitlines(keepends=True)
    for index, line in reversed([*enumerate(lines)]):
        match = _LINE.match(line.splitlines()[0])
        if match and match[1] == preference.value:
            start, end = match.span(2)
            quote = match[2][0] if _QUOTED.fullmatch(match[2]) else ""
            lines[index] = f"{line[:start]}{quote}{value}{quote}{line[end:]}"
            break
    else:
        if lines and not lines[-1].endswith(("\n", "\r")):
            lines.append("\n")
        lines.append(f"{preference.value}={value}\n")
    return "".join(lines).encode()


DEFAULTS = _config({})
