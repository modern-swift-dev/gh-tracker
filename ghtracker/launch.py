"""Runs an action: fills its prompt for one pull request and opens the agent in a new terminal window."""

from __future__ import annotations

import re
import shlex
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from .config import Action, Agent
from .runs import prune_runs, record_run
from .triage import TriagedPR


class LaunchError(Exception):
    pass


def launch(action: Action, agent: Agent, item: TriagedPR, workdir_template: str, runs_dir: Path) -> Path:
    """Returns the working directory the agent was started in."""
    pr = item.pr
    workdir = resolve_workdir(workdir_template, pr.repo)
    prompt = render_prompt(action.path.read_text(), item, workdir)

    now = datetime.now(UTC)
    prune_runs(runs_dir, now)
    runs_dir.mkdir(parents=True, exist_ok=True)
    stamp = now.astimezone().strftime("%Y%m%d-%H%M%S")
    base = runs_dir / f"{stamp}-{action.id}-{pr.repo.replace('/', '-')}-{pr.number}"
    prompt_file = base.with_suffix(".md")
    script = base.with_suffix(".command")
    prompt_file.write_text(prompt)
    # The prompt reaches the agent through an environment variable, so text from GitHub
    # (titles, branch names) is never parsed by the shell.
    script.write_text(
        "#!/bin/zsh\n"
        f"cd -- {shlex.quote(str(workdir))} || exit 1\n"
        f"export GHT_PROMPT_FILE={shlex.quote(str(prompt_file))}\n"
        'export GHT_PROMPT="$(cat "$GHT_PROMPT_FILE")"\n'
        f"print -r -- {shlex.quote(f'▶ {action.label} · {agent.name} · {pr.repo}#{pr.number} · {workdir}')}\n"
        f"{agent.command}\n"
    )
    script.chmod(0o755)

    # macOS opens .command files in the default terminal app.
    result = subprocess.run(["open", str(script)], capture_output=True, text=True)
    if result.returncode != 0:
        raise LaunchError(f"Could not open a terminal: {result.stderr.strip()}")
    record_run(script, pr.url, action.label, agent.name, now)
    return workdir


def resolve_workdir(template: str, repo: str) -> Path:
    """The clone of `repo` named by GHT_WORKDIR, or a sibling clone whose origin is `repo`."""
    owner, name = repo.split("/", 1)
    try:
        path = Path(template.format(owner=owner, name=name)).expanduser()
    except (KeyError, IndexError, ValueError) as error:
        raise LaunchError(f"GHT_WORKDIR={template!r} is invalid; use {{owner}} and {{name}}") from error
    if path.is_dir():
        return path
    # The clone may use another directory name (e.g. gh-tracker cloned as ghtracker).
    if path.parent.is_dir():
        for candidate in sorted(path.parent.iterdir()):
            if (candidate / ".git").exists() and _origin_is(candidate, repo):
                return candidate
    raise LaunchError(f"No local clone of {repo}: looked for {path} and for another clone in {path.parent}. Clone it there or change GHT_WORKDIR in .env.")


def render_prompt(template: str, item: TriagedPR, workdir: Path) -> str:
    pr = item.pr
    values = {
        "url": pr.url,
        "repo": pr.repo,
        "number": str(pr.number),
        "title": pr.title,
        "head_ref": pr.head_ref,
        "base_ref": pr.base_ref,
        "lane": item.lane.title,
        "workdir": str(workdir),
    }
    for key, value in values.items():
        template = template.replace("{{" + key + "}}", value)
    return template


def _origin_is(clone: Path, repo: str) -> bool:
    result = subprocess.run(["git", "-C", str(clone), "remote", "get-url", "origin"], capture_output=True, text=True)
    pattern = rf"github\.com[:/]{re.escape(repo)}(\.git)?/?$"
    return result.returncode == 0 and re.search(pattern, result.stdout.strip(), re.IGNORECASE) is not None
