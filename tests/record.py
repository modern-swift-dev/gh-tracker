"""Records how GitHub answers queries/pulls.graphql about public pull requests, for tests/test_recorded.py:

    python3 -m tests.record <name> <pull request URL> <login>

Saves tests/recorded/<name>.json, as GitHub answers the person with that login. People's logins and forks are
replaced, and comments' text is left out. Record again when the query reads more fields. Closed pull requests keep their
reviews; what an open one shows may be gone by then."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

RECORDED = Path(__file__).parent / "recorded"
_QUERY = Path(__file__).parent.parent / "queries" / "pulls.graphql"


def main(name: str, url: str, login: str) -> None:
    pr_id = _gh("pr", "view", url, "--json", "id", "--jq", ".id").strip()
    answer = json.loads(_gh("api", "graphql", "-F", f"query=@{_QUERY}", "-f", f"ids[]={pr_id}", "-f", f"viewer={login}"))
    node = answer["data"]["nodes"][0]
    anonymize(node)
    RECORDED.mkdir(exist_ok=True)
    (RECORDED / f"{name}.json").write_text(json.dumps(node, indent=1) + "\n")


def _gh(*arguments: str) -> str:
    return subprocess.run(["gh", *arguments], check=True, capture_output=True, text=True).stdout


def anonymize(node: dict[str, Any]) -> None:
    node["headRefName"] = "topic"  # Often starts with a login.
    for parent in (node["baseRef"] or {"associatedPullRequests": {"nodes": []}})["associatedPullRequests"]["nodes"]:
        if parent["repository"]["nameWithOwner"] != node["repository"]["nameWithOwner"]:  # In someone's fork.
            parent |= {"title": "(left out)", "url": f"https://github.com/someone/fork/pull/{parent['number']}", "repository": {"nameWithOwner": "someone/fork"}}
    _anonymize_people(node, {})


def _anonymize_people(value: Any, people: dict[str, str]) -> None:
    """Each person becomes person1, person2... throughout; bots keep their names."""
    if isinstance(value, list):
        for item in value:
            _anonymize_people(item, people)
    elif isinstance(value, dict):
        if "login" in value and value.get("__typename") != "Bot":
            value["login"] = people.setdefault(value["login"], f"person{len(people) + 1}")
        if value.get("bodyText"):
            value["bodyText"] = "(left out)"
        for item in value.values():
            _anonymize_people(item, people)


if __name__ == "__main__":
    main(*sys.argv[1:])
