"""Failing checks: reading why they fail, and re-running them. Over HTTP, on the server review_case.py runs."""

from __future__ import annotations

import json
import time
from typing import Any

from ghtracker.github.command import FetchError

from .review_case import ME, ReviewCase, not_answered, user
from .test_triage import actions_check, check_run, rollup

RERUN = "/review/acme/app/1/rerun"


class RerunTests(ReviewCase):
    def failing(self, *checks: dict[str, Any], **node: Any) -> None:
        """Your pull request, with those checks."""
        self.add_pull(1, self.origin.open_pull(1, self.origin.commit_aside({"a.txt": "a\n"})), "author:@me", author=user(ME), commits=rollup("FAILURE", *checks), **node)
        self.refresh()

    def reran(self) -> list[str]:
        return [sent["path"] for sent in self.github.sent]

    def test_one_click_re_runs_every_workflow_that_failed(self) -> None:
        self.failing(actions_check("test", 7), actions_check("lint", 7), actions_check("lint", 8, workflow="Style"), actions_check("docs", 9, "SUCCESS"), check_run("ci/other", "FAILURE"))
        self.assertIn('id="lane-checks"', self.get("/?view=mine")[1])
        for page in (self.get("/?view=mine")[1], self.get("/review/acme/app/1/details")[1]):
            self.assertIn("Re-run failed checks", page)

        self.assertEqual(self.post(RERUN, {}), (200, {"problem": None}))
        self.assertEqual(self.reran(), ["repos/acme/app/actions/runs/7/rerun-failed-jobs", "repos/acme/app/actions/runs/8/rerun-failed-jobs"])

    def test_it_is_read_again_until_its_checks_show_as_running(self) -> None:
        self.failing(actions_check("test", 7), actions_check("lint", 7, "SUCCESS"))
        self.github.reads_before_rerun_shows = 2
        self.assertEqual(self.post(RERUN, {})[0], 200)
        page = self.get("/?view=mine")[1]
        self.assertNotIn('id="lane-checks"', page)
        self.assertIn('id="lane-waiting"', page)
        self.assertNotIn("Re-run failed checks", page)
        self.assertIn("1 running, 1 passed", self.get("/review/acme/app/1/details")[1])

    def test_it_is_not_sent_twice(self) -> None:
        self.failing(actions_check("test", 7))
        self.github.reads_before_rerun_shows, self.github.shows_old_failures = 100, True
        self.post(RERUN, {})
        status, answer = self.post(RERUN, {})
        self.assertEqual((status, answer["error"]), (409, "They were re-run already. GitHub is about to show them as running."))
        self.assertEqual(len(self.reran()), 1)

    def test_other_services_checks_have_no_button(self) -> None:
        self.failing(check_run("ci/other", "FAILURE"), actions_check("test", 7, "SUCCESS"))
        for page in (self.get("/?view=mine")[1], self.get("/review/acme/app/1/details")[1]):
            self.assertNotIn("Re-run failed checks", page)
        self.assertEqual(self.post(RERUN, {})[1]["error"], "None of its failing checks is from GitHub Actions anymore. Reload the page.")

    def test_the_button_is_off_while_a_workflow_that_failed_still_runs(self) -> None:
        self.failing(actions_check("test", 7, running=True), actions_check("lint", 8, workflow="Style"))
        why = "CI is still running: GitHub only re-runs its failed checks once it ends."
        for page in (self.get("/?view=mine")[1], self.get("/review/acme/app/1/details")[1]):
            self.assertRegex(page, "disabled[^>]*>[^>]*(<svg.*?</svg>)?Re-run failed checks")
            self.assertIn(why, page)
        self.assertEqual(self.post(RERUN, {}), (409, {"error": why}))
        self.assertEqual(self.reran(), [])

    def test_a_workflow_that_failed_past_the_first_100_checks_is_re_run_too(self) -> None:
        self.failing(actions_check("test", 7), *(actions_check(f"ok {n}", 9, "SUCCESS") for n in range(100)), actions_check("late", 8))
        self.post(RERUN, {})
        self.assertEqual(self.reran(), ["repos/acme/app/actions/runs/7/rerun-failed-jobs", "repos/acme/app/actions/runs/8/rerun-failed-jobs"])

    def test_refusals_give_githubs_reason(self) -> None:
        self.failing(actions_check("test", 7), actions_check("lint", 8, workflow="<Style>"))
        self.github.refused_runs = {8: "This workflow run cannot be retried"}
        self.assertEqual(self.post(RERUN, {}), (200, {"problem": "GitHub refused to re-run <Style>: This workflow run cannot be retried"}))
        self.assertEqual(self.post(RERUN, {})[1]["error"], "GitHub refused to re-run <Style>: This workflow run cannot be retried")
        self.assertEqual(self.reran(), ["repos/acme/app/actions/runs/7/rerun-failed-jobs"])

    def test_one_that_is_not_on_the_list_can_be_re_run(self) -> None:
        self.add_pull(2, self.origin.open_pull(2, self.origin.commit_aside({"a.txt": "a\n"})), None, commits=rollup("FAILURE", actions_check("test", 7)))
        self.refresh()
        self.assertIn("Re-run failed checks", self.get("/review/acme/app/2/details")[1])
        self.assertEqual(self.post("/review/acme/app/2/rerun", {})[0], 200)
        self.assertNotIn("Re-run failed checks", self.get("/review/acme/app/2/details")[1])


