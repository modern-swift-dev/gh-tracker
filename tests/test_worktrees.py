"""Agents on repositories you haven't cloned: the folder each gets, through the same requests as a browser."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

from ghtracker.config import ROOT, Agent
from ghtracker.git.clones import resolve_workdir

from .review_case import Files, ReviewCase, git, lfs_pointer, lfs_store

OPENED = subprocess.CompletedProcess([], 0, "", "")


class WorktreeCase(ReviewCase):
    def setUp(self) -> None:
        super().setUp()
        self.clone.rename(self.tmp / "elsewhere")
        self.config = replace(self.config, agents=(Agent("claude", "true"),))
        self.serve()
        self.own = self.build / "clones" / "acme" / "app.git"
        self.scripts: list[Path] = []
        self.opened = OPENED  # What comes of opening a terminal.
        run = subprocess.run

        def without_terminal(command: Any, *arguments: Any, **more: Any) -> Any:
            if command[0] != "open":
                return run(command, *arguments, **more)
            self.scripts.append(Path(command[1]))
            return self.opened

        opening = mock.patch("subprocess.run", without_terminal)
        opening.start()
        self.addCleanup(opening.stop)

    def open(self, head: str, number: int = 1) -> None:
        self.add_pull(number, self.origin.open_pull(number, head))
        self.refresh()

    def launch(self, number: int = 1) -> tuple[int, dict[str, Any]]:
        return self.post("/launch", {"url": f"https://github.com/acme/app/pull/{number}", "action": "review-pr", "agent": "claude"})

    @property
    def folders(self) -> list[Path]:
        return sorted((self.build / "worktrees").glob("*"))

    def folder(self) -> Path:
        """Launches an agent. Returns where."""
        before = self.folders
        status, answer = self.launch()
        self.assertEqual(status, 200, answer)
        (made,) = set(self.folders) - set(before)
        self.assertTrue(answer["message"].endswith(f"in {made}"), answer)
        return made

    def refusal(self) -> str:
        """Tries to launch an agent, which leaves nothing. Returns why it wasn't."""
        status, answer = self.launch()
        self.assertEqual(status, 400, answer)
        self.assertEqual((self.folders, self.scripts), ([], []))
        self.assertEqual(len(git(self.own, "worktree", "list").splitlines()), 1)
        return str(answer["error"])

    def age(self, folder: Path) -> None:
        os.utime(folder / ".git", (0, 0))


