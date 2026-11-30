"""Shared fixtures for the acceptance-gate unit tests: synthetic git repos, a demo
pytest-bdd project, and config and record factories. All data is synthetic."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

ROW_ID = "D[0-9]+[a-z]+"
COMMENT_URL = "https://github.com/example/repo/issues/9001#issuecomment-1"

_GIT_FLAGS = (
    "-c",
    "user.name=gate-test",
    "-c",
    "user.email=gate-test@example.invalid",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "core.hooksPath=/dev/null",
)


def git_run(repo: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", "-C", str(repo), *_GIT_FLAGS, *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout


def init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git_run(path, "init", "-q", "-b", "main")
    return path


def commit(repo: Path, files: dict[str, str], message: str) -> str:
    for rel, text in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    git_run(repo, "add", "-A")
    git_run(repo, "commit", "-q", "-m", message)
    return git_run(repo, "rev-parse", "HEAD").strip()


def config_data(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "schema": 1,
        "owner": "gate-owner",
        "integration_branch": "main",
        "accept_branch_prefix": "accept/",
        "spec": {"format": "gherkin", "paths": ["demo.feature"]},
        "glue": {"paths": ["test_demo.py"]},
        "derivations": {"dir": "derivations"},
        "protected": {"paths": ["demo.feature", "test_demo.py", "derivations/**"]},
        "red_at_base": {"overlay": ["demo.feature", "test_demo.py", "derivations"]},
        "adapter": {
            "row_id_pattern": ROW_ID,
            "scenario_name": "^(?P<row_id>D[0-9]+[a-z]+):? ",
            "run": [sys.executable, "-m", "pytest", "-k", "{row_id}"],
            "run_extra": ["-p", "no:cacheprovider", "-q", "--junitxml={junit}"],
        },
        "sources": [],
        "domain_notes": "",
        "checks": {"per_row_comment": True},
    }
    data.update(overrides)
    return data


def demo_config(**overrides: Any) -> Any:
    from scripts.acceptance_gate import config

    return config.parse(config_data(**overrides))


def row_data(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": "D1a",
        "behaviour_ref": "Expected outcome, sentence 1",
        "inputs": {"number": "21"},
        "expected": ["$42"],
        "probes": [],
        "sources": [
            {
                "locator": "Synthetic Handbook (2026), section 1, table A",
                "quote": "The result is twice the number.",
                "retrieved": "2026-11-27",
            }
        ],
        "arithmetic": "21 doubled is 42, so $42",
        "assumptions": ["synthetic rule for tests"],
        "codex": {
            "quotes": ["The result is twice the number."],
            "expected": ["$42"],
            "quote_agree": True,
            "value_agree": True,
        },
        "dispute": {"status": "none", "ruling": None, "ruled_by": None, "issue_comment_url": None},
    }
    row.update(overrides)
    return row


def record_data(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "schema": 1,
        "issue": 9001,
        "config_sha": "a" * 40,
        "gates": {"framing_lint": "pass", "findings": [], "intent_check": "ok", "note": ""},
        "cost": {"tokens": 1000, "wall_clock_minutes": 3, "web_fetches": 2},
        "rows": [row_data()],
    }
    data.update(overrides)
    return data


def record_yaml(data: dict[str, Any]) -> str:
    return yaml.safe_dump(data, sort_keys=False)


def write_record(root: Path, issue: int, data: dict[str, Any]) -> Path:
    path = root / "derivations" / f"{issue}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(record_yaml(data), encoding="utf-8")
    return path


ROWS_FEATURE = """Feature: Rows

  Background:
    Given the year is 2026

  Scenario: D7a: A row
    Given a wage of $50,000
    And turnover of 20%
    When the year is projected
    Then the income is $40,000
    And the rate is 15%

  Scenario: Not a row
    Given nothing
"""

ENGINE_RIGHT = "def double(n):\n    return n * 2\n"
ENGINE_WRONG = "def double(n):\n    return n * 3\n"
ENGINE_MISSING = "def triple(n):\n    return n * 3\n"

DEMO_FEATURE = """Feature: Demo

  Scenario: D1a: Doubling
    Given the number 21
    When it is doubled
    Then the result is $42

  Scenario: D1b: Broken step
    Given the number 21
    When it is tripled
    Then the result is $63

  Scenario: D1c: Crash
    Given the number 0
    When it is inverted
    Then the result is $1
"""

_STRICT_ASSERT = (
    'assert box["result"] == float(amount.replace("$", "").replace(",", "")), (box, amount)'
)
_WEAK_ASSERT = 'assert box["result"] > 0, (box, amount)'

DEMO_STEPS = f'''"""Steps for demo.feature."""

from pytest_bdd import given, parsers, scenarios, then, when

from engine_demo import double

scenarios("demo.feature")


@given(parsers.parse("the number {{n:d}}"), target_fixture="box")
def _number(n):
    return {{"n": n}}


@when("it is doubled")
def _double(box):
    box["result"] = double(box["n"])


@when("it is inverted")
def _invert(box):
    box["result"] = 1 / box["n"]


@then(parsers.parse("the result is {{amount}}"))
def _result(box, amount):
    {_STRICT_ASSERT}
'''

WEAK_STEPS = DEMO_STEPS.replace(_STRICT_ASSERT, _WEAK_ASSERT)


def demo_files(*, engine: str = ENGINE_RIGHT, steps: str = DEMO_STEPS) -> dict[str, str]:
    """A self-contained pytest-bdd project; its own pytest.ini makes it the rootdir."""
    return {
        "pytest.ini": "[pytest]\n",
        "engine_demo.py": engine,
        "demo.feature": DEMO_FEATURE,
        "test_demo.py": steps,
        ".acceptance.yml": yaml.safe_dump(config_data(), sort_keys=False),
    }


class FakeGitHub:
    """An injectable GitHub client: canned JSON per API path; anything else is a lookup failure."""

    def __init__(self, routes: dict[str, Any] | None = None) -> None:
        self.routes = dict(routes or {})
        self.calls: list[str] = []

    def get_json(self, path: str) -> Any:
        from scripts.acceptance_gate import github_api

        self.calls.append(path)
        if path not in self.routes:
            raise github_api.GitHubError(f"GET {path} failed: 404")
        value = self.routes[path]
        if isinstance(value, Exception):
            raise value
        return value


def user(login: str, *, user_id: int = 1, user_type: str = "User") -> dict[str, Any]:
    return {"login": login, "id": user_id, "type": user_type}


def issue_comment(
    comment_id: int,
    login: str,
    number: int,
    slug: str = "example/repo",
    *,
    user_type: str = "User",
) -> dict[str, Any]:
    """One route: an issue comment by *login* that sits on issue or PR *number*."""
    body = {
        "user": user(login, user_type=user_type),
        "issue_url": f"https://api.github.com/repos/{slug}/issues/{number}",
    }
    return {f"/repos/{slug}/issues/comments/{comment_id}": body}


def write_files(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return root
