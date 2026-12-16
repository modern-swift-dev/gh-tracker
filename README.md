# gh-tracker

A single static HTML page showing the open pull requests that need your attention, built from GitHub data with the `gh` CLI.

```sh
make        # fetch from GitHub, render build/index.html
make open   # ...and open it in your browser
```

Requires `gh` (logged in with `gh auth login`) and Python 3.12+. There are no other dependencies.

## What you see

Two GitHub searches feed the page: open PRs **you authored** and open PRs **where your review is requested** (directly or through a team). Each PR goes into exactly one lane. The first lane that matches wins:

| Lane | Your PRs land here when… |
| --- | --- |
| Ready to merge | GitHub says it's mergeable (`CLEAN`), and it's approved or nobody is still requested to review it |
| Review requested | *(others' PRs)* your review, or your team's, is requested |
| Changes requested | a reviewer requested changes and hasn't been asked to re-review |
| Needs rebase | it has merge conflicts, or branch protection says it's behind its base branch |
| Checks failing | a CI check run or commit status failed |
| Awaiting your reply | someone else spoke last in an unresolved review thread, or a human left a comment after your last commit |
| Waiting on others | none of the above, e.g. reviews pending or checks running |
| Drafts | your draft PRs |

Badges on each row explain why it's in that lane and link straight to the failing check, review or comment.

## Commands

| | |
| --- | --- |
| `make html` | Re-render from the last fetch, offline |
| `make test` | Unit tests (`unittest`) |
| `make check` | `mypy --strict`, run through `uvx` |
| `make clean` | Delete `build/` |

## Layout

- `queries/pulls.graphql`: the single GraphQL query used for both searches
- `ghtracker/model.py`: parses the JSON into typed dataclasses and enums
- `ghtracker/triage.py`: decides lanes and badges
- `ghtracker/render.py` and `ghtracker/assets/`: the HTML page