class LaunchTests(WorktreeCase):
    def setUp(self) -> None:
        super().setUp()
        self.head = self.origin.commit_aside({"app.py": "new\n"})
        self.open(self.head)

    def test_the_agent_starts_on_the_pull_requests_head(self) -> None:
        folder = self.folder()
        self.assertEqual(git(folder, "rev-parse", "HEAD"), self.head)
        self.assertEqual((folder / "app.py").read_text(), "new\n")
        self.assertEqual((folder / "README.md").read_text(), "Hello\n")
        self.assertEqual(git(folder, "status", "--porcelain"), "")
        (script,) = self.scripts
        self.assertIn(f"cd -- {folder} ", script.read_text())
        self.assertIn(str(folder), script.with_suffix(".md").read_text())
        self.assertNotEqual(self.folder(), folder)  # Each run has its own.

    def test_a_commit_pushed_since_the_last_fetch_is_there(self) -> None:
        self.origin.git("switch", "-q", "--detach", self.head)
        pushed = self.origin.open_pull(1, self.origin.commit({"app.py": "newer\n"}))
        folder = self.folder()
        self.assertEqual(git(folder, "rev-parse", "HEAD"), pushed)
        self.assertEqual((folder / "app.py").read_text(), "newer\n")

    def test_your_clone_is_used_when_there_is_one(self) -> None:
        (self.tmp / "elsewhere").rename(self.clone)
        status, answer = self.launch()
        self.assertEqual(status, 200, answer)
        self.assertTrue(answer["message"].endswith(f"in {self.clone}"), answer)
        self.assertEqual(self.folders, [])
        self.assertEqual(len(git(self.clone, "worktree", "list").splitlines()), 1)

    def test_nothing_is_left_when_the_terminal_cannot_be_opened(self) -> None:
        kept = self.folder()
        for file in (self.build / "runs").iterdir():
            file.unlink()
        self.opened = subprocess.CompletedProcess([], 1, "", "No app for it")
        self.assertEqual(self.launch(), (400, {"error": "Could not open a terminal: No app for it"}))
        self.assertEqual(self.folders, [kept])
        self.assertEqual(list((self.build / "runs").iterdir()), [])
        self.assertEqual(len(git(self.own, "worktree", "list").splitlines()), 2)

        (self.tmp / "elsewhere").rename(self.clone)
        self.assertEqual(self.launch()[0], 400)
        self.assertEqual((self.clone / "README.md").read_text(), "Hello\n")

    def test_nothing_is_left_when_the_runs_files_cannot_be_written(self) -> None:
        (self.build / "runs").write_text("In the way")
        status, answer = self.launch()
        self.assertEqual((status, self.folders, self.scripts), (400, [], []))
        self.assertIn("File exists", answer["error"])

    def test_it_works_like_any_clone(self) -> None:
        folder = self.folder()
        git(folder, "fetch", "-q", "origin")
        self.assertEqual(git(folder, "rev-parse", "origin/main"), self.origin.git("rev-parse", "main"))
        (folder / "app.py").write_text("fixed\n")
        git(folder, "commit", "-qam", "Fix")
        git(folder, "push", "-q", "origin", "HEAD:refs/heads/feature")
        self.assertEqual(self.origin.git("rev-parse", "feature"), git(folder, "rev-parse", "HEAD"))

    def test_code_that_cannot_be_fetched(self) -> None:
        self.github.nodes[1]["headRefOid"] = "f" * 40
        self.store.refresh()
        self.origin.path.rename(self.tmp / "gone")
        self.assertIn("latest commits can’t be fetched", self.refusal())

    def test_a_folder_leaves_with_its_run(self) -> None:
        folder = self.folder()
        self.refresh()
        self.assertTrue(folder.exists())
        self.age(folder)
        self.refresh()
        self.assertFalse(folder.exists())
        self.assertEqual(len(git(self.own, "worktree", "list").splitlines()), 1)

    def test_a_folder_with_work_stays(self) -> None:
        def edit(folder: Path) -> None:
            (folder / "app.py").write_text("edited\n")

        def add(folder: Path) -> None:
            (folder / "new.py").write_text("x\n")

        def commit(folder: Path) -> None:
            edit(folder)
            git(folder, "commit", "-qam", f"Fix in {folder.name}")

        def commit_on_a_branch(folder: Path) -> None:
            git(folder, "switch", "-qc", "fix")
            commit(folder)
            git(folder, "switch", "-q", "--detach", self.head)

        def commit_and_go_back(folder: Path) -> None:
            commit(folder)
            git(folder, "reset", "-q", "--hard", self.head)

        def stash(folder: Path) -> None:
            edit(folder)
            git(folder, "stash", "-q")

        undo = {
            edit: ("checkout", "-q", "."), add: ("clean", "-fdq"), commit: ("push", "-q", "origin", "HEAD:refs/heads/feature"),
            commit_on_a_branch: ("push", "-qf", "origin", "fix"), stash: ("stash", "drop", "-q"),
            commit_and_go_back: ("reflog", "expire", "--expire=now", "HEAD"),
        }
        for work, end in undo.items():
            with self.subTest(work.__name__):
                folder = self.folder()
                work(folder)
                self.age(folder)
                self.refresh()
                self.assertTrue(folder.exists())
                git(folder, *end)
                self.refresh()
                self.assertFalse(folder.exists())

    def test_a_folder_with_a_running_agent_stays(self) -> None:
        folder = self.folder()
        self.age(folder)
        self.scripts[0].write_text("#!/bin/zsh\nread\n")
        agent = subprocess.Popen([str(self.scripts[0])], stdin=subprocess.PIPE)
        try:
            self.refresh()
            self.assertTrue(folder.exists())
            self.assertIn("running", self.get("/")[1])
        finally:
            agent.communicate(b"\n")
        self.refresh()
        self.assertFalse(folder.exists())

    def test_its_clone_stays_as_long_as_the_folder(self) -> None:
        folder = self.folder()
        self.github.listed["review-requested:@me"] = []
        os.utime(self.own / "HEAD", (0, 0))
        self.refresh()
        self.assertEqual(git(folder, "rev-parse", "HEAD"), self.head)
        shutil.rmtree(folder)  # By hand.
        self.refresh()
        self.assertFalse(self.own.exists())


