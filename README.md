# gh-tracker

A local web page showing the open pull requests that need your attention, built from GitHub data with the `gh` CLI. From each pull request you can start a coding agent (Claude Code, Codex, Copilot or your own command) with a prompt you control.

```sh
cp .env.example .env   # optional: port, cache, agents, where your clones live
make                   # serve http://127.0.0.1:8765
make open              # ...and open it in your browser
```

Requires `gh` (logged in with `gh auth login`), macOS and Python 3.12+. There are no other dependencies.

The server listens on 127.0.0.1 only. GitHub results are cached in `build/` for `GHT_CACHE_TTL` seconds (5 minutes by default), so reloading the page doesn't hit the API. **Refresh** always fetches again. If a fetch fails, the page keeps showing the cached data and says why.

## What you see

Four GitHub searches feed the page: open PRs **you authored**, open PRs **where your review is requested** (directly or through a team), and others' open PRs **you commented on** (code review comments included) or **that mention you**. A PR found by several searches counts as yours first, then as a review request. Each PR goes into exactly one lane. The first lane that matches wins:

| Lane | Your PRs land here when… |
| --- | --- |
| Ready to merge | GitHub says it's mergeable (`CLEAN`), and it's approved or nobody is still requested to review it |
| Review requested | *(others' PRs)* your review, or your team's, is requested |
| Changes requested | a reviewer requested changes and hasn't been asked to re-review |
| Needs rebase | it has merge conflicts, or branch protection says it's behind its base branch |
| Checks failing | a CI check run or commit status failed |
| Awaiting your reply | someone else spoke last in an unresolved review thread, or a human left a comment after your last commit. *(Others' PRs you commented on or were mentioned in)* someone replied in a review thread you started, or the latest comment @mentions you |
| Waiting on others | none of the above, e.g. reviews pending or checks running |
| Drafts | your draft PRs |
| Following | *(others' PRs you commented on or were mentioned in)* nothing new for you |

Each pull request is three lines:

1. Merge status icon, `owner/repo#number`, title
2. Author, last update
3. Unanswered comments, unseen commits, labels, then failing checks and a few badges (review requested, merge conflicts…)

**Unanswered comments** are unresolved review threads where someone else spoke last. On your own PRs that's any such thread, plus a human's conversation comment newer than your last commit. On others' PRs it's only the threads you started. Click the count to read them; click a comment to open it on GitHub.

**Unseen commits** are the commits pushed since the last review: yours on others' PRs, anyone else's on your own. The count links to the changes in just those commits. If the branch was force-pushed since the review, every commit counts as unseen and the link goes to the commit list.

The icon in front of each pull request is its merge status. Hover it to see why.

- **Green check**: GitHub would merge it now.
- **Red cross**: something is wrong: changes requested, merge conflicts or failing checks.
- **Gray clock**: something is missing: approval, running checks, an update from the base branch, or it's a draft.

Clicking the failing-checks count lists every failing check, each linking to that check's page.

## Actions

Every Markdown file in `prompts/` is an action in a pull request's **Run** menu, labelled by its first `# ` heading. Edit the files to change what the agents do, or add a file to add an action. They are re-read on every request, so no restart is needed. The defaults:

| File | Does |
| --- | --- |
| `babysit-pr.md` | Fixes failing CI and merge conflicts, pushes, and repeats until the PR is green |
| `address-reviews.md` | Works through requested changes and unresolved threads, and drafts replies for you to approve |
| `review-pr.md` | Reviews someone else's PR and reports findings to you without posting |

Prompts can use `{{url}}`, `{{repo}}`, `{{number}}`, `{{title}}`, `{{head_ref}}`, `{{base_ref}}`, `{{lane}}` and `{{workdir}}`.

Running an action opens a new terminal window in your clone of the repository and starts the agent picked in the menu, with the filled-in prompt in `$GHT_PROMPT` (and in a file at `$GHT_PROMPT_FILE`). Agents are shell commands set in `.env`. `claude`, `codex` and `copilot` are built in, and `GHT_AGENT_<NAME>=…` overrides one or adds your own (see `.env.example`). The clone is found through `GHT_WORKDIR` (`~/dev/{owner}/{name}` by default), or failing that, a clone of the same repository in that directory under another name. The script and prompt of each run are kept in `build/runs/`.

## Commands

| | |
| --- | --- |
| `make test` | Unit tests (`unittest`) |
| `make check` | `mypy --strict`, run through `uvx` |
| `make clean` | Delete `build/`: the cache and past runs |

## Layout

- `queries/pulls.graphql`: the single GraphQL query used for both searches
- `ghtracker/github.py`: runs the searches with `gh` and caches them
- `ghtracker/server.py`: the local web server
- `ghtracker/config.py`: `.env` settings, agents and the actions in `prompts/`
- `ghtracker/launch.py`: fills a prompt and opens the agent in a terminal
- `ghtracker/model.py`: parses the JSON into typed dataclasses and enums
- `ghtracker/triage.py`: decides lanes and badges
- `ghtracker/render.py` and `ghtracker/assets/`: the HTML page
