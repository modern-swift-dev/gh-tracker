# Track the pull requests that need your attention.
#
#   make          Serve the page on http://127.0.0.1:8765 (port and more in ~/.config/ghtracker/config.env)
#   make open     ...and open it in your browser
#   make test     Run the unit tests
#   make check    Type-check with mypy (via uvx, nothing is installed in the project)
#   make clean    Delete build/ (the GitHub cache, its own clones, the scripts of past runs, your snoozes and the notifications' app, not drafts/)

PYTHON := python3

.PHONY: serve open test check clean

serve:
	@$(PYTHON) -m ghtracker

open:
	@$(PYTHON) -m ghtracker --open

test:
	@$(PYTHON) -m unittest discover -s tests -t .

check:
	@uvx mypy --strict ghtracker tests

clean:
	@if [ -n "$$(ls build/worktrees 2>/dev/null)" ]; then echo "Agents have worked in these folders. Delete them first if you need nothing in them:"; ls -d build/worktrees/*; exit 1; fi
	rm -rf build