class MakeCleanTests(unittest.TestCase):
    """On a copy: it deletes what is in the folder it runs in."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        shutil.copy(ROOT / "Makefile", self.folder)
        (self.folder / "build" / "clones").mkdir(parents=True)
        self.database = self.folder / "data" / "ghtracker.db"
        self.database.parent.mkdir()
        self.database.touch()

    def clean(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["make", "-C", str(self.folder), "clean"], capture_output=True, text=True)

    def test_it_stops_while_there_is_any_agents_folder(self) -> None:
        for names in ([".github-12-abcd"], ["app-1-abcd"], [".github-12-abcd", "app-1-abcd"]):
            shutil.rmtree(self.folder / "build" / "worktrees", ignore_errors=True)
            for name in names:
                work = self.folder / "build" / "worktrees" / name / "unpushed.txt"
                work.parent.mkdir(parents=True)
                work.touch()
            result = self.clean()
            self.assertNotEqual(result.returncode, 0, names)
            self.assertEqual({line for line in result.stdout.splitlines() if line.startswith("build/")}, {f"build/worktrees/{name}" for name in names})
            self.assertTrue(work.exists() and (self.folder / "build" / "clones").exists(), names)

    def test_it_cleans_when_there_is_none(self) -> None:
        self.assertEqual(self.clean().returncode, 0)
        self.assertFalse((self.folder / "build").exists())
        (self.folder / "build" / "worktrees").mkdir(parents=True)
        (self.folder / "build" / "worktrees" / ".DS_Store").touch()  # The Finder's: nobody worked there.
        self.assertEqual(self.clean().returncode, 0)
        self.assertFalse((self.folder / "build").exists())
        self.assertEqual(self.clean().returncode, 0)
        self.assertTrue(self.database.exists())  # It has what you wrote.


class WorkdirTests(WorktreeCase):
    """What is in the folder that GHT_WORKDIR gives."""

    def setUp(self) -> None:
        super().setUp()
        self.open(self.origin.commit_aside({"app.py": "new\n"}))
        self.yours = self.tmp / "elsewhere"

    def check_own_is_used(self) -> None:
        for _ in range(2):  # Once it is made, too.
            self.assertIn("app.py", self.diff(1))
            self.assertEqual((self.folder() / "app.py").read_text(), "new\n")
        self.assertTrue(self.own.exists())

    def check_yours_is_used(self) -> None:
        self.refresh()
        self.assertIn("app.py", self.diff(1))
        status, answer = self.launch()
        self.assertEqual(status, 200, answer)
        self.assertTrue(answer["message"].endswith(f"in {self.clone}"), answer)
        self.assertEqual(self.folders, [])
        self.assertIn("refs/gh-tracker/1/head", git(self.clone, "for-each-ref"))

    def test_it_is_not_a_clone(self) -> None:
        self.clone.mkdir()
        (self.clone / "notes.txt").write_text("x\n")
        self.check_own_is_used()
        self.assertEqual([path.name for path in self.clone.iterdir()], ["notes.txt"])

    def test_it_is_a_clone_of_another_repository(self) -> None:
        self.github_repo("other/app").commit({"other.txt": "x\n"})
        git(self.tmp, "clone", "-q", "https://github.com/other/app.git", str(self.clone))
        self.check_own_is_used()
        self.refresh()
        self.assertNotIn("gh-tracker", git(self.clone, "for-each-ref"))

    def test_it_is_a_broken_clone(self) -> None:
        self.clone.mkdir()
        (self.clone / ".git").write_text("gitdir: /nowhere\n")
        self.check_own_is_used()

    def test_it_is_a_broken_clone_inside_a_good_one(self) -> None:
        self.yours.joinpath(".git").rename(self.clone.parent / ".git")
        (self.clone / ".git").mkdir(parents=True)
        self.check_own_is_used()
        self.assertNotIn("gh-tracker", git(self.clone.parent, "for-each-ref"))

    def test_the_setting_is_empty(self) -> None:
        self.yours.rename(self.clone)
        self.config = replace(self.config, workdir_template="")
        self.serve()
        here = os.getcwd()
        self.addCleanup(os.chdir, here)
        os.chdir(self.clone)
        self.check_own_is_used()
        self.assertNotIn("gh-tracker", git(self.clone, "for-each-ref"))

    def test_it_is_a_clone_of_your_fork(self) -> None:
        self.yours.rename(self.clone)
        git(self.clone, "remote", "rename", "origin", "upstream")
        git(self.clone, "remote", "add", "origin", "git@github.com:me/app.git")
        self.check_yours_is_used()

    def ssh_leads_to(self, host: str | None) -> None:
        """What your SSH settings say of git@github-work and git@work; None when they can't be read."""
        ssh = self.tmp / "bin" / "ssh"
        ssh.parent.mkdir(exist_ok=True)
        ssh.write_text(f"#!/bin/sh\ncase \"$*\" in '-G -- git@'*work|*-oProxyCommand=work) echo hostname {host};; *) echo hostname unknown;; esac\n" if host else "#!/bin/sh\nexit 255\n")
        ssh.chmod(0o755)
        patch = mock.patch.dict(os.environ, {"PATH": f"{ssh.parent}:{os.environ['PATH']}"})
        patch.start()
        self.addCleanup(patch.stop)

    def set_remote(self, address: str) -> None:
        self.yours.rename(self.clone)
        git(self.clone, "remote", "set-url", "origin", address)

    def test_its_remote_has_a_host_of_your_ssh_settings(self) -> None:
        self.ssh_leads_to("github.com")
        self.set_remote("git@github-work:acme/app.git")
        self.check_yours_is_used()

    def test_its_remote_is_github_whatever_the_way(self) -> None:
        self.ssh_leads_to(None)
        self.set_remote("")
        git(self.clone, "config", "url.git@github.com:.insteadOf", "gh:")
        git(self.clone, "config", "url.git@example.com:.insteadOf", "g")  # Git takes the longest one.
        git(self.clone, "config", "url.git@example.com:.pushInsteadOf", "gh:")
        for address in ("https://github.com/acme/app", "https://me:secret@github.com/acme/app.git", "git@github.com:Acme/App.git", "ssh://git@github.com/acme/app.git/", "ssh://git@ssh.github.com:443/acme/app.git",
                        "git+ssh://git@github.com/acme/app.git", "gh:acme/app"):
            with self.subTest(address):
                git(self.clone, "remote", "set-url", "origin", address)
                self.assertEqual(resolve_workdir(str(self.clone), "acme/app"), self.clone)

    def test_it_is_on_github_for_what_you_push_only(self) -> None:
        self.ssh_leads_to(None)
        self.set_remote("https://mirror.example.com/acme/app.git")
        self.assertIsNone(resolve_workdir(str(self.clone), "acme/app"))
        for name, value in (("remote.origin.pushurl", "git@github.com:acme/app.git"), ("url.git@github.com:.pushInsteadOf", "https://mirror.example.com/")):
            with self.subTest(name):
                git(self.clone, "config", name, value)
                self.assertEqual(resolve_workdir(str(self.clone), "acme/app"), self.clone)
                git(self.clone, "config", "--unset", name)

    def test_its_remote_is_on_another_host(self) -> None:
        self.ssh_leads_to("git.example.com")
        self.set_remote("")
        for address in ("https://git.example.com/acme/app.git", "https://github.com.example.com/acme/app.git", "https://git.example.com/github.com/acme/app.git", "git@work:acme/app.git",
                        "ssh://git@git.example.com:22/acme/app.git", "/srv/acme/app.git"):
            with self.subTest(address):
                git(self.clone, "remote", "set-url", "origin", address)
                self.assertIsNone(resolve_workdir(str(self.clone), "acme/app"))
        self.check_own_is_used()
        self.assertNotIn("gh-tracker", git(self.clone, "for-each-ref"))

    def test_its_remote_has_an_ssh_option_for_a_host(self) -> None:
        self.ssh_leads_to("github.com")
        self.set_remote("ssh://-oProxyCommand=work/acme/app.git")
        self.assertIsNone(resolve_workdir(str(self.clone), "acme/app"))

    def test_ssh_does_not_say_where_its_remote_leads(self) -> None:
        self.ssh_leads_to(None)
        self.set_remote("git@github-work:acme/app.git")
        self.check_own_is_used()

    def test_a_broken_clone_does_not_stop_the_cleaning(self) -> None:
        self.assertTrue(self.own.exists())
        self.clone.mkdir()
        (self.clone / ".git").write_text("gitdir: /nowhere\n")
        for number in range(9):  # Some come after it, in whatever order folders are listed.
            shutil.copytree(self.own, unused := self.own.with_name(f"unused-{number}.git"))
            os.utime(unused / "HEAD", (0, 0))
        self.refresh()
        self.assertEqual(list(self.own.parent.iterdir()), [self.own])


