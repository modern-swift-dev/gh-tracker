from __future__ import annotations

import json
import socket
import subprocess
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

from ghtracker.config import Config, load_actions, load_config
from ghtracker.github import Store
from ghtracker.launch import LaunchError, render_prompt, resolve_workdir
from ghtracker.server import TOKEN_HEADER, App, _handler
from ghtracker.triage import Role, triage

from .test_triage import ME, make_pr


class ConfigTests(unittest.TestCase):
    def test_env_file_adds_and_overrides_agents(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = Path(tmp) / ".env"
            env.write_text(
                "# comment\n"
                "GHT_PORT=9000\n"
                "GHT_AGENT=mytool\n"
                "GHT_AGENT_MYTOOL='my-tool --file \"$GHT_PROMPT_FILE\"'\n"
                'export GHT_AGENT_CLAUDE="claude --model opus \\"$GHT_PROMPT\\""\n'
            )
            config = load_config(env)
        self.assertEqual(config.port, 9000)
        self.assertEqual(config.default_agent, "mytool")
        self.assertEqual(config.agent("mytool"), config.agents[-1])
        self.assertEqual(config.agents[-1].command, 'my-tool --file "$GHT_PROMPT_FILE"')
        self.assertEqual([a.name for a in config.agents], ["claude", "codex", "copilot", "mytool"])

    def test_unknown_default_agent_is_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = Path(tmp) / ".env"
            env.write_text("GHT_AGENT=nope\n")
            with self.assertRaises(ValueError):
                load_config(env)

    def test_actions_are_prompt_files_labelled_by_heading(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "b-fix.md").write_text("Intro\n# Fix it\nbody")
            (Path(tmp) / "a-plain.md").write_text("no heading")
            actions = load_actions(Path(tmp))
        self.assertEqual([(a.id, a.label) for a in actions], [("a-plain", "a-plain"), ("b-fix", "Fix it")])


class LaunchTests(unittest.TestCase):
    def test_render_prompt_fills_placeholders(self) -> None:
        item = triage(make_pr(title="Add $(rm -rf) feature"), Role.AUTHOR, ME)
        text = render_prompt("{{repo}}#{{number}} {{title}} on {{head_ref}} in {{workdir}} {{unknown}}", item, Path("/w"))
        self.assertEqual(text, "acme/app#1 Add $(rm -rf) feature on feature in /w {{unknown}}")

    def test_workdir_falls_back_to_a_clone_with_another_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clone = Path(tmp) / "acme" / "application"
            clone.mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(clone)], check=True)
            subprocess.run(["git", "-C", str(clone), "remote", "add", "origin", "git@github.com:acme/app.git"], check=True)
            template = f"{tmp}/{{owner}}/{{name}}"
            self.assertEqual(resolve_workdir(template, "acme/app"), clone)
            with self.assertRaises(LaunchError):
                resolve_workdir(template, "acme/other")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


class ServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        cache = Path(self.tmp.name)
        (cache / "authored.json").write_text(json.dumps([_search_page([_pr_node()])]))
        for name in ("review-requested.json", "commented.json", "mentioned.json"):
            (cache / name).write_text(json.dumps([_search_page([])]))

        self.port = _free_port()
        config = Config(port=self.port, cache_ttl_seconds=10**9, workdir_template="/nonexistent/{owner}/{name}", agents=(), default_agent="claude")
        store = Store(cache, Path("unused.graphql"), config.cache_ttl_seconds)
        self.app = App(config=config, store=store, token="secret")
        self.server = ThreadingHTTPServer(("127.0.0.1", self.port), _handler(self.app))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def request(self, method: str, path: str, headers: dict[str, str], body: dict[str, Any] | None = None) -> tuple[int, str]:
        connection = HTTPConnection("127.0.0.1", self.port, timeout=5)
        connection.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
        response = connection.getresponse()
        result = response.status, response.read().decode()
        connection.close()
        return result

    def test_page_is_served_from_cache_with_its_token(self) -> None:
        status, body = self.request("GET", "/", {"Host": f"localhost:{self.port}"})
        self.assertEqual(status, 200)
        self.assertIn('content="secret"', body)
        self.assertIn("https://github.com/acme/app/pull/1", body)

    def test_foreign_host_is_rejected(self) -> None:
        status, _ = self.request("GET", "/", {"Host": f"evil.example:{self.port}"})
        self.assertEqual(status, 421)

    def test_post_without_token_is_rejected(self) -> None:
        status, _ = self.request("POST", "/refresh", {"Host": f"127.0.0.1:{self.port}"})
        self.assertEqual(status, 403)

    def test_launch_of_unknown_action_is_rejected(self) -> None:
        headers = {"Host": f"127.0.0.1:{self.port}", TOKEN_HEADER: "secret"}
        body = {"action": "no-such-action", "agent": "claude", "url": "https://github.com/acme/app/pull/1"}
        status, text = self.request("POST", "/launch", headers, body)
        self.assertEqual(status, 404)
        self.assertIn("Unknown action", text)


def _search_page(nodes: list[dict[str, Any]]) -> dict[str, Any]:
    return {"data": {"viewer": {"login": ME}, "search": {"nodes": nodes}}}


def _pr_node() -> dict[str, Any]:
    return {
        "number": 1,
        "title": "Add feature",
        "url": "https://github.com/acme/app/pull/1",
        "isDraft": False,
        "createdAt": "2026-12-01T10:00:00Z",
        "updatedAt": "2026-12-02T10:00:00Z",
        "additions": 1,
        "deletions": 1,
        "headRefName": "feature",
        "headRefOid": "c1",
        "baseRefName": "main",
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "BLOCKED",
        "reviewDecision": None,
        "repository": {"nameWithOwner": "acme/app"},
        "author": {"__typename": "User", "login": ME, "avatarUrl": None},
        "labels": {"nodes": []},
        "reviewRequests": {"nodes": []},
        "latestReviews": {"nodes": []},
        "reviewThreads": {"nodes": []},
        "comments": {"nodes": []},
        "allCommits": {"totalCount": 1, "nodes": [{"commit": {"oid": "c1"}}]},
        "commits": {"nodes": []},
    }


if __name__ == "__main__":
    unittest.main()
