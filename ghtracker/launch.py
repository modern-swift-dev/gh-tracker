"""Runs an action: fills its prompt for one pull request and opens the agent in a new terminal window."""

from __future__ import annotations

import shlex
import subprocess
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
    base = runs_dir / f"{stamp}-{action.id}-{pr.repo.replace('/', '-')}-{pr.number}"
    prompt_file = base.with_suffix(".md")
    script = base.with_suffix(".command")
    try:
        prune_runs(runs_dir, now)
        runs_dir.mkdir(parents=True, exist_ok=True)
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
    except OSError as error:
        delete_run(script)
        raise LaunchError(f"Could not start the agent: {error}") from error
    except LaunchError:
        delete_run(script)
        raise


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
    for key, value in values.items():
        template = template.replace("{{" + key + "}}", value)
    return template
