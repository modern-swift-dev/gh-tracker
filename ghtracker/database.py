"""The file that keeps what GitHub said and what you wrote: opens it, brings it up to this version, and lets every thread
use it. Each module reads and writes its own tables."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

# What brings the file from each version to the next: a new one goes through them all. Never change one that was released,
# add another. What GitHub says can be dropped there, and is read again. Drafts and snoozes have to come along.
_UPGRADES = (
    """
    -- What GitHub says. Each download, and the issues or pull requests that it brought, in the order of their rowid.
    CREATE TABLE downloads (
        name TEXT PRIMARY KEY,
        digest TEXT NOT NULL, -- Of the queries it was fetched with; empty without any.
        fetched_at REAL NOT NULL,
        content BLOB NOT NULL -- JSON: what it says besides those.
    ) STRICT;
    CREATE TABLE nodes (
        download TEXT NOT NULL,
        id TEXT NOT NULL, -- GitHub's.
        content TEXT NOT NULL, -- JSON.
        PRIMARY KEY (download, id)
    ) STRICT;
    CREATE INDEX nodes_in_order ON nodes (download); -- It has their rowid too: reading them in order sorts nothing.
    -- What the page of a pull request needs besides.
    CREATE TABLE details (
        repo TEXT NOT NULL COLLATE NOCASE,
        number INTEGER NOT NULL,
        digest TEXT NOT NULL,
        read_at REAL NOT NULL,
        content TEXT NOT NULL,
        PRIMARY KEY (repo, number)
    ) STRICT;

    -- What you write.
    CREATE TABLE drafts (
        repo TEXT NOT NULL COLLATE NOCASE,
        number INTEGER NOT NULL,
        content TEXT NOT NULL,
        PRIMARY KEY (repo, number)
    ) STRICT;
    CREATE TABLE new_issue (
        only INTEGER PRIMARY KEY CHECK (only = 1), -- There is one at a time.
        content TEXT NOT NULL
    ) STRICT;
    CREATE TABLE snoozes (
        id TEXT PRIMARY KEY, -- GitHub's.
        kind TEXT NOT NULL,
        repo TEXT NOT NULL, -- This and the number only name one that can't be read.
        number INTEGER NOT NULL,
        content TEXT NOT NULL
    ) STRICT;
    """,
    """
    -- What the notifications know of each pull request and issue, which a restart would forget.
    CREATE TABLE notifications (
        only INTEGER PRIMARY KEY CHECK (only = 1), -- All of it is saved at once.
        content TEXT NOT NULL -- JSON.
    ) STRICT;
    """,
    """
    -- What GitHub says. The saved copies of issues' pages: what it said of each last.
    CREATE TABLE issue_pages (
        repo TEXT NOT NULL COLLATE NOCASE,
        number INTEGER NOT NULL,
        digest TEXT NOT NULL, -- Of the query it was read with.
        read_at REAL NOT NULL, -- When it was asked for.
        listed TEXT, -- A digest of the issue as the lists had it then, to tell what changed there since: NULL when they hadn't it.
        kept_since REAL, -- When its two weeks started: NULL while its issue is on the lists.
        content TEXT NOT NULL, -- JSON.
        PRIMARY KEY (repo, number)
    ) STRICT;
    """,
    """
    -- What GitHub says. The labels of each repository, as last read.
    CREATE TABLE labels (
        repo TEXT PRIMARY KEY COLLATE NOCASE,
        read_at REAL NOT NULL,
        content TEXT NOT NULL -- JSON: null where you may not label issues.
    ) STRICT;
    """,
    """
    -- What you write. What you said of each repository, by GitHub's id, which a rename keeps.
    CREATE TABLE repositories (
        id TEXT PRIMARY KEY, -- GitHub's.
        repo TEXT NOT NULL, -- `owner/name` as last seen.
        content TEXT NOT NULL -- JSON.
    ) STRICT;
    """,
    """
    -- What you write. When each snooze ends at the latest, in seconds since 1970: NULL when only something new ends it.
    ALTER TABLE snoozes ADD COLUMN until REAL;
    """,
)

# In the file's header, as https://sqlite.org/fileformat.html says.
_MAGIC = b"SQLite format 3\0"
_VERSION_AT = slice(60, 64)


class NotOpened(Exception):
    """Why the database can't be used, which is left as it is."""


class Database:
    def __init__(self, path: Path) -> None:
        """Makes it when there is none. Raises NotOpened."""
        self.path = path
        self._lock = threading.Lock()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists():
                self._check_version()
            self._connection = sqlite3.connect(path, autocommit=True, check_same_thread=False)
            self._connection.text_factory = _text
            try:
                self._check_content()
                self._upgrade()
            except BaseException:
                self.close()
                raise
        except UnicodeDecodeError as error:  # Of what SQLite says is wrong, which quotes the file.
            raise self._damaged("It has text that isn’t UTF-8") from error
        except (OSError, sqlite3.Error) as error:
            if isinstance(error, sqlite3.Error) and error.sqlite_errorcode & 0xFF in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
                raise self._damaged(str(error)) from error
            raise NotOpened(f"{path} can’t be opened: {error}.") from error

    def close(self) -> None:
        with self._lock:  # Closing it under a thread that uses it crashes Python.
            self._connection.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """What is done with what it gives is saved together, or not at all when something raises. One thread at a time: the
        others wait, so don't wait for anything meanwhile."""
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                yield self._connection
                self._connection.execute("COMMIT")
            except BaseException:
                if self._connection.in_transaction:  # SQLite ends it itself when the disk is full, say.
                    self._connection.execute("ROLLBACK")
                raise

    def _check_version(self) -> None:
        """Before SQLite opens it, which can already write to a file that isn't this version's to change: to undo a change
        that was cut short, say."""
        with self.path.open("rb") as file:
            header = file.read(_VERSION_AT.stop)
        if int.from_bytes(header[_VERSION_AT]) > len(_UPGRADES) and header.startswith(_MAGIC):
            raise NotOpened(f"{self.path} comes from a newer version of gh-tracker. Update this one to use it.")

    def _check_content(self) -> None:
        (found,) = self._connection.execute("PRAGMA integrity_check(1)").fetchone()
        if found != "ok":
            raise self._damaged(str(found))

    def _upgrade(self) -> None:
        """All or nothing. It writes even when there is nothing to upgrade: better to know now that the file can't be."""
        with self.transaction() as db:
            for upgrade in _UPGRADES[_version(db) :]:
                db.executescript(upgrade)
            db.execute(f"PRAGMA user_version = {len(_UPGRADES)}")

    def _damaged(self, why: str) -> NotOpened:
        return NotOpened(f"{self.path} is damaged, and is left as it is: {' '.join(why.split())}.")


def _text(saved: bytes) -> str | bytes:
    """As it is when it isn't UTF-8: json.loads then says so to what reads it, which knows what can't be read."""
    try:
        return saved.decode()
    except UnicodeDecodeError:
        return saved


def _version(connection: sqlite3.Connection) -> int:
    version: int = connection.execute("PRAGMA user_version").fetchone()[0]
    return version
