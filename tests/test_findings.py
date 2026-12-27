"""What a review agent found: read from the file its prompt names, and shown on the lines it is about."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest import mock

from ghtracker.config import Agent
from ghtracker.runs import findings_path, record_run

from .test_drafts import NEW, DraftCase


class FindingsTests(DraftCase):
    def setUp(self) -> None:
        super().setUp()
        self.script = self.build / "runs" / "20261225-review-pr-acme-app-7.command"
        self.script.parent.mkdir()
        record_run(self.script, "https://github.com/acme/app/pull/7", "Review PR", "claude", datetime.now(UTC), Path("/w"))

    def report(self, *findings: Any, **more: Any) -> None:
        """What the agent writes."""
        self.write_file(json.dumps({"commit": self.head, "findings": findings} | more))

    def write_file(self, content: str) -> None:
        findings_path(self.script).write_text(content)

    def read(self, seen: str = "") -> dict[str, Any]:
        status, body = self.get(f"/review/acme/app/7/findings?base={self.base}&old={self.base}&new={self.head}&seen={seen}")
        self.assertEqual(status, 200, body)
        return json.loads(body)  # type: ignore[no-any-return]

    def found(self) -> list[tuple[str, int | None, bool]]:
        return [(finding["body"], finding["end"] and finding["end"]["line"], finding["isLost"]) for finding in self.read()["findings"]]

    def test_they_are_on_their_lines(self) -> None:
        self.assertEqual(self.read()["findings"], [])
        self.report({"file": "app.py", "line": 11, "severity": "high", "text": "Off by <b>one</b>"})
        (finding,) = self.read()["findings"]
        self.assertEqual({name: finding[name] for name in ("file", "body", "severity", "agent", "start", "end", "madeOn", "isLost")}, {
            "file": "app.py", "body": "Off by <b>one</b>", "severity": "high", "agent": "claude",
            "start": {"side": "RIGHT", "line": 11}, "end": {"side": "RIGHT", "line": 11}, "madeOn": self.head, "isLost": False,
        })

    def test_those_without_a_line_of_the_diff_are_told_apart(self) -> None:
        self.report({"file": "app.py", "line": 11, "severity": "low", "text": "here"}, {"file": "app.py", "line": 20, "severity": "low", "text": "far"})
        self.assertEqual(self.found(), [("here", 11, False), ("far", None, True)])
        self.assertEqual(self.read()["findings"][1]["line"], 20)

    def test_a_file_that_cannot_be_read_is_reported(self) -> None:
        good = {"file": "a", "line": 1, "severity": "low", "text": "x"}
        for content, reason in (
            ("{", "isn’t JSON"), ("[]", "no list"), ("[" * 100_000, "isn’t JSON"), ('{"findings": []}', "commit"), ('{"commit": "--help", "findings": []}', "commit"),
            (json.dumps({"commit": self.head, "findings": [good, {**good, "severity": "<b>"}]}), "severity of finding 2"),
            (json.dumps({"commit": self.head, "findings": [{**good, "line": "11"}]}), "line of finding 1"),
            (json.dumps({"commit": self.head, "findings": [{**good, "text": ""}]}), "Finding 1 needs"),
            (json.dumps({"commit": self.head, "findings": ["x"]}), "Finding 1 isn’t"), ("x" * 1_000_001, "over 1 MB"),
            (json.dumps({"commit": self.head, "findings": [{**good, "severity": []}]}), "severity of finding 1"),
            (json.dumps({"commit": self.head, "findings": [{**good, "file": "\ud800"}]}), "Finding 1 needs"),
        ):
            self.write_file(content)
            answer = self.read()
            self.assertEqual((answer["findings"], len(answer["problems"])), ([], 1), content[:40])
            self.assertIn(reason, answer["problems"][0]["reason"])
            self.assertEqual(answer["problems"][0]["path"], str(findings_path(self.script)))
        findings_path(self.script).chmod(0)
        self.assertIn("Permission denied", self.read()["problems"][0]["reason"])

    def test_a_damaged_list_of_those_handled_is_reported(self) -> None:
        self.report({"file": "app.py", "line": 11, "severity": "high", "text": "Here"})
        other = self.script.with_name("20261226-review-pr-acme-app-7.command")
        record_run(other, "https://github.com/acme/app/pull/7", "Review PR", "codex", datetime.now(UTC), Path("/w"))
        findings_path(other).write_text(findings_path(self.script).read_text())
        handled = self.script.with_suffix(".handled")
        for content in ("[", "3", '{"a": 1}', "[[]]"):
            handled.write_text(content)
            answer = self.read()
            self.assertEqual([finding["agent"] for finding in answer["findings"]], ["codex"], content)
            (problem,) = answer["problems"]
            self.assertEqual((problem["agent"], problem["path"]), ("claude", str(handled)))
            self.assertIn("kept or discarded", problem["reason"])
        self.assertEqual(self.post("/review/acme/app/7/finding", {"handled": answer["findings"][0]["id"]}), (200, {}))
        self.assertEqual(handled.read_text(), "[[]]")
        self.assertEqual(self.read()["findings"], [])
        handled.unlink()
        self.assertEqual([finding["agent"] for finding in self.read()["findings"]], ["claude"])

    def test_several_are_handled_at_once(self) -> None:
        self.report(*({"file": "app.py", "line": 11, "severity": "low", "text": f"{number}"} for number in range(16)))
        ids = [finding["id"] for finding in self.read()["findings"]]
        with ThreadPoolExecutor(max_workers=10) as pool:
            self.assertEqual({status for status, _ in pool.map(lambda id: self.post("/review/acme/app/7/finding", {"handled": id}), ids)}, {200})
        self.assertEqual(self.read()["findings"], [])

    def test_nothing_is_sent_unless_it_is_kept(self) -> None:
        self.report({"file": "app.py", "line": 11, "severity": "high", "text": "Mine now"}, {"file": "app.py", "line": 12, "severity": "low", "text": "No"})
        self.assertEqual(self.send(summary="x")[0], 200)
        self.assertEqual(self.github.sent[-1]["comments"], [])
        kept, other = self.read()["findings"]
        self.assertEqual(self.write("Mine now, edited", ("RIGHT", 11))[0], 200)
        for finding in (kept, other):
            self.assertEqual(self.post("/review/acme/app/7/finding", {"handled": finding["id"]}), (200, {}))
        self.assertEqual(self.found(), [])
        self.serve()
        self.assertEqual(self.found(), [])
        self.assertEqual(self.send()[0], 200)
        self.assertEqual([comment["body"] for comment in self.github.sent[-1]["comments"]], ["Mine now, edited"])

    def test_new_commits_since(self) -> None:
        self.report({"file": "app.py", "line": 11, "severity": "high", "text": "moved"}, {"file": "app.py", "line": 12, "severity": "low", "text": "changed"})
        made_on = self.head
        self.head = self.origin.open_pull(7, self.origin.commit_aside({"app.py": "first\n" + NEW.replace("line 11b", "line 11c")}))
        self.github.nodes[7]["headRefOid"] = self.github.details[7]["headRefOid"] = self.head
        self.refresh()
        self.assertEqual(self.found(), [("moved", 12, False), ("changed", None, True)])
        self.assertEqual({finding["madeOn"] for finding in self.read()["findings"]}, {made_on})

    def test_it_only_answers_in_full_when_something_changed(self) -> None:
        self.report({"file": "app.py", "line": 11, "severity": "high", "text": "x"})
        first = self.read()
        self.assertEqual(self.read(first["stamp"]), {"stamp": first["stamp"]})
        self.post("/review/acme/app/7/finding", {"handled": first["findings"][0]["id"]})
        self.assertEqual(self.read(first["stamp"])["findings"], [])

    def test_those_of_other_pull_requests_are_not_shown(self) -> None:
        record_run(self.script, "https://github.com/acme/app/pull/8", "Review PR", "claude", datetime.now(UTC), Path("/w"))
        self.report({"file": "app.py", "line": 11, "severity": "high", "text": "x"})
        self.assertEqual(self.read(), {"stamp": ""})

    def test_the_review_prompt_says_where_to_write_them(self) -> None:
        self.script.with_suffix(".json").unlink()
        self.config = replace(self.config, agents=(Agent("claude", "true"),))
        self.serve()
        with mock.patch("ghtracker.launch.subprocess") as terminal:  # Only there: Git still runs.
            terminal.run.return_value.returncode = 0
            status, answer = self.post("/launch", {"url": "https://github.com/acme/app/pull/7", "action": "review-pr", "agent": "claude"})
        self.assertEqual(status, 200, answer)
        (script,) = (self.build / "runs").glob("*.command")
        self.assertIn(f"`{findings_path(script)}`", script.with_suffix(".md").read_text())
