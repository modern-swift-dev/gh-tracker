# Track the pull requests and issues that need your attention.
#
#   make          Serve the page on http://127.0.0.1:8765 (port and more in ~/.config/ghtracker/config.env)
#   make open     ...and open it in your browser
#   make test     Run the unit tests (via uvx)
#   make test-ui  Run the tests that open the pages in a browser (via uvx; downloads the browser once, about 210 MB)
#   make check    Type-check with mypy (via uvx, nothing is installed in the project)
#   make clean    Delete build/ (its own clones, the scripts of past runs and the notifications' app, not data/: what GitHub said, your drafts and your snoozes)

PYTHON := python3
# Fixed, as each version comes with its own browser to download.
PLAYWRIGHT := playwright==1.66.1
# Several tests at once, on every core up to 12: with more, they only wait for each other.
PYTEST := --with pytest-xdist==3.9.0 pytest==9.2.0 -q -p no:cacheprovider -n auto --maxprocesses=12 --dist worksteal

.PHONY: serve open test test-ui check clean

serve:
	@$(PYTHON) -m ghtracker

open:
	@$(PYTHON) -m ghtracker --open

test:
	@uvx --python "$$(command -v $(PYTHON))" $(PYTEST) tests

test-ui:
	@uvx --python "$$(command -v $(PYTHON))" --from $(PLAYWRIGHT) playwright install --only-shell chromium
	@uvx --python "$$(command -v $(PYTHON))" --with $(PLAYWRIGHT) $(PYTEST) tests/ui.py

check:
	@uvx --with $(PLAYWRIGHT) mypy --strict ghtracker tests

clean:
	@folders=$$(find build/worktrees -mindepth 1 -maxdepth 1 -type d 2>/dev/null); if [ -n "$$folders" ]; then echo "Agents have worked in these folders. Delete them first if you need nothing in them:"; echo "$$folders"; exit 1; fi
	rm -rf build