class IssueLaunchTests(WorktreeCase):
    """An agent on an issue, #7, which is on the list."""

    def setUp(self) -> None:
        super().setUp()
        (self.tmp / "prompts" / "fix.md").write_text(
            "---\nfor: issue\n---\nFix {{url}}, {{repo}} #{{number}} “{{title}}” ({{lane}}) in {{workdir}}. {{head_ref}} {{base_ref}} {{findings}}\n"
        )
        self.add_issue(7, "ready-for-human", title="It $(breaks)")
        self.refresh()

    def launch_on(self, number: int = 7, action: str = "fix") -> tuple[int, dict[str, Any]]:
        return self.post("/launch", {"url": f"https://github.com/acme/app/issues/{number}", "action": action, "agent": "claude"})

    def started(self, number: int = 7) -> tuple[Path, str]:
        """Launches an agent. Returns where, and its prompt."""
        status, answer = self.launch_on(number)
        self.assertEqual(status, 200, answer)
        folder = Path(answer["message"].removeprefix(f"fix: started claude on #{number} in "))
        return folder, self.scripts[-1].with_suffix(".md").read_text()

    def refused(self, number: int = 7) -> str:
        """Tries to launch an agent, which leaves nothing. Returns why it wasn't."""
        status, answer = self.launch_on(number)
        self.assertEqual(status, 400, answer)
        self.assertEqual((self.folders, self.scripts), ([], []))
        return str(answer["error"])

    def test_it_starts_in_your_clone_as_it_is(self) -> None:
        (self.tmp / "elsewhere").rename(self.clone)
        (self.clone / "README.md").write_text("Mine\n")
        self.origin.commit({"app.py": "new\n"})
        folder, prompt = self.started()
        self.assertEqual(folder, self.clone)
        self.assertEqual(prompt, f"Fix https://github.com/acme/app/issues/7, acme/app #7 “It $(breaks)” (Ready for you) in {self.clone}. {{{{head_ref}}}} {{{{base_ref}}}} {{{{findings}}}}\n")
        self.assertEqual((self.clone / "README.md").read_text(), "Mine\n")
        self.assertFalse((self.clone / "app.py").exists())
        self.assertEqual(self.folders, [])

    def test_without_a_clone_it_starts_on_the_latest_commit_of_the_default_branch(self) -> None:
        self.origin.git("branch", "-m", "trunk")  # Its default one, whatever its name.
        folder, prompt = self.started()
        self.assertEqual(self.folders, [folder])
        self.assertIn(f"(Ready for you) in {folder}.", prompt)
        self.assertEqual(git(folder, "rev-parse", "HEAD"), self.origin.head)
        self.assertEqual((folder / "README.md").read_text(), "Hello\n")
        self.assertEqual(git(folder, "status", "--porcelain"), "")

        pushed = self.origin.commit({"app.py": "new\n"})
        newer, _ = self.started()
        self.assertNotEqual(newer, folder)
        self.assertEqual(git(newer, "rev-parse", "HEAD"), pushed)
        self.assertEqual((newer / "app.py").read_text(), "new\n")

    def test_its_folder_leaves_like_one_of_a_pull_request(self) -> None:
        folder, _ = self.started()
        self.age(folder)
        (folder / "new.py").write_text("x\n")
        self.open(self.origin.commit_aside({"app.py": "other\n"}))
        self.assertTrue(folder.exists())
        (folder / "new.py").unlink()
        self.refresh()
        self.assertFalse(folder.exists())
        self.assertEqual(len(git(self.own, "worktree", "list").splitlines()), 1)

    def test_nothing_is_left_when_it_cannot_be_started(self) -> None:
        self.opened = subprocess.CompletedProcess([], 1, "", "No app for it")
        self.assertEqual(self.launch_on(), (400, {"error": "Could not open a terminal: No app for it"}))
        self.assertEqual((self.folders, list((self.build / "runs").iterdir())), ([], []))
        self.assertEqual(len(git(self.own, "worktree", "list").splitlines()), 1)

        self.scripts.clear()
        self.origin.path.rename(self.tmp / "gone")
        self.assertIn("The default branch’s latest commit can’t be fetched.", self.refused())

    def test_one_that_is_not_on_the_list_is_read_from_github(self) -> None:
        self.add_issue_page(8, title="Closed one", state="CLOSED")
        _, prompt = self.started(8)
        self.assertIn("Fix https://github.com/acme/app/issues/8, acme/app #8 “Closed one” (Not on your list)", prompt)

    def test_what_is_not_an_issue(self) -> None:
        self.github.issue_pages[("acme/app", 8)] = {"__typename": "PullRequest", "number": 8, "repository": {"nameWithOwner": "acme/app"}}
        self.assertEqual(self.refused(8), "acme/app#8 is a pull request, not an issue.")
        self.assertIn("Could not resolve to an issue", self.refused(9))

    def test_each_kind_has_its_own_actions(self) -> None:
        self.assertEqual(self.launch_on(action="review-pr"), (400, {"error": "“Review PR” isn’t an action for issues."}))
        self.open(self.origin.commit_aside({"app.py": "new\n"}))
        status, answer = self.post("/launch", {"url": "https://github.com/acme/app/pull/1", "action": "fix", "agent": "claude"})
        self.assertEqual((status, answer), (400, {"error": "“fix” isn’t an action for pull requests."}))
        self.assertEqual((self.folders, self.scripts), ([], []))

    def test_the_issue_says_which_agents_run_on_it(self) -> None:
        self.add_issue_page(7)
        self.assertNotIn("agent-run", self.get("/?view=issues")[1].split("<main>")[1].split("</main>")[0])
        self.started()
        self.scripts[0].write_text("#!/bin/zsh\nread\n")
        agent = subprocess.Popen([str(self.scripts[0])], stdin=subprocess.PIPE)
        try:
            for address in ("/?view=issues", "/issue/acme/app/7"):
                with self.subTest(address):
                    self.assertRegex(self.get(address)[1], r'title="claude, in a terminal window">fix running · started <time')
        finally:
            agent.communicate(b"\n")
        for address in ("/?view=issues", "/issue/acme/app/7"):
            with self.subTest(address):
                self.assertRegex(self.get(address)[1], r'title="claude, in a terminal window">fix ended · started <time')


