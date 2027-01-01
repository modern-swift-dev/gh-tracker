"""Tips for first-time users, each pointing at one part of the page (see app.js)."""

from __future__ import annotations

from enum import Enum


class Tip(Enum):
    """Declaration order is the order they're shown in: the page first, then a row, then the tools around them.

    The value is kept in the browser once the tip is seen: don't change it, or the tip shows again."""

    VIEWS = "views"
    SECTIONS = "sections"
    REVIEW = "review"
    MERGE_STATUS = "merge-status"
    REVIEW_ORDER = "review-order"
    WAIT = "wait"
    COMMENTS = "comments"
    UNSEEN_COMMITS = "unseen-commits"
    FAILING_CHECKS = "failing-checks"
    STACK = "stack"
    SIZE = "size"
    SNOOZE = "snooze"
    RUN = "run"
    FILTER = "filter"
    REPOSITORIES = "repositories"
    PERIOD = "period"
    STATS = "stats"
    FRESHNESS = "freshness"
    MORE = "more"

    @property
    def anchor(self) -> str:
        """A CSS selector for what the tip points at. The tip waits until one of its matches is shown."""
        return _TIP_TEXT[self][0]

    @property
    def title(self) -> str:
        return _TIP_TEXT[self][1]

    @property
    def body(self) -> str:
        """HTML."""
        return _TIP_TEXT[self][2]


_TIP_TEXT: dict[Tip, tuple[str, str, str]] = {
    Tip.VIEWS: (
        ".views",
        "Four views",
        "<strong>Needs you</strong> gathers what needs you in the rest: <strong>My PRs</strong>, yours; <strong>My Reviews</strong>, "
        "others' that ask for your review, that you're in or that nobody is reviewing; <strong>Issues</strong>, those of the "
        "repositories you follow, and others that involve you. Each number is what needs you there.",
    ),
    Tip.SECTIONS: (
        ".tiles",
        "Most urgent first",
        "Each pull request or issue sits in one section only: the first that matches. Click a tile to see just that "
        "section, unfolded, and again to see them all, the others folded. Sections with a gray count don't need you, "
        "and most of them start folded.",
    ),
    Tip.REVIEW: (
        ".pr > .status + .main .title",  # Not those without a merge status, whose title can go to GitHub.
        "Review it here",
        "Click a title, or the number under it, to read the pull request's code without going to GitHub. "
        "<strong>↗</strong> opens it there.",
    ),
    Tip.MERGE_STATUS: (
        ".pr > .status",
        "Can it merge?",
        "Green: GitHub would merge it now. Red: something is wrong. Gray: something is missing, such as an approval "
        "or running checks. Hover the icon to see exactly why.",
    ),
    Tip.REVIEW_ORDER: (
        "#lane-review > summary h2",
        "Which review first",
        "Re-reviews come first, then requests to you, then to your teams, each longest wait first; those with failing checks come last. Look out for "
        "<strong>Your approval unblocks it</strong> and <strong>Unblocks N stacked</strong>: those reviews free up "
        "the most.",
    ),
    Tip.WAIT: (
        ".pr .wait",
        "How long it has waited",
        "Counted in working hours only, 9:00 to 17:00 on weekdays. It turns amber past the target and red past twice "
        "it. Hover it for the target.",
    ),
    Tip.COMMENTS: (
        ".pr .comments-toggle",
        "Read comments here",
        "Click to read the comments still waiting for you, without leaving the page. Reply answers one from here. Click one to open it in its review.",
    ),
    Tip.UNSEEN_COMMITS: (
        '.pr .unseen[href*="since=review"]',
        "Only what's new",
        "Commits pushed since your last review. The link shows just their changes, so you re-review only what's new.",
    ),
    Tip.FAILING_CHECKS: (
        ".pr .checks-toggle",
        "What failed",
        "Click to list every failing check. Open one of GitHub Actions to read the end of its log; the others link to their own page.",
    ),
    Tip.STACK: (
        ".stack-head",
        "A stack",
        "Pull requests built on each other are shown together, bottom first, since they merge in that order. The "
        "header shows each one's status in merge order, and what holds up the next one. Click it to fold the "
        "stack away: it stays folded until you unfold it.",
    ),
    Tip.SIZE: (
        ".pr .size",
        "Size",
        "Lines changed: <strong>S</strong> up to 50, <strong>M</strong> up to 250, <strong>L</strong> up to 1,000, "
        "<strong>H</strong> above. Hover it for the exact figures.",
    ),
    Tip.SNOOZE: (
        ".pr .snooze",
        "Not now",
        "Sets the pull request aside, in <strong>Snoozed</strong>, until there is something new for you: a push, a "
        "comment, a review, or a reason to be in another section. Or pick a time, such as tomorrow at 9:00: it comes "
        "back by then, or sooner when something is new.",
    ),
    Tip.RUN: (
        ".pr .run",
        "Hand it to an agent",
        "Starts a coding agent on this pull request in a new terminal, in your clone, with a prompt you wrote. "
        "<strong>New action…</strong> creates one, as a Markdown file in <code>~/.config/ghtracker/prompts/</code>.",
    ),
    Tip.FILTER: (
        ".search",
        "Find one quickly",
        "Press <kbd>/</kbd> anywhere to filter by title, repository or author, and by a pull request's branch or "
        "an issue's labels. <kbd>Esc</kbd> clears it.",
    ),
    Tip.REPOSITORIES: (
        "#repos",
        "Narrow it down",
        "Show only the repositories you tick (and on My Reviews, hide some authors, or pull requests with failing checks). Your picks stay in the address, "
        "so bookmark the view you use most.",
    ),
    Tip.PERIOD: (
        "#days",
        "Period",
        "How far back your review statistics go, and how long My Reviews keeps pull requests you only commented on "
        "or were mentioned in, and those nobody is reviewing. On Issues, how long it keeps those outside the repositories "
        "you follow.",
    ),
    Tip.STATS: (
        "#stats > summary h2",
        "Your reviews",
        "What you reviewed today and this week, against your goals (your share of the reviews your repositories need). "
        "Click the line to unfold your streak and how long reviews take: it stays as you leave it. Hover a figure for "
        "what it counts.",
    ),
    Tip.FRESHNESS: (
        "[data-generated]",
        "How fresh the data is",
        "The page fetches again on its own while it's open, and turns this amber or red when the data is late. "
        "<strong>Refresh</strong> fetches now.",
    ),
    Tip.MORE: (
        "#tips-replay",
        "More as you go",
        "Other tips show up the first time what they explain does, such as a stack or new commits. Show them all "
        "again from here. <kbd>?</kbd> lists the keyboard shortcuts.",
    ),
}
