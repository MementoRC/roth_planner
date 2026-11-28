"""Structure of the acceptance-gate workflow, its setup action and the CI trigger."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

REPO = Path(__file__).resolve().parent.parent
WORKFLOW = ".github/workflows/acceptance-gate.yml"
ACTION = ".github/actions/acceptance-setup/action.yml"
CREDENTIAL = re.compile(r"TOKEN|ACTIONS_RUNTIME_|ACTIONS_ID_TOKEN_REQUEST_", re.IGNORECASE)
UNTRUSTED = re.compile(
    r"\$\{\{\s*github\.(event\.pull_request\.(title|body|head\.ref|head\.label)"
    r"|head_ref|event\.review\.body|event\.pull_request\.base\.ref)"
)


def _yaml(rel: str) -> dict[Any, Any]:
    return yaml.safe_load((REPO / rel).read_text(encoding="utf-8"))


def _jobs() -> dict[str, Any]:
    return _yaml(WORKFLOW)["jobs"]


def _runs(job: dict[str, Any]) -> str:
    return "\n".join(s.get("run", "") for s in job["steps"])


def _env_names(job: dict[str, Any]) -> set[str]:
    names = set(job.get("env", {}))
    for step in job["steps"]:
        names |= set(step.get("env", {}))
    return names


def test_workflow_and_action_parse() -> None:
    assert _yaml(WORKFLOW)["name"] == "Acceptance Gate"
    assert _yaml(ACTION)["runs"]["using"] == "composite"


def test_triggers() -> None:
    on = _yaml(WORKFLOW)[True]  # PyYAML reads "on" as True
    assert "accept/**" in on["pull_request"]["branches"]
    assert on["pull_request_review"]["types"] == ["submitted"]
    assert "pull_request_target" not in on


def test_ci_runs_on_fix_prs_into_accept_branches() -> None:
    assert "accept/**" in _yaml(".github/workflows/ci.yml")[True]["pull_request"]["branches"]


def test_every_job_has_a_timeout() -> None:
    for job_id, job in _jobs().items():
        assert isinstance(job.get("timeout-minutes"), int), job_id


def test_aggregator_needs_every_gate_job() -> None:
    jobs = _jobs()
    assert jobs["gate"]["name"] == "Acceptance Gate"
    assert set(jobs["gate"]["needs"]) >= {"detect", "pr-code", "trusted"}
    assert [j for j in jobs.values() if j.get("name") == "Acceptance Gate"] == [jobs["gate"]]


def test_pr_code_job_holds_no_credential_and_no_write_permission() -> None:
    job = _jobs()["pr-code"]
    assert job["permissions"] == {"contents": "read"}
    assert not [n for n in _env_names(job) if CREDENTIAL.search(n)]
    assert "github.token" not in yaml.safe_dump(job)
    assert "secrets." not in yaml.safe_dump(job)
    for step in job["steps"]:
        if str(step.get("uses", "")).startswith("actions/checkout"):
            assert step["with"]["persist-credentials"] is False
    heads = [s for s in job["steps"] if s.get("with", {}).get("path") == "head"]
    assert heads[0]["with"]["ref"] == "${{ github.event.pull_request.head.sha }}"
    for sub in ("assertion-check", "red-at-base"):
        assert f"$GATE {sub}" in _runs(job)


def test_every_checkout_drops_credentials() -> None:
    for job_id, job in _jobs().items():
        for step in job["steps"]:
            if str(step.get("uses", "")).startswith("actions/checkout"):
                assert step["with"]["persist-credentials"] is False, job_id


def test_trusted_job_runs_gate_code_from_the_base_checkout() -> None:
    job = _jobs()["trusted"]
    gate = [s for s in job["steps"] if s.get("with", {}).get("path") == "gate"]
    assert gate[0]["with"]["ref"] == "${{ github.event.pull_request.base.sha }}"
    for step in job["steps"]:
        if "$GATE" in step.get("run", ""):
            assert step["working-directory"] == "gate"
            assert "--repo ../head" in step["run"]
    assert job["permissions"]["statuses"] == "read"
    assert job["permissions"]["issues"] == "read"


def test_trusted_github_arguments() -> None:
    run = _runs(_jobs()["trusted"])
    assert "--repo-slug ${{ github.repository }}" in run
    assert '--pr "$PR_NUMBER"' in run
    assert "--integration-ref refs/remotes/origin/development" in run
    assert '--status-creator "github-actions[bot]"' in run
    assert "--head-is-same-repo" in run
    assert '[ "$SAME_REPO" = "true" ]' in run


def test_status_write_exists_only_on_the_recorder() -> None:
    for job_id, job in _jobs().items():
        has = job.get("permissions", {}).get("statuses") == "write"
        assert has == (job_id == "record-approved-sha"), job_id
    record = _jobs()["record-approved-sha"]
    assert "github.event.pull_request.head.repo.full_name == github.repository" in record["if"]
    assert "approved-sha record" in _runs(record)


def test_deferred_exit_code_is_never_swallowed() -> None:
    run = _runs(_jobs()["pr-code"])
    assert "-eq 4" in run
    assert 'exit "$rc"' in run
    assert "|| true" not in run


def test_comment_is_posted_only_after_checking_the_body_file() -> None:
    steps = {s.get("name"): s for s in _jobs()["trusted"]["steps"]}
    post = steps["Post the per-row comment"]["run"]
    assert "[ ! -s comment.md ]" in post
    assert post.index("-s comment.md") < post.index("gh pr comment")


def test_bootstrap_flag_is_never_passed() -> None:
    text = (REPO / WORKFLOW).read_text(encoding="utf-8")
    for line in text.splitlines():
        assert not (not line.lstrip().startswith("#") and "--bootstrap" in line), line


def test_untrusted_event_fields_stay_out_of_run_scripts() -> None:
    for job_id, job in _jobs().items():
        for step in job["steps"]:
            assert not UNTRUSTED.search(step.get("run", "")), job_id
    for step in _yaml(ACTION)["runs"]["steps"]:
        assert "${{" not in step.get("run", "")


def test_git_hooks_are_disabled_for_every_job() -> None:
    env = _yaml(WORKFLOW)["env"]
    assert env["GIT_CONFIG_KEY_0"] == "core.hooksPath"
    assert env["GIT_CONFIG_VALUE_0"] == "/dev/null"
    fetch = _yaml(ACTION)["runs"]["steps"][0]["run"]
    assert "-c core.hooksPath=/dev/null" in fetch
