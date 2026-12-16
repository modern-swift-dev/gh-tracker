"""Usage: python3 -m ghtracker AUTHORED_JSON REVIEW_REQUESTED_JSON OUTPUT_HTML"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path

from .model import load_search
from .render import render_page
from .triage import triage_all


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    authored_path, review_path, output_path = (Path(a) for a in argv)
    authored = load_search(authored_path)
    review_requested = load_search(review_path)
    items = triage_all(list(authored.pull_requests), list(review_requested.pull_requests), authored.viewer)

    generated_at = datetime.fromtimestamp(authored_path.stat().st_mtime, UTC)
    output_path.write_text(render_page(items, authored.viewer, generated_at))
    print(f"Wrote {output_path} ({len(items)} pull requests)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
