from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import replace
from http.client import HTTPConnection
from pathlib import Path
from socketserver import BaseServer
from datetime import UTC, datetime, timedelta
from html import unescape
from typing import Any
from unittest import mock

from ghtracker.config import Agent, Config, NotCreated, create_action, load_actions, load_config
from ghtracker.database import Database
from ghtracker.github.command import FetchError, Gh
from ghtracker.github.store import Snapshot, Store, _Fetch, _Failures
from ghtracker.git.clones import resolve_workdir
from ghtracker.git.command import GitError
from ghtracker.launch import Subject, render_prompt
from ghtracker.notifier import Notifier
from ghtracker.review_app import Reviews
from ghtracker.runs import prune_runs, recent_runs, record_run
from ghtracker.server import TOKEN_HEADER, App, LocalServer, _handler, make_app
from ghtracker.snooze import Snoozed, Snoozes
from ghtracker.triage import Lane, Role, TriagedPR, triage

from .test_triage import ME, asking, check_run, comment, commit, hold_today, make_pr, repository, review, rollup, user


class ConfigTests(unittest.TestCase):
    def test_env_file_adds_and_overrides_agents(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = Path(tmp) / "config.env"
            env.write_text(
                "# comment\n"
                "GHT_PORT=9000\n"
                "GHT_AGENT=mytool\n"
                "GHT_AGENT_MYTOOL='my-tool --file \"$GHT_PROMPT_FILE\"'\n"
                'export GHT_AGENT_CLAUDE="claude --model opus \\"$GHT_PROMPT\\""\n'
            )
            config = load_config(env)
        self.assertEqual(config.port, 9000)
        self.assertEqual(config.review_target_hours, 8)  # The default.
        self.assertEqual((config.daily_review_goal, config.weekly_review_goal, config.reviews_per_pr), (None, None, 2))  # The defaults.
        self.assertEqual(config.default_agent, "mytool")
        self.assertEqual(config.agent("mytool"), config.agents[-1])
        self.assertEqual(config.agents[-1].command, 'my-tool --file "$GHT_PROMPT_FILE"')
        self.assertEqual([a.name for a in config.agents], ["claude", "codex", "copilot", "mytool"])

    def test_quotes_are_only_removed_when_they_are_a_pair(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = Path(tmp) / "config.env"
            for value, command in (
                ('"/My Tools/x" "$GHT_PROMPT"', '"/My Tools/x" "$GHT_PROMPT"'), ("'/My Tools/x' '$GHT_PROMPT_FILE'", "'/My Tools/x' '$GHT_PROMPT_FILE'"),
                ('"/My Tools/x"', "/My Tools/x"), ("'\"/My Tools/x\" \"$GHT_PROMPT\"'", '"/My Tools/x" "$GHT_PROMPT"'), ('"x \\"$GHT_PROMPT\\""', 'x \\"$GHT_PROMPT\\"'), ('"', '"'),
            ):
                env.write_text(f"GHT_AGENT_X={value}\n")
                self.assertEqual(load_config(env).agents[-1].command, command)
            (Path(tmp) / "a.md").write_text('---\nname: "Fix" and "merge"\ndescription: "Both"\n---\n')
            ((action,), _) = load_actions(Path(tmp))
            self.assertEqual((action.label, action.description), ('"Fix" and "merge"', "Both"))

    def test_the_cache_is_kept_for_a_minute_at_least(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = Path(tmp) / "config.env"
            env.write_text("GHT_CACHE_TTL=60\n")
            self.assertEqual(load_config(env).cache_ttl_seconds, 60)
            env.write_text("GHT_CACHE_TTL=59\n")
            with self.assertRaisesRegex(ValueError, "GHT_CACHE_TTL=59, instead of a whole number of 60 or more"):
                load_config(env)

    def test_unknown_default_agent_is_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = Path(tmp) / "config.env"
            env.write_text("GHT_AGENT=nope\n")
            with self.assertRaises(ValueError):
                load_config(env)

    def test_review_goals_can_be_set(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = Path(tmp) / "config.env"
            env.write_text("GHT_DAILY_REVIEW_GOAL=0\nGHT_WEEKLY_REVIEW_GOAL=8\nGHT_REVIEWS_PER_PR=1\n")
            config = load_config(env)
        self.assertEqual((config.daily_review_goal, config.weekly_review_goal, config.reviews_per_pr), (0, 8, 1))

    def test_actions_are_prompt_files_labelled_by_heading(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "b-fix.md").write_text("Intro\n# Fix it\nbody")
            (Path(tmp) / "a-plain.md").write_text("no heading")
            actions, _ = load_actions(Path(tmp))
        self.assertEqual([(a.id, a.label) for a in actions], [("a-plain", "a-plain"), ("b-fix", "Fix it")])

    def test_front_matter_names_an_action_and_is_not_in_its_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "a.md").write_text('---\n# A comment\nname: "Fix: it"\ndescription: Until it <works>\n---\n\n# Heading\n---\nbody')
            (Path(tmp) / "b.md").write_text("---\nother: x\n---\n# Heading")
            (Path(tmp) / "c.md").write_text("---\nname: Never closed\n")
            actions, _ = load_actions(Path(tmp))
        self.assertEqual([(a.label, a.description, a.prompt) for a in actions],
                         [("Fix: it", "Until it <works>", "# Heading\n---\nbody"), ("Heading", "", "# Heading"), ("c", "", "---\nname: Never closed\n")])

    def test_an_action_can_be_created(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prompts = Path(tmp) / "none" / "prompts"
            action = create_action("  Fix: the\nCI {now}! ", prompts)
            self.assertEqual((action.id, action.label, action.path), ("fix-the-ci-now", "Fix: the CI {now}!", prompts / "fix-the-ci-now.md"))
            self.assertTrue(action.path.read_text().startswith("---\nname: Fix: the CI {now}!\ndescription:\n"))
            self.assertEqual(action.description, "")
            self.assertEqual(load_actions(prompts), ((action,), ()))
            # What the header says is filled in is.
            item = triage(make_pr(), Role.AUTHOR, ME)
            self.assertNotIn("{{", render_prompt(action.path.read_text(), Subject.of_pull(item), Path("/w"), Path("/f")))
            self.assertEqual(render_prompt(action.prompt, Subject.of_pull(item), Path("/w"), Path("/f")), f"The pull request is {item.pr.url}, and you are in /w.\n")

            action.path.write_text("Mine")
            for name in ("fix the ci now", "../..", " "):
                with self.assertRaises(NotCreated):
                    create_action(name, prompts)
            self.assertEqual(action.path.read_text(), "Mine")
            self.assertEqual(create_action("../../Évasion", prompts).path, prompts / "évasion.md")

    def test_nothing_needs_to_be_configured(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(load_config(Path(tmp) / "none" / "config.env").default_agent, "claude")
            self.assertEqual(load_actions(Path(tmp) / "none" / "prompts"), ((), ()))


class LaunchTests(unittest.TestCase):
    def test_render_prompt_fills_placeholders(self) -> None:
        item = triage(make_pr(title="Add $(rm -rf) feature"), Role.AUTHOR, ME)
        text = render_prompt("{{repo}}#{{number}} {{title}} on {{head_ref}} in {{workdir}} to {{findings}} {{unknown}}", Subject.of_pull(item), Path("/w"), Path("/r/1.findings"))
        self.assertEqual(text, "acme/app#1 Add $(rm -rf) feature on feature in /w to /r/1.findings {{unknown}}")

    def test_placeholders_in_what_is_filled_in_stay(self) -> None:
        title = "Document {{workdir}}, {{findings}} and {{title}}"
        item = triage(make_pr(title=title), Role.AUTHOR, ME)
        self.assertEqual(render_prompt("{{title}} in {{workdir}}", Subject.of_pull(item), Path("/{{findings}}"), Path("/f")), f"{title} in /{{{{findings}}}}")

    def test_workdir_falls_back_to_a_clone_with_another_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clone = Path(tmp) / "acme" / "application"
            clone.mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(clone)], check=True)
            subprocess.run(["git", "-C", str(clone), "remote", "add", "origin", "git@github.com:acme/app.git"], check=True)
            template = f"{tmp}/{{owner}}/{{name}}"
            self.assertEqual(resolve_workdir(template, "acme/app"), clone)
            self.assertIsNone(resolve_workdir(template, "acme/other"))
            fork = Path(tmp) / "acme" / "a-fork"  # It comes first, but the other is closer.
            subprocess.run(["git", "init", "-q", str(fork)], check=True)
            subprocess.run(["git", "-C", str(fork), "remote", "add", "upstream", "https://github.com/acme/app"], check=True)
            self.assertEqual(resolve_workdir(template, "acme/app"), clone)
            shutil.rmtree(clone)
            self.assertEqual(resolve_workdir(template, "acme/app"), fork)
            with self.assertRaises(GitError):
                resolve_workdir("{oops}", "acme/app")


def shown_by(button: str, url: str, page: str) -> str:
    """What the button says that the pull request's row shows."""
    match = re.search(rf'data-url="{re.escape(url)}".*?</li>', page, re.DOTALL)
    assert match is not None
    shown = re.search(rf'<button[^>]* class="[^"]*\b{button}"[^>]* data-shown="([^"]*)"', match[0])
    assert shown is not None, match[0]
    return unescape(shown[1])


def run(server: BaseServer) -> None:
    """In the background. It looks often whether it has to stop: each test waits for that, and every half a second is what
    most of the time went into."""
    threading.Thread(target=server.serve_forever, args=(0.005,), daemon=True).start()


def wait_for(name: str) -> None:
    """What the threads of that name do in the background."""
    for thread in threading.enumerate():
        if thread.name == name:
            thread.join(30)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


@contextmanager
def fetched_at(seconds: float) -> Iterator[None]:
    """What is fetched meanwhile is from then, in seconds since 1970."""
    with mock.patch("ghtracker.github.store.time", wraps=time) as clock:
        clock.time.return_value = seconds
        yield


@contextmanager
def empty_database() -> Iterator[Database]:
    with tempfile.TemporaryDirectory() as tmp, closing(Database(Path(tmp) / "ghtracker.db")) as database:
        yield database


class ServerTests(unittest.TestCase):
    server: LocalServer | None = None
    app: App

    def setUp(self) -> None:
        hold_today(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name)
        self.database = Database(self.folder / "ghtracker.db")
        self.fetched([_pr_node()])
        self.port = _free_port()
        config = Config(port=self.port, cache_ttl_seconds=10**9, workdir_template="/nonexistent/{owner}/{name}", agents=(), default_agent="claude",
                        daily_review_goal=5, weekly_review_goal=25, reviews_per_pr=2, review_target_hours=8, long_lived_branches=frozenset(), notifications=False)
        self.serve(Store(Gh(Path("unused")), self.database, config.cache_ttl_seconds), config)

    def serve(self, store: Store, config: Config | None = None) -> None:
        """Serves the store, in place of the one served so far."""
        config = config or self.app.config
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        self.app = make_app(config, self.folder / "config.env", store, self.database, self.folder, self.folder / "prompts", token="secret", notifier=Notifier(self.folder, ""))
        self.server = LocalServer(("127.0.0.1", self.port), _handler(self.app))
        run(self.server)

    def tearDown(self) -> None:
        assert self.server is not None
        self.server.shutdown()
        self.server.server_close()
        wait_for("fetch")
        wait_for("prefetch")  # It reads the database and writes in the folder.
        self.database.close()
        self.tmp.cleanup()

    def fetched(self, yours: Sequence[dict[str, Any]], asking_you: Sequence[dict[str, Any]] = (), seconds: float | None = None) -> None:
        """Those are your pull requests and those that ask for your review, as fetched now or then."""
        with fetched_at(time.time() if seconds is None else seconds):
            Store(_Listing(yours, asking_you), self.database, ttl_seconds=60).refresh()

    def request(self, method: str, path: str, headers: dict[str, str], body: dict[str, Any] | None = None) -> tuple[int, str]:
        connection = HTTPConnection("127.0.0.1", self.port, timeout=5)
        connection.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
        response = connection.getresponse()
        result = response.status, response.read().decode()
        connection.close()
        return result

    def test_page_is_served_from_cache_with_its_token(self) -> None:
        status, body = self.request("GET", "/?view=mine", {"Host": f"localhost:{self.port}"})
        self.assertEqual(status, 200)
        self.assertIn('content="secret"', body)
        self.assertIn("https://github.com/acme/app/pull/1", body)

    def test_days_parameter_picks_the_window_and_falls_back_to_the_default(self) -> None:
        host = {"Host": f"localhost:{self.port}"}
        for path, selected in (("/?view=reviews&days=7", "7"), ("/?view=reviews&days=5", "30"), ("/?view=reviews&days=abc", "30"), ("/?view=reviews", "30")):
            status, body = self.request("GET", path, host)
            self.assertEqual(status, 200, path)
            self.assertIn(f'<option value="{selected}" selected>', body, path)

    def test_repo_parameters_filter_the_page_and_tick_the_menu(self) -> None:
        host = {"Host": f"localhost:{self.port}"}
        status, body = self.request("GET", "/?view=mine&repo=acme/app&repo=acme/other", host)
        self.assertEqual(status, 200)
        self.assertIn("https://github.com/acme/app/pull/1", body)
        self.assertIn('value="acme/app" checked><span>acme/app</span><span class="n">1</span>', body)
        self.assertIn('value="acme/other" checked><span>acme/other</span><span class="n">0</span>', body)
        self.assertIn("<strong>2 repositories</strong>", body)

        status, body = self.request("GET", "/?view=mine&repo=acme/other", host)
        self.assertNotIn("https://github.com/acme/app/pull/1", body)
        self.assertIn('value="acme/app"><span>acme/app</span>', body)  # Still offered, unticked.

    def test_hidden_authors_leave_my_reviews_and_are_unticked_in_the_menu(self) -> None:
        def by(login: str, number: int, repo: str = "acme/app") -> dict[str, Any]:
            return _pr_node() | {"id": f"PR_{number}", "number": number, "url": f"https://github.com/{repo}/pull/{number}", "repository": repository(repo),
                                 "author": user(login)}
        self.fetched([_pr_node()], [by("bob", 2), by("carol", 3), by("carol", 4, "acme/web")])
        host = {"Host": f"localhost:{self.port}"}

        _, mine = self.request("GET", "/?view=mine&hide-author=carol", host)
        self.assertNotIn('id="author-menu"', mine)  # My PRs has no author picker...
        self.assertIn("https://github.com/acme/app/pull/1", mine)  # ...nor filters by author.
        self.assertIn('href="?view=reviews&amp;hide-author=carol"', mine)  # The pick is kept for My Reviews.

        _, everyone = self.request("GET", "/?view=reviews", host)
        self.assertIn('id="author-all" checked><span>All authors</span><span class="n">3</span>', everyone)
        self.assertIn('value="bob" checked><span>@bob</span><span class="n">1</span>', everyone)
        self.assertIn('value="carol" checked><span>@carol</span><span class="n">2</span>', everyone)

        _, bob = self.request("GET", "/?view=reviews&hide-author=carol", host)
        self.assertIn("https://github.com/acme/app/pull/2", bob)
        self.assertNotIn("https://github.com/acme/app/pull/3", bob)
        self.assertIn('value="carol"><span>@carol</span>', bob)  # Still offered, unticked.
        self.assertIn("<strong>All but @carol</strong>", bob)
        self.assertIn('value="acme/app"><span>acme/app</span><span class="n">1</span>', bob)  # Repositories count bob's only...
        self.assertNotIn("<span>acme/web</span>", bob)

        _, web = self.request("GET", "/?view=reviews&repo=acme/web", host)
        self.assertIn('value="carol" checked><span>@carol</span><span class="n">1</span>', web)  # ...and authors the picked repositories'.
        self.assertNotIn("@bob</span>", web)

    def test_failing_parameter_hides_reviews_with_failing_checks(self) -> None:
        red = _pr_node() | {"id": "PR_2", "number": 2, "url": "https://github.com/acme/app/pull/2", "author": user("bob"), "reviewRequests": asking({"login": ME}), "commits": rollup("FAILURE", check_run("build", "FAILURE"))}
        self.fetched([_pr_node()], [red])
        host = {"Host": f"localhost:{self.port}"}
        _, shown = self.request("GET", "/?view=reviews", host)
        self.assertIn("https://github.com/acme/app/pull/2", shown)
        self.assertIn('id="hide-failing"><span>', shown)
        self.assertIn('title="1 need you">1</span>', shown)

        _, hidden = self.request("GET", "/?view=reviews&failing=hide", host)
        self.assertNotIn("https://github.com/acme/app/pull/2", hidden)
        self.assertIn('id="hide-failing" checked>', hidden)
        self.assertNotIn('title="1 need you">1</span>', hidden)

        _, mine = self.request("GET", "/?view=mine&failing=hide", host)
        self.assertNotIn('id="hide-failing"', mine)
        self.assertIn('href="?view=reviews&amp;failing=hide"', mine)  # Kept for My Reviews.

    def test_view_parameter_picks_the_view(self) -> None:
        host = {"Host": f"localhost:{self.port}"}
        _, mine = self.request("GET", "/?view=mine", host)
        self.assertIn("https://github.com/acme/app/pull/1", mine)
        self.assertIn('href="?view=mine" aria-current="page">My PRs', mine)
        for path in ("/?view=reviews", "/?view=reviews&repo=acme/app"):
            _, theirs = self.request("GET", path, host)
            self.assertNotIn("https://github.com/acme/app/pull/1", theirs, path)
            self.assertIn('aria-current="page">My Reviews', theirs, path)
        _, bogus = self.request("GET", "/?view=nope", host)
        self.assertIn('href="/" aria-current="page">Needs you', bogus)

    def test_stale_cache_is_served_at_once_and_refreshed_in_the_background(self) -> None:
        store = _SlowStore(self.database, Path("unused"), ttl_seconds=0)
        self.serve(store)
        host = {"Host": f"localhost:{self.port}"}
        status, body = self.request("GET", "/?view=mine", host)
        self.assertEqual(status, 200)
        self.assertIn("<body data-refreshing ", body)
        self.assertIn("https://github.com/acme/app/pull/1", body)  # The cached data.
        self.assertEqual(json.loads(self.request("GET", "/status", host)[1])["refreshing"], True)
        self.request("GET", "/?view=mine", host)  # Still running: no second fetch.
        store.release.set()
        store.done.wait(5)
        for _ in range(50):
            if not store.is_refreshing:
                break
            time.sleep(0.01)
        self.assertFalse(store.is_refreshing)
        self.assertEqual(store.fetches, 1)

    def test_status_starts_a_fetch_for_pages_left_open(self) -> None:
        store = _SlowStore(self.database, Path("unused"), ttl_seconds=60)
        store.release.set()
        self.serve(store)
        host = {"Host": f"localhost:{self.port}"}
        _, body = self.request("GET", "/?view=mine", host)
        self.assertIn(f'data-generated data-ttl="{10**9}"', body)
        self.assertEqual(store.fetches, 0)
        self.fetched([_pr_node()], seconds=0)  # The page stayed open: its data got older than the TTL.
        status = json.loads(self.request("GET", "/status", host)[1])
        self.assertEqual(status, {"refreshing": True, "stamp": store.stamp, "running": "", "problem": ""})
        store.done.wait(5)
        self.assertEqual(store.fetches, 1)

    def test_failed_background_refresh_is_shown_and_not_retried_at_once(self) -> None:
        store = _SlowStore(self.database, Path("unused"), ttl_seconds=60, fail=True)
        self.fetched([_pr_node()], seconds=0)  # Older than the TTL.
        store.release.set()
        self.serve(store)
        host = {"Host": f"localhost:{self.port}"}
        self.request("GET", "/?view=mine", host)
        store.done.wait(5)
        for _ in range(50):
            if not store.is_refreshing:
                break
            time.sleep(0.01)
        status, body = self.request("GET", "/?view=mine", host)
        self.assertEqual(status, 200)
        self.assertIn("Some data could not be refreshed: it is shown as last fetched.</strong> Could not fetch your review requests: rate limited.", body)
        self.assertIn("data-failed", body)  # The data's age shows red.
        self.assertNotIn("<body data-refreshing", body)  # Waits a TTL before trying again on its own.
        self.assertEqual(store.fetches, 1)

    def test_page_is_served_while_the_statistics_are_fetched(self) -> None:
        gh = _SlowStatistics(Path("unused"))
        self.database.close()
        self.database = Database(self.folder / "empty.db")
        store = Store(gh, self.database, ttl_seconds=60)
        self.serve(store)
        host = {"Host": f"localhost:{self.port}"}
        status, body = self.request("GET", "/?view=mine", host)
        self.assertEqual(status, 200)
        self.assertIn("<body data-refreshing ", body)
        self.assertIn("Fetching your review statistics…", body)
        gh.release.set()
        store.refresh()
        _, body = self.request("GET", "/?view=mine", host)
        self.assertNotIn("Fetching your review statistics…", body)
        self.assertIn("Reviewed today", body)

    def test_foreign_host_is_rejected(self) -> None:
        status, _ = self.request("GET", "/?view=mine", {"Host": f"evil.example:{self.port}"})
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

    def test_an_action_is_created_from_the_page(self) -> None:
        host = {"Host": f"localhost:{self.port}"}
        page = self.request("GET", "/?view=mine", host)[1]
        self.assertIn('id="new-action"', page)
        self.assertIn('class="action run"', page)
        with mock.patch("ghtracker.launch.subprocess.run", return_value=mock.Mock(returncode=0)) as run:
            status, text = self.post("/new-action", {"name": "Fix it"})
        file = self.folder / "prompts" / "fix-it.md"
        self.assertEqual((status, json.loads(text)["id"], json.loads(text)["label"]), (200, "fix-it", "Fix it"))
        self.assertEqual(run.call_args.args[0], ["open", str(file)])
        self.assertIn('data-action="fix-it">Fix it</button>', self.request("GET", "/?view=mine", host)[1])
        file.write_text(file.read_text().replace("description:", "description: Until it <works>"))
        self.assertIn("Fix it<small>Until it &lt;works&gt;</small></button>", self.request("GET", "/?view=mine", host)[1])

        status, text = self.post("/new-action", {"name": "Fix it"})
        self.assertEqual(status, 400)
        self.assertIn("already exists", text)
        self.assertEqual(self.post("/new-action", {})[0], 400)
        with mock.patch("ghtracker.launch.subprocess.run", return_value=mock.Mock(returncode=1, stderr="No app")):
            status, text = self.post("/new-action", {"name": "Other"})
        self.assertEqual(status, 200)
        self.assertIn("No app", text)

    def test_a_prompt_that_cannot_be_read_is_named_and_hides_nothing_else(self) -> None:
        prompts = self.folder / "prompts"
        prompts.mkdir()
        (prompts / "good.md").write_text("# Good one")
        host = {"Host": f"localhost:{self.port}"}
        self.assertNotIn("can’t be read", self.request("GET", "/?view=mine", host)[1])
        (prompts / ".#good.md").symlink_to("me@mac.123:1")  # As Emacs makes beside a prompt with unsaved changes.
        self.assertNotIn("can’t be read", self.request("GET", "/?view=mine", host)[1])

        (prompts / "latin.md").write_bytes(b"Caf\xe9")
        (prompts / "folder.md").mkdir()
        (prompts / "link.md").symlink_to("nowhere")
        status, body = self.request("GET", "/?view=mine", host)
        self.assertEqual(status, 200)
        self.assertIn("https://github.com/acme/app/pull/1", body)
        self.assertIn('data-action="good">Good one</button>', body)
        for name, reason in (("latin.md", "It isn’t UTF-8."), ("folder.md", "Is a directory."), ("link.md", "No such file or directory.")):
            self.assertIn(f"{prompts / name} can’t be read. {reason}", body)

        self.serve(self.app.store, replace(self.app.config, agents=(Agent("claude", "true"),)))
        with mock.patch.object(Reviews, "workdir", return_value=self.folder), mock.patch("ghtracker.launch.subprocess.run", return_value=mock.Mock(returncode=0)):
            status, body = self.post("/launch", {"url": "https://github.com/acme/app/pull/1", "action": "good", "agent": "claude"})
        self.assertEqual(status, 200, body)

        (prompts / "latin.md").write_text("Café")
        (prompts / "folder.md").rmdir()
        (prompts / "link.md").unlink()
        body = self.request("GET", "/?view=mine", host)[1]
        self.assertNotIn("can’t be read", body)
        self.assertIn('data-action="latin"', body)

    def test_runs_started_in_the_same_second_each_have_their_own_files(self) -> None:
        nodes = [_pr_node() | {"id": f"PR_{number}", "number": number, "url": f"https://github.com/acme/next.js/pull/{number}", "repository": repository("acme/next.js")} for number in (1, 2)]
        self.fetched(nodes)
        prompts, runs = self.folder / "prompts", self.folder / "runs"
        prompts.mkdir()
        for name in ("fix", "fix.v2"):
            (prompts / f"{name}.md").write_text(f"{name} {{{{url}}}} to {{{{findings}}}}")
        self.serve(self.app.store, replace(self.app.config, agents=(Agent("claude", "true"),)))
        now = datetime.now(UTC)
        old = runs / "20261220-101010-fix-acme-next.command"  # As named before: without the number.
        runs.mkdir()
        record_run(old, "https://github.com/acme/next.js/pull/1", "Old", "claude", now, self.folder)

        started = [(name, f"https://github.com/acme/next.js/pull/{number}") for name in ("fix", "fix.v2") for number in (1, 2) for _ in range(2)]
        opened: list[Path] = []

        def open_terminal(command: list[str], **_: Any) -> mock.Mock:
            opened.append(Path(command[1]))
            return mock.Mock(returncode=0)

        with (mock.patch.object(Reviews, "workdir", return_value=self.folder), mock.patch("ghtracker.launch.datetime", mock.Mock(now=lambda zone: now)),
              mock.patch("ghtracker.launch.subprocess.run", side_effect=open_terminal)):
            for name, url in started:
                status, body = self.post("/launch", {"url": url, "action": name, "agent": "claude"})
                self.assertEqual(status, 200, body)
        self.assertEqual(len(set(opened)), len(started))
        by_id = {run.id: run for run in recent_runs(runs, now)}
        for (name, url), script in zip(started, opened, strict=True):
            run = by_id.pop(script.name.removesuffix(".command"))
            prompt = script.with_name(f"{run.id}.md")
            self.assertEqual(prompt.read_text(), f"{name} {url} to {run.findings}")
            self.assertIn(str(prompt), script.read_text())
            self.assertEqual((run.url, run.action, run.findings.name), (url, name, f"{run.id}.findings"))
            self.assertTrue(os.access(script, os.X_OK))
        (left,) = by_id.values()
        self.assertEqual((left.action, left.findings), ("Old", old.with_name("20261220-101010-fix-acme-next.findings")))

    def post(self, path: str, body: dict[str, Any]) -> tuple[int, str]:
        return self.request("POST", path, {"Host": f"127.0.0.1:{self.port}", TOKEN_HEADER: "secret"}, body)

    def test_snoozing_sets_a_pull_request_aside_until_unsnoozed(self) -> None:
        url = "https://github.com/acme/app/pull/1"
        node = _pr_node() | {"mergeStateStatus": "CLEAN"}
        self.fetched([node])
        host = {"Host": f"localhost:{self.port}"}
        self.assertIn('id="lane-ready"', self.request("GET", "/?view=mine", host)[1])

        self.assertEqual(self.post("/snooze", {"url": url, "shown": shown_by("snooze", url, self.request("GET", "/?view=mine", host)[1]), "until": "something-new"})[0], 200)
        _, body = self.request("GET", "/?view=mine", host)
        self.assertNotIn('id="lane-ready"', body)
        self.assertIn('id="lane-snoozed"', body)
        self.assertIn("You're all caught up.", body)

        self.assertEqual(self.post("/wake", {"url": url})[0], 200)
        self.assertIn('id="lane-ready"', self.request("GET", "/?view=mine", host)[1])
        self.assertEqual(self.post("/snooze", {"url": "https://github.com/acme/app/pull/404"})[0], 404)
        self.assertEqual(self.post("/snooze", {})[0], 400)

    def test_asking_for_another_review_asks_whoever_is_still_to_ask(self) -> None:
        requested = _pr_node() | {"headRefOid": "c2", "reviews": {"nodes": [review("alice", "CHANGES_REQUESTED", on="c1"), review("bob", "CHANGES_REQUESTED", on="c1")]}}
        asked_bob = requested | {"reviewRequests": {"nodes": [{"requestedReviewer": user("bob")}]}}  # Since the last fetch.
        asked_both = requested | {"reviewRequests": {"nodes": [{"requestedReviewer": user("bob")}, {"requestedReviewer": user("alice")}]}}
        self.fetched([requested])
        gh = _Rereading(Path("unused"))
        store = Store(gh, self.database, ttl_seconds=10**9)
        gh.nodes = [asked_bob, asked_both]
        self.serve(store)
        host = {"Host": f"localhost:{self.port}"}
        self.assertIn("Ask @alice, @bob to review again", self.request("GET", "/?view=mine", host)[1])

        body = {"url": "https://github.com/acme/app/pull/1", "shown": '["alice", "bob"]'}
        self.assertEqual(self.post("/ask-again", body)[0], 200)
        self.assertEqual(gh.posted, [("repos/acme/app/pulls/1/requested_reviewers", {"reviewers": ["alice"]})])
        self.assertNotIn("to review again", self.request("GET", "/?view=mine", host)[1])  # Read again right after.
        self.assertEqual(self.post("/ask-again", body)[0], 409)  # Nobody left to ask.
        self.assertEqual(len(gh.posted), 1)


class StoreTests(unittest.TestCase):
    """Each download succeeds or fails on its own."""

    def test_a_failed_download_keeps_its_old_data_and_is_named(self) -> None:
        with empty_database() as database:
            gh = _FakeGitHub(Path("unused"))
            store = Store(gh, database, ttl_seconds=60)
            gh.refuse_involves = False
            with fetched_at(1_000_000):
                store.refresh()
            gh.refuse_involves = True
            store.refresh()
            self.assertEqual(store.snapshot().fetched_at, datetime.fromtimestamp(1_000_000, UTC))  # The oldest data shown.
            self.assertEqual(
                store.last_error,
                "Could not fetch pull requests you're involved in: Resource protected by organization SAML enforcement."
                " An organization requires single sign-on: run `gh auth refresh` and authorize it in the browser,"
                " or grant it under GitHub Settings > Applications > Authorized OAuth Apps > GitHub CLI. Then press Refresh.",
            )
            self.assertEqual([i.pr.number for i in store.snapshot().items], [1])

    def test_data_fetched_with_an_older_query_is_fetched_again_first(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, empty_database() as database:
            queries = Path(tmp)
            (queries / "pulls.graphql").write_text("older query")
            gh = _FakeGitHub(queries)
            gh.refuse_involves = False
            Store(gh, database, ttl_seconds=60).refresh()
            (queries / "pulls.graphql").write_text("query")
            store = Store(_FakeGitHub(queries), database, ttl_seconds=60)
            self.assertFalse(store.has_cache())  # The server waits for a fetch.
            store.refresh()
            self.assertTrue(store.has_cache())
            self.assertNotIn(Role.PARTICIPANT, store.snapshot().searched)  # Failed again: dropped, not misread.
            self.assertEqual([i.pr.number for i in store.snapshot().items], [1])

    def test_a_query_file_rewritten_unchanged_keeps_the_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, empty_database() as database:
            queries = Path(tmp)
            (queries / "pulls.graphql").write_text("query")
            store = Store(_FakeGitHub(queries), database, ttl_seconds=60)
            store.refresh()
            self.assertTrue(store.has_cache())
            (queries / "pulls.graphql").write_text("query")  # As `git checkout` does: newer, same content.
            os.utime(queries / "pulls.graphql", (time.time() + 60, time.time() + 60))
            self.assertTrue(Store(_FakeGitHub(queries), database, ttl_seconds=60).has_cache())  # After a restart.
            (queries / "pulls.graphql").write_text("query { more }")
            self.assertFalse(Store(_FakeGitHub(queries), database, ttl_seconds=60).has_cache())

    def test_a_query_changed_on_disk_changes_nothing_until_a_restart(self) -> None:
        def answer(command: tuple[str, ...]) -> bytes:
            asked.extend(part.removeprefix("query=") for part in command if part.startswith("query="))
            return github.run(command)

        asked: list[str] = []
        with tempfile.TemporaryDirectory() as tmp, empty_database() as database:
            queries = Path(tmp)
            for name in ("search", "pulls", "history"):
                (queries / f"{name}.graphql").write_text(f"query {{ {name} }}")
            github, gh = _FakeGitHub(queries), _Answering(queries)
            github.refuse_involves, gh.answer = False, answer
            store = Store(gh, database, ttl_seconds=60)
            store.refresh()
            for path in queries.iterdir():  # As `git pull` does.
                path.write_text("query { new }")
            self.assertTrue(store.has_cache())
            self.assertFalse(store.refresh_in_background_if_stale())
            asked.clear()
            store.refresh()
            self.assertEqual(set(asked), {"query { search }", "query { pulls }", "query { history }"})
            self.assertEqual((store.last_error, len(store.snapshot().items)), (None, 1))
            self.assertFalse(Store(_FakeGitHub(queries), database, ttl_seconds=60).has_cache())

    def test_the_page_is_ready_before_the_statistics(self) -> None:
        with empty_database() as database:
            gh = _SlowStatistics(Path("unused"))
            store = Store(gh, database, ttl_seconds=60)
            store.refresh_page_first()
            self.assertTrue(store.has_cache())
            self.assertTrue(store.is_refreshing)
            snapshot = store.snapshot()
            self.assertEqual([i.pr.number for i in snapshot.items], [1])
            self.assertIsNone(snapshot.history)
            gh.release.set()
            store.refresh()  # Waits for the running fetch.
            self.assertFalse(store.is_refreshing)
            self.assertIsNotNone(store.snapshot().history)

    def test_statistics_fetched_with_an_older_query_are_not_shown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, empty_database() as database:
            queries = Path(tmp)
            (queries / "history.graphql").write_text("query")
            gh = _FakeGitHub(queries)
            store = Store(gh, database, ttl_seconds=60)
            gh.refuse_involves = False  # A failed fetch would wait a TTL before trying again on its own.
            store.refresh()
            self.assertIsNotNone(store.snapshot().history)
            (queries / "history.graphql").write_text("query { more }")
            gh = _FakeGitHub(queries)
            gh.refuse_involves = False
            store = Store(gh, database, ttl_seconds=60)
            self.assertTrue(store.has_cache())  # The page is still shown at once...
            self.assertIsNone(store.snapshot().history)  # ...but not the statistics,
            self.assertTrue(store.refresh_in_background_if_stale())  # which are fetched again.
            store.refresh()
            self.assertIsNotNone(store.snapshot().history)

    def test_works_without_data_a_download_never_got(self) -> None:
        with empty_database() as database:
            store = Store(_FakeGitHub(Path("unused")), database, ttl_seconds=60)
            store.refresh()
            self.assertTrue(store.has_cache())
            self.assertNotIn(Role.PARTICIPANT, store.snapshot().searched)
            self.assertEqual(len(store.snapshot().items), 1)


    def test_pull_requests_are_read_by_id_10_at_a_time(self) -> None:
        with empty_database() as database:
            gh = _ManyPullRequests(Path("unused"))
            store = Store(gh, database, ttl_seconds=60)
            store.refresh()
            self.assertIsNone(store.last_error)
            self.assertEqual(gh.batches, [10, 10, 10])
            self.assertEqual(len(store.snapshot().items), 30)

    def test_a_batch_that_github_gives_up_on_is_read_in_smaller_ones(self) -> None:
        """As it does of one with too many busy pull requests."""
        timed_out = json.dumps({"data": None, "errors": [{"message": "Something went wrong while executing your query on 2027-01-01."}]}).encode()
        for error in (FetchError("gh: HTTP 502"), FetchError("gh: Something went wrong", timed_out)):
            with self.subTest(str(error)), empty_database() as database:
                gh = _ManyPullRequests(Path("unused"))
                gh.failure = _giving(error, lambda numbers: len(numbers) > 5)
                store = Store(gh, database, ttl_seconds=60)
                store.refresh()
                self.assertIsNone(store.last_error)
                self.assertEqual(gh.batches, [10, 5, 5] * 3)
                self.assertEqual(len(store.snapshot().items), 30)

    def test_what_github_cuts_short_is_read_in_smaller_ones(self) -> None:
        """It answers then, but leaves parts of the pull requests out, and says so."""
        def cut_short(numbers: list[int]) -> FetchError | None:
            if len(numbers) <= 5:
                return None
            errors = [{"path": ["nodes", at, "comments"], "message": "Resource limits for this query exceeded."} for at in range(2, len(numbers))]
            return FetchError("gh: Resource limits for this query exceeded.", json.dumps({"data": {"nodes": [_numbered(n) for n in numbers]}, "errors": errors}).encode())

        with empty_database() as database:
            gh = _ManyPullRequests(Path("unused"))
            gh.failure = cut_short
            store = Store(gh, database, ttl_seconds=60)
            store.refresh()
            self.assertIsNone(store.last_error)
            self.assertEqual(gh.batches, [10, 5, 3] * 3)
            self.assertEqual(len(store.snapshot().items), 30)

    def test_pull_requests_that_github_always_gives_up_on_do_not_hold_back_the_others(self) -> None:
        for stuck, left in ((1, range(6, 31)), (12, (*range(1, 11), *range(16, 31)))):
            with self.subTest(stuck), empty_database() as database:
                gh = _ManyPullRequests(Path("unused"))
                gh.failure = _giving(FetchError("gh: HTTP 502"), lambda numbers: stuck in numbers)
                store = Store(gh, database, ttl_seconds=60)
                store.refresh()
                self.assertEqual(store.last_error, "Could not fetch all your pull requests: gh: HTTP 502.")
                self.assertEqual({item.pr.number for item in store.snapshot().items}, set(left))
                gh.failure = None
                store.refresh()
                self.assertEqual(len(store.snapshot().items), 30)
                gh.failure = _giving(FetchError("gh: HTTP 502"), lambda numbers: stuck in numbers)
                store.refresh()
                self.assertEqual(len(store.snapshot().items), 30)  # Those stay as last fetched.

    def test_nothing_more_is_asked_once_github_gives_up_on_the_first_ones_or_refuses(self) -> None:
        for error, batches in ((FetchError("gh: HTTP 502"), [10, 5, 5]), (FetchError("gh: Bad credentials (HTTP 401)"), [10])):
            with self.subTest(str(error)), empty_database() as database:
                gh = _ManyPullRequests(Path("unused"))
                gh.failure = _giving(error, lambda numbers: True)
                store = Store(gh, database, ttl_seconds=60)
                store.refresh()
                self.assertEqual(gh.batches, batches)
                self.assertIn(f"Could not fetch your pull requests: {error}", store.last_error or "")
                self.assertEqual(store.saved_pulls("acme/app"), [])

    def test_reads_what_is_opened_in_the_repositories_you_review(self) -> None:
        def opened(repo: str) -> dict[str, Any]:
            return {"url": f"https://github.com/{repo}/pull/7", "createdAt": "2026-12-01T10:00:00Z", "mergedAt": None, "author": user("bob"),
                    "timelineItems": {"pageInfo": {"hasNextPage": False}, "nodes": []}}

        asked = _pr_node() | {"id": "PR_9", "repository": repository("acme/web")}

        def answer(command: tuple[str, ...]) -> bytes:
            search = next((part for part in command if part.startswith("q=")), "")
            if "user/teams" in command:
                return b"[[]]"
            if "ids[]=PR_9" in command:
                return _answer({"nodes": [asked]})
            if "review-requested:@me" in search:
                return _answer(_search_data([{"id": "PR_9"}]))
            if "reviewed-by:@me" in search:
                return _answer(_search_data([opened("acme/app"), opened("acme/app")]))
            if "repo:" in search:
                searched.append(search.split("repo:")[1].split()[0])
                return _answer(_search_data([opened(searched[-1])]))
            return _answer(_search_data([]))

        searched: list[str] = []
        with empty_database() as database:
            gh = _Answering(Path("unused"))
            store = Store(gh, database, ttl_seconds=60)
            gh.answer = answer
            store.refresh()
            self.assertIsNone(store.last_error)
            history = store.snapshot().history
        self.assertEqual(searched, ["acme/app", "acme/web"])
        assert history is not None and history.opened is not None
        self.assertEqual([pr.repo for pr in history.opened], ["acme/app", "acme/web"])

    def test_an_answer_that_is_not_json_is_an_error_and_is_not_retried_at_once(self) -> None:
        with empty_database() as database:
            gh = _Answering(Path("unused"))
            store = Store(gh, database, ttl_seconds=60)
            gh.answer = lambda command: b"<html>502 Bad Gateway</html>"
            store.refresh()
            self.assertIn("Could not fetch your pull requests: GitHub's answer could not be read", store.last_error or "")
            self.assertFalse(store.has_cache())
            self.assertFalse(store.refresh_in_background_if_stale())

    def test_an_answer_that_cannot_be_read_does_not_replace_the_cache(self) -> None:
        with empty_database() as database:
            store = Store(_FakeGitHub(Path("unused")), database, ttl_seconds=60)
            store.refresh()
            gh = _Answering(Path("unused"))
            broken = Store(gh, database, ttl_seconds=60)
            gh.answer = lambda command: _answer({"nodes": [{"id": "PR_1"}]}) if "ids[]=PR_1" in command else _answer(_search_data([{"id": "PR_1"}]))
            broken.refresh()
            self.assertIn("could not be read (KeyError", broken.last_error or "")
            self.assertEqual([i.pr.number for i in broken.snapshot().items], [1])

    def test_a_crash_is_reported(self) -> None:
        with empty_database() as database:
            gh = _Answering(Path("unused"))
            store = Store(gh, database, ttl_seconds=60)
            with mock.patch.object(store, "_fetch", side_effect=OSError("disk full")), mock.patch("traceback.print_exc"):
                store.refresh()
            self.assertEqual(store.last_error, "The fetch stopped unexpectedly (OSError: disk full).")
            self.assertFalse(store.refresh_in_background_if_stale())

    def test_what_could_be_read_is_kept_when_some_could_not(self) -> None:
        """One pull request is refused, as when its organization requires single sign-on: gh fails, yet prints the rest."""
        def answer(command: tuple[str, ...]) -> bytes:
            if "user/teams" in command:
                return b"[[]]"
            if "ids[]=PR_1" in command:
                raise FetchError("gh: SAML", _answer({"nodes": [None, _pr_node() | {"id": "PR_2", "number": 2, "url": "https://x/2"}, None]}, ["SAML", "SAML"]))
            return _answer(_search_data([{"id": "PR_1"}, {"id": "PR_2"}, {"id": "PR_3"}] if any("is:open is:pr archived:false author:@me" in part for part in command) else []))

        with empty_database() as database:
            cached = _pr_node() | {"title": "As last fetched"}  # PR_1; PR_3 was never read.
            Store(_Listing([cached]), database, ttl_seconds=60).refresh()
            gh = _Answering(Path("unused"))
            store = Store(gh, database, ttl_seconds=60)
            gh.answer = answer
            store.refresh()
            self.assertTrue((store.last_error or "").startswith("Could not fetch all your pull requests: SAML. An organization requires single sign-on"), store.last_error)
            self.assertEqual({i.pr.number: i.pr.title for i in store.snapshot().items}, {1: "As last fetched", 2: "Add feature"})

    def test_an_error_without_data_fails_the_download(self) -> None:
        with empty_database() as database:
            gh = _Answering(Path("unused"))
            store = Store(gh, database, ttl_seconds=60)

            def refuse(command: tuple[str, ...]) -> bytes:
                raise FetchError("gh: rate limited", b'{"data": {"viewer": {"login": "me"}, "search": null}, "errors": [{"message": "rate limited"}]}')

            gh.answer = refuse
            store.refresh()
            self.assertIn("Could not fetch your pull requests: gh: rate limited.", store.last_error or "")
            self.assertFalse(store.has_cache())

    def test_every_page_of_a_search_is_read(self) -> None:
        def answer(command: tuple[str, ...]) -> bytes:
            if "user/teams" in command:
                return b"[[]]"
            ids = [part.removeprefix("ids[]=") for part in command if part.startswith("ids[]=")]
            if ids:
                return _answer({"nodes": [_pr_node() | {"id": i, "url": f"https://x/{i}"} for i in ids]})
            if not any("is:open" in part for part in command):
                return _answer(_search_data([]))
            return _answer(_search_data([{"id": "PR_2"}]) if "endCursor=next" in command else _search_data([{"id": "PR_1"}], next_page="next"))

        with empty_database() as database:
            gh = _Answering(Path("unused"))
            store = Store(gh, database, ttl_seconds=60)
            gh.answer = answer
            store.refresh()
            self.assertIsNone(store.last_error)
            self.assertEqual(len(store.snapshot().items), 2)

    def test_unknown_mergeability_is_read_again_without_making_the_data_look_newer(self) -> None:
        with empty_database() as database:
            gh = _Rereading(Path("unused"))
            store = Store(gh, database, ttl_seconds=60)
            gh.nodes = [_pr_node() | {"mergeable": "UNKNOWN"}, _pr_node() | {"mergeable": "CONFLICTING"}]
            store.refresh()
            self.assertEqual(gh.nodes, [])  # Read twice.
            self.assertEqual([i.lane for i in store.snapshot().items], [Lane.NEEDS_REBASE])

            with fetched_at(1_000_000):
                store.refresh()
            gh.nodes = [_pr_node() | {"title": "Renamed"}]
            store.reread(["PR_1"])
            snapshot = store.snapshot()
            self.assertEqual((snapshot.items[0].pr.title, snapshot.fetched_at), ("Renamed", datetime.fromtimestamp(1_000_000, UTC)))


def snapshot_of(*items: TriagedPR) -> Snapshot:
    return Snapshot(ME, items, None, datetime(2026, 12, 20, tzinfo=UTC), frozenset(Role), frozenset())


class SnoozeTests(unittest.TestCase):
    def test_a_snooze_ends_with_something_new_for_you(self) -> None:
        def item(**overrides: Any) -> TriagedPR:
            return triage(make_pr(**({"comments": {"nodes": [comment("alice")]}} | overrides)), Role.AUTHOR, ME)

        with empty_database() as database:
            snoozes = Snoozes(database)

            def lane(**overrides: Any) -> Lane:
                """As snoozed when it was as at first."""
                snoozes.snooze(item(), Snoozed.of(item()), None, [item()])
                return snoozes.apply(lambda: snapshot_of(item(**overrides))).items[0].lane

            self.assertEqual(lane(), Lane.SNOOZED)
            bot = comment("codecov", kind="Bot")
            self.assertEqual(lane(updatedAt="2026-12-09T10:00:00Z", comments={"nodes": [comment("alice"), bot]}), Lane.SNOOZED)
            self.assertEqual(lane(comments={"nodes": [comment("alice"), comment("bob")]}), Lane.AWAITING_REPLY)
            self.assertEqual(lane(headRefOid="c4"), Lane.AWAITING_REPLY)
            self.assertEqual(lane(mergeable="CONFLICTING"), Lane.NEEDS_REBASE)
            self.assertEqual(snoozes.apply(lambda: snapshot_of(item())).items[0].lane, Lane.AWAITING_REPLY)  # Once over it stays so.

    def test_closed_pull_requests_are_forgotten(self) -> None:
        one, two = (triage(make_pr(id=f"PR_{n}", mergeStateStatus="CLEAN", reviewDecision=None), Role.AUTHOR, ME) for n in (1, 2))
        with empty_database() as database:
            snoozes = Snoozes(database)
            snoozes.snooze(one, Snoozed.of(one), None, [one, two])
            snoozes.snooze(two, Snoozed.of(two), None, [two])
            self.assertEqual([item.lane for item in snoozes.apply(lambda: snapshot_of(one, two)).items], [Lane.READY_TO_MERGE, Lane.SNOOZED])


class RunTests(unittest.TestCase):
    NOW = datetime(2026, 12, 20, 12, tzinfo=UTC)

    def test_a_run_is_running_until_its_script_ends(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "with space.command"
            script.write_text("#!/bin/zsh\nread\n")
            script.chmod(0o755)
            record_run(script, "https://x/1", "Babysit PR", "claude", self.NOW, Path("/w"))
            process = subprocess.Popen([str(script)], stdin=subprocess.PIPE)
            try:
                (run,) = recent_runs(Path(tmp), self.NOW)
                self.assertTrue(run.is_running)
                self.assertEqual((run.url, run.action, run.agent, run.started_at), ("https://x/1", "Babysit PR", "claude", self.NOW))
                self.assertTrue(recent_runs(Path(tmp), self.NOW + timedelta(days=3)))  # Shown as long as it runs.
            finally:
                process.communicate(b"\n")
            self.assertFalse(recent_runs(Path(tmp), self.NOW)[0].is_running)
            self.assertEqual(recent_runs(Path(tmp), self.NOW + timedelta(days=3)), ())

    def test_old_runs_are_deleted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for name, days in (("old", 15), ("new", 13)):
                for extension in ("command", "md", "json"):
                    path = Path(tmp) / f"{name}.{extension}"
                    path.write_text("{}")
                    os.utime(path, ((self.NOW - timedelta(days=days)).timestamp(),) * 2)
            prune_runs(Path(tmp), self.NOW)
            self.assertEqual({path.stem for path in Path(tmp).iterdir()}, {"new"})
            prune_runs(Path(tmp) / "none", self.NOW)


class _Answering(Gh):
    """Answers every gh command with `answer`."""

    answer: Callable[[tuple[str, ...]], bytes]

    def run(self, command: tuple[str, ...], stdin: bytes | None = None, timeout: float = 120) -> bytes:
        return self.answer(command)


class _Listing(Gh):
    """Your open pull requests and those that ask for your review are these; nothing else is found."""

    def __init__(self, yours: Sequence[dict[str, Any]], asking_you: Sequence[dict[str, Any]] = ()) -> None:
        super().__init__(Path("unused"))
        self.yours, self.asking_you = yours, asking_you

    def run(self, command: tuple[str, ...], stdin: bytes | None = None, timeout: float = 120) -> bytes:
        if "user/teams" in command:
            return b"[[]]"
        nodes = {node["id"]: node for node in (*self.yours, *self.asking_you)}
        if ids := [part.removeprefix("ids[]=") for part in command if part.startswith("ids[]=")]:
            return _answer({"nodes": [nodes[id] for id in ids]})
        search = next((part for part in command if part.startswith("q=") and "is:open" in part), "")
        found = self.yours if " author:@me" in search else self.asking_you if "review-requested:@me" in search else ()
        return _answer(_search_data([{"id": node["id"]} for node in found]))


class _ManyPullRequests(Gh):
    """30 of your pull requests are open; nothing else is found. Records how many are read per request. `failure` says why
    those with these numbers can't be read together, if they can't."""

    failure: Callable[[list[int]], FetchError | None] | None = None

    def __init__(self, queries_dir: Path) -> None:
        super().__init__(queries_dir)
        self.batches: list[int] = []

    def run(self, command: tuple[str, ...], stdin: bytes | None = None, timeout: float = 120) -> bytes:
        if "user/teams" in command:
            return b"[[]]"
        ids = [int(part.removeprefix("ids[]=PR_")) for part in command if part.startswith("ids[]=")]
        if ids:
            self.batches.append(len(ids))
            if self.failure and (error := self.failure(ids)):
                raise error
            return _answer({"nodes": [_numbered(n) for n in ids]})
        mine = any(" author:@me" in part and "is:open" in part for part in command)  # Not -author:@me.
        return _answer(_search_data([{"id": f"PR_{n}"} for n in range(1, 31)] if mine else []))


class _FakeGitHub(Gh):
    """Answers like gh would, except that the involves: search is refused (unless refuse_involves is cleared).
    Your open pull requests are one, with the id PR_1."""

    refuse_involves = True

    def run(self, command: tuple[str, ...], stdin: bytes | None = None, timeout: float = 120) -> bytes:
        if self.refuse_involves and any("involves:" in part for part in command):
            raise FetchError("Resource protected by organization SAML enforcement")
        if "user/teams" in command:
            return b"[[]]"
        if "-f" in command and command[command.index("-f") + 1].startswith("ids[]="):  # Pull requests read by id.
            ids = [part.removeprefix("ids[]=") for part in command if part.startswith("ids[]=")]
            return _answer({"nodes": [_pr_node() if pr_id == "PR_1" else None for pr_id in ids]})
        nodes: list[dict[str, Any] | None] = [{"id": "PR_1"}, {}] if any("author:@me" in part and "is:open" in part for part in command) else []
        return _answer(_search_data(nodes))


class _Rereading(_FakeGitHub):
    """PR_1 reads as each of `nodes` in turn. Keeps what is posted instead of posting it."""

    def __init__(self, queries_dir: Path) -> None:
        super().__init__(queries_dir)
        self.nodes: list[dict[str, Any]] = []
        self.posted: list[tuple[str, dict[str, Any]]] = []

    def wait(self, seconds: float) -> None:
        pass

    def run(self, command: tuple[str, ...], stdin: bytes | None = None, timeout: float = 120) -> bytes:
        if "POST" in command:
            self.posted.append((command[command.index("--input") - 1], json.loads(stdin or b"")))
            return b"{}"
        if "ids[]=PR_1" in command and self.nodes:
            return _answer({"nodes": [self.nodes.pop(0)]})
        return super().run(command)


class _SlowStatistics(_FakeGitHub):
    """Like _FakeGitHub, but the statistics' downloads end only once `release` is set."""

    def __init__(self, queries_dir: Path) -> None:
        super().__init__(queries_dir)
        self.release = threading.Event()

    def run(self, command: tuple[str, ...], stdin: bytes | None = None, timeout: float = 120) -> bytes:
        if not any("is:open" in part or part.startswith("ids[]=") for part in command):
            self.release.wait(5)
        return super().run(command)


class _SlowStore(Store):
    """Fetches only once `release` is set, without touching GitHub."""

    def __init__(self, database: Database, queries_dir: Path, ttl_seconds: int, fail: bool = False) -> None:
        super().__init__(Gh(queries_dir), database, ttl_seconds)
        self.release, self.done = threading.Event(), threading.Event()
        self.fetches = 0
        self.fail = fail

    def _fetch(self, fetch: _Fetch) -> _Failures:
        self.fetches += 1
        self.release.wait(5)
        self.done.set()
        return _Failures(others="Could not fetch your review requests: rate limited." if self.fail else None)


def _search_data(nodes: list[dict[str, Any] | None], next_page: str | None = None) -> dict[str, Any]:
    return {"viewer": {"login": ME}, "search": {"pageInfo": {"hasNextPage": next_page is not None, "endCursor": next_page}, "nodes": nodes}}


def _answer(data: dict[str, Any], errors: list[str] | None = None) -> bytes:
    return json.dumps({"data": data} | ({"errors": [{"message": e} for e in errors]} if errors else {})).encode()


def _giving(error: FetchError, fails: Callable[[list[int]], bool]) -> Callable[[list[int]], FetchError | None]:
    """For _ManyPullRequests.failure: that error, for the numbers that `fails` picks."""
    return lambda numbers: error if fails(numbers) else None


def _numbered(number: int) -> dict[str, Any]:
    return _pr_node() | {"id": f"PR_{number}", "number": number, "url": f"https://github.com/acme/app/pull/{number}"}


def _pr_node() -> dict[str, Any]:
    return {
        "id": "PR_1",
        "number": 1,
        "title": "Add feature",
        "url": "https://github.com/acme/app/pull/1",
        "state": "OPEN",
        "isDraft": False,
        "createdAt": "2026-12-01T10:00:00Z",
        "updatedAt": "2026-12-02T10:00:00Z",
        "additions": 1,
        "deletions": 1,
        "headRefName": "feature",
        "headRefOid": "c1",
        "isCrossRepository": False,
        "baseRefName": "main",
        "baseRef": None,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "BLOCKED",
        "mergeQueueEntry": None,
        "isMergeQueueEnabled": False,
        "autoMergeRequest": None,
        "reviewDecision": None,
        "repository": repository("acme/app"),
        "locked": False,
        "author": user(ME),
        "labels": {"nodes": []},
        "reviewRequests": {"nodes": []},
        "reviews": {"nodes": []},
        "yourReviews": {"nodes": []},
        "latestOpinionatedReviews": {"nodes": []},
        "reviewThreads": {"totalCount": 0, "nodes": []},
        "comments": {"nodes": []},
        "allCommits": {"totalCount": 1, "nodes": [commit("c1")]},
        "commits": {"nodes": []},
        "timelineItems": {"nodes": []},
    }


if __name__ == "__main__":
    unittest.main()
