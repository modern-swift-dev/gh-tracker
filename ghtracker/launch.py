"""Runs an action: fills its prompt for one pull request and opens the agent in a new terminal window."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from .config import Action, Agent
from .runs import delete_run, findings_path, prune_runs, record_run
from .triage import TriagedPR


class LaunchError(Exception):
    pass


def launch(action: Action, agent: Agent, item: TriagedPR, workdir: Path, runs_dir: Path) -> None:
    """Starts the agent in `workdir`. Raises LaunchError, and leaves no file of the run then."""
    pr = item.pr

    now = datetime.now(UTC)
    stamp = now.astimezone().strftime("%Y%m%d-%H%M%S")
    try:
        prune_runs(runs_dir, now)
        runs_dir.mkdir(parents=True, exist_ok=True)
        # A name that no other run has: two can start in the same second.
        created, name = tempfile.mkstemp(prefix=f"{stamp}-{action.id}-{pr.repo.replace('/', '-')}-{pr.number}-", suffix=".command", dir=runs_dir)
        os.close(created)
        script = Path(name)
        try:
            _start(script, action, agent, item, workdir, now)
        except Exception:
            delete_run(script)
            raise
    except OSError as error:
        raise LaunchError(f"Could not start the agent: {error}") from error


def _start(script: Path, action: Action, agent: Agent, item: TriagedPR, workdir: Path, now: datetime) -> None:
    pr = item.pr
    prompt_file = script.with_suffix(".md")
    prompt_file.write_text(render_prompt(action.prompt, item, workdir, findings_path(script)))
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
    record_run(script, pr.url, action.label, agent.name, now, workdir)  # First: once the agent started, nothing can fail.

    # macOS opens .command files in the default terminal app.
    result = subprocess.run(["open", str(script)], capture_output=True, text=True)
    if result.returncode != 0:
        raise LaunchError(f"Could not open a terminal: {result.stderr.strip()}")


def open_in_editor(path: Path) -> None:
    """In the default app for its type. Raises LaunchError."""
    result = subprocess.run(["open", str(path)], capture_output=True, text=True)
    if result.returncode != 0:
        raise LaunchError(f"Could not open {path}: {result.stderr.strip()}")


def render_prompt(template: str, item: TriagedPR, workdir: Path, findings: Path) -> str:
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
        "findings": str(findings),
    }
    # All at once: a title can have placeholders too, which are only text.
    return re.sub(r"\{\{(\w+)\}\}", lambda placeholder: values.get(placeholder[1], placeholder[0]), template)
