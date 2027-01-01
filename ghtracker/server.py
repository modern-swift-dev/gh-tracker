"""A local web server for the page: saved data, a refresh button and actions that launch agents."""

from __future__ import annotations

import fcntl
import hmac
import json
import os
import re
import secrets
import signal
import socketserver
import sys
import tempfile
import threading
import traceback
from base64 import b64encode
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from hashlib import sha256
from html import escape
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import chain
from pathlib import Path
from typing import IO, Any, assert_never
from urllib.parse import parse_qs, quote, unquote, urlsplit

from . import commands
from .config import CONFIG_FILE, PROMPTS_DIR, ROOT, Config, NotCreated, Preference, Target, create_action, load_actions
from .database import Database, NotOpened
from .diff import ReviewError
from .drafts import DraftKind, Drafts, Edit, Edited, ItemDrafts, NewIssue, edit_from, new_issue_from, span_from, wording_json
from .github.checks import Checks
from .github.command import FetchError, Gh
from .github.completions import CompletionKind, Completions, Reference, read_assignable, read_people, read_references, saved_people, saved_references
from .github.details import Details
from .github.issue import IsPullRequest, RepositoryLabels, read_issue
from .github.issue_writes import CloseReason, IssueWrites
from .github.issues import ISSUES_ELSEWHERE, YOUR_ISSUES, IssueRead, fetched_issues, parse_repositories
from .github.markdown import render_markdown
from .github.merging import Merging
from .github.posting import PeopleList
from .github.repositories import named, offered
from .github.saved_issues import SavedCopy, SavedIssues
from .github.saved_labels import Labels
from .github.store import Snapshot, Store
from .github.unpicked import UNPICKED_PULLS, UnpickedPulls, unpicked_pulls
from .github.uploads import TAKEN, MediaKind, MediaType, NotUploaded, label, upload
from .github.writes import Writes
from .git.clones import Clones
from .git.command import GitError, shown_path
from .git.lfs import LfsDownloads
from .git.worktrees import Worktrees
from .issue_app import Issues, NotClosed, NotReplaced
from .issues import FetchedIssues, IssueKey, IssueSection, Meaning, Meanings, TriagedIssue, parse_issue, triage_issues, typed_repository, within_period, without_headers
from .launch import LaunchError, Subject, launch, open_in_editor
from .merge import Merges
from .model import MergeMethod, Person, Side, Span, Verdict
from .needs import NeedsSection
from .notifier import Notifier
from .preferences import NotSaved, Preferences
from .render import render_page
from .render_conversation import github_html
from .render_issue import AgentControls, render_issue_page, render_issue_problem, render_new_issue_page
from .render_issues import render_issues_page
from .render_needs import render_needs_page
from .render_list import ASSETS, Controls, scripts
from .render_settings import render_settings_page
from .review import Arrangement, Shown, image_type
from .review_app import PullKey, Reviews
from .runs import recent_runs
from .sending import NotSent
from .snooze import IssueSnoozes, Snoozed, SnoozedIssue, Snoozes, SnoozeTimes, TooLate, Until, end_of
from .stats import ReviewStats, review_goals, review_stats, weekly_share
from .triage import FollowWindow, Lane, TriagedPR, View, in_repositories, issue_path, merges_by_url, review_path, set_quiet_aside, updated_within, within_window, without_authors, without_failing_checks
from .unreadable import Unreadable
from .watch import Notification, Watch
from .whitespace import WhitespaceView

BUILD_DIR = ROOT / "build"
DATABASE = ROOT / "data" / "ghtracker.db"  # It has what you wrote: not in the build folder, which can be deleted.
TOKEN_HEADER = "X-GHT-Token"
_FRESHNESS_CHECK_SECONDS = 60  # As a page left open does.
_PATIENCE_SECONDS = 1.0  # What stopping waits for.
_COMPLETED_LENGTH = 100  # Of what is typed after `#` or `@`, the most that is asked about.
_CHUNK = 1024 * 1024  # Of a file you add, how much is in memory at once.
# <owner>/<name>/<number>, of a pull request or an issue.
_NUMBERED = r"(?P<repo>[A-Za-z0-9][\w-]*/(?!\.\.?/)[\w.-]+)/(?P<number>[1-9]\d{0,9})"
_REPOSITORY = re.compile(r"[A-Za-z0-9][\w-]*/(?!\.\.?$)[\w.-]+")  # <owner>/<name>
# /review/<owner>/<name>/<number>, /issue/<owner>/<name>/<number>, and the parts of those pages.
_REVIEW_PATH = re.compile(rf"/review/{_NUMBERED}(?:/(?P<part>[a-z-]+))?")
_ISSUE_PATH = re.compile(rf"/issue/{_NUMBERED}(?:/(?P<part>[a-z-]+))?")
# /pull/<owner>/<name>/<number>, what the links of descriptions and comments to a pull request open.
_PULL_PATH = re.compile(rf"/pull/{_NUMBERED}")
_NEW_ISSUE_PATH = re.compile(r"/new-issue/(?P<part>text|create)")
# An issue's address on GitHub, as its row and its page give it.
_ISSUE_URL = re.compile(r"https://github\.com/(?P<repo>[A-Za-z0-9][\w-]*/(?!\.\.?/)[\w.-]+)/issues/(?P<number>[1-9]\d{0,9})")
# Where the images of descriptions and comments come from: those of private repositories included.
_GITHUB_IMAGES = "https://*.githubusercontent.com https://github.com https://github.githubassets.com https://github-production-user-asset-6210df.s3.amazonaws.com"
# The files that pages load: what they run is only ever one of these, or what the list has in its page.
_ASSET_TYPES = {
    "style.css": "text/css", "review.css": "text/css", "writing.css": "text/css", "requests.js": "text/javascript", "reading.js": "text/javascript", "run.js": "text/javascript", "review.js": "text/javascript", "composing.js": "text/javascript", "replying.js": "text/javascript", "issue.js": "text/javascript", "new-issue.js": "text/javascript", "settings.js": "text/javascript", "writing.js": "text/javascript", "completing.js": "text/javascript", "attaching.js": "text/javascript", "pickers.js": "text/javascript", "check-logs.js": "text/javascript", "merge.js": "text/javascript", "highlight-worker.js": "text/javascript", "highlight.min.js": "text/javascript",
    "highlight-dockerfile.min.js": "text/javascript", "highlight-gradle.min.js": "text/javascript", "highlight-cmake.min.js": "text/javascript",
    "highlight-terraform.js": "text/javascript", "highlight-zig.js": "text/javascript", "icon.svg": "image/svg+xml",
}


@dataclass(frozen=True)
class App:
    preferences: Preferences
    store: Store
    snoozes: Snoozes
    issue_snoozes: IssueSnoozes
    snooze_times: SnoozeTimes
    reviews: Reviews
    issues: Issues
    saved_issues: SavedIssues
    details: Details
    labels: Labels
    merges: Merges
    drafts: Drafts
    worktrees: Worktrees
    prompts_dir: Path
    runs_dir: Path
    watch: Watch
    notifier: Notifier  # Only used while notifications are on.
    # Sent with every POST. Other web pages cannot read it or set the header, so they
    # cannot make this server refresh or launch agents on your behalf.
    token: str

    @property
    def config(self) -> Config:
        """As it is now: the settings page changes some of it. Read it once for what needs several settings."""
        return self.preferences.config


def make_app(config: Config, config_file: Path, store: Store, database: Database, build_dir: Path, prompts_dir: Path, token: str, notifier: Notifier) -> App:
    clones = Clones(config.workdir_template, build_dir)
    lfs = LfsDownloads(build_dir)
    worktrees = Worktrees(config.workdir_template, build_dir, clones, lfs)
    drafts = Drafts(database)
    details = Details(store.gh, store, database, config.long_lived_branches)
    snoozes = Snoozes(database)
    issue_snoozes = IssueSnoozes(database)
    snooze_times = SnoozeTimes(database)

    def changed(before: Config, now: Config) -> None:
        store.fetch_every(now.cache_ttl_seconds)
        if now.notifications and not before.notifications:
            notifier.check()  # As when the server starts with them.
        store.mark_changed()  # The list shows most of them.

    preferences = Preferences(config, config_file, changed)

    def notify(notification: Notification) -> None:
        if preferences.config.notifications:
            notifier.notify(notification)

    watch = Watch(store, database, snoozes, issue_snoozes, snooze_times, notify)
    checks = Checks(store.gh)
    merging = Merging(store.gh, config.long_lived_branches)
    writes = Writes(store.gh, store, details, checks, merging, watch.acting_on)
    reviews = Reviews(store, details, writes, checks, clones, worktrees, lfs, drafts, build_dir / "runs")
    saved_issues = SavedIssues(store.gh, store, database, partial(_needing_you, store, issue_snoozes))

    def fetched() -> None:
        watch.fetched()
        saved_issues.read_in_background()

    store.on_page_saved = reviews.prefetch_in_background
    store.on_fetched = fetched
    drafts.on_changed = store.mark_changed
    return App(
        preferences=preferences,
        store=store,
        snoozes=snoozes,
        issue_snoozes=issue_snoozes,
        snooze_times=snooze_times,
        reviews=reviews,
        issues=Issues(IssueWrites(store.gh, store, watch.acting_on, partial(_keeping_snoozed, store, issue_snoozes), watch.opening), drafts),
        saved_issues=saved_issues,
        details=details,
        labels=Labels(store.gh, database),
        merges=Merges(store, merging, writes, drafts, build_dir / "runs"),
        drafts=drafts,
        worktrees=worktrees,
        prompts_dir=prompts_dir,
        runs_dir=build_dir / "runs",
        watch=watch,
        notifier=notifier,
        token=token,
    )


