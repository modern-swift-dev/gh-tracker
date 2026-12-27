"""What you set in `~/.config/ghtracker/`: settings in `config.env` (real environment variables win), agents, and the actions in `prompts/`."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from .unreadable import Unreadable, reason_of

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = Path.home() / ".config" / "ghtracker"  # Yours: gh-tracker only adds the actions you create from the page.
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


@dataclass(frozen=True)
class Agent:
    name: str
    command: str


@dataclass(frozen=True)
class Action:
    """One prompt file in prompts/. The label shown in the page is the name in its front matter, or its first `# ` heading."""

    id: str
    label: str
    description: str  # From the front matter; empty without one.
    path: Path
    prompt: str  # Without the front matter.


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
    notifications: bool  # On your Mac, about pull requests that newly need you. The server then fetches with no page open.

    def agent(self, name: str) -> Agent | None:
        return next((a for a in self.agents if a.name == name), None)


def load_config(env_file: Path = CONFIG_FILE) -> Config:
    values = _read_env_file(env_file) if env_file.exists() else {}
    values.update({k: v for k, v in os.environ.items() if k.startswith("GHT_")})

    commands = dict(_BUILTIN_AGENTS)
    for key, value in values.items():
        if key.startswith(_AGENT_PREFIX) and value:
            commands[key.removeprefix(_AGENT_PREFIX).lower()] = value
    agents = tuple(Agent(name, command) for name, command in commands.items())

    default_agent = values.get("GHT_AGENT", "claude").lower()
    if default_agent not in commands:
        raise ValueError(f"GHT_AGENT={default_agent} but no such agent; known: {', '.join(commands)}")

    return Config(
        port=int(values.get("GHT_PORT", "8765")),
        cache_ttl_seconds=int(values.get("GHT_CACHE_TTL", "900")),
        workdir_template=values.get("GHT_WORKDIR", "~/dev/{owner}/{name}"),
        agents=agents,
        default_agent=default_agent,
        daily_review_goal=_optional_int(values.get("GHT_DAILY_REVIEW_GOAL")),
        weekly_review_goal=_optional_int(values.get("GHT_WEEKLY_REVIEW_GOAL")),
        reviews_per_pr=int(values.get("GHT_REVIEWS_PER_PR", "2")),
        review_target_hours=int(values.get("GHT_REVIEW_TARGET_HOURS", "8")),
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
        except (OSError, UnicodeDecodeError) as error:
            problems.append(Unreadable(path, reason_of(error)))
    return tuple(actions), tuple(problems)


# The comment is in the front matter so that agents don't get it.
_NEW_ACTION = """---
name: {name}
description:
# Write the prompt under this header, which agents don't get. These are filled in:
# {{{{url}}}} {{{{repo}}}} {{{{number}}}} {{{{title}}}} {{{{head_ref}}}} {{{{base_ref}}}} {{{{lane}}}} {{{{workdir}}}} {{{{findings}}}}
---

The pull request is {{{{url}}}}, and you are in {{{{workdir}}}}.
"""


def create_action(name: str, prompts_dir: Path) -> Action:
    """Makes a prompt file to fill in, named after the action. Raises NotCreated."""
    name = " ".join(name.split())
    stem = re.sub(r"[\W_]+", "-", name.lower()).strip("-")
    if not stem:
        raise NotCreated("The name needs a letter or a digit.")
    path = prompts_dir / f"{stem}.md"
    try:
        prompts_dir.mkdir(parents=True, exist_ok=True)
        with path.open("x") as file:
            file.write(_NEW_ACTION.format(name=name))
    except FileExistsError as error:
        raise NotCreated(f"{path} already exists: pick another name.") from error
    except OSError as error:
        raise NotCreated(f"Could not create {path}: {error.strerror}.") from error
    return _read_action(path)


_FRONT_MATTER = re.compile(r"\A---\n(.*?)^---[ \t]*(?:\n|\Z)", re.DOTALL | re.MULTILINE)


def _read_action(path: Path) -> Action:
    prompt = path.read_text()
    name = description = ""
    if header := _FRONT_MATTER.match(prompt):
        name, description = _field("name", header[1]), _field("description", header[1])
        prompt = prompt[header.end():].lstrip("\n")
    heading = next((line[2:].strip() for line in prompt.splitlines() if line.startswith("# ")), "")
    return Action(id=path.stem, label=name or heading or path.stem, description=description, path=path, prompt=prompt)


def _field(name: str, front_matter: str) -> str:
    """Its value, on one line; empty without one."""
    match = re.search(rf"^{name}:[ \t]*(.*?)[ \t]*$", front_matter, re.MULTILINE)
    return _unquoted(match[1]) if match else ""


def _is_on(name: str, value: str) -> bool:
    match value.lower():
        case "on":
            return True
        case "off":
            return False
        case _:
            raise ValueError(f"{name}={value}, instead of on or off")


def _optional_int(value: str | None) -> int | None:
    return int(value) if value else None


def _unquoted(value: str) -> str:
    """Without one pair of surrounding quotes."""
    return value[1:-1] if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"" else value


_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")


def _read_env_file(path: Path) -> dict[str, str]:
    """KEY=VALUE lines. One pair of surrounding quotes is removed; nothing is expanded."""
    values: dict[str, str] = {}
    for line in path.read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = _LINE.match(line)
        if not match:
            raise ValueError(f"{path}: cannot parse line: {line!r}")
        key, value = match.groups()
        values[key] = _unquoted(value)
    return values
