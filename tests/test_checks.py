"""Failing checks: re-running them. Over HTTP, on the server review_case.py runs."""

from __future__ import annotations

from typing import Any

from .review_case import ME, ReviewCase, user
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
        self.assertIn('id="lane-checks"', self.get("/")[1])
        for page in (self.get("/")[1], self.get("/review/acme/app/1/details")[1]):
            self.assertIn("Re-run failed checks", page)

        self.assertEqual(self.post(RERUN, {}), (200, {"problem": None}))
        self.assertEqual(self.reran(), ["repos/acme/app/actions/runs/7/rerun-failed-jobs", "repos/acme/app/actions/runs/8/rerun-failed-jobs"])

    def test_it_is_read_again_until_its_checks_show_as_running(self) -> None:
        self.failing(actions_check("test", 7), actions_check("lint", 7, "SUCCESS"))
        self.github.reads_before_rerun_shows = 2
        self.assertEqual(self.post(RERUN, {})[0], 200)
        page = self.get("/")[1]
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
        for page in (self.get("/")[1], self.get("/review/acme/app/1/details")[1]):
            self.assertNotIn("Re-run failed checks", page)
        self.assertEqual(self.post(RERUN, {})[1]["error"], "None of its failing checks is from GitHub Actions anymore. Reload the page.")

    def test_the_button_is_off_while_a_workflow_that_failed_still_runs(self) -> None:
        self.failing(actions_check("test", 7, running=True), actions_check("lint", 8, workflow="Style"))
        why = "CI is still running: GitHub only re-runs its failed checks once it ends."
        for page in (self.get("/")[1], self.get("/review/acme/app/1/details")[1]):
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