def keep_fetching(app: App, every: float) -> threading.Event:
    """Fetches in the background each time the data is older than its TTL, as a page left open does, and tells of the snoozed
    ones whose time came, while notifications are on and until the event returned is set."""
    stop = threading.Event()

    def run() -> None:
        while not stop.is_set():
            try:
                if app.config.notifications:
                    app.store.refresh_in_background_if_stale()
                    app.watch.without_fetch()
            except Exception:  # Too many open files, say. Without this thread, notifications would end without a word.
                traceback.print_exc()
            stop.wait(every)

    threading.Thread(target=run, daemon=True).start()
    return stop


class LocalServer(ThreadingHTTPServer):
    def server_bind(self) -> None:
        # HTTPServer looks up the host's name, which can hang for half a minute on macOS. Nothing uses it.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "localhost", self.server_address[1]


class NotStarted(Exception):
    """Why the server can't start."""


def _claim(folder: Path) -> None:
    """Keeps every other server off the folder until this process ends, killed or not: each one's saves would undo the
    other's. Raises NotStarted when there is one."""
    try:
        fcntl.flock(os.open(folder, os.O_RDONLY), fcntl.LOCK_EX | fcntl.LOCK_NB)  # Never closed: that would free it.
    except BlockingIOError as error:
        raise NotStarted(f"gh-tracker is already running from {folder}. Use that one, or stop it first.") from error


def _interrupt_when_asked_to_end() -> None:
    """Closing the terminal's window, or `kill`, then ends the server as Ctrl-C does."""
    for asked in (signal.SIGHUP, signal.SIGTERM):
        if signal.getsignal(asked) is signal.SIG_DFL:  # `nohup` ignores the first.
            signal.signal(asked, signal.default_int_handler)


def serve(config: Config) -> None:
    """Until you stop it, which ends the process. Raises NotStarted."""
    _claim(ROOT)
    try:
        database = Database(DATABASE)
    except NotOpened as error:
        raise NotStarted(str(error)) from error
    store = Store(Gh(ROOT / "queries"), database, config.cache_ttl_seconds, config.long_lived_branches, others=(YOUR_ISSUES, ISSUES_ELSEWHERE, UNPICKED_PULLS))
    address = f"http://127.0.0.1:{config.port}"
    notifier = Notifier(BUILD_DIR, address)
    app = make_app(config, CONFIG_FILE, store, database, BUILD_DIR, PROMPTS_DIR, token=secrets.token_urlsafe(24), notifier=notifier)
    server = LocalServer(("127.0.0.1", config.port), _handler(app))
    try:
        _interrupt_when_asked_to_end()
        if config.notifications:
            notifier.check()
        keep_fetching(app, _FRESHNESS_CHECK_SECONDS)
        print(f"Serving on {address} (Ctrl-C to stop)", file=sys.stderr, flush=True)
        server.serve_forever()
    except KeyboardInterrupt:
        for asked in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
            signal.signal(asked, signal.SIG_IGN)  # It is stopping already.
        commands.stop(_PATIENCE_SECONDS)
        os._exit(0)  # Otherwise Python would first run everything that waits in thread pools.


@dataclass(frozen=True)
class PageQuery:
    """What the page's address picks."""

    view: View
    window: FollowWindow
    repos: frozenset[str]
    hidden_authors: frozenset[str]  # On My Reviews.
    hide_failing: bool  # My Reviews' pull requests with failing checks.

    @classmethod
    def parse(cls, query: str) -> PageQuery:
        values = parse_qs(query)
        return cls(
            view=_view(values.get("view", [""])[0]),
            window=_follow_window(values.get("days", [""])[0]),
            repos=frozenset(values.get("repo", [])),
            hidden_authors=frozenset(values.get("hide-author", [])),
            hide_failing=values.get("failing") == ["hide"],
        )


def _commit(query: dict[str, list[str]], name: str) -> str | None:
    """A commit's hash in the address; None for anything else, which must not reach git."""
    return next(iter(_commits(query, name)), None)


def _commits(query: dict[str, list[str]], name: str) -> tuple[str, ...]:
    return tuple(value for value in query.get(name, []) if re.fullmatch(r"[0-9a-f]{40}", value))


def _hex(value: str, length: int) -> str:
    """Raises ValueError when it isn't that many hexadecimal digits."""
    if not re.fullmatch(f"[0-9a-f]{{{length}}}", value):
        raise ValueError(value)
    return value


def _heads(value: str) -> list[str]:
    """Commits' hashes, separated by commas. Raises ValueError for anything else."""
    return [_hex(head, 40) for head in value.split(",")]


def _pulls(value: str) -> list[int]:
    """Pull requests' numbers, separated by commas, if any. Raises ValueError for anything else."""
    return [int(number) for number in value.split(",")] if value else []


def _id(value: str) -> str:
    """One of GitHub's, or a word. Raises ValueError for anything else."""
    if not re.fullmatch(r"[\w=-]{1,200}", value):
        raise ValueError(value)
    return value


def _file(request: dict[str, Any]) -> str:
    """The path of the file a page names. Raises KeyError or TypeError."""
    return unquote(request["file"], errors="surrogateescape")


def _was(request: dict[str, Any]) -> list[str]:
    """What the page can have saved before, which this replaces. Raises KeyError or TypeError."""
    return [str(text) for text in request["was"]]


def _texts(value: object) -> dict[str, str]:
    """Raises TypeError when it isn't texts by name."""
    if not isinstance(value, dict) or not all(isinstance(text, str) for text in value.values()):
        raise TypeError(value)
    return value


def _until(request: dict[str, Any]) -> datetime | None:
    """When the snooze a page asks for ends at the latest, if at a time. Raises ValueError and TooLate."""
    return end_of(Until(request.get("until")), str(request.get("day")))


def _whole(request: dict[str, Any]) -> Shown:
    """The whole diff a page shows, for what it sends. Raises ValueError or KeyError."""
    base = _hex(request["base"], 40)
    return Shown(base, base, _hex(request["commit"], 40))


def _shown(query: dict[str, list[str]]) -> Shown | None:
    base, old, new = (_commit(query, name) for name in ("base", "old", "new"))
    return Shown(base, old, new, _whitespace(query), old_base=_commit(query, "was"), parents=_commits(query, "parent")) if base and old and new else None


def _picked(query: dict[str, list[str]]) -> tuple[str, str] | None:
    """The first and last commits to narrow a diff to: `<commit>` or `<commit>..<commit>`."""
    match = re.fullmatch(r"([0-9a-f]{40})(?:\.\.([0-9a-f]{40}))?", query.get("commits", [""])[0])
    return (match[1], match[2] or match[1]) if match else None


def _path(query: dict[str, list[str]]) -> str:
    return query["path"][0]


def _side(query: dict[str, list[str]]) -> Side | None:
    value = query.get("side", [""])[0]
    return next((side for side in Side if side.value == value), None)


def _whitespace(query: dict[str, list[str]]) -> WhitespaceView:
    return WhitespaceView.read(query.get("hide", [""])[0], is_all_shown=query.get("whitespace") == ["all"])


def _arrangement(query: dict[str, list[str]]) -> Arrangement:
    return Arrangement(split=query.get("view") == ["split"], tree=query.get("files") == ["tree"])


def _number(query: dict[str, list[str]], name: str) -> int:
    """0 when it isn't one."""
    value = query.get(name, [""])[0]
    return int(value) if re.fullmatch(r"[0-9]{1,9}", value) else 0


def _follow_window(days: str) -> FollowWindow:
    """The window picked in the page's dropdown; the default for anything else."""
    try:
        return FollowWindow(int(days))
    except ValueError:
        return FollowWindow.default()


def _view(value: str) -> View:
    """The view picked with the switch; the default for anything else."""
    try:
        return View(value)
    except ValueError:
        return View.default()


def _section_ids(view: View) -> frozenset[str]:
    """The names that `?section=` can have on `view`."""
    match view:
        case View.NEEDS_YOU:
            return frozenset(section.value for section in NeedsSection)
        case View.MY_PRS | View.MY_REVIEWS:
            return frozenset(lane.value for lane in Lane if lane.view is view)
        case View.ISSUES:
            return frozenset(section.value for section in IssueSection)


def _with_view(query: str) -> str | None:
    """The address of the view that has the section that `query` names without naming a view, as one bookmarked when My
    PRs was the default does; None when there is nothing to add."""
    values = parse_qs(query)
    section = values.get("section", [""])[0]
    if "view" in values or section in _section_ids(View.default()):
        return None
    return next((f"/?view={view.value}&{query}" for view in View if section in _section_ids(view)), None)


