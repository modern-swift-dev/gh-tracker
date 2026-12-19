"""A local web server for the page: cached data, a refresh button and actions that launch agents."""

from __future__ import annotations

import hmac
import json
import secrets
import socketserver
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from html import escape
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .config import ROOT, Config, load_actions
from .github import Store
from .launch import LaunchError, launch
from .render import Controls, render_page
from .stats import Goals, review_stats
from .triage import FollowWindow, View, by_authors, in_repositories, within_window

BUILD_DIR = ROOT / "build"
TOKEN_HEADER = "X-GHT-Token"


@dataclass(frozen=True)
class App:
    config: Config
    store: Store
    # Sent with every POST. Other web pages cannot read it or set the header, so they
    # cannot make this server refresh or launch agents on your behalf.
    token: str


class LocalServer(ThreadingHTTPServer):
    def server_bind(self) -> None:
        # HTTPServer looks up the host's name, which can hang for half a minute on macOS. Nothing uses it.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "localhost", self.server_address[1]


def serve(config: Config) -> None:
    store = Store(BUILD_DIR, ROOT / "queries", config.cache_ttl_seconds)
    app = App(config=config, store=store, token=secrets.token_urlsafe(24))
    server = LocalServer(("127.0.0.1", config.port), _handler(app))
    print(f"Serving on http://127.0.0.1:{config.port} (Ctrl-C to stop)", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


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


def _handler(app: App) -> type[BaseHTTPRequestHandler]:
    allowed_hosts = {f"127.0.0.1:{app.config.port}", f"localhost:{app.config.port}"}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if not self._host_ok():
                return
            url = urlsplit(self.path)
            if url.path == "/status":
                # Open pages ask every minute: this is also what keeps a page left open up to date.
                refreshing = app.store.refresh_in_background_if_stale()
                fetched_at = app.store.fetched_at()
                self._json(HTTPStatus.OK, {"refreshing": refreshing, "fetched_at": fetched_at.isoformat() if fetched_at else None})
                return
            if url.path != "/":
                self._send(HTTPStatus.NOT_FOUND, "text/plain", b"Not found")
                return
            query = parse_qs(url.query)
            window = _follow_window(query.get("days", [""])[0])
            repos = frozenset(query.get("repo", []))
            authors = frozenset(query.get("author", []))
            view = _view(query.get("view", [""])[0])
            if not app.store.has_cache():
                app.store.refresh_page_first()  # Nothing to show yet: waits for the page's searches, not the statistics.
            if not app.store.has_cache():
                body = f"<!doctype html><title>PR tracker</title><h1>Could not fetch from GitHub</h1><pre>{escape(app.store.last_error or '')}</pre>"
                self._send(HTTPStatus.BAD_GATEWAY, "text/html; charset=utf-8", body.encode())
                return
            refreshing = app.store.refresh_in_background_if_stale()
            snapshot = app.store.snapshot()
            now = datetime.now(UTC)
            windowed = within_window(snapshot.items, window, now)
            in_view = [item for item in windowed if item.lane.view is view]
            picked = by_authors(in_repositories(windowed, repos), authors)
            needs_you = Counter(item.lane.view for item in picked if item.lane.needs_you)
            # Every repository in this view, with its pull request count by the picked authors, plus any picked one that has none now.
            counts = Counter(item.pr.repo for item in by_authors(in_view, authors))
            for repo in repos:
                counts.setdefault(repo, 0)
            # Likewise every author, on My Reviews only, counted in the picked repositories.
            author_counts: Counter[str] = Counter()
            if view is View.MY_REVIEWS:
                author_counts.update(item.pr.author_login for item in in_repositories(in_view, repos))
                for author in authors:
                    author_counts.setdefault(author, 0)
            controls = Controls(
                token=app.token,
                actions=load_actions(),
                agents=tuple(a.name for a in app.config.agents),
                default_agent=app.config.default_agent,
                error=app.store.last_error,
                refreshing=refreshing,
                cache_ttl_seconds=app.config.cache_ttl_seconds,
                follow_window=window,
                repositories=tuple(sorted(counts.items(), key=lambda entry: entry[0].lower())),
                selected_repos=repos,
                authors=tuple(sorted(author_counts.items(), key=lambda entry: entry[0].lower())),
                selected_authors=authors,
                view=view,
                review_target=timedelta(hours=app.config.review_target_hours),
                now=now,
                needs_you=dict(needs_you),
            )
            history = snapshot.history
            stats = (
                review_stats(
                    history.reviewed,
                    history.authored,
                    snapshot.viewer,
                    history.teams,
                    Goals(per_workday=app.config.daily_review_goal, per_workweek=app.config.weekly_review_goal),
                    days=window.value,
                    now=now,
                )
                if history
                else None
            )
            page = render_page([item for item in picked if item.lane.view is view], snapshot.viewer, snapshot.fetched_at, controls, stats)
            self._send(HTTPStatus.OK, "text/html; charset=utf-8", page.encode())

        def do_POST(self) -> None:
            if not self._host_ok():
                return
            if not hmac.compare_digest(self.headers.get(TOKEN_HEADER, ""), app.token):
                self._json(HTTPStatus.FORBIDDEN, {"error": "Stale page: reload it and try again."})
                return
            if self.path == "/refresh":
                app.store.refresh()  # Whatever failed is shown in the page, which reloads.
                self._json(HTTPStatus.OK, {})
            elif self.path == "/launch":
                self._launch()
            else:
                self._json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

        def _launch(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            try:
                request = json.loads(self.rfile.read(length))
                action_id, agent_name, url = str(request["action"]), str(request["agent"]), str(request["url"])
            except (ValueError, KeyError, TypeError):
                self._json(HTTPStatus.BAD_REQUEST, {"error": "Malformed request"})
                return
            action = next((a for a in load_actions() if a.id == action_id), None)
            agent = app.config.agent(agent_name)
            item = app.store.snapshot().find(url)
            if action is None or agent is None or item is None:
                missing = "action" if action is None else "agent" if agent is None else "pull request"
                self._json(HTTPStatus.NOT_FOUND, {"error": f"Unknown {missing}: reload the page."})
                return
            try:
                workdir = launch(action, agent, item, app.config.workdir_template, BUILD_DIR / "runs")
            except LaunchError as e:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
                return
            message = f"{action.label}: started {agent.name} on #{item.pr.number} in {workdir}"
            self._json(HTTPStatus.OK, {"message": message})

        def _host_ok(self) -> bool:
            # Rejects DNS-rebinding attacks, where another site's name resolves to 127.0.0.1.
            if self.headers.get("Host") in allowed_hosts:
                return True
            self._send(HTTPStatus.MISDIRECTED_REQUEST, "text/plain", b"Unexpected Host header")
            return False

        def _json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
            self._send(status, "application/json", json.dumps(payload).encode())

        def _send(self, status: HTTPStatus, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

    return Handler
