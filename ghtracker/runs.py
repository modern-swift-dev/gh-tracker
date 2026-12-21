"""The agents started from the page. Each run is three files in build/runs/: its script, its prompt and a record of it."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

_KEPT = timedelta(days=14)  # Older runs' files are deleted when another one starts.
_SHOWN = timedelta(days=1)  # How long the page shows that a run ended.


@dataclass(frozen=True)
class Run:
    id: str  # The name of its files, without extension.
    url: str  # Of its pull request.
    action: str  # The action's label.
    agent: str
    started_at: datetime
    is_running: bool  # Its script still runs, in a terminal somewhere.


def record_run(script: Path, url: str, action: str, agent: str, started_at: datetime) -> None:
    record = {"url": url, "action": action, "agent": agent, "started_at": started_at.isoformat()}
    script.with_suffix(".json").write_text(json.dumps(record))


def recent_runs(runs_dir: Path, now: datetime) -> tuple[Run, ...]:
    """The runs still going, and the ones started within a day, oldest first."""
    runs = _all_runs(runs_dir)
    return tuple(run for run in runs if run.is_running or now - run.started_at <= _SHOWN)


def prune_runs(runs_dir: Path, now: datetime) -> None:
    """Deletes the files of runs that ended and are older than two weeks, records or not."""
    running = {run.id for run in _all_runs(runs_dir) if run.is_running}
    for path in runs_dir.iterdir() if runs_dir.is_dir() else ():
        if path.stem not in running and now.timestamp() - path.stat().st_mtime > _KEPT.total_seconds():
            path.unlink()


def _all_runs(runs_dir: Path) -> list[Run]:
    records = sorted(runs_dir.glob("*.json"))
    if not records:
        return []
    commands = _process_commands()
    runs = []
    for path in records:
        try:
            record = json.loads(path.read_text())
            runs.append(
                Run(
                    id=path.stem,
                    url=record["url"],
                    action=record["action"],
                    agent=record["agent"],
                    started_at=datetime.fromisoformat(record["started_at"]),
                    is_running=any(command.endswith(str(path.with_suffix(".command"))) for command in commands),
                )
            )
        except (ValueError, KeyError, TypeError):
            continue  # Not a record.
    return runs


def _process_commands() -> list[str]:
    """The command line of every process of yours: a run's is `/bin/zsh <its script>`, until the agent exits or its
    window is closed."""
    result = subprocess.run(["ps", "-xww", "-o", "command="], capture_output=True, text=True, errors="replace")
    return [line.rstrip() for line in result.stdout.splitlines()]