def _page(app: App, query: PageQuery, refreshing: bool, now: datetime, rows_of: str | None = None) -> str:
    """The page as of `now`, a whole second, from the cache; or only the rows of the section `rows_of` names, which has
    some. Requires app.store.has_cache()."""
    _notice_snoozes_over(app)
    stamp, rows_stamp = app.store.stamp, app.store.rows_stamp  # Before what they are about.
    config = app.config
    snapshot = app.snoozes.apply(app.store.snapshot)
    fetched = _issues(app, snapshot.viewer)
    issues = None if fetched is None else within_period(fetched.issues, query.window, now)
    picked_issues = None if issues is None else without_headers(item for item in issues if not query.repos or item.issue.repo in query.repos)
    listed = windowed = set_quiet_aside(within_window(snapshot.items, query.window, now), now)
    if query.hide_failing:
        windowed = without_failing_checks(windowed)
    in_view = [item for item in windowed if item.lane.view is query.view]
    picked = without_authors(in_repositories(windowed, query.repos), query.hidden_authors)
    unpicked = _nobody_reviewing(app, snapshot, query.window, now)
    # They are all on My Reviews.
    unpicked_here = unpicked.pulls if query.view is View.MY_REVIEWS else ()
    # Each menu counts what the other one leaves.
    listed_repos: Iterable[str]
    match query.view:
        case View.NEEDS_YOU:
            listed_repos = chain(
                (item.pr.repo for item in without_authors(windowed, query.hidden_authors) if item.lane.needs_you),
                (item.issue.repo for item in without_headers(issues or ()) if item.section.needs_you),
            )
        case View.MY_PRS | View.MY_REVIEWS:
            listed_repos = chain(
                (item.pr.repo for item in without_authors(in_view, query.hidden_authors)),
                (pull.repo for pull in unpicked_here if pull.author_login not in query.hidden_authors),
            )
        case View.ISSUES:
            listed_repos = (item.issue.repo for item in issues or ())
        case _:
            assert_never(query.view)
    repositories = _counts(listed_repos, query.repos)
    authors = _counts(
        chain(
            (item.pr.author_login for item in in_repositories(in_view, query.repos)),
            (pull.author_login for pull in unpicked_here if not query.repos or pull.repo in query.repos),
        ),
        query.hidden_authors,
    )
    all_drafts, damaged_drafts = app.drafts.all()
    pull_drafts, pulls_left = _view_drafts(all_drafts, DraftKind.PULL, [*(item.pr.url for item in listed), *(pull.url for pull in unpicked.pulls)])
    issue_drafts, issues_left = _view_drafts(all_drafts, DraftKind.ISSUE, [item.issue.url for item in issues or ()])
    left: tuple[ItemDrafts, ...]
    match query.view:
        case View.NEEDS_YOU:
            drafts, left = pull_drafts | issue_drafts, ()  # It only has what needs you: the other views say what left.
        case View.MY_PRS | View.MY_REVIEWS:
            drafts, left = pull_drafts, pulls_left
        case View.ISSUES:
            drafts, left = issue_drafts, () if issues is None else issues_left  # Until then, none can have left.
        case _:
            assert_never(query.view)
    actions, unreadable_prompts = load_actions(app.prompts_dir)
    needs_you: dict[View, int] = Counter(item.lane.view for item in picked if item.lane.needs_you)
    if picked_issues is not None:
        needs_you[View.ISSUES] = sum(item.section.needs_you for item in picked_issues)
    needs_you[View.NEEDS_YOU] = sum(needs_you.values())
    controls = Controls(
        token=app.token,
        stamp=stamp,
        rows_stamp=rows_stamp,
        rows_of=rows_of,
        actions=actions,
        agents=tuple(a.name for a in config.agents),
        default_agent=config.default_agent,
        error=app.store.last_error,
        is_unreached=app.store.unreached is not None,
        unreadable=(*unreadable_prompts, *damaged_drafts, *app.snoozes.unreadable(), *app.issue_snoozes.unreadable(), *app.store.followed.choices().unreadable),
        notifications_problem=_notifications_problem(app.notifier, config),
        refreshing=refreshing,
        cache_ttl_seconds=config.cache_ttl_seconds,
        follow_window=query.window,
        repositories=repositories,
        selected_repos=query.repos,
        authors=authors if query.view is View.MY_REVIEWS else (),
        hidden_authors=query.hidden_authors,
        hide_failing=query.hide_failing,
        view=query.view,
        review_target=timedelta(hours=config.review_target_hours),
        now=now,
        needs_you=needs_you,
        runs=recent_runs(app.runs_dir, now),
        drafts=drafts,
        merges=merges_by_url(snapshot.items),
        left_with_drafts=left,
    )
    # The data's age is that of the oldest of what the page shows.
    match query.view:
        case View.NEEDS_YOU:
            fetched_at = min(filter(None, (snapshot.fetched_at, fetched.fetched_at if fetched else None)))
            return render_needs_page(picked, picked_issues, snapshot.viewer, fetched_at, controls, _stats(config, snapshot, query.window, now))
        case View.MY_PRS | View.MY_REVIEWS:
            items = [item for item in picked if item.lane.view is query.view]
            shown = tuple(pull for pull in unpicked_here if (not query.repos or pull.repo in query.repos) and pull.author_login not in query.hidden_authors)
            more = frozenset(repo for repo in unpicked.more if not query.repos or repo in query.repos)
            fetched_at = min(filter(None, (snapshot.fetched_at, unpicked.fetched_at if query.view is View.MY_REVIEWS else None)))
            return render_page(items, snapshot.viewer, fetched_at, controls, _stats(config, snapshot, query.window, now), UnpickedPulls(shown, more, unpicked.fetched_at))
        case View.ISSUES:
            return render_issues_page(picked_issues, snapshot.viewer, fetched.fetched_at if fetched else None, controls, _has_new_issue(app))


def _notice_snoozes_over(app: App) -> None:
    """Pages left open are behind once the time of a snooze came. Call it before you read the store's stamp."""
    if app.snooze_times.came():
        app.store.mark_changed()


def _nobody_reviewing(app: App, snapshot: Snapshot, window: FollowWindow, now: datetime) -> UnpickedPulls:
    """Those updated within the window that aren't in another section."""
    found = unpicked_pulls(app.store)
    elsewhere = {item.pr.url for item in snapshot.items}
    pulls = [pull for pull in updated_within(found.pulls, window, now) if pull.url not in elsewhere]
    return replace(found, pulls=tuple(pulls))


def _now() -> datetime:
    """To the second, as the address of the rows a page left out says it."""
    return datetime.now(UTC).replace(microsecond=0)


def _moment(value: str) -> datetime | None:
    """The one that many seconds after 1970; None when it isn't such a number."""
    return datetime.fromtimestamp(int(value), UTC) if re.fullmatch(r"[0-9]{1,10}", value) else None


def _left_out(app: App, query: PageQuery, section: str, stamp: str, now: datetime) -> str | None:
    """The rows a page left out of a section, as it would have had them. None when what it was made from changed since."""
    if app.store.rows_stamp != stamp or not app.store.has_cache():
        return None
    rows = _page(app, query, False, now, rows_of=section)
    return rows if app.store.rows_stamp == stamp else None


def _has_new_issue(app: App) -> bool:
    """A damaged one is named on the list with the other drafts, and offers nothing to go on with."""
    try:
        return app.issues.new_issue() is not None
    except Unreadable:
        return False


def _triage_labels(app: App, repo: str) -> dict[str, Any]:
    """For the list's bar: the label that each meaning puts on an issue there, the first of those that have it. Raises
    FetchError."""
    found = app.labels.read(repo)
    meanings = app.store.followed.choices().meanings(found.repo_id)
    names = [label.name for label in found.to_put_on]
    return {"labels": [{"value": meaning.value, "title": meaning.title, "name": name} for meaning in Meaning if (name := meanings.first(meaning, names))]}


def _labels(app: App, repo: str) -> dict[str, Any]:
    """All of them, for the picker, whether you may label issues there, which is also when the form of a new issue offers
    assignees, and the one that form ticks from the start. Raises FetchError."""
    found, saved_at = _last_labels(app.labels, repo)
    return _offered(found, app.store.followed.choices().meanings(found.repo_id)) | saved_at


def _last_labels(labels: Labels, repo: str) -> tuple[RepositoryLabels, dict[str, str]]:
    """As GitHub has them, or those last read when it can't be reached, and what then says from when. Raises FetchError."""
    try:
        return labels.read(repo), {}
    except FetchError as error:
        saved = labels.saved(repo) if error.is_unreached else None
        if saved is None:
            raise
        return saved.labels, {"savedAt": saved.read_at.isoformat()}


def _offered(found: RepositoryLabels, meanings: Meanings) -> dict[str, Any]:
    start = meanings.first(Meaning.NEEDS_TRIAGE, (label.name for label in found.to_put_on))
    return {"labels": [asdict(label) for label in found.to_put_on], "mayLabel": found.may_label} | ({"start": start} if start else {})


def _settings_labels(app: App, repo: str, *, repo_id: str) -> dict[str, Any]:
    """For the settings page: every label of that repository with its meaning, and those you said something of that it
    hasn't anymore, renamed or deleted since. Raises FetchError."""
    found, saved_at = _last_labels(app.labels, repo)
    choices = app.store.followed.choices()
    meanings = choices.meanings(repo_id)
    choice = choices.by_id.get(repo_id)
    here = {label.name.lower() for label in found.all}
    return {
        "labels": [asdict(label) | {"meaning": _meaning_value(meanings.of(label.name))} for label in found.all],
        "gone": [{"name": name, "meaning": _meaning_value(meaning)} for name, meaning in (choice.labels.items() if choice else ()) if name.lower() not in here],
    } | saved_at


def _meaning_value(meaning: Meaning | None) -> str:
    """As the pages write it: empty for none."""
    return meaning.value if meaning else ""


@dataclass(frozen=True)
class _Asked:
    """What /completions is asked for."""

    kind: CompletionKind
    repo: str
    number: int | None  # Of the issue or pull request the box is on.
    text: str  # What is typed after `#` or `@`.


def _asked(query: str) -> _Asked | None:
    """As completing.js asks; None when it isn't that."""
    values = parse_qs(query, keep_blank_values=True)
    if not {"kind", "repo"} <= values.keys() <= {"kind", "repo", "number", "q"} or any(len(found) != 1 for found in values.values()):
        return None
    repo, number, text = values["repo"][0], values.get("number", [None])[0], values.get("q", [""])[0]
    if not _REPOSITORY.fullmatch(repo) or (number is not None and not re.fullmatch(r"[1-9][0-9]{0,8}", number)) or len(text) > _COMPLETED_LENGTH or "\0" in text:
        return None
    try:
        kind = CompletionKind(values["kind"][0])
    except ValueError:
        return None
    return _Asked(kind, repo, None if number is None else int(number), text)


