"""Sends a file to GitHub for a repository, as `gh --attach` does, and gives the Markdown that shows it. An upload can't
be undone. Nobody sees it until you send that Markdown, so sending it again does no harm: after a lost answer, nothing is
looked for."""

from __future__ import annotations

import json
import re
import unicodedata
from enum import Enum
from http import HTTPStatus
from pathlib import Path
from urllib.parse import quote, urlencode

from .command import UNREADABLE, FetchError, Gh, refusal

_MB = 1024 * 1024
_SECONDS = 15 * 60  # A video on a slow line takes a while.
_NAME_LENGTH = 200
_ADDRESS = re.compile(r"https://github\.com/[^\s()<>\[\]\\]+")  # Nothing that would end the Markdown it goes in.
_WRITERS = ("WRITE", "MAINTAIN", "ADMIN")
TAKEN = "GitHub takes png, jpg, jpeg, gif, webp and svg up to 10 MB, and mp4, mov and webm up to 100 MB."
_NOT_A_WRITER = "GitHub only takes files from people who can write to the repository."
_TOO_MANY = "GitHub refused it: too many files at once. Wait a moment, then add the file again."
_LOST = "GitHub didn’t answer: add the file again."


class MediaKind(Enum):
    IMAGE = 10 * _MB  # The largest GitHub takes.
    VIDEO = 100 * _MB  # 10 MB on a free plan, which only GitHub knows.


class MediaType(Enum):
    PNG = "png", "image/png", MediaKind.IMAGE
    JPG = "jpg", "image/jpeg", MediaKind.IMAGE
    JPEG = "jpeg", "image/jpeg", MediaKind.IMAGE
    GIF = "gif", "image/gif", MediaKind.IMAGE
    WEBP = "webp", "image/webp", MediaKind.IMAGE
    SVG = "svg", "image/svg+xml", MediaKind.IMAGE
    MP4 = "mp4", "video/mp4", MediaKind.VIDEO
    MOV = "mov", "video/quicktime", MediaKind.VIDEO
    WEBM = "webm", "video/webm", MediaKind.VIDEO

    @property
    def extension(self) -> str:
        return self.value[0]

    @property
    def content_type(self) -> str:
        return self.value[1]

    @property
    def kind(self) -> MediaKind:
        return self.value[2]

    @classmethod
    def of(cls, name: str) -> MediaType | None:
        """The one of that file, by its extension."""
        _, dot, extension = name.rpartition(".")
        return next((media for media in cls if dot and media.extension == extension.lower()), None)


class NotUploaded(Exception):
    """Why the file isn't to be had, as the page says it."""


def label(name: str) -> str:
    """A file's name, which is only a label: without a path or control characters, and short, keeping its extension."""
    name = "".join(char for char in name.rpartition("/")[2] if unicodedata.category(char) != "Cc")
    end = name[name.rfind("."):][-10:] if "." in name else ""
    return name if len(name) <= _NAME_LENGTH else name[: _NAME_LENGTH - len(end)] + end


def upload(gh: Gh, repo: str, name: str, media: MediaType, file: Path) -> str:
    """The Markdown of the file, once GitHub has it. Raises NotUploaded."""
    query = urlencode({"name": name, "content_type": media.content_type, "repository_id": _repository_id(gh, repo)}, quote_via=quote)
    command = (
        "gh", "api", "--method", "POST", f"https://uploads.github.com/user-attachments/assets?{query}",
        "-H", "Content-Type: application/octet-stream", "-H", "Accept: application/vnd.github+json", "--input", str(file),
    )
    try:
        url = json.loads(gh.run(command, timeout=_SECONDS))["url"]
        if not _ADDRESS.fullmatch(url):
            raise NotUploaded(_LOST)
    except FetchError as error:
        raise NotUploaded(_why(error)) from error
    except UNREADABLE as error:
        raise NotUploaded(_LOST) from error
    if media.kind is MediaKind.VIDEO:
        return str(url)  # GitHub shows a player for an address on its own.
    alt = re.sub(r"([\\\[\]])", r"\\\1", name.rpartition(".")[0])
    return f"![{alt}]({url})"


def _repository_id(gh: Gh, repo: str) -> int:
    """GitHub's number for it, when you can add files to it. Raises NotUploaded: nothing was sent."""
    owner, name = repo.split("/")
    try:
        data, _ = gh.graphql("upload.graphql", "-f", f"owner={owner}", "-f", f"name={name}")
        if data["repository"]["viewerPermission"] not in _WRITERS:
            raise NotUploaded(_NOT_A_WRITER)
        return int(data["repository"]["databaseId"])
    except FetchError as error:
        raise NotUploaded(f"GitHub can’t be reached: {error}") from error
    except UNREADABLE as error:
        raise NotUploaded(f"GitHub’s answer about the repository could not be read ({type(error).__name__}: {error}).") from error


def _why(error: FetchError) -> str:
    if not error.is_refusal:
        return _LOST
    if error.status == HTTPStatus.NOT_FOUND:
        return _NOT_A_WRITER
    if error.status == HTTPStatus.TOO_MANY_REQUESTS:
        return _TOO_MANY
    return f"GitHub refused it: {refusal(error)}"