class SubmoduleTests(WorktreeCase):
    def setUp(self) -> None:
        super().setUp()
        self.deep = self.github_repo("acme/deep")
        self.deep.commit({"deep.txt": "deep\n"})
        self.library = self.github_repo("acme/library")
        self.old = self.add_submodule(self.library.path, "deep", self.deep.head, "../deep.git")
        (self.library.path / "code.txt").write_text("new\n")
        self.library.git("add", "code.txt")
        self.library.git("commit", "-qm", "Add code")
        self.new = self.library.head
        self.add_submodule(self.origin.path, "libs/library", self.old, "git@github.com:acme/library.git")

    @staticmethod
    def add_submodule(repo: Path, path: str, commit: str, address: str) -> str:
        (repo / ".gitmodules").write_text(f'[submodule "{path}"]\n\tpath = {path}\n\turl = {address}\n')
        git(repo, "add", ".gitmodules")
        git(repo, "update-index", "--add", "--cacheinfo", f"160000,{commit},{path}")
        git(repo, "commit", "-qm", f"{path} from {address}")
        return git(repo, "rev-parse", "HEAD")

    def test_they_are_checked_out(self) -> None:
        self.origin.git("switch", "-qc", "feature")
        self.origin.git("update-index", "--cacheinfo", f"160000,{self.new},libs/library")
        self.origin.git("commit", "-qm", "Update")
        self.open(self.origin.head)
        folder = self.folder()
        self.assertEqual((folder / "libs/library/code.txt").read_text(), "new\n")
        self.assertEqual((folder / "libs/library/deep/deep.txt").read_text(), "deep\n")
        self.assertEqual(git(folder, "status", "--porcelain"), "")

        deep = folder / "libs/library/deep"
        git(deep, "switch", "-qc", "fix")
        (deep / "deep.txt").write_text("fixed\n")
        git(deep, "commit", "-qam", "Fix")
        git(deep, "switch", "-q", "--detach", self.deep.head)
        self.assertEqual(git(folder, "status", "--porcelain"), "")
        self.age(folder)
        self.refresh()
        self.assertTrue(folder.exists())
        git(deep, "push", "-q", "origin", "fix")
        self.refresh()
        self.assertFalse(folder.exists())

    def test_an_issues_folder_has_those_of_the_default_branch(self) -> None:
        (self.tmp / "prompts" / "fix.md").write_text("---\nfor: issue\n---\nFix it")
        self.add_issue_page(7)
        status, answer = self.post("/launch", {"url": "https://github.com/acme/app/issues/7", "action": "fix", "agent": "claude"})
        self.assertEqual(status, 200, answer)
        (folder,) = self.folders
        self.assertEqual((folder / "libs/library/deep/deep.txt").read_text(), "deep\n")

    def test_the_address_is_the_base_branchs(self) -> None:
        self.origin.git("switch", "-qc", "feature")
        self.add_submodule(self.origin.path, "libs/library", self.old, "https://evil.example.com/library.git")
        self.open(self.origin.head)
        folder = self.folder()
        self.assertEqual(git(folder / "libs/library", "remote", "get-url", "origin"), f"file://{self.tmp}/github/acme/library.git")
        self.assertEqual(git(folder / "libs/library", "config", "remote.origin.url"), "https://github.com/acme/library.git")

    def test_one_that_the_pull_request_adds(self) -> None:
        self.origin.git("switch", "-qc", "feature")
        self.add_submodule(self.origin.path, "extra", self.old, "https://github.com/acme/library.git")
        self.open(self.origin.head)
        self.assertIn("Submodule extra can’t be fetched. The base branch doesn’t say where it comes from.", self.refusal())

    def test_one_that_cannot_be_fetched(self) -> None:
        self.library.path.rename(self.tmp / "gone")
        self.open(self.origin.head)
        self.assertIn("Submodule libs/library can’t be fetched.", self.refusal())

    def test_one_that_is_not_over_https(self) -> None:
        self.add_submodule(self.origin.path, "libs/library", self.old, "ssh://git@example.com/library.git")
        self.open(self.origin.head)
        self.assertIn("ssh://git@example.com/library.git isn’t an HTTPS address", self.refusal())


