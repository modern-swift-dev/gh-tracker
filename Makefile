# Track the pull requests that need your attention.
#
#   make          Fetch your open pull requests from GitHub and render build/index.html
#   make open     ...and open the page in your browser
#   make html     Re-render from the last fetch, without hitting the network
#   make test     Run the unit tests
#   make check    Type-check with mypy (via uvx, nothing is installed in the project)
#   make clean    Delete build/

BUILD  := build
QUERY  := queries/pulls.graphql
SEARCH := is:open is:pr archived:false
PYTHON := python3

.PHONY: all fetch html open test check clean

all: fetch html

fetch:
	@mkdir -p $(BUILD)
	@echo "Fetching pull requests you authored…"
	@gh api graphql --paginate --slurp -F query=@$(QUERY) -f q='$(SEARCH) author:@me' > $(BUILD)/authored.json.tmp
	@mv $(BUILD)/authored.json.tmp $(BUILD)/authored.json
	@echo "Fetching pull requests awaiting your review…"
	@gh api graphql --paginate --slurp -F query=@$(QUERY) -f q='$(SEARCH) review-requested:@me' > $(BUILD)/review-requested.json.tmp
	@mv $(BUILD)/review-requested.json.tmp $(BUILD)/review-requested.json

html:
	@$(PYTHON) -m ghtracker $(BUILD)/authored.json $(BUILD)/review-requested.json $(BUILD)/index.html

open: all
	@open $(BUILD)/index.html

test:
	@$(PYTHON) -m unittest discover -s tests -t .

check:
	@uvx mypy --strict ghtracker tests

clean:
	rm -rf $(BUILD)
