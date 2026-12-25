# Babysit PR

Babysit my pull request {{url}} ("{{title}}", `{{head_ref}}` → `{{base_ref}}`) until it is ready to merge.
It is currently in the "{{lane}}" lane of my PR tracker.

You are in {{repo}} at {{workdir}}. If that is in a `build/worktrees/` folder, it was made for you, on the
pull request's latest commit: work right there, push `HEAD` to `{{head_ref}}` in the repository the pull
request comes from, and leave the folder in place. Otherwise it is my clone. Do not change my current
checkout there: fetch the branch and work in a new `git worktree` next to it, and remove that worktree
when you are done.

Loop until the pull request is green and conflict-free, or until you are stuck:

1. Check the state with `gh pr view {{number}}` and `gh pr checks {{number}}`.
2. If it conflicts with or is behind `{{base_ref}}`, rebase onto the latest `origin/{{base_ref}}`,
   resolve the conflicts, run the tests, and push with `--force-with-lease`.
3. If a check fails, read its logs (`gh run view --log-failed`), fix the cause, run the tests
   locally, then commit and push. Re-run a check only if the failure is clearly flaky, and say so.
4. While checks are running, wait and check again (`gh pr checks {{number}} --watch`).

Rules:
- Never merge the pull request and never push to `{{base_ref}}`.
- Do not address review comments here; only CI and merge conflicts.
- Stop and ask me before any change that goes beyond fixing the failure.
- Finish with a short summary: what failed, what you changed, and the current state.

<!-- Add your own instructions below. Placeholders: {{url}} {{repo}} {{number}} {{title}} {{head_ref}} {{base_ref}} {{lane}} {{workdir}} {{findings}} -->