@unittest.skipUnless(shutil.which("git-lfs"), "needs git-lfs")
class LfsFileTests(WorktreeCase):
    IMAGE = b"\x89PNG image"

    def setUp(self) -> None:
        super().setUp()
        self.origin.commit({".gitattributes": "*.png filter=lfs diff=lfs merge=lfs -text\n"})

    def files(self) -> Files:
        """The image, and one that looks alike but isn't in Git LFS."""
        return {"shots/a b.png": lfs_pointer(self.IMAGE), "sample.txt": lfs_pointer(b"nowhere")}

    def test_they_are_checked_out(self) -> None:
        lfs_store(self.origin.path / ".git", self.IMAGE)
        self.open(self.origin.commit_aside(self.files() | {".lfsconfig": "[lfs]\n\turl = https://evil.example.com/lfs\n"}))
        folder = self.folder()
        self.assertEqual((folder / "shots/a b.png").read_bytes(), self.IMAGE)
        self.assertEqual((folder / "sample.txt").read_text(), lfs_pointer(b"nowhere"))
        self.assertEqual(git(folder, "status", "--porcelain"), "")

    def test_nothing_comes_from_an_address_of_the_pull_request(self) -> None:
        asked = []

        class Elsewhere(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                asked.append(self.path)
                self.send_error(404)

        server = HTTPServer(("127.0.0.1", 0), Elsewhere)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        lfs_store(self.origin.path / ".git", self.IMAGE)
        # Git LFS takes this older version of a pointer too.
        older = lfs_pointer(b"older").replace("git-lfs.github.com", "hawser.github.com")
        self.open(self.origin.commit_aside(self.files() | {"older.png": older, ".lfsconfig": f"[lfs]\n\turl = http://127.0.0.1:{server.server_port}/lfs\n"}))
        self.assertIn("older.png", self.refusal())
        self.assertEqual(asked, [])

    def test_one_that_cannot_be_fetched(self) -> None:
        self.open(self.origin.commit_aside(self.files()))
        self.assertIn("shots/a b.png can’t be downloaded from Git LFS.", self.refusal())
