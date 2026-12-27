"""Usage: python3 -m ghtracker [--open]

Serves the pull request page on http://127.0.0.1:$GHT_PORT. --open also opens it in your browser.
"""

from __future__ import annotations

import sys
import threading
import webbrowser

from .config import load_config
from .server import NotStarted, serve


def main(argv: list[str]) -> int:
    if argv not in ([], ["--open"]):
        print(__doc__, file=sys.stderr)
        return 2
    try:
        config = load_config()
        if argv:
            # The socket is bound before the browser's request can arrive.
            opening = threading.Timer(0.5, webbrowser.open, [f"http://127.0.0.1:{config.port}/"])
            opening.daemon = True  # Not when the server can't start.
            opening.start()
        serve(config)
    except (ValueError, NotStarted) as error:
        print(f"Not started: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