def step(name: str, started: str, completed: str, conclusion: str = "success") -> dict[str, Any]:
    """Times are seconds of the minute 10:00."""
    return {"name": name, "conclusion": conclusion, "started_at": f"2026-12-20T10:00:{started}Z", "completed_at": f"2026-12-20T10:00:{completed}Z"}


def log(*lines: tuple[str, str]) -> bytes:
    """As GitHub gives it: each line has its time, here the seconds of the minute 10:00."""
    return b"\xef\xbb\xbf" + "".join(f"2026-12-20T10:00:{at}00000Z {text}\n" for at, text in lines).encode()


class LogTests(ReviewCase):
    def setUp(self) -> None:
        super().setUp()
        self.add_pull(1, self.origin.open_pull(1, self.origin.commit_aside({"a.txt": "a\n"})), "author:@me", author=user(ME),
                      commits=rollup("FAILURE", actions_check("test", 7, job=70), check_run("ci/other", "FAILURE")))
        self.refresh()

    def read(self) -> tuple[int, dict[str, Any]]:
        status, body = self.get("/review/acme/app/1/log?job=70")
        return status, json.loads(body)

    def shown(self, *steps: dict[str, Any], log: bytes) -> list[str]:
        self.github.jobs[70], self.github.logs[70] = {"steps": list(steps)}, log
        status, answer = self.read()
        self.assertEqual(status, 200, answer)
        lines: list[str] = answer["log"].split("\n")
        return lines

    def test_a_check_of_github_actions_opens_and_others_keep_their_link(self) -> None:
        for page in (self.get("/?view=mine")[1], self.get("/review/acme/app/1/details")[1].replace('\\"', '"')):
            self.assertIn('data-job="70"', page)
            self.assertRegex(page, 'href="https://github.com/acme/app/actions/runs/7/job/70"[^>]*>Whole log')
            self.assertRegex(page, 'href="https://ci/ci/other"[^>]*>(<svg.*?</svg>)?(<span>)?ci/other')
            self.assertEqual(page.count("data-job="), 1)
        self.assertEqual(self.github.downloaded, [])  # Only once it is opened.

    def test_the_end_of_the_failed_step_ends_with_why_it_failed(self) -> None:
        """The steps around it ran within the same second, and logs don't say which step a line is from."""
        lines = self.shown(
            step("Set up job", "01", "02"), step("Build", "02", "05"), step("Lint", "05", "05"), step("Test", "05", "06", "failure"), step("Clean up", "06", "06"), step("Complete job", "06", "06"),
            log=log(("01.10", "Current runner version"), ("02.10", "##[group]Run make"), ("02.20", "built"), ("05.01", "still building"), ("05.10", "##[group]Run make lint"), ("05.20", "##[endgroup]"), ("05.30", "linted"),
                    ("05.40", "##[group]Run make test"), ("05.50", "##[endgroup]"), ("06.10", "\x1b[31mexpected 2, got <b>3</b>\x1b[0m"), ("06.20", "##[error]Process completed with exit code 1."),
                    ("06.30", "##[group]Run make clean"), ("06.40", "cleaned"), ("06.50", "Cleaning up orphan processes")),
        )
        self.assertEqual(lines, ["##[group]Run make test", "##[endgroup]", "expected 2, got <b>3</b>", "##[error]Process completed with exit code 1."])

    def test_a_step_of_the_same_second_that_left_no_line_does_not_hide_the_failed_one(self) -> None:
        """As in vercel/next.js, whose steps that wait for others write nothing when these are done."""
        lines = self.shown(
            step("Restore", "05", "05"), step("Wait", "05", "05"), step("Test", "05", "09", "failure"), step("Save cache", "09", "09"),
            log=log(("05.10", "##[group]Run actions/cache/restore"), ("05.20", "restored"), ("05.30", "##[group]Run make test"), ("08.00", "expected 2, got 3"), ("09.10", "##[error]Process completed with exit code 1."),
                    ("09.20", "##[group]Run actions/cache/save"), ("09.30", "saving")),
        )
        self.assertEqual(lines, ["##[group]Run actions/cache/restore", "restored", "##[group]Run make test", "expected 2, got 3", "##[error]Process completed with exit code 1."])

    def test_nor_does_it_when_the_next_step_starts_within_that_second_too(self) -> None:
        lines = self.shown(
            step("Wait", "05", "05"), step("Test", "05", "05", "failure"), step("Save cache", "05", "06"),
            log=log(("05.10", "##[group]Run make test"), ("05.20", "expected 2, got 3"), ("05.30", "##[error]Process completed with exit code 1."), ("05.40", "##[group]Run actions/cache/save"), ("06.10", "saving")),
        )
        self.assertEqual(lines, ["##[group]Run make test", "expected 2, got 3", "##[error]Process completed with exit code 1."])

    def test_nor_does_it_when_the_next_step_starts_others(self) -> None:
        lines = self.shown(
            step("Wait", "05", "05"), step("Test", "05", "05", "failure"), step("Upload", "05", "06"),
            log=log(("05.10", "##[group]Run make test"), ("05.20", "##[error]Process completed with exit code 1."), ("05.30", "##[group]Run acme/upload"), ("05.40", "##[group]Run zip"), ("06.10", "zipping")),
        )
        self.assertEqual(lines, ["##[group]Run make test", "##[error]Process completed with exit code 1."])

    def test_a_whole_job_within_a_second(self) -> None:
        lines = self.shown(
            step("Set up job", "05", "05"), step("Lint", "05", "05"), step("Test", "05", "05", "failure"), step("Post Lint", "05", "05"), step("Complete job", "05", "05"),
            log=log(("05.05", "Current runner version"), ("05.10", "##[group]Run make lint"), ("05.20", "linted"), ("05.30", "##[group]Run make test"), ("05.40", "##[error]Process completed with exit code 1."),
                    ("05.50", "Post job cleanup."), ("05.60", "Cleaning up orphan processes")),
        )
        self.assertEqual(lines, ["##[group]Run make test", "##[error]Process completed with exit code 1."])

    def test_only_its_last_100_lines_are_sent(self) -> None:
        noise = [("03.00", f"line {n}") for n in range(300)]
        lines = self.shown(step("Test", "02", "04", "failure"), step("Clean up", "05", "08"),
                           log=log(("02.10", "##[group]Run make test"), *noise, ("04.00", "##[error]Process completed with exit code 1."), ("05.10", "##[group]Run make clean"), *(("06.00", "cleaned") for _ in range(200))))
        self.assertEqual((len(lines), lines[0], lines[-1]), (100, "line 201", "##[error]Process completed with exit code 1."))

    def test_an_error_followed_by_much_more_is_still_shown(self) -> None:
        lines = self.shown(step("Lint", "02", "04", "failure"),
                           log=log(("02.10", "##[group]Run acme/lint@v1"), ("02.20", "why"), ("02.30", "##[error]Unused variable"), *(("03.00", f"telemetry {n}") for n in range(300))))
        self.assertEqual(lines[:3], ["##[group]Run acme/lint@v1", "why", "##[error]Unused variable"])

    def test_progress_bars_and_colours_are_left_out(self) -> None:
        lines = self.shown(step("Test", "02", "03", "failure"), log=log(("02.10", "10%\r50%\r100%\r"), ("02.20", "\x1b]8;;https://x\x07link\x1b]8;;\x07\x08!"), ("02.30", "a\tb")))
        self.assertEqual(lines, ["100%", "link!", "a\tb"])

    def test_a_log_of_many_megabytes_stays_small_and_quick(self) -> None:
        big = log(("02.10", "##[group]Run make test"), *(("03.00", "x" * 100) for _ in range(400_000)), ("03.50", "y" * 5_000_000), ("04.00", "##[error]Process completed with exit code 1."))
        started = time.monotonic()
        lines = self.shown(step("Test", "02", "04", "failure"), log=big)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual((len(lines), lines[-1]), (100, "##[error]Process completed with exit code 1."))
        self.assertLess(sum(map(len, lines)), 20_000)

    def test_it_says_why_a_log_cannot_be_shown(self) -> None:
        failed, passed = step("Test", "02", "04", "failure"), step("Test", "02", "04")
        blocked = FetchError('Get "https://productionresultssa7.blob.core.windows.net/actions-results/1?sig=s3cret": dial tcp 20.1.2.3:443: connect: connection refused')
        for steps, answer, said in (
            ([], not_answered(410, "Server Error"), "GitHub deleted this log: it only keeps them for some time."),  # It forgets the steps too.
            ([failed], not_answered(410, "Server Error"), "GitHub deleted this log: it only keeps them for some time."),
            ([passed], b"", "None of its steps failed, so no log says why it did."),
            ([], not_answered(404, "Not Found"), "None of its steps failed, so no log says why it did."),
            ([failed], not_answered(403, "Must have admin rights to Repository."), "GitHub doesn’t let you read this log: Must have admin rights to Repository."),
            ([failed], FetchError("unknown flag: --allow-escape-sequences\n\nUsage:  gh api <endpoint> [flags]"), "Reading why a check failed takes gh 2.97 or later: update it, then try again."),
            ([failed], blocked, "The log couldn’t be downloaded from productionresultssa7.blob.core.windows.net: dial tcp 20.1.2.3:443: connect: connection refused. "
                                "A firewall such as Little Snitch can block that address while the rest of GitHub works: allow *.blob.core.windows.net."),
        ):
            with self.subTest(said):
                self.github.jobs[70], self.github.logs[70] = {"steps": steps}, answer
                self.assertEqual(self.read(), (502, {"error": said}))
        self.github.jobs.clear()
        self.assertEqual(self.read()[1]["error"], "GitHub doesn’t let you read this check: Not Found")

    def test_a_job_is_a_number(self) -> None:
        self.assertEqual(self.get("/review/acme/app/1/log?job=../../secrets")[0], 404)
