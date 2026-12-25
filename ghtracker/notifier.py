"""Shows notifications on macOS, through a small app of its own (notifier/main.swift): one sent with AppleScript can't
open a page. The app is compiled on this Mac when first needed."""

from __future__ import annotations

import hashlib
import plistlib
import shutil
import subprocess
import threading
from collections.abc import Callable
from enum import StrEnum
from pathlib import Path

from .watch import Notification

_SOURCE = Path(__file__).parent / "notifier" / "main.swift"
_IDENTIFIER = "dev.modern-swift.gh-tracker"  # What macOS remembers your permission by.
_REGISTER = "/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
_ANSWER_SECONDS = 6 * 60  # macOS asks for your permission the first time: the app gives up after 5 minutes.

_NOT_ALLOWED = "macOS doesn't allow them: turn them on in System Settings > Notifications > gh-tracker."
_NO_TOOLS = "Apple's developer tools, which compile the app that shows them, are missing: run xcode-select --install in a terminal."


class _Answer(StrEnum):
    """The app's, when nothing went wrong. Anything else it says is why it failed."""

    ALLOWED = "allowed"
    DENIED = "denied"


class NotifierError(Exception):
    """Why notifications can't be shown, and what to do about it."""


def _run(*command: str) -> None:
    try:
        result = subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=_ANSWER_SECONDS)
    except subprocess.TimeoutExpired as error:
        raise NotifierError(f"{command[0]} took too long.") from error
    except OSError as error:
        raise NotifierError(str(error)) from error
    if result.returncode != 0:
        raise NotifierError(result.stderr.strip() or f"{command[0]} exited with {result.returncode}.")


class Notifier:
    def __init__(self, build_dir: Path, address: str, run: Callable[..., None] = _run) -> None:
        """`address` is this server's, which the app only opens pages of. `run` runs a command, or raises NotifierError."""
        self.problem: str | None = None  # Why the last notification or check failed.
        self._run = run
        self._app = build_dir / "gh-tracker.app"
        self._digest_path = build_dir / "gh-tracker.app.sha256"
        self._answer_path = build_dir / "gh-tracker.app.answer"
        self._info = plistlib.dumps({
            "CFBundleIdentifier": _IDENTIFIER, "CFBundleName": "gh-tracker", "CFBundleExecutable": "gh-tracker", "CFBundlePackageType": "APPL",
            "CFBundleShortVersionString": "1.0", "CFBundleVersion": "1", "LSUIElement": True, "GHTAddress": address,
        })
        self._starting = threading.Lock()  # One at a time, so that the app is never compiled twice at once.
        self._check: threading.Thread | None = None  # The last one.
        self._checking = threading.Lock()  # Guards the field above.

    def notify(self, notification: Notification) -> None:
        """In the background."""
        self._start(notification.title, notification.body, notification.path)

    def check(self, wait_seconds: float = 0) -> None:
        """Finds out in the background whether notifications can be shown, and waits for the answer that long at most.
        macOS asks for your permission the first time."""
        with self._checking:
            if self._check is None or not self._check.is_alive():
                self._check = self._start("check")
            check = self._check
        check.join(wait_seconds)

    def _start(self, *arguments: str) -> threading.Thread:
        """Starts the app, in a thread that stopping the server doesn't wait for."""
        thread = threading.Thread(target=self._ask, args=arguments, name="notifier", daemon=True)
        thread.start()
        return thread

    def _ask(self, *arguments: str) -> None:
        with self._starting:
            try:
                self._compile()
                self._answer_path.unlink(missing_ok=True)
                # Without a shell: what comes from GitHub stays an argument.
                self._run("open", "-n", "-g", "-W", "--stdout", str(self._answer_path), str(self._app), "--args", *arguments)
                match self._answer_path.read_text(errors="replace").strip() if self._answer_path.exists() else "":
                    case _Answer.ALLOWED:
                        self.problem = None
                    case _Answer.DENIED:
                        self.problem = _NOT_ALLOWED
                    case "":
                        self.problem = "The app that shows them stopped without an answer."
                    case error:
                        self.problem = error
            except (NotifierError, OSError) as error:
                self.problem = str(error)

    def _compile(self) -> None:
        """Again when its source or this server's address changed."""
        digest = hashlib.sha256(_SOURCE.read_bytes() + self._info).hexdigest()
        if self._app.exists() and self._digest_path.exists() and self._digest_path.read_text() == digest:
            return
        try:
            self._run("xcode-select", "-p")  # Without the tools, swiftc would open a window to install them.
        except NotifierError as error:
            raise NotifierError(_NO_TOOLS) from error
        self._digest_path.unlink(missing_ok=True)
        shutil.rmtree(self._app, ignore_errors=True)
        programs = self._app / "Contents" / "MacOS"
        programs.mkdir(parents=True)
        (self._app / "Contents" / "Info.plist").write_bytes(self._info)
        self._run("swiftc", "-O", str(_SOURCE), "-o", str(programs / "gh-tracker"))
        self._run("codesign", "--force", "--sign", "-", str(self._app))
        self._run(_REGISTER, "-f", str(self._app))  # macOS may refuse an app it doesn't know without asking you.
        self._digest_path.write_text(digest)