def _completions(gh: Gh, asked: _Asked) -> Completions[Person] | Completions[Reference]:
    """Raises FetchError."""
    match asked.kind:
        case CompletionKind.PEOPLE:
            return read_people(gh, asked.repo, asked.number, asked.text, datetime.now(UTC))
        case CompletionKind.REFERENCES:
            return read_references(gh, asked.repo, asked.text)
        case CompletionKind.ASSIGNABLE:
            return read_assignable(gh, asked.repo, asked.text, datetime.now(UTC))


def _saved_completions(app: App, asked: _Asked) -> Completions[Person] | Completions[Reference] | None:
    """What is saved answers when GitHub can't be reached. None when there is nothing of that repository, and for a picker
    of people."""
    if asked.kind is CompletionKind.ASSIGNABLE:
        return None
    items = [*app.saved_issues.of_repository(asked.repo), *app.store.saved_pulls(asked.repo), *app.details.of_repository(asked.repo)]
    found = saved_people(items, asked.number) if asked.kind is CompletionKind.PEOPLE else saved_references(items)
    return found if found.found else None


def _settings_page(app: App) -> str:
    """Asks GitHub which repositories there are. Without its answer, those whose labels were read are listed."""
    choices = app.store.followed.choices()
    try:
        found, problem = offered(app.store.gh, [id for id, choice in choices.by_id.items() if choice.is_followed]), ""
    except FetchError as error:
        found, problem = None, f"GitHub can’t be reached: {error}" if error.is_unreached else str(error)
    return render_settings_page(app.token, app.preferences.shown(), choices, found, problem, app.labels.all_saved() if found is None else [])


def _offered_repositories(store: Store, viewer: str, kept: str) -> list[str]:
    """Those a new issue is offered for: those you follow, also without an open issue, any other with an issue on the
    page, and the one `kept` with an issue you started, if any, as it was saved."""
    saved = store.saved(YOUR_ISSUES)
    unfollowed = {choice.repo for choice in store.followed.choices().by_id.values() if choice.is_followed is False}
    followed = [name for name in (parse_repositories(saved.content) if saved else ()) if name not in unfollowed]
    listed = (item.issue.repo for item in fetched_issues(store, viewer).issues)
    return sorted({name.lower(): name for name in (*listed, *followed, *([kept] if kept else []))}.values(), key=str.lower)


def _new_issue(value: str) -> NewIssue | None:
    """As the form of a new issue sends it: empty, or JSON. Raises ValueError, KeyError or TypeError when it isn't one."""
    issue = new_issue_from(json.loads(value)) if value else None
    if issue and issue.repo and not _REPOSITORY.fullmatch(issue.repo):
        raise ValueError(value)
    return issue


def _edited(value: object) -> Edited:
    """What a page says an edit is of. Raises TypeError when it can't be."""
    if value is None or type(value) is int:
        return value
    raise TypeError(value)


def _edit(value: str, about: Edited) -> Edit | None:
    """As the forms of an issue's page send one: empty, or JSON. Raises ValueError, KeyError or TypeError when it isn't one."""
    return edit_from(json.loads(value), about) if value else None


def _names(value: object) -> tuple[str, ...]:
    """The names of labels, or logins, as a page sends them. Raises TypeError or ValueError when they aren't."""
    if not isinstance(value, list) or not all(isinstance(name, str) for name in value):
        raise TypeError(value)
    if "" in value:  # Nothing is called that, and the address to remove such a label is the one that removes them all.
        raise ValueError(value)
    return tuple(value)


def _view_drafts(all_drafts: Sequence[ItemDrafts], kind: DraftKind, listed: Sequence[str]) -> tuple[dict[str, ItemDrafts], tuple[ItemDrafts, ...]]:
    """What you haven't sent on a view's kind, by URL, and those of them on what isn't among the `listed` URLs."""
    urls = {url.lower(): url for url in listed}  # Drafts can be under other capitals.
    drafts: dict[str, ItemDrafts] = {}
    for its_drafts in all_drafts:
        if its_drafts.kind is kind:
            key = (IssueKey if kind is DraftKind.ISSUE else PullKey)(its_drafts.repo, its_drafts.number)
            drafts[urls.get(key.url.lower(), key.url)] = its_drafts
    return drafts, tuple(drafts[url] for url in drafts.keys() - urls.values())


def _issues(app: App, viewer: str) -> FetchedIssues | None:
    """The issues as last fetched, with the snoozed ones set aside. None until a fetch of both downloads succeeds, unless
    the one that did found some: nothing can't be said to be all there is."""
    fetched = app.issue_snoozes.apply(partial(fetched_issues, app.store, viewer))
    return fetched if fetched.issues or fetched.is_complete else None


def _pull_address(app: App, key: PullKey) -> str:
    """Its review here, unless that would first download the code of a repository that is none of yours: GitHub then."""
    return review_path(key.repo, key.number) if _is_on_a_list(app, key.repo) or app.reviews.has_clone(key.repo) else key.url


def _is_on_a_list(app: App, repo: str) -> bool:
    if not app.store.has_cache():
        return False
    snapshot = app.store.snapshot()
    listed = chain((item.pr.repo for item in snapshot.items), (item.issue.repo for item in fetched_issues(app.store, snapshot.viewer).issues))
    return repo.lower() in map(str.lower, listed)


def _needing_you(store: Store, snoozes: IssueSnoozes) -> set[str]:
    """The ids of the issues that need you."""
    if not store.has_cache():  # It isn't known who you are yet.
        return set()
    fetched = snoozes.apply(partial(fetched_issues, store, store.snapshot().viewer))
    return {item.issue.id for item in fetched.issues if item.section.needs_you}


def _keeping_snoozed(store: Store, snoozes: IssueSnoozes, issue_id: str, read: Callable[[], IssueRead]) -> AbstractContextManager[None]:
    """Around what you do to an issue, as IssueSnoozes.keeping. Without the list, nothing can be told of it."""
    return snoozes.keeping([issue_id], lambda: {issue_id: _triaged_now(store, read())}) if store.has_cache() else nullcontext()


def _triaged_now(store: Store, read: IssueRead) -> TriagedIssue:
    """As the list has it, or else, being closed, as it was just read."""
    viewer = store.snapshot().viewer
    if listed := next((item for item in fetched_issues(store, viewer).issues if item.issue.id == read.id), None):
        return listed
    issue, choices = parse_issue(read.node), store.followed.choices()
    is_followed = read.is_followed(choices)
    return triage_issues((issue,) if is_followed else (), viewer, () if is_followed else (issue,), meanings=choices.meanings)[0]


@contextmanager
def _as_your_doing(app: App, repo_id: str) -> Iterator[None]:
    """Around what you say of a repository's labels, which can move its issues: that is nothing new to you, so it neither
    notifies nor wakes a snoozed one."""
    if not app.store.has_cache():
        yield
        return
    viewer = app.store.snapshot().viewer

    def read() -> dict[str, TriagedIssue]:
        return {item.issue.id: item for item in fetched_issues(app.store, viewer).issues if item.issue.repo_id == repo_id}

    ids = frozenset(read())
    with app.watch.acting_on(ids), app.issue_snoozes.keeping(ids, read):
        yield


def _notifications_problem(notifier: Notifier, config: Config) -> str:
    """Why notifications can't be shown and what to do about it; empty when they can, or are off."""
    if not config.notifications or notifier.problem is None:
        return ""
    return f"{notifier.problem}\nTo do without them, turn them off in Settings."


def _waiting_for_review(app: App) -> list[TriagedPR]:
    """In the page's order."""
    items = set_quiet_aside(app.snoozes.apply(app.store.snapshot).items, datetime.now(UTC))
    return [item for item in items if item.lane is Lane.REVIEW_REQUESTED]


def _following(items: Sequence[TriagedPR], url: str) -> list[TriagedPR]:
    """Those after that one, then those before it."""
    at = next((index for index, item in enumerate(items) if item.pr.url == url), -1)
    return [*items[at + 1 :], *items[: max(at, 0)]]


def _counts(names: Iterable[str], selected: frozenset[str]) -> tuple[tuple[str, int], ...]:
    """How many times each name comes up, sorted by name; the selected ones are listed even when they don't."""
    counts = Counter(names)
    return tuple(sorted(((name, counts[name]) for name in counts.keys() | selected), key=lambda entry: entry[0].lower()))


def _stats(config: Config, snapshot: Snapshot, window: FollowWindow, now: datetime) -> ReviewStats | None:
    history = snapshot.history
    if history is None:
        return None
    share = weekly_share(history.opened, snapshot.viewer, config.reviews_per_pr, now) if history.opened is not None else None
    goals = review_goals(config.daily_review_goal, config.weekly_review_goal, share)
    return review_stats(history.reviewed, history.authored, snapshot.viewer, history.teams, goals, days=window.value, now=now)


