"""Runs gh, git and other programs, until the server stops: it ends them then, and starts no more."""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from collections.abc import Mapping, Sequence


_lock = threading.Lock()  # Guards the fields below, and starting a program.
_running: set[subprocess.Popen[bytes]] = set()
_is_stopping = False


def run(command: Sequence[str | bytes], stdin: bytes = b"", timeout: float | None = None, environment: Mapping[str, str] | None = None) -> subprocess.CompletedProcess[bytes]:
    """Raises OSError when it can't be started, and subprocess.TimeoutExpired. When the server is stopping, SystemExit
    ends the thread without a word: an error would be taken for the program's own."""
    with _lock:
        if _is_stopping:
            raise SystemExit
        # In a group of its own, with the programs it starts: they all end together, and Ctrl-C only reaches the server.
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=environment, process_group=0)
        _running.add(process)
    try:
        with process:
            try:
                output, errors = process.communicate(stdin, timeout)
            except BaseException:
                _signal(process, signal.SIGKILL)
                raise
    finally:
        with _lock:
            _running.discard(process)
    if _is_stopping and process.returncode != 0:
        raise SystemExit
    return subprocess.CompletedProcess(command, process.returncode, output, errors)


def stop(patience: float) -> None:
    """Ends every program, and waits that long at most, in seconds, for the threads that were using them: what they were
    saving is saved, and what they had half made is deleted."""
    global _is_stopping
    with _lock:
        _is_stopping = True
        for process in _running:
            _signal(process, signal.SIGTERM)
    deadline = time.monotonic() + patience
    for thread in threading.enumerate():
        if thread is not threading.current_thread():
            thread.join(max(0.0, deadline - time.monotonic()))
    with _lock:
        for process in _running:
            _signal(process, signal.SIGKILL)


def _signal(process: subprocess.Popen[bytes], how: signal.Signals) -> None:
    try:
        os.killpg(process.pid, how)
    except (ProcessLookupError, PermissionError):
        pass  # It just ended: macOS says that it isn't allowed then.
