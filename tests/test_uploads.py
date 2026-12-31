"""Adding images and videos: what the server takes from a page, what it sends to GitHub and what it answers."""

from __future__ import annotations

import json
import socket
from http.client import HTTPConnection
from typing import Any
from urllib.parse import urlencode

from ghtracker.github.command import FetchError
from ghtracker.server import TOKEN_HEADER

from .review_case import ReviewCase, not_answered

MB = 1024 * 1024
TAKEN = "GitHub takes png, jpg, jpeg, gif, webp and svg up to 10 MB, and mp4, mov and webm up to 100 MB."
WRITERS_ONLY = "GitHub only takes files from people who can write to the repository."
LOST = "GitHub didn’t answer: add the file again."


class UploadTests(ReviewCase):
    def add(self, name: str, content: bytes = b"picture", repo: str = "acme/app", token: str | None = None) -> tuple[int, dict[str, Any]]:
        """What a page sends for a file."""
        connection = HTTPConnection("127.0.0.1", self.port, timeout=30)
        connection.request("POST", f"/upload?{urlencode({'repo': repo, 'name': name})}", body=content,
                           headers={"Host": f"localhost:{self.port}", TOKEN_HEADER: token or self.token, "Content-Type": "application/octet-stream"})
        response = connection.getresponse()
        result = response.status, json.loads(response.read())
        connection.close()
        return result

    def test_an_image_is_sent_and_answered_with_its_markdown(self) -> None:
        answer = self.add("my shot.png", b"\x89PNG\x00\xff")
        self.assertEqual(answer, (200, {"markdown": "![my shot](https://github.com/user-attachments/assets/1)", "isBlock": False}))
        self.assertEqual(self.github.uploaded, [{"name": "my shot.png", "content_type": "image/png", "repository_id": "4321"}])
        [(file, content, timeout)] = self.github.uploaded_files
        self.assertEqual((content, timeout), (b"\x89PNG\x00\xff", 900))
        self.assertFalse(file.exists())

    def test_each_type_has_its_content_type_and_a_video_is_its_address_alone(self) -> None:
        types = {
            "a.jpg": "image/jpeg", "a.jpeg": "image/jpeg", "a.GIF": "image/gif", "a.webp": "image/webp", "a.svg": "image/svg+xml",
            "a.mp4": "video/mp4", "a.MOV": "video/quicktime", "a.webm": "video/webm",
        }
        answers = [self.add(name)[1] for name in types]
        self.assertEqual([sent["content_type"] for sent in self.github.uploaded], list(types.values()))
        self.assertEqual([answer["isBlock"] for answer in answers], [False] * 5 + [True] * 3)
        self.assertEqual(answers[-1]["markdown"], "https://github.com/user-attachments/assets/8")

    def test_brackets_and_backslashes_of_the_name_are_escaped(self) -> None:
        self.assertEqual(self.add("a [1] \\b.png")[1]["markdown"], "![a \\[1\\] \\\\b](https://github.com/user-attachments/assets/1)")

    def test_the_name_is_only_a_label(self) -> None:
        self.add("../../etc/pass\nwd\x07&x=1.png")
        self.add("é" * 300 + ".webm")
        self.assertEqual([sent["name"] for sent in self.github.uploaded], ["passwd&x=1.png", "é" * 195 + ".webm"])

    def test_another_type_or_too_large_a_file_is_not_sent(self) -> None:
        for name, content in (("notes.pdf", b"x"), ("png", b"x"), ("big.png", bytes(10 * MB + 1))):
            with self.subTest(name):
                self.assertEqual(self.add(name, content), (409, {"error": TAKEN}))
        self.assertEqual(self.github.uploaded, [])
        self.assertEqual(self.add("full.png", bytes(10 * MB))[0], 200)
        self.assertEqual(self.add("clip.mp4", bytes(10 * MB + 1))[0], 200)

    def test_only_those_who_can_write_to_the_repository_send_files(self) -> None:
        for permission in ("READ", "TRIAGE", None):
            with self.subTest(permission=permission):
                self.github.upload_permission = permission  # type: ignore[assignment]
                self.assertEqual(self.add("shot.png"), (409, {"error": WRITERS_ONLY}))
        self.assertEqual(self.github.uploaded, [])
        for permission in ("WRITE", "MAINTAIN", "ADMIN"):
            self.github.upload_permission = permission
            self.assertEqual(self.add("shot.png")[0], 200)

    def test_a_refusal_says_why(self) -> None:
        said = {
            404: WRITERS_ONLY,
            422: "GitHub refused it: Video is over the limit of your plan",
            429: "GitHub refused it: too many files at once. Wait a moment, then add the file again.",
        }
        for status, why in said.items():
            with self.subTest(status=status):
                self.github.failed_upload = FetchError(
                    f"gh: Validation Failed (HTTP {status})", json.dumps({"message": "Validation Failed", "errors": [{"message": "Video is over the limit of your plan"}]}).encode(),
                )
                self.assertEqual(self.add("shot.png"), (409, {"error": why}))
        self.assertFalse(any(file.exists() for file, _, _ in self.github.uploaded_files))

    def test_a_lost_answer_says_to_add_the_file_again(self) -> None:
        for failure in (not_answered(502, "Bad Gateway"), FetchError("Could not run gh: timed out")):
            with self.subTest(str(failure)):
                self.github.failed_upload = failure
                self.assertEqual(self.add("shot.png"), (409, {"error": LOST}))
        self.github.failed_upload = None
        for answer in (b"<html>", b"{}", b'{"url": 1}', b'{"url": "http://github.com/a"}', b'{"url": "https://example.com/a"}', b'{"url": "https://github.com/a)![b"}'):
            with self.subTest(answer=answer):
                self.github.upload_answer = answer
                self.assertEqual(self.add("shot.png"), (409, {"error": LOST}))

    def test_without_github_nothing_is_sent(self) -> None:
        self.github.down = "no network"
        self.assertEqual(self.add("shot.png"), (409, {"error": "GitHub can’t be reached: no network"}))
        self.assertEqual(self.github.uploaded, [])

    def test_only_its_own_pages_send_files(self) -> None:
        self.assertEqual(self.add("shot.png", bytes(5 * MB), token="other"), (403, {"error": "Stale page: reload it and try again."}))
        self.assertEqual(self.add("shot.png", repo="acme/..")[0], 400)
        self.assertEqual(self.add("shot.png", b"")[0], 400)
        self.assertEqual(self.github.uploaded, [])

    def test_a_file_cut_off_on_the_way_is_not_sent(self) -> None:
        with socket.create_connection(("127.0.0.1", self.port), timeout=30) as connection:
            connection.sendall(f"POST /upload?repo=acme%2Fapp&name=shot.png HTTP/1.1\r\nHost: localhost:{self.port}\r\n{TOKEN_HEADER}: {self.token}\r\nContent-Length: 100\r\n\r\nhalf".encode())
            connection.shutdown(socket.SHUT_WR)
            connection.recv(1000)  # Until it is done with it.
        self.assertEqual(self.github.uploaded, [])