def _handler(app: App) -> type[BaseHTTPRequestHandler]:
    allowed_hosts = {f"127.0.0.1:{app.config.port}", f"localhost:{app.config.port}"}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if not self._host_ok():
                return
            url = urlsplit(self.path)
            if url.path == "/status":
                self._status()
            elif url.path == "/triage-labels":
                self._labels_of(parse_qs(url.query).get("repo", [""])[0], _triage_labels)
            elif url.path == "/labels":
                self._labels_of(parse_qs(url.query).get("repo", [""])[0], _labels)
            elif url.path == "/settings/labels":
                values = parse_qs(url.query)
                self._labels_of(values.get("repo", [""])[0], partial(_settings_labels, repo_id=values.get("id", [""])[0]))
            elif url.path == "/completions":
                self._completions(_asked(url.query))
            elif url.path == "/":
                if address := _with_view(url.query):
                    self._redirect(address)
                elif self._cache_ready():
                    self._serve_page(PageQuery.parse(url.query))
            elif url.path == "/rows":
                self._rows(url.query)
            elif (name := url.path.removeprefix("/assets/")) in _ASSET_TYPES:
                self._send(HTTPStatus.OK, f"{_ASSET_TYPES[name]}; charset=utf-8", (ASSETS / name).read_bytes())
            elif match := _REVIEW_PATH.fullmatch(url.path):
                self._review(PullKey(match["repo"], int(match["number"])), match["part"], parse_qs(url.query, errors="surrogateescape"))
            elif (match := _ISSUE_PATH.fullmatch(url.path)) and match["part"] is None:
                self._issue(match["repo"], int(match["number"]))
            elif match and match["part"] == "drafts":
                self._issue_drafts(IssueKey(match["repo"], int(match["number"])))
            elif match := _PULL_PATH.fullmatch(url.path):
                self._redirect(_pull_address(app, PullKey(match["repo"], int(match["number"]))))
            elif url.path == "/new-issue":
                self._new_issue_page(parse_qs(url.query).get("repo", [""])[0])
            elif url.path == "/settings":
                self._settings()
            else:
                self._send(HTTPStatus.NOT_FOUND, "text/plain", b"Not found")

        def _status(self) -> None:
            # Open pages ask every minute: this is also what keeps a page left open up to date.
            refreshing = app.store.refresh_in_background_if_stale()
            _notice_snoozes_over(app)
            stamp = app.store.stamp  # After that: once no fetch runs, what the last one changed counts.
            config = app.config
            if config.notifications and app.notifier.problem:
                app.notifier.check(wait_seconds=2)  # You may have solved it since.
            running = [run.id for run in recent_runs(app.runs_dir, datetime.now(UTC)) if run.is_running]
            self._json(
                HTTPStatus.OK,
                {"refreshing": refreshing, "stamp": stamp, "running": " ".join(running), "problem": _notifications_problem(app.notifier, config)},
            )

        def _cache_ready(self) -> bool:
            """Whether there is something to show; answers the request with why otherwise."""
            if not app.store.has_cache():
                app.store.refresh_page_first()  # Nothing to show yet: waits for the page's searches, not the statistics.
            if app.store.has_cache():
                return True
            unreached = app.store.unreached and f"GitHub can’t be reached: {app.store.unreached}"
            why = "\n".join(filter(None, (unreached, app.store.last_error)))
            body = f"<!doctype html><meta charset=\"utf-8\"><title>gh-tracker</title><h1>Could not fetch from GitHub</h1><pre>{escape(why)}</pre>"
            self._send(HTTPStatus.BAD_GATEWAY, "text/html; charset=utf-8", body.encode())
            return False

        def _review(self, key: PullKey, part: str | None, query: dict[str, list[str]]) -> None:
            if part is not None and self._from_another_site():
                # Its parts are only for its own page: another site's must not make this server fetch code.
                self._send(HTTPStatus.FORBIDDEN, "text/plain", b"Not from this page")
                return
            if not self._cache_ready():
                return
            match part:
                case None:
                    self._page_of_github(HTTPStatus.OK, app.reviews.page(key, app.token))
                case "details":
                    self._answer(partial(app.reviews.details, key))
                case "commits" if (shown := _shown(query)) and "path" in query:
                    self._answer(partial(app.reviews.commits, key, shown, _path(query)))
                case "writer" if (shown := _shown(query)) and "path" in query and (side := _side(query)):
                    self._answer(partial(app.reviews.writer, key, shown, _path(query), side, _number(query, "line")))
                case "findings" if shown := _shown(query):
                    self._json(HTTPStatus.OK, app.reviews.findings(key, shown, query.get("seen", [""])[0]))
                case "became" if shown := _shown(query):
                    self._answer(partial(app.reviews.became, key, shown))
                case "viewed":
                    self._answer(partial(app.reviews.viewed, key))
                case "drafts":
                    self._answer(partial(app.reviews.drafts, key, _shown(query)))
                case "news" if commit := _commit(query, "shown"):
                    app.store.refresh_in_background_if_stale()  # An open review keeps the list up to date too.
                    self._json(HTTPStatus.OK, app.reviews.news(key, commit))
                case "log" if re.fullmatch(r"[1-9]\d{0,18}", job := query.get("job", [""])[0]):
                    self._answer(partial(app.reviews.log, key, int(job)))
                case "merge" if re.fullmatch(r"[0-9a-f]{40}(,[0-9a-f]{40})*", heads := query.get("heads", [""])[0]):
                    self._outcome("form", partial(app.merges.form, key, _heads(heads)))
                case "diff":
                    self._found(key, partial(app.reviews.diff, key, _commit(query, "head"), _picked(query), since_review=query.get("since") == ["review"], whitespace=_whitespace(query), arrangement=_arrangement(query)))
                case "file" if (shown := _shown(query)) and "path" in query:
                    self._found(key, partial(app.reviews.file, key, shown, _arrangement(query), _path(query)))
                case "lines" if (shown := _shown(query)) and "path" in query:
                    self._found(key, partial(app.reviews.lines, key, shown, _arrangement(query), _path(query), _number(query, "from"), _number(query, "count")))
                case "content" if (shown := _shown(query)) and "path" in query and (side := _side(query)):
                    self._content(key, shown, _path(query), side)
                case "search" if (shown := _shown(query)) and (text := query.get("q", [""])[0]) and not set(text) & set("\0\n"):
                    self._found(key, partial(app.reviews.search, key, shown, _arrangement(query), text))
                case _:
                    self._send(HTTPStatus.NOT_FOUND, "text/plain", b"Not found")

        def _issue_drafts(self, key: IssueKey) -> None:
            """What you wrote there and haven't sent, as a review's page gets it."""
            if self._from_another_site():
                self._send(HTTPStatus.FORBIDDEN, "text/plain", b"Not from this page")
                return
            self._answer(lambda: {"texts": dict(app.issues.drafts(key).texts)})

        def _issue(self, repo: str, number: int) -> None:
            # Each time asks GitHub: another site may link here, but not make this server ask by embedding it.
            if self._from_another_site() and self.headers.get("Sec-Fetch-Dest", "document") != "document":
                self._send(HTTPStatus.FORBIDDEN, "text/plain", b"Not from this page")
                return
            try:
                found = app.saved_issues.open(repo, number)
            except FetchError as error:
                status = HTTPStatus.NOT_FOUND if error.status == HTTPStatus.NOT_FOUND else HTTPStatus.BAD_GATEWAY
                self._page_of_github(status, render_issue_problem(repo, number, str(error)))
                return
            copy = None
            if isinstance(found, SavedCopy):
                copy, found = found, found.issue
            if isinstance(found, IsPullRequest):
                self._redirect(_pull_address(app, PullKey(found.repo, found.number)))
                return
            if (found.repo.lower(), found.number) != (repo.lower(), number):  # Renamed or transferred.
                app.drafts.move(repo, number, found.repo, found.number)
                self._redirect(issue_path(found.repo, found.number))
                return
            listed = _issues(app, app.store.snapshot().viewer) if app.store.has_cache() else None
            is_listed = None if listed is None else any(item.issue.url == found.url for item in listed.issues)
            actions, unreadable_prompts = load_actions(app.prompts_dir)
            controls = AgentControls(
                token=app.token,
                actions=actions,
                unreadable=unreadable_prompts,
                agents=tuple(a.name for a in app.config.agents),
                default_agent=app.config.default_agent,
                runs=recent_runs(app.runs_dir, datetime.now(UTC)),
            )
            try:
                drafts, drafts_problem = app.issues.drafts(IssueKey(found.repo, found.number)), ""
            except Unreadable as error:
                drafts, drafts_problem = ItemDrafts(found.repo, found.number), str(error)
            self._page_of_github(HTTPStatus.OK, render_issue_page(found, is_listed, controls, drafts, drafts_problem, copy))

        def _settings(self) -> None:
            # Each time asks GitHub: another site may link here, but not make this server ask by embedding it.
            if self._from_another_site() and self.headers.get("Sec-Fetch-Dest", "document") != "document":
                self._send(HTTPStatus.FORBIDDEN, "text/plain", b"Not from this page")
                return
            self._page_of_github(HTTPStatus.OK, _settings_page(app))

        def _set_preference(self) -> None:
            """Writes a setting in config.env, and uses it from then on."""
            try:
                request = self._request()
                preference, typed, stamp = Preference(request["name"]), request["value"], request["stamp"]
                if not isinstance(typed, str) or not isinstance(stamp, str):
                    raise TypeError(request)
            except (ValueError, KeyError, TypeError):
                self._json(HTTPStatus.BAD_REQUEST, {"error": "Malformed request"})
                return
            try:
                self._json(HTTPStatus.OK, asdict(app.preferences.save(preference, typed, stamp)))
            except NotSaved as error:
                self._json(HTTPStatus.CONFLICT, {"error": str(error)})

        def _follow(self) -> None:
            """Saves what you say of following a repository that the settings page lists."""
            try:
                request = self._request()
                repo_id, repo, is_followed = str(request["id"]), str(request["name"]), request["followed"]
                if not re.fullmatch(r"\S{1,200}", repo_id) or not _REPOSITORY.fullmatch(repo) or not isinstance(is_followed, bool):
                    raise ValueError(request)
            except (ValueError, KeyError, TypeError):
                self._json(HTTPStatus.BAD_REQUEST, {"error": "Malformed request"})
                return
            self._choose(repo_id, repo, is_followed)

        def _say_meaning(self, *, is_forgotten: bool) -> None:
            """Saves what you say a label of a repository means, empty for nothing; or, when `is_forgotten`, drops what you
            said of one."""
            try:
                request = self._request()
                repo_id, repo, label = str(request["id"]), str(request["name"]), request["label"]
                if not re.fullmatch(r"\S{1,200}", repo_id) or not _REPOSITORY.fullmatch(repo) or not isinstance(label, str) or not label:
                    raise ValueError(request)
                if is_forgotten:
                    meaning = Meaning.by_name(label)
                else:
                    meaning = None if request["meaning"] == "" else Meaning(request["meaning"])
            except (ValueError, KeyError, TypeError):
                self._json(HTTPStatus.BAD_REQUEST, {"error": "Malformed request"})
                return
            with _as_your_doing(app, repo_id):
                app.store.followed.say(repo_id, repo, label, meaning)
                app.store.mark_changed()  # Its issues move at once, without a fetch.
            self._json(HTTPStatus.OK, {})

        def _add_repository(self) -> None:
            """Follows the repository you name, once GitHub says that it can be."""
            try:
                typed = str(self._request()["repository"])
            except (ValueError, KeyError, TypeError):
                self._json(HTTPStatus.BAD_REQUEST, {"error": "Malformed request"})
                return
            repo = typed_repository(typed)
            if repo is None:
                self._json(HTTPStatus.CONFLICT, {"error": f"“{typed.strip()}” isn’t a repository: write owner/name, or its address on GitHub."})
                return
            try:
                found = named(app.store.gh, repo)
            except FetchError as error:
                why = f"GitHub can’t be reached: {error}" if error.is_unreached else f"{repo} can’t be read: {error}"
                self._json(HTTPStatus.BAD_GATEWAY, {"error": why})
                return
            if found.is_archived:
                self._json(HTTPStatus.CONFLICT, {"error": f"{found.name} is archived, so it can’t be followed."})
            elif not found.has_issues:
                self._json(HTTPStatus.CONFLICT, {"error": f"{found.name} has its issues turned off, so it can’t be followed."})
            else:
                self._choose(found.id, found.name, True)

        def _choose(self, repo_id: str, repo: str, is_followed: bool) -> None:
            app.store.followed.choose(repo_id, repo, is_followed)
            app.store.mark_changed()  # Those of one you stop following leave the list at once.
            app.store.fetch_again()
            self._json(HTTPStatus.OK, {})

        def _new_issue_page(self, picked: str) -> None:
            """`picked` is the repository the address names, which doesn't replace the one of an issue you started."""
            if not self._cache_ready():
                return
            try:
                written, drafts_problem = app.issues.new_issue(), ""
            except Unreadable as error:
                written, drafts_problem = None, str(error)
            kept = written.repo if written else ""
            repositories = _offered_repositories(app.store, app.store.snapshot().viewer, kept)
            picked = kept or picked
            picked = next((name for name in repositories if name.lower() == picked.lower()), "")
            self._page_of_github(HTTPStatus.OK, render_new_issue_page(app.token, repositories, picked, written, drafts_problem))

        def _labels_of(self, repo: str, read: Callable[[App, str], dict[str, Any]]) -> None:
            """The labels of a repository, as `read` gives them."""
            # Each time asks GitHub: only for gh-tracker's own pages.
            if self._from_another_site():
                self._send(HTTPStatus.FORBIDDEN, "text/plain", b"Not from this page")
            elif not _REPOSITORY.fullmatch(repo):
                self._json(HTTPStatus.BAD_REQUEST, {"error": "Malformed request"})
            else:
                try:
                    answer = read(app, repo)
                except FetchError as error:
                    self._json(HTTPStatus.BAD_GATEWAY, {"error": str(error)})
                else:
                    self._json(HTTPStatus.OK, answer)

        def _completions(self, asked: _Asked | None) -> None:
            # Each time asks GitHub: only for gh-tracker's own pages.
            if self._from_another_site():
                self._send(HTTPStatus.FORBIDDEN, "text/plain", b"Not from this page")
            elif asked is None:
                self._json(HTTPStatus.BAD_REQUEST, {"error": "Malformed request"})
            else:
                is_saved = False
                try:
                    completions = _completions(app.store.gh, asked)
                except FetchError as error:
                    saved = _saved_completions(app, asked) if error.is_unreached else None
                    if saved is None:
                        self._json(HTTPStatus.BAD_GATEWAY, {"error": str(error)})
                        return
                    completions, is_saved = saved, True
                answer = {"found": [asdict(one) for one in completions.found], "isAll": completions.is_all}
                self._json(HTTPStatus.OK, answer | ({"isSaved": True} if is_saved else {}))

        def _redirect(self, address: str) -> None:
            self._send(HTTPStatus.FOUND, "text/plain", b"", {"Location": address})

        def _page_of_github(self, status: HTTPStatus, html: str, inline: Sequence[str] = ()) -> None:
            """A page that shows what GitHub rendered: only gh-tracker's own scripts run there, and images only come from
            GitHub's servers. `inline` are the scripts in the page itself, as the list's: its styles are there too."""
            assets = f"http://{self.headers['Host']}/assets/"
            own = "".join(f" 'sha256-{b64encode(sha256(script.encode()).digest()).decode()}'" for script in inline)
            styles = f"{assets} 'unsafe-inline'" if inline else assets
            policy = (
                f"default-src 'none'; script-src {assets}{own}; style-src {styles}; connect-src 'self'; img-src 'self' {_GITHUB_IMAGES}; "
                f"media-src {_GITHUB_IMAGES}; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
            )
            self._send(status, "text/html; charset=utf-8", html.encode(), {"Content-Security-Policy": policy})

        def _answer(self, read: Callable[[], dict[str, Any]]) -> None:
            try:
                self._json(HTTPStatus.OK, read())
            except (ReviewError, Unreadable) as error:
                self._json(HTTPStatus.BAD_GATEWAY, {"error": str(error)})

        def _found(self, key: PullKey, read: Callable[[], str | None]) -> None:
            """Answers with a part of the diff, which may not be there."""
            try:
                html = read()
            except ReviewError as error:
                self._html_part(HTTPStatus.BAD_GATEWAY, app.reviews.problem(key, error))
            else:
                self._html_part(HTTPStatus.NOT_FOUND if html is None else HTTPStatus.OK, html or "Not in this diff")

        def _content(self, key: PullKey, shown: Shown, path: str, side: Side) -> None:
            """A file as it is in the pull request: an image, which runs nothing, or a download."""
            try:
                found = app.reviews.content(key, shown, path, side)
            except ReviewError as error:
                self._send(HTTPStatus.BAD_GATEWAY, "text/plain; charset=utf-8", str(error).encode())
                return
            if found is None:
                self._send(HTTPStatus.NOT_FOUND, "text/plain", b"Not in this diff")
                return
            name, body = found
            headers = {"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox"}
            if (kind := image_type(name)) is None:
                headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(shown_path(name.rpartition('/')[2]), safe='')}"
            self._send(HTTPStatus.OK, kind or "application/octet-stream", body, headers)

        def _html_part(self, status: HTTPStatus, html: str) -> None:
            """A part of the review page: opened by itself, it runs and loads nothing."""
            self._send(status, "text/html; charset=utf-8", html.encode(), {"Content-Security-Policy": "default-src 'none'; sandbox"})

        def _serve_page(self, query: PageQuery) -> None:
            """Requires _cache_ready()."""
            refreshing = app.store.refresh_in_background_if_stale()
            self._page_of_github(HTTPStatus.OK, _page(app, query, refreshing, _now()), inline=scripts())

        def _rows(self, query: str) -> None:
            """Those a page left out of one of its sections: its filters are in the address, as the page's were."""
            values = parse_qs(query)
            section, stamp, at = (values.get(name, [""])[0] for name in ("section", "stamp", "at"))
            picked = PageQuery.parse(query)
            if section not in _section_ids(picked.view) or (now := _moment(at)) is None:
                self._json(HTTPStatus.BAD_REQUEST, {"error": "Malformed request"})
                return
            rows = _left_out(app, picked, section, stamp, now)
            self._json(HTTPStatus.OK, {"isStale": True} if rows is None else {"rows": rows})

        def do_POST(self) -> None:
            if not self._host_ok():
                return
            address = urlsplit(self.path)
            if not hmac.compare_digest(self.headers.get(TOKEN_HEADER, ""), app.token):
                if address.path == "/upload":
                    self._drain()  # The page can then read the answer.
                self._json(HTTPStatus.FORBIDDEN, {"error": "Stale page: reload it and try again."})
                return
            if self.path == "/refresh":
                app.store.refresh()  # Whatever failed is shown in the page, which reloads.
                self._json(HTTPStatus.OK, {})
                return
            if self.path == "/new-action":
                self._new_action()
                return
            if self.path == "/preview":
                self._preview()
                return
            if self.path == "/settings/follow":
                self._follow()
                return
            if self.path == "/settings/preference":
                self._set_preference()
                return
            if self.path == "/settings/add":
                self._add_repository()
                return
            if self.path in ("/settings/label", "/settings/forget-label"):
                self._say_meaning(is_forgotten=self.path == "/settings/forget-label")
                return
            if address.path == "/upload":
                self._upload(parse_qs(address.query))
                return
            if match := _NEW_ISSUE_PATH.fullmatch(self.path):
                self._new_issue_action(match["part"])
                return
            review, issue = _REVIEW_PATH.fullmatch(self.path), _ISSUE_PATH.fullmatch(self.path)
            if match := review or issue:
                try:
                    request = self._request()
                    repo, number = match["repo"], int(match["number"])
                    act = self._review_action(PullKey(repo, number), match["part"], request) if review else self._issue_action(IssueKey(repo, number), match["part"], request)
                except (ValueError, KeyError, TypeError):
                    self._json(HTTPStatus.BAD_REQUEST, {"error": "Malformed request"})
                else:
                    try:
                        act()
                    except Unreadable as error:  # Your drafts, which are read before anything is sent.
                        self._json(HTTPStatus.CONFLICT, {"error": str(error)})
                return
            handle = {"/launch": self._launch, "/snooze": self._snooze, "/wake": self._wake, "/ask-again": self._ask_again}.get(self.path)
            if handle is None:
                self._json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                return
            try:
                request = self._request()
                url = str(request["url"])
            except (ValueError, KeyError, TypeError):
                self._json(HTTPStatus.BAD_REQUEST, {"error": "Malformed request"})
                return
            if self.path == "/launch" and (issue := _ISSUE_URL.fullmatch(url)):
                self._launch_on_issue(url, issue["repo"], int(issue["number"]), request)
                return
            item = app.store.snapshot().find(url) if app.store.has_cache() else None
            if item is not None:
                handle(item, request)
                return
            of_issue = {"/snooze": self._snooze_issue, "/wake": self._wake_issue}.get(self.path)
            if of_issue and app.store.has_cache():
                fetched = fetched_issues(app.store, app.store.snapshot().viewer)
                if fetched_issue := next((one for one in fetched.issues if one.issue.url == url), None):
                    of_issue(fetched_issue, fetched, request)
                    return
            kind = "issue" if _ISSUE_URL.fullmatch(url) else "pull request"
            self._json(HTTPStatus.NOT_FOUND, {"error": f"Unknown {kind}: reload the page."})

        def _review_action(self, key: PullKey, part: str | None, request: dict[str, Any]) -> Callable[[], None]:
            """What a review page asks to do. Raises ValueError, KeyError or TypeError when the request is malformed."""
            match part:
                case "draft":
                    return partial(self._save_draft, key, _hex(request["id"], 32), _whole(request), _file(request), span_from(request["lines"]), str(request["body"]), _was(request))
                case "text":
                    return partial(self._save_text, key, _id(request["about"]), str(request["body"]), _was(request))
                case "finding":
                    return partial(self._change, partial(app.reviews.handle_finding, key, _hex(request["handled"], 32)))
                case "reply":
                    return partial(self._change, partial(app.reviews.reply, key, _id(request["thread"]), int(request["comment"]), str(request["body"]), _was(request)))
                case "comment":
                    return partial(self._change, partial(app.reviews.comment, key, str(request["body"]), _was(request)))
                case "assignees" | "reviewers":
                    which = PeopleList.ASSIGNEES if part == "assignees" else PeopleList.REVIEWERS
                    return partial(self._change, partial(app.reviews.change_people, key, which, _names(request["add"]), _names(request["remove"])))
                case "viewed":
                    return partial(self._change, partial(app.reviews.mark_viewed, key, _file(request), request["viewed"] is True))
                case "resolve":
                    return partial(self._change, partial(app.reviews.resolve, key, _id(request["thread"]), request["resolved"] is True))
                case "rerun":
                    return partial(self._outcome, "problem", partial(app.reviews.rerun, key))
                case "merge":
                    return partial(self._outcome, "problem", partial(app.merges.merge, key, _heads(str(request["heads"])), _pulls(str(request["above"])), str(request["base"]), MergeMethod(request["method"]), request["deleteBranches"] is True))
                case "base":
                    return partial(self._change, partial(app.merges.change_base, key, str(request["from"]), str(request["to"])))
                case "send":
                    return partial(self._send_review, key, Verdict(request["verdict"]), str(request["summary"]), _texts(request["comments"]), _was(request), _whole(request), request.get("despiteNewCommits") is True)
                case _:
                    return partial(self._json, HTTPStatus.NOT_FOUND, {"error": "Not found"})

        def _issue_action(self, key: IssueKey, part: str | None, request: dict[str, Any]) -> Callable[[], None]:
            """What an issue's page asks to do. Raises ValueError, KeyError or TypeError when the request is malformed."""
            match part:
                case "text":
                    return partial(self._change, partial(app.issues.save_text, key, str(request["title"]), str(request["body"]), _was(request)))
                case "comment":
                    return partial(self._change, partial(app.issues.comment, key, str(request["title"]), str(request["body"]), _was(request)))
                case "edit" | "save":
                    about = _edited(request["comment"])
                    edit, was = _edit(str(request["body"]), about), [_edit(text, about) for text in _was(request)]
                    act = app.issues.save_edit if part == "edit" else app.issues.edit
                    return partial(self._change, partial(act, key, str(request["title"]), about, edit, was))
                case "close":
                    return partial(self._close_issue, partial(app.issues.close, key, str(request["title"]), CloseReason(request["reason"]), str(request["body"]), _was(request)))
                case "reopen":
                    return partial(self._change, partial(app.issues.reopen, key))
                case "status":
                    return partial(self._change, partial(app.issues.set_status, key, _id(request["status"]), str(request["duplicate"])))
                case "triage":
                    return partial(self._change, partial(app.issues.set_triage_label, key, Meaning(request["label"])))
                case "labels":
                    return partial(self._change, partial(app.issues.change_labels, key, _names(request["add"]), _names(request["remove"])))
                case "assign":
                    return partial(self._change, partial(app.issues.assign_yourself, key, request["assigned"] is True))
                case "assignees":
                    return partial(self._change, partial(app.issues.change_assignees, key, _names(request["add"]), _names(request["remove"])))
                case _:
                    return partial(self._json, HTTPStatus.NOT_FOUND, {"error": "Not found"})

        def _preview(self) -> None:
            """How GitHub shows a Markdown text of that repository, or of none yet. It posts nothing."""
            try:
                request = self._request()
                repo, text = str(request["repo"]), str(request["text"])
                if repo and not _REPOSITORY.fullmatch(repo):
                    raise ValueError(repo)
            except (ValueError, KeyError, TypeError):
                self._json(HTTPStatus.BAD_REQUEST, {"error": "Malformed request"})
                return
            try:
                html = render_markdown(app.store.gh, repo, text)
            except FetchError as error:
                if error.is_refusal:
                    self._json(HTTPStatus.CONFLICT, {"error": f"GitHub refused it: {error}"})
                else:
                    self._json(HTTPStatus.BAD_GATEWAY, {"error": f"GitHub didn’t answer: {error}"})
            else:
                self._json(HTTPStatus.OK, {"html": github_html(html)})

        def _upload(self, query: dict[str, list[str]]) -> None:
            """Sends the file that the body holds to GitHub, for a repository, and answers with its Markdown. It is on
            disk only meanwhile."""
            repo, name = query.get("repo", [""])[0], label(query.get("name", [""])[0])
            media = MediaType.of(name)
            if not _REPOSITORY.fullmatch(repo) or not self._length():
                self._drain()
                self._json(HTTPStatus.BAD_REQUEST, {"error": "Malformed request"})
            elif media is None or self._length() > media.kind.value:
                self._drain()
                self._json(HTTPStatus.CONFLICT, {"error": TAKEN})
            else:
                with tempfile.NamedTemporaryFile(prefix="gh-tracker-") as file:
                    if not self._receive(file):
                        return  # The page is gone: half a file isn't sent.
                    try:
                        status, answer = HTTPStatus.OK, {"markdown": upload(app.store.gh, repo, name, media, Path(file.name)), "isBlock": media.kind is MediaKind.VIDEO}
                    except NotUploaded as error:
                        status, answer = HTTPStatus.CONFLICT, {"error": str(error)}
                self._json(status, answer)  # Once the file is gone.

        def _from_another_site(self) -> bool:
            """Whether the browser says that a page of another site makes the request."""
            return self.headers.get("Sec-Fetch-Site", "none") not in ("same-origin", "none")

        def _request(self) -> Any:
            """What the body says, in JSON. Raises ValueError."""
            return json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))

        def _length(self) -> int:
            """Of the request's body; 0 when it doesn't say."""
            value = self.headers.get("Content-Length", "")
            return int(value) if re.fullmatch(r"[0-9]{1,15}", value) else 0

        def _body(self) -> Iterator[bytes]:
            left = self._length()
            while left and (chunk := self.rfile.read(min(left, _CHUNK))):
                left -= len(chunk)
                yield chunk

        def _drain(self) -> None:
            """Reads the body and drops it: a browser that is still sending it doesn't see the answer."""
            for _ in self._body():
                pass

        def _receive(self, file: IO[bytes]) -> bool:
            """Writes the body there. Returns whether all of it came."""
            received = sum(file.write(chunk) for chunk in self._body())
            file.flush()
            return received == self._length()

        def _new_issue_action(self, part: str) -> None:
            """What the form of a new issue asks to do."""
            try:
                request = self._request()
                issue, was = _new_issue(str(request["body"])), [_new_issue(text) for text in _was(request)]
                labels = () if part == "text" else _names(request["labels"])
            except (ValueError, KeyError, TypeError):
                self._json(HTTPStatus.BAD_REQUEST, {"error": "Malformed request"})
                return
            if not app.store.has_cache():
                self._json(HTTPStatus.CONFLICT, {"error": "Reload the page."})
                return
            try:
                if part == "text":
                    self._change(partial(app.issues.save_new_issue, issue, was))
                    return
                try:
                    created, problem = app.issues.create(issue, was, labels)
                except NotSent as error:
                    self._json(HTTPStatus.CONFLICT, {"error": error.reason})
                else:
                    self._json(HTTPStatus.OK, {"address": issue_path(created.repo, created.number)} | ({"problem": problem} if problem else {}))
            except Unreadable as error:
                self._json(HTTPStatus.CONFLICT, {"error": str(error)})

        def _close_issue(self, close: Callable[[], None]) -> None:
            """Like _change, and says when your comment was sent all the same: the page then empties it."""
            try:
                close()
            except NotSent as error:
                self._json(HTTPStatus.CONFLICT, {"error": error.reason} | ({"isCommentSent": True} if isinstance(error, NotClosed) else {}))
            else:
                self._json(HTTPStatus.OK, {})

        def _save_draft(self, key: PullKey, id: str, shown: Shown, path: str, span: Span | None, body: str, was: list[str]) -> None:
            try:
                self._json(HTTPStatus.OK, app.reviews.save_draft(key, id, shown, path, span, body, was))
            except ReviewError as error:
                self._json(HTTPStatus.CONFLICT, {"error": str(error)})

        def _save_text(self, key: PullKey, about: str, text: str, was: list[str]) -> None:
            try:
                app.reviews.save_text(key, about, text, was)
            except ReviewError as error:
                self._json(HTTPStatus.CONFLICT, {"error": str(error)})
            else:
                self._json(HTTPStatus.OK, {})

        def _change(self, change: Callable[[], None]) -> None:
            try:
                change()
            except NotSent as error:
                # With what GitHub has now, when your edit would have replaced something else.
                self._json(HTTPStatus.CONFLICT, {"error": error.reason} | ({"now": wording_json(error.now)} if isinstance(error, NotReplaced) else {}))
            else:
                self._json(HTTPStatus.OK, {})

        def _outcome(self, name: str, act: Callable[[], str | None]) -> None:
            """Answers with what it returns, under that name."""
            try:
                self._json(HTTPStatus.OK, {name: act()})
            except NotSent as error:
                self._json(HTTPStatus.CONFLICT, {"error": error.reason})

        def _send_review(self, key: PullKey, verdict: Verdict, summary: str, seen: dict[str, str], was: list[str], shown: Shown, despite_new_commits: bool) -> None:
            """Sends a review to GitHub, and answers with the next pull request that waits for yours."""
            order = _waiting_for_review(app)  # Before this one leaves it.
            try:
                app.reviews.send(key, verdict, summary, seen, was, shown, despite_new_commits)
            except NotSent as error:
                self._json(HTTPStatus.CONFLICT, {"error": error.reason, "pending": error.pending_url, "head": error.new_head, "isStale": error.is_stale})
                return
            following = next((item for item in _following(order, key.url) if item.pr.url in {left.pr.url for left in _waiting_for_review(app)}), None)
            self._json(HTTPStatus.OK, {"next": {"title": following.pr.title, "address": review_path(following.pr.repo, following.pr.number)} if following else None})

        def _new_action(self) -> None:
            """Creates a prompt file, and opens it for you to write the prompt."""
            try:
                request = self._request()
                name = str(request["name"])
                target = Target(request.get("for", Target.PULL_REQUEST.value))
            except (ValueError, KeyError, TypeError):
                self._json(HTTPStatus.BAD_REQUEST, {"error": "Malformed request"})
                return
            try:
                action = create_action(name, app.prompts_dir, target)
            except NotCreated as e:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
                return
            app.store.mark_changed()  # Its menus are on every row.
            message = f"Created {action.path}. Write its prompt there."
            try:
                open_in_editor(action.path)
            except LaunchError as e:
                message = f"Created “{action.label}”. {e}"
            self._json(HTTPStatus.OK, {"id": action.id, "label": action.label, "message": message})

        def _launch(self, item: TriagedPR, request: dict[str, Any]) -> None:
            self._start_agent(Target.PULL_REQUEST, lambda: (Subject.of_pull(item), app.reviews.workdir(item)), request)

        def _launch_on_issue(self, url: str, repo: str, number: int, request: dict[str, Any]) -> None:
            """On your list or not: what the prompt says of it comes from the list, or else from GitHub, never from the
            page."""

            def prepare() -> tuple[Subject, Path]:
                issues = fetched_issues(app.store, app.store.snapshot().viewer).issues if app.store.has_cache() else ()
                listed = next((item for item in issues if item.issue.url == url), None)
                if listed:
                    subject = Subject.of_issue(listed.issue, listed.section.title)
                else:
                    found = read_issue(app.store.gh, repo, number)
                    if isinstance(found, IsPullRequest):
                        raise LaunchError(f"{found.repo}#{found.number} is a pull request, not an issue.")
                    subject = Subject.of_issue(found, "Not on your list")
                return subject, app.worktrees.default_workdir(subject.repo, subject.number)

            self._start_agent(Target.ISSUE, prepare, request)

        def _start_agent(self, target: Target, prepare: Callable[[], tuple[Subject, Path]], request: dict[str, Any]) -> None:
            """Starts what the request names on what `prepare` gives, with the folder to work in. It raises LaunchError,
            GitError or FetchError."""
            action = next((a for a in load_actions(app.prompts_dir)[0] if a.id == request.get("action")), None)
            agent = app.config.agent(str(request.get("agent")))
            if action is None or agent is None:
                self._json(HTTPStatus.NOT_FOUND, {"error": f"Unknown {'action' if action is None else 'agent'}: reload the page."})
                return
            if action.target is not target:
                self._json(HTTPStatus.BAD_REQUEST, {"error": f"“{action.label}” isn’t an action for {target.value}s."})
                return
            try:
                subject, workdir = prepare()
                try:
                    launch(action, agent, subject, workdir, app.runs_dir)
                except Exception:
                    app.worktrees.discard(workdir)
                    raise
            except (LaunchError, GitError, FetchError) as e:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
                return
            message = f"{action.label}: started {agent.name} on #{subject.number} in {workdir}"
            self._json(HTTPStatus.OK, {"message": message})

        def _snooze(self, item: TriagedPR, request: dict[str, Any]) -> None:
            try:
                shown, until = Snoozed.read(self._shown(request)), _until(request)
            except ValueError:
                self._stale()
                return
            except TooLate as error:
                self._json(HTTPStatus.CONFLICT, {"error": str(error)})
                return
            with app.watch.acting_on([item.pr.id]):
                snapshot = app.store.snapshot()
                app.snoozes.snooze(item, shown, until, snapshot.items if snapshot.is_complete and app.store.brought_everything else None)
            app.store.mark_changed()
            self._json(HTTPStatus.OK, {})

        def _wake(self, item: TriagedPR, request: dict[str, Any]) -> None:
            with app.watch.acting_on([item.pr.id]):
                app.snoozes.wake(item)
            app.store.mark_changed()
            self._json(HTTPStatus.OK, {})

        def _snooze_issue(self, item: TriagedIssue, fetched: FetchedIssues, request: dict[str, Any]) -> None:
            try:
                shown, until = SnoozedIssue.read(self._shown(request)), _until(request)
            except ValueError:
                self._stale()
                return
            except TooLate as error:
                self._json(HTTPStatus.CONFLICT, {"error": str(error)})
                return
            with app.watch.acting_on([item.issue.id]):
                app.issue_snoozes.snooze(item, shown, until, fetched.issues if fetched.is_complete and app.store.brought_everything else None)
            app.store.mark_changed()
            self._json(HTTPStatus.OK, {})

        def _wake_issue(self, item: TriagedIssue, fetched: FetchedIssues, request: dict[str, Any]) -> None:
            with app.watch.acting_on([item.issue.id]):
                app.issue_snoozes.wake(item)
            app.store.mark_changed()
            self._json(HTTPStatus.OK, {})

        def _ask_again(self, item: TriagedPR, request: dict[str, Any]) -> None:
            """Asks for another review the reviewers the button named, unless they've been asked or have reviewed since."""
            try:
                named = self._shown(request)
            except ValueError:
                named = None
            if not isinstance(named, list) or not all(isinstance(login, str) for login in named):
                self._stale()
                return
            try:
                app.store.reread([item.pr.id])
                current = app.store.snapshot().find(item.pr.url)
                logins = [login for login in (current.ask_again if current else ()) if login in named]
                if not logins:
                    self._json(HTTPStatus.CONFLICT, {"error": "Nobody left to ask: this changed on GitHub since. Reload the page."})
                    return
            except FetchError as e:
                self._json(HTTPStatus.BAD_GATEWAY, {"error": f"GitHub can’t be reached: {e}"})
                return
            self._change(partial(app.reviews.ask_again, item, logins))

        def _shown(self, request: dict[str, Any]) -> Any:
            """What the row showed, as its button says. Raises ValueError."""
            try:
                return json.loads(request["shown"])
            except (KeyError, TypeError, RecursionError) as error:
                raise ValueError(request) from error

        def _stale(self) -> None:
            """The page doesn't say what it shows, as this version's does."""
            self._json(HTTPStatus.BAD_REQUEST, {"error": "Stale page: reload it and try again."})

        def _host_ok(self) -> bool:
            # Rejects DNS-rebinding attacks, where another site's name resolves to 127.0.0.1.
            if self.headers.get("Host") in allowed_hosts:
                return True
            self._send(HTTPStatus.MISDIRECTED_REQUEST, "text/plain", b"Unexpected Host header")
            return False

        def _json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
            self._send(status, "application/json", json.dumps(payload).encode())

        def _send(self, status: HTTPStatus, content_type: str, body: bytes, headers: Mapping[str, str] | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            # In another site's frame, your clicks could be led to a button that merges.
            for name, value in ({"Content-Security-Policy": "frame-ancestors 'none'"} | dict(headers or {})).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

    return Handler
