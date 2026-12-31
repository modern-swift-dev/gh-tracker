"""Runs an action: fills its prompt for one pull request or issue and opens the agent in a new terminal window."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .config import Action, Agent, Target
from .github.issue import IssueDetails
from .issues import Issue
from .runs import delete_run, findings_path, prune_runs, record_run
from .triage import TriagedPR


class LaunchError(Exception):
    pass


@dataclass(frozen=True)
class Subject:
    """What an agent is started on."""

    target: Target
    url: str
    repo: str
    number: int
    values: Mapping[str, str]  # What the placeholders of a prompt stand for, besides `workdir` and `findings`.

    @classmethod
    def of_pull(cls, item: TriagedPR) -> Subject:
        pr = item.pr
        more = {"head_ref": pr.head_ref, "base_ref": pr.base_ref}
        return cls(Target.PULL_REQUEST, pr.url, pr.repo, pr.number, _values(pr.url, pr.repo, pr.number, pr.title, item.lane.title) | more)

    @classmethod
    def of_issue(cls, issue: Issue | IssueDetails, lane: str) -> Subject:
        """`lane` is the title of its section."""
        return cls(Target.ISSUE, issue.url, issue.repo, issue.number, _values(issue.url, issue.repo, issue.number, issue.title, lane))


def _values(url: str, repo: str, number: int, title: str, lane: str) -> dict[str, str]:
    """The placeholders that pull requests and issues both have."""
    return {"url": url, "repo": repo, "number": str(number), "title": title, "lane": lane}


def launch(action: Action, agent: Agent, subject: Subject, workdir: Path, runs_dir: Path) -> None:
    """Starts the agent in `workdir`. Raises LaunchError, and leaves no file of the run then."""
    now = datetime.now(UTC)
    stamp = now.astimezone().strftime("%Y%m%d-%H%M%S")
    try:
        prune_runs(runs_dir, now)
        runs_dir.mkdir(parents=True, exist_ok=True)
        # A name that no other run has: two can start in the same second.
        created, name = tempfile.mkstemp(prefix=f"{stamp}-{action.id}-{subject.repo.replace('/', '-')}-{subject.number}-", suffix=".command", dir=runs_dir)
        os.close(created)
        script = Path(name)
        try:
            _start(script, action, agent, subject, workdir, now)
        except Exception:
            delete_run(script)
            raise
    except OSError as error:
        raise LaunchError(f"Could not start the agent: {error}") from error


def _start(script: Path, action: Action, agent: Agent, subject: Subject, workdir: Path, now: datetime) -> None:
    prompt_file = script.with_suffix(".md")
    prompt_file.write_text(render_prompt(action.prompt, subject, workdir, findings_path(script)))
    # The prompt reaches the agent through an environment variable, so text from GitHub
    # (titles, branch names) is never parsed by the shell.
    script.write_text(
        "#!/bin/zsh\n"
        f"cd -- {shlex.quote(str(workdir))} || exit 1\n"
        f"export GHT_PROMPT_FILE={shlex.quote(str(prompt_file))}\n"
        'export GHT_PROMPT="$(cat "$GHT_PROMPT_FILE")"\n'
        f"print -r -- {shlex.quote(f'▶ {action.label} · {agent.name} · {subject.repo}#{subject.number} · {workdir}')}\n"
        f"{agent.command}\n"
    )
    script.chmod(0o755)
    record_run(script, subject.url, action.label, agent.name, now, workdir)  # First: once the agent started, nothing can fail.

    # macOS opens .command files in the default terminal app.
    result = subprocess.run(["open", str(script)], capture_output=True, text=True)
    if result.returncode != 0:
        raise LaunchError(f"Could not open a terminal: {result.stderr.strip()}")


def open_in_editor(path: Path) -> None:
    """In the default app for its type. Raises LaunchError."""
    result = subprocess.run(["open", str(path)], capture_output=True, text=True)
    if result.returncode != 0:
        raise LaunchError(f"Could not open {path}: {result.stderr.strip()}")


def render_prompt(template: str, subject: Subject, workdir: Path, findings: Path) -> str:
    values = {**subject.values, "workdir": str(workdir)}
    if subject.target is Target.PULL_REQUEST:  # An issue has no review to show them in.
        values["findings"] = str(findings)
    # All at once: a title can have placeholders too, which are only text.
    return re.sub(r"\{\{(\w+)\}\}", lambda placeholder: values.get(placeholder[1], placeholder[0]), template)
