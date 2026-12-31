"""The agents started from the page. Each run is a few files in build/runs/: its script, its prompt, a record of it, and
what it found."""

from __future__ import annotations

import json
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from . import commands

_KEPT = timedelta(days=14)  # Older runs' files are deleted when another one starts.
_SHOWN = timedelta(days=1)  # How long the page shows that a run ended.


@dataclass(frozen=True)
class Run:
    id: str  # The name of its files, without extension.
    url: str  # Of its pull request or issue.
    action: str  # The action's label.
    agent: str
    started_at: datetime
    is_running: bool  # Its script still runs, in a terminal somewhere.
    workdir: Path  # Where it works.
    findings: Path  # Where its prompt asks for what it finds, if it does.


def record_run(script: Path, url: str, action: str, agent: str, started_at: datetime, workdir: Path) -> None:
    record = {"url": url, "action": action, "agent": agent, "started_at": started_at.isoformat(), "workdir": str(workdir)}
    script.with_suffix(".json").write_text(json.dumps(record))


def delete_run(script: Path) -> None:
    """Its files, as far as they can be deleted."""
    for extension in (".command", ".md", ".json"):
        with suppress(OSError):
            script.with_suffix(extension).unlink()


def recent_runs(runs_dir: Path, now: datetime) -> tuple[Run, ...]:
    """The runs still going, and the ones started within a day, oldest first."""
    runs = _all_runs(runs_dir)
    return tuple(run for run in runs if run.is_running or now - run.started_at <= _SHOWN)


def runs_on(runs_dir: Path, url: str) -> tuple[Run, ...]:
    """Every run on that pull request or issue whose files are still there, oldest first."""
    return tuple(run for run in _all_runs(runs_dir) if run.url == url)


def findings_path(base: Path) -> Path:
    """`base` is any of the run's files."""
    return base.with_suffix(".findings")


def prune_runs(runs_dir: Path, now: datetime) -> None:
    """Deletes the files of runs that ended and are older than two weeks, records or not."""
    running = {run.id for run in _all_runs(runs_dir) if run.is_running}
    for path in runs_dir.iterdir() if runs_dir.is_dir() else ():
        with suppress(FileNotFoundError):  # Another run that starts now can have deleted it.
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
                    workdir=Path(record.get("workdir", "")),  # Runs of earlier versions don't say.
                    findings=findings_path(path),
                )
            )
        except (OSError, ValueError, KeyError, TypeError):
            continue  # Not a record, or one just deleted.
    return runs


def _process_commands() -> list[str]:
    """The command line of every process of yours: a run's is `/bin/zsh <its script>`, until the agent exits or its
    window is closed."""
    result = commands.run(["ps", "-xww", "-o", "command="])
    return [line.rstrip() for line in result.stdout.decode(errors="replace").splitlines()]
