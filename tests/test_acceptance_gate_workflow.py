"""Security properties of the acceptance-gate workflow, its setup action and the CI checksum job.

These tests parse the YAML and assert what the design protects (see the header of the workflow),
not what the file happens to look like.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts.acceptance_gate import framing_lint
from scripts.acceptance_gate.__main__ import build_parser

REPO = Path(__file__).resolve().parent.parent
WORKFLOW = ".github/workflows/acceptance-gate.yml"
ACTION = ".github/actions/acceptance-setup/action.yml"
CI = ".github/workflows/ci.yml"
GUARD = "Acceptance files unchanged since approved SHA"
GATE_SHA = "${{ needs.detect.outputs.gate_sha }}"
HEAD_SHA = "${{ github.event.pull_request.head.sha }}"
PR_CODE_JOBS = ("assertion-check", "red-at-base")
PR_JOBS_WITH_GATE = (
    "checksum",
    "rows-match",
    "glue-lint",
    "record-first",
    "gates",
    "assertion-check",
    "red-at-base",
    "path-guard",
    "per-row-comment",
)
REVIEW_JOBS = ("record-approved-sha", "path-guard-approval")
MANDATORY = {
    "detect",
    "checksum",
    "rows-match",
    "glue-lint",
    "record-first",
    "gates",
    "assertion-check",
    "red-at-base",
    "path-guard",
}
CREDENTIAL = re.compile(r"TOKEN|SECRET|ACTIONS_RUNTIME_|ACTIONS_ID_TOKEN_REQUEST_", re.IGNORECASE)
PINNED = re.compile(r"[\w.-]+/[\w.-]+(/[\w./-]+)?@[0-9a-f]{40}")
USES_LINE = re.compile(r"^\s*(?:- )?uses:\s*(\S+)(.*)$")
# Actions whose tag could not be resolved to a commit SHA (none today).
UNRESOLVED: frozenset[str] = frozenset()


def _yaml(rel: str) -> dict[Any, Any]:
    return yaml.safe_load((REPO / rel).read_text(encoding="utf-8"))


def _jobs(rel: str = WORKFLOW) -> dict[str, Any]:
    return _yaml(rel)["jobs"]


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    return job["steps"]


def _runs(job: dict[str, Any]) -> str:
    return "\n".join(s.get("run", "") for s in _steps(job))


def _checkouts(job: dict[str, Any]) -> dict[str, str | None]:
    return {
        s["with"].get("path", "."): s["with"].get("ref")
        for s in _steps(job)
        if str(s.get("uses", "")).startswith("actions/checkout")
    }


def _runs_pr_code(step: dict[str, Any]) -> bool:
    run = step.get("run", "")
    return "$GATE assertion-check" in run or "$GATE red-at-base" in run


def _bash(script: str, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    bash = shutil.which("bash")
    assert bash is not None
    full = {"PATH": os.environ["PATH"], "HOME": str(cwd), **env}
    return subprocess.run(  # noqa: S603 - fixed interpreter, script from the repo, fixed env
        [bash, "-c", script], cwd=cwd, env=full, capture_output=True, text=True, check=False
    )


def test_workflow_and_action_parse() -> None:
    assert _yaml(WORKFLOW)["name"] == "Acceptance Gate"
    assert _yaml(ACTION)["runs"]["using"] == "composite"


def test_triggers() -> None:
    on = _yaml(WORKFLOW)[True]  # PyYAML reads "on" as True
    assert "accept/**" in on["pull_request"]["branches"]
    assert on["pull_request_review"]["types"] == ["submitted"]
    assert on["push"]["branches"] == ["development"]
    assert "pull_request_target" not in on


def test_ci_runs_on_fix_prs_into_accept_branches() -> None:
    assert "accept/**" in _yaml(CI)[True]["pull_request"]["branches"]


def test_review_runs_are_never_cancelled() -> None:
    concurrency = _yaml(WORKFLOW)["concurrency"]
    assert concurrency["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"
    assert "github.event.review.id" in concurrency["group"]


def test_every_job_has_a_timeout() -> None:
    for job_id, job in _jobs().items():
        assert isinstance(job.get("timeout-minutes"), int), job_id


def test_the_workflow_states_that_codeowners_is_the_control_for_its_own_rewrite() -> None:
    head = (REPO / WORKFLOW).read_text(encoding="utf-8").split("name:", 1)[0]
    head = " ".join(line.lstrip("# ") for line in head.splitlines())
    assert "CODEOWNERS" in head
    assert "merge ref" in head


def test_codeowners_covers_the_gate_workflow_and_setup_action() -> None:
    lines = (REPO / ".github/CODEOWNERS").read_text(encoding="utf-8").splitlines()
    owned = {line.split()[0] for line in lines if line.strip() and not line.startswith("#")}
    assert "/.github/workflows/acceptance-gate.yml" in owned
    assert "/.github/actions/acceptance-setup/" in owned


# (i) the PR-code jobs hold no credential and run no action after the PR code
@pytest.mark.parametrize("job_id", PR_CODE_JOBS)
def test_pr_code_job_holds_no_credential_and_no_write_permission(job_id: str) -> None:
    job = _jobs()[job_id]
    assert job["permissions"] == {"contents": "read"}
    assert not CREDENTIAL.search(yaml.safe_dump(job))
    assert "secrets." not in yaml.safe_dump(job)
    fetch = _fetch_step(job)
    assert "extraheader" not in fetch["run"]
    assert "credential" not in fetch["run"].lower()


def _fetch_step(job: dict[str, Any]) -> dict[str, Any]:
    return next(s for s in _steps(job) if "git init -q head" in s.get("run", ""))


PIXI_URL = (
    "https://github.com/prefix-dev/pixi/releases/download/v0.85.0/"
    "pixi-x86_64-unknown-linux-musl.tar.gz"
)
PIXI_SHA256 = "e3c34f16cb634d5f20ffd4aa60a2844b3cacbdb16b0566c2dfe1d89619f13cab"


@pytest.mark.parametrize("job_id", PR_CODE_JOBS)
def test_pr_code_job_is_action_free(job_id: str) -> None:
    steps = _steps(_jobs()[job_id])
    assert all("uses" not in step for step in steps)
    first = next(i for i, step in enumerate(steps) if _runs_pr_code(step))
    assert first > 0
    assert not any(_runs_pr_code(step) for step in steps[:first])


@pytest.mark.parametrize("job_id", PR_CODE_JOBS)
def test_pr_code_job_takes_sha_and_refs_from_env_with_hooks_off(job_id: str) -> None:
    fetch = _fetch_step(_jobs()[job_id])
    assert fetch["env"] == {"HEAD_SHA": HEAD_SHA, "GATE_SHA": GATE_SHA}
    run = fetch["run"]
    assert "${{" not in run
    assert "fetch --no-tags origin" in run
    assert "+refs/heads/development:refs/remotes/origin/development" in run
    assert "+refs/heads/${BASE_REF}:refs/remotes/origin/${BASE_REF}" in run
    assert 'checkout -q --detach "$HEAD_SHA"' in run
    assert "--depth=1" in run
    for line in run.splitlines():
        if re.search(r"\bgit\b.*\b(fetch|checkout)\b", line):
            assert "core.hooksPath=/dev/null" in line, line


@pytest.mark.parametrize("job_id", PR_CODE_JOBS)
def test_pr_code_job_pins_pixi_by_sha256_before_extraction(job_id: str) -> None:
    steps = _steps(_jobs()[job_id])
    index, install = next((i, s) for i, s in enumerate(steps) if PIXI_URL in s.get("run", ""))
    run = install["run"]
    assert "curl --proto '=https' --tlsv1.2 -fsSL" in run
    assert f'echo "{PIXI_SHA256}  $dl/pixi.tar.gz" | sha256sum -c -' in run
    assert "set -euo pipefail" in run
    assert run.index("sha256sum -c -") < run.index("tar -xzf")
    assert index < next(i for i, s in enumerate(steps) if _runs_pr_code(s))


@pytest.mark.parametrize("job_id", PR_CODE_JOBS)
def test_pr_code_job_invokes_pixi_by_absolute_path(job_id: str) -> None:
    job = _jobs()[job_id]
    for step in _steps(job):
        run = step.get("run", "")
        assert "GITHUB_PATH" not in run
        for line in run.splitlines():
            if re.search(r"(?<![\w/\"-])pixi\s+(run|install)\b", line):
                raise AssertionError(line)
    pixi_lines = [ln for s in _steps(job) for ln in s.get("run", "").splitlines() if "pixi" in ln]
    assert any('"$RUNNER_TEMP/pixi-bin/pixi" install --locked -e ci' in ln for ln in pixi_lines)
    assert any('GATE="$RUNNER_TEMP/pixi-bin/pixi run -e ci' in ln for ln in pixi_lines)


@pytest.mark.parametrize("job_id", PR_CODE_JOBS)
def test_pr_code_job_puts_the_verified_pixi_on_the_step_path_for_the_row_adapter(
    job_id: str,
) -> None:
    runs = [s.get("run", "") for s in _steps(_jobs()[job_id])]
    gate_run = next(r for r in runs if 'GATE="$RUNNER_TEMP/pixi-bin/pixi run' in r)
    assert 'export PATH="$RUNNER_TEMP/pixi-bin:$PATH"' in gate_run
    assert gate_run.index("export PATH=") < gate_run.index("GATE=")


def test_the_gates_job_may_read_pull_request_review_comments() -> None:
    assert _jobs()["gates"]["permissions"] == {
        "contents": "read",
        "issues": "read",
        "pull-requests": "read",
    }


def test_the_setup_action_pins_the_same_pixi_version() -> None:
    setup = next(s for s in _yaml(ACTION)["runs"]["steps"] if "setup-pixi" in str(s.get("uses")))
    assert setup["with"]["pixi-version"] == "v0.85.0"


def test_pr_code_results_leave_as_data_not_as_artifacts() -> None:
    for job_id, job in _jobs().items():
        for step in _steps(job):
            assert "artifact" not in str(step.get("uses", "")), job_id
            assert "continue-on-error" not in step, job_id
        assert "continue-on-error" not in job, job_id
    collect = next(s for s in _steps(_jobs()["red-at-base"]) if s.get("id") == "collect")
    assert "uses" not in collect
    assert "32768" in collect["run"]
    assert "base64 -w0" in collect["run"]
    assert "$GITHUB_OUTPUT" in collect["run"]
    assert _jobs()["red-at-base"]["outputs"] == {
        "result_b64": "${{ steps.collect.outputs.result_b64 }}"
    }


def test_deferred_exit_code_is_never_swallowed() -> None:
    run = _runs(_jobs()["assertion-check"])
    assert "-eq 4" in run
    assert 'exit "$rc"' in run
    assert "|| true" not in run


def test_every_checkout_drops_credentials() -> None:
    for rel in (WORKFLOW, CI):
        for job_id, job in _jobs(rel).items():
            for step in job.get("steps", []):
                if str(step.get("uses", "")).startswith("actions/checkout"):
                    assert step["with"]["persist-credentials"] is False, (rel, job_id)


# (ii) gate code comes from development, never from the PR base or head
@pytest.mark.parametrize("job_id", PR_JOBS_WITH_GATE)
def test_gate_code_runs_from_the_development_sha(job_id: str) -> None:
    job = _jobs()[job_id]
    if job_id in PR_CODE_JOBS:
        assert _fetch_step(job)["env"]["GATE_SHA"] == GATE_SHA
        assert _fetch_step(job)["env"]["HEAD_SHA"] == HEAD_SHA
    else:
        assert _checkouts(job)["gate"] == GATE_SHA
        assert _checkouts(job).get("head") == HEAD_SHA
    for step in _steps(job):
        if re.search(r"\$GATE(?!\w)", step.get("run", "")):
            assert step["working-directory"] == "gate", job_id
            assert "--repo ../head" in step["run"], job_id


@pytest.mark.parametrize("job_id", REVIEW_JOBS)
def test_review_jobs_take_gate_code_from_development(job_id: str) -> None:
    job = _jobs()[job_id]
    assert _checkouts(job)["gate"] == "${{ steps.resolve.outputs.gate_sha }}"
    run = next(s for s in _steps(job) if s.get("id") == "resolve")["run"]
    assert "main|development|accept/*) ;;" in run
    assert "git ls-remote" in run
    assert "refs/heads/development" in run


@pytest.mark.parametrize("job_id", REVIEW_JOBS)
def test_review_jobs_reject_a_base_outside_the_allowlist(tmp_path: Path, job_id: str) -> None:
    run = next(s for s in _steps(_jobs()[job_id]) if s.get("id") == "resolve")["run"]
    done = _bash(run.split("sha=$(", 1)[0], tmp_path, {"BASE_REF": "release/1"})
    assert done.returncode == 1
    assert _bash(run.split("sha=$(", 1)[0], tmp_path, {"BASE_REF": "accept/x"}).returncode == 0


def test_no_gate_checkout_is_ever_the_pr_base_or_head() -> None:
    text = (REPO / WORKFLOW).read_text(encoding="utf-8")
    assert "base.sha" not in text
    for job_id, job in _jobs().items():
        gate = _checkouts(job).get("gate")
        assert gate is None or "pull_request" not in gate, job_id


def test_detect_resolves_the_gate_sha_and_bootstrap_from_development() -> None:
    detect = _jobs()["detect"]
    run = next(s for s in _steps(detect) if s.get("id") == "paths")["run"]
    assert 'echo "gate_sha=$(git rev-parse refs/remotes/origin/development)"' in run
    assert "refs/remotes/origin/development:${gate_file}" in run
    assert "scripts/acceptance_gate/__main__.py" in run
    assert "base.sha" not in run
    assert '"$HEAD_REF" = "development" ] && [ "$SAME_REPO" = true' in run
    assert '[ "$BASE_REF" = main ]' in run


def test_detect_fails_on_a_base_that_is_not_allowed() -> None:
    run = next(s for s in _steps(_jobs()["detect"]) if s.get("id") == "paths")["run"]
    assert "main|development|accept/*) ;;" in run
    assert "*) echo" in run
    assert "exit 1" in run.split("main|development|accept/*)", 1)[1].split("esac", 1)[0]


def test_detect_pattern_covers_the_gate_paths() -> None:
    run = next(s for s in _steps(_jobs()["detect"]) if s.get("id") == "paths")["run"]
    match = re.search(r"pattern='([^']+)'", run)
    assert match is not None
    pattern = match.group(1)
    for path in (
        "tests/acceptance/features/x.feature",
        "tests/acceptance/derivations/1.yaml",
        "tests/acceptance/dsl.py",
        "tests/acceptance.sha256",
        ".acceptance.yml",
        "scripts/acceptance_gate/__main__.py",
        ".github/workflows/acceptance-gate.yml",
        ".github/actions/acceptance-setup/action.yml",
    ):
        assert re.search(pattern, path), path
    assert not re.search(pattern, "engine/tax.py")


# (iii) literal integration ref
def test_integration_ref_is_a_literal() -> None:
    run = _runs(_jobs()["gates"])
    refs = re.findall(r"--integration-ref (\S+)", run)
    assert refs == ["refs/remotes/origin/development"]
    for job in _jobs().values():
        for ref in re.findall(r"--(?:integration|config)-ref (\S+)", _runs(job)):
            assert ref == "refs/remotes/origin/development"


# (iv) aggregator behaviour, executed
def _aggregate(
    results: str,
    *,
    run: str = "true",
    changed: str = "true",
    same_repo: str = "true",
    bootstrap: str = "false",
    detect: str = "success",
) -> int:
    step = _steps(_jobs()["gate"])[0]
    env = {
        "PATH": os.environ["PATH"],
        "DETECT_RESULT": detect,
        "RESULTS": f"{detect} {results}",
        "RUN": run,
        "CHANGED": changed,
        "SAME_REPO": same_repo,
        "BOOTSTRAP": bootstrap,
    }
    bash = shutil.which("bash")
    assert bash is not None
    done = subprocess.run(  # noqa: S603 - fixed interpreter, script from the repo, fixed env
        [bash, "-c", step["run"]], env=env, capture_output=True, text=True, check=False
    )
    return done.returncode


ALL_OK = " ".join(["success"] * 8)


def test_aggregator_needs_every_mandatory_job() -> None:
    jobs = _jobs()
    assert jobs["gate"]["name"] == "Acceptance Gate"
    assert set(jobs["gate"]["needs"]) >= MANDATORY
    assert [j for j in jobs.values() if j.get("name") == "Acceptance Gate"] == [jobs["gate"]]


def test_aggregator_passes_when_every_job_succeeded() -> None:
    assert _aggregate(ALL_OK) == 0


@pytest.mark.parametrize("bad", ["failure", "cancelled", "skipped"])
def test_aggregator_fails_any_non_success_when_the_gate_ran(bad: str) -> None:
    assert _aggregate(f"{ALL_OK} {bad}") == 1


@pytest.mark.parametrize("bad", ["failure", "cancelled"])
def test_aggregator_fails_failure_and_cancelled_even_in_bootstrap(bad: str) -> None:
    assert _aggregate(f"success skipped {bad}", run="false", bootstrap="true") == 1


def test_aggregator_accepts_skipped_in_the_bootstrap_case() -> None:
    assert _aggregate("skipped " * 8, run="false", bootstrap="true") == 0


def test_aggregator_accepts_skipped_when_no_acceptance_path_changed() -> None:
    assert _aggregate("skipped " * 8, run="false", changed="false") == 0


def test_aggregator_rejects_skipped_gate_jobs_when_the_gate_should_have_run() -> None:
    assert _aggregate("skipped " * 8, run="false", changed="true", bootstrap="false") == 1


def test_aggregator_rejects_a_fork_with_acceptance_changes() -> None:
    assert _aggregate("skipped " * 8, run="false", same_repo="false", bootstrap="true") == 1


def test_aggregator_rejects_a_detect_that_did_not_succeed() -> None:
    assert _aggregate("skipped " * 8, run="false", changed="false", detect="failure") == 1


# (v) statuses: write
def test_statuses_write_exists_only_on_review_event_jobs_that_run_no_pr_code() -> None:
    for job_id, job in _jobs().items():
        has = job.get("permissions", {}).get("statuses") == "write"
        assert has == (job_id in REVIEW_JOBS), job_id
    for job_id in REVIEW_JOBS:
        job = _jobs()[job_id]
        assert "github.event_name == 'pull_request_review'" in job["if"]
        assert "github.event.pull_request.head.repo.full_name == github.repository" in job["if"]
        assert not any(_runs_pr_code(step) for step in _steps(job))
    assert "approved-sha record" in _runs(_jobs()["record-approved-sha"])


# (vi) every action pinned to a full commit SHA with a version comment
def _uses_lines(rel: str) -> list[tuple[str, str]]:
    found = []
    for line in (REPO / rel).read_text(encoding="utf-8").splitlines():
        match = USES_LINE.match(line)
        if match and not line.lstrip().startswith("#"):
            found.append((match[1], match[2]))
    return found


@pytest.mark.parametrize("rel", [WORKFLOW, ACTION, CI])
def test_every_action_is_pinned_to_a_full_commit_sha(rel: str) -> None:
    uses = _uses_lines(rel)
    assert uses
    for target, trailer in uses:
        if target.startswith("./") or target in UNRESOLVED:
            continue
        assert PINNED.fullmatch(target), target
        assert re.fullmatch(r"\s+# v\d+(\.\d+)*\s*", trailer), (target, trailer)


# (vii) the required check names
def test_the_required_path_guard_name_belongs_to_one_job() -> None:
    jobs = _jobs()
    assert [job_id for job_id, job in jobs.items() if job.get("name") == GUARD] == ["path-guard"]
    approval = jobs["path-guard-approval"]
    assert "startsWith(github.event.pull_request.head.ref, 'accept/')" in approval["if"]
    assert "context=acceptance-path-guard-on-approval" in _steps(approval)[-1]["run"]
    assert approval["needs"] == "record-approved-sha"


def test_rerun_on_base_move_reevaluates_open_accept_prs() -> None:
    job = _jobs()["rerun-on-base-move"]
    assert job["if"] == "github.event_name == 'push'"
    assert job["permissions"] == {"actions": "write", "pull-requests": "read"}
    run = _runs(job)
    assert 'startswith("accept/")' in run
    assert "gh run rerun" in run


# (viii) untrusted fields never inside a run script
def test_no_expression_is_interpolated_into_a_run_script() -> None:
    for job_id, job in _jobs().items():
        for step in _steps(job):
            assert "${{" not in step.get("run", ""), job_id
    for step in _yaml(ACTION)["runs"]["steps"]:
        assert "${{" not in step.get("run", "")
    for step in _jobs(CI)["acceptance-checksum"]["steps"]:
        assert "${{" not in step.get("run", "")


def test_untrusted_event_fields_reach_scripts_only_through_env() -> None:
    workflow_env = _yaml(WORKFLOW)["env"]
    assert workflow_env["BASE_REF"] == "${{ github.event.pull_request.base.ref }}"
    assert workflow_env["HEAD_REF"] == "${{ github.event.pull_request.head.ref }}"


def test_bootstrap_flag_is_never_passed() -> None:
    for line in (REPO / WORKFLOW).read_text(encoding="utf-8").splitlines():
        assert not (not line.lstrip().startswith("#") and "--bootstrap" in line), line


def test_git_hooks_are_disabled_for_every_job() -> None:
    env = _yaml(WORKFLOW)["env"]
    assert env["GIT_CONFIG_KEY_0"] == "core.hooksPath"
    assert env["GIT_CONFIG_VALUE_0"] == "/dev/null"
    assert "-c core.hooksPath=/dev/null" in _yaml(ACTION)["runs"]["steps"][0]["run"]


# the checksum verifier is trusted
def test_the_checksum_job_verifies_with_the_trusted_script() -> None:
    run = _steps(_jobs()["checksum"])[-1]["run"]
    assert "cp gate/scripts/acceptance_checksum.py head/scripts/acceptance_checksum.py" in run
    assert run.index("cp gate/") < run.index(
        "python3 -I head/scripts/acceptance_checksum.py verify"
    )


def test_ci_checksum_job_verifies_with_the_integration_branchs_script() -> None:
    job = _jobs(CI)["acceptance-checksum"]
    assert job["permissions"] == {"contents": "read"}
    assert _checkouts(job) == {"head": None, "gate": "development"}
    run = _steps(job)[-1]["run"]
    assert "cp gate/scripts/acceptance_checksum.py head/scripts/acceptance_checksum.py" in run
    assert "python3 -I head/scripts/acceptance_checksum.py verify" in run


# the per-row comment reads red-at-base as untrusted data and fails closed
def test_comment_job_fails_closed_without_the_red_at_base_data() -> None:
    job = _jobs()["per-row-comment"]
    assert job["permissions"] == {"contents": "read", "pull-requests": "write"}
    assert not any(_runs_pr_code(step) for step in _steps(job))
    run = _steps(job)[-1]["run"]
    assert 'if [ -z "$RED_B64" ]; then' in run
    assert run.index('-z "$RED_B64"') < run.index("exit 1") < run.index("base64 -d")
    assert run.index("[ ! -s ../comment.md ]") < run.index("gh pr comment")


# every CLI call in the workflow uses real flags
def _gate_commands() -> list[list[str]]:
    commands = []
    jobs = _jobs()
    for job in jobs.values():
        text = _runs(job).replace("\\\n", " ")
        for line in text.splitlines():
            if "$GATE " not in line:
                continue
            tokens = shlex.split(line.split("$GATE ", 1)[1])
            tokens = [t for t in tokens if t != "${same_repo[@]}"]
            commands.append([_expand(t) for t in tokens])
    return commands


def _expand(token: str) -> str:
    known = {
        "$BASE_REF": "main",
        "$PR_NUMBER": "7",
        "$GITHUB_REPOSITORY": "owner/name",
        "$REVIEW_SHA": "0" * 40,
        "$HEAD_REF": "accept/x",
    }
    out = token
    for name, value in known.items():
        out = out.replace(name, value)
    return re.sub(r"\$\w+", "x", out)


def test_every_gate_command_in_the_workflow_parses_with_the_real_cli() -> None:
    commands = _gate_commands()
    assert {c[0] for c in commands} >= {
        "rows-match",
        "glue-lint",
        "record-first",
        "gates",
        "assertion-check",
        "red-at-base",
        "path-guard",
        "comment",
        "approved-sha",
    }
    for command in commands:
        build_parser().parse_args(command)


# detect and the red-at-base collect step, executed against real temporary git repositories
GIT_ENV = {
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
}


def _git(cwd: Path, *args: str, capture: bool = False) -> str:
    git = shutil.which("git")
    assert git is not None
    env = {"PATH": os.environ["PATH"], "HOME": str(cwd), **GIT_ENV}
    done = subprocess.run(  # noqa: S603 - fixed binary and arguments, throwaway repository
        [git, *args], cwd=cwd, env=env, check=True, capture_output=True, text=True
    )
    return done.stdout.strip() if capture else ""


def _put(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def work(tmp_path: Path) -> Path:
    """A clone of an origin that has main and development, on a fresh feature branch."""
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    _put(origin, "tests/acceptance/a.feature", "Feature: a\n  Scenario: I1a: x\n    Given y\n")
    _put(origin, "engine/x.py", "X = 1\n")
    _put(origin, "scripts/acceptance_gate/__main__.py", "")
    _put(origin, ".acceptance.yml", "version: 1\n")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-q", "-m", "base")
    _git(origin, "branch", "development")
    clone = tmp_path / "work"
    _git(tmp_path, "clone", "-q", str(origin), str(clone))
    _git(clone, "checkout", "-q", "-b", "feature")
    return clone


def _outputs(path: Path) -> dict[str, str]:
    pairs = (line.partition("=") for line in path.read_text(encoding="utf-8").splitlines())
    return {key: value for key, _, value in pairs}


def _detect(
    work: Path, *, base: str = "main", head_ref: str = "feature", same_repo: str = "true"
) -> tuple[int, dict[str, str]]:
    run = next(s for s in _steps(_jobs()["detect"]) if s.get("id") == "paths")["run"]
    out = work.parent / "github_output"
    out.write_text("", encoding="utf-8")
    env = {
        **GIT_ENV,
        "BASE_REF": base,
        "HEAD_REF": head_ref,
        "SAME_REPO": same_repo,
        "GITHUB_OUTPUT": str(out),
    }
    done = _bash(run, work, env)
    return done.returncode, _outputs(out)


def _commit(work: Path) -> None:
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "change")


def test_detect_sees_a_rename_out_of_a_guarded_path(work: Path) -> None:
    (work / "docs").mkdir()
    _git(work, "mv", "tests/acceptance/a.feature", "docs/a.feature")
    _commit(work)
    rc, out = _detect(work)
    assert rc == 0
    assert out["changed"] == "true"
    assert out["run"] == "true"


def test_detect_sees_a_deleted_guarded_file(work: Path) -> None:
    _git(work, "rm", "-q", "tests/acceptance/a.feature")
    _commit(work)
    assert _detect(work)[1]["changed"] == "true"


def test_detect_sees_a_modified_guarded_file(work: Path) -> None:
    _put(work, ".acceptance.yml", "version: 2\n")
    _commit(work)
    assert _detect(work)[1]["changed"] == "true"


def test_detect_ignores_an_unrelated_change(work: Path) -> None:
    _put(work, "engine/x.py", "X = 2\n")
    _commit(work)
    rc, out = _detect(work)
    assert rc == 0
    assert out["changed"] == "false"
    assert out["run"] == "false"


def test_detect_treats_a_differently_cased_guarded_path_as_guarded(work: Path) -> None:
    _put(work, "Tests/Acceptance/b.feature", "Feature: b\n")
    _commit(work)
    assert _detect(work)[1]["changed"] == "true"


def _drop_from_base(work: Path, rel: str) -> None:
    """Remove `rel` from origin's main, then move the feature branch onto that new base."""
    origin = work.parent / "origin"
    _git(origin, "rm", "-r", "-q", rel)
    _git(origin, "commit", "-q", "-m", f"drop {rel}")
    _git(work, "fetch", "-q", "origin")
    _git(work, "reset", "-q", "--hard", "origin/main")


@pytest.mark.parametrize("entry", ["tests/acceptance", "scripts/acceptance_gate"])
def test_detect_guards_a_symlink_at_the_directory_itself(work: Path, entry: str) -> None:
    _drop_from_base(work, entry)
    (work / entry).parent.mkdir(parents=True, exist_ok=True)
    (work / entry).symlink_to("../engine")
    _commit(work)
    assert _detect(work)[1]["changed"] == "true"


def test_detect_guards_a_gitlink_at_the_directory_itself(work: Path) -> None:
    _drop_from_base(work, "tests/acceptance")
    sha = _git(work, "rev-parse", "HEAD", capture=True)
    _git(work, "update-index", "--add", "--cacheinfo", f"160000,{sha},tests/acceptance")
    _git(work, "commit", "-q", "-m", "gitlink")  # no `add -A`: it would drop the dirless gitlink
    assert _detect(work)[1]["changed"] == "true"


def test_detect_does_not_guard_a_sibling_with_the_same_prefix(work: Path) -> None:
    _put(work, "tests/acceptance_extra/x.py", "X = 1\n")
    _put(work, "scripts/acceptance_gate_extra/x.py", "X = 1\n")
    _commit(work)
    assert _detect(work)[1]["changed"] == "false"


def test_detect_sees_a_non_ascii_guarded_path(work: Path) -> None:
    _put(work, "tests/acceptance/café.feature", "Feature: c\n")
    _commit(work)
    assert _detect(work)[1]["changed"] == "true"


def test_detect_skips_a_promotion_from_the_integration_branch(work: Path) -> None:
    _put(work, ".acceptance.yml", "version: 2\n")
    _commit(work)
    assert _detect(work, head_ref="development")[1]["changed"] == "false"


def test_detect_does_not_skip_a_development_pr_into_an_accept_branch(work: Path) -> None:
    _git(work, "branch", "accept/1-x", "origin/main")
    _git(work, "push", "-q", "origin", "accept/1-x")
    _put(work, ".acceptance.yml", "version: 2\n")
    _commit(work)
    rc, out = _detect(work, base="accept/1-x", head_ref="development")
    assert rc == 0
    assert out["changed"] == "true"


def test_detect_fails_closed_when_git_diff_fails(work: Path) -> None:
    # The base ref does not exist, so `git diff` fails: that must fail the job, not read as
    # "no guarded path changed".
    rc, out = _detect(work, base="accept/missing")
    assert rc == 1
    assert out == {}


def test_detect_takes_gate_sha_and_bootstrap_from_development_not_from_the_pr(work: Path) -> None:
    _git(work, "rm", "-q", "scripts/acceptance_gate/__main__.py")
    _commit(work)
    out = _detect(work)[1]
    assert out["bootstrap"] == "false"
    assert out["gate_sha"] == _git(
        work, "rev-parse", "refs/remotes/origin/development", capture=True
    )


@pytest.mark.parametrize("base", ["release/1", "feature", "Main", "accept"])
def test_detect_fails_on_a_base_outside_the_allowlist(work: Path, base: str) -> None:
    assert _detect(work, base=base)[0] == 1


def _collect(tmp_path: Path, make: Callable[[Path], object]) -> dict[str, str]:
    run = next(s for s in _steps(_jobs()["red-at-base"]) if s.get("id") == "collect")["run"]
    out = tmp_path / "github_output"
    out.write_text("", encoding="utf-8")
    make(tmp_path / "red-at-base.json")
    assert _bash(run, tmp_path, {"GITHUB_OUTPUT": str(out)}).returncode == 0
    return _outputs(out)


def test_collect_emits_a_small_result_as_one_base64_line(tmp_path: Path) -> None:
    out = _collect(tmp_path, lambda p: p.write_bytes(b'{"rows": []}\n'))
    assert out["result_b64"] == "eyJyb3dzIjogW119Cg=="


def test_collect_emits_a_result_of_exactly_32_kib(tmp_path: Path) -> None:
    assert "result_b64" in _collect(tmp_path, lambda p: p.write_bytes(b"x" * 32768))


def test_collect_drops_a_result_over_32_kib(tmp_path: Path) -> None:
    assert _collect(tmp_path, lambda p: p.write_bytes(b"x" * 32769)) == {}


def test_collect_drops_a_missing_result(tmp_path: Path) -> None:
    assert _collect(tmp_path, lambda p: None) == {}


def test_collect_drops_a_symlink(tmp_path: Path) -> None:
    secret = tmp_path / "secret"
    secret.write_text("s", encoding="utf-8")
    assert _collect(tmp_path, lambda p: p.symlink_to(secret)) == {}


def _comment(tmp_path: Path, **env: str) -> subprocess.CompletedProcess[str]:
    (tmp_path / "gate").mkdir(exist_ok=True)
    step = _steps(_jobs()["per-row-comment"])[-1]
    return _bash(step["run"], tmp_path / "gate", env)


@pytest.mark.parametrize(
    "b64",
    ["A" * 43693, "not base64!", "ab\ncd", "=AAA"],
    ids=["oversized", "bad", "newline", "pad"],
)
def test_comment_job_rejects_oversized_or_invalid_base64(tmp_path: Path, b64: str) -> None:
    done = _comment(tmp_path, RED_RESULT="success", RED_B64=b64)
    assert done.returncode == 1
    assert "refusing to decode" in done.stdout
    assert not (tmp_path / "red-at-base.json").exists()


def test_comment_job_is_a_noop_when_red_at_base_did_not_succeed(tmp_path: Path) -> None:
    assert _comment(tmp_path, RED_RESULT="failure", RED_B64="").returncode == 0


# no job restores or saves a cache
def test_no_job_uses_a_cache() -> None:
    assert _yaml(ACTION)["inputs"]["cache"]["default"] == "false"
    for job_id, job in _jobs().items():
        for step in _steps(job):
            assert "cache" not in str(step.get("uses", "")), job_id
            assert "setup-pixi" not in str(step.get("uses", "")), job_id
            if step.get("uses") == "./gate/.github/actions/acceptance-setup":
                assert step["with"]["cache"] == "false", job_id


def test_issue_template_has_the_behaviour_labels_in_order() -> None:
    text = (REPO / ".github/ISSUE_TEMPLATE/behaviour.md").read_text(encoding="utf-8")
    section = framing_lint.extract_behaviour(text)
    assert section is not None
    labels = [
        line.split(":", 1)[0] for _, line in section if ":" in line and not line.startswith(" ")
    ]
    assert labels == ["Owner intent", "Symptom", "Inputs", "Expected outcome", "Owner decision"]


def test_pr_template_carries_the_acceptance_checklist() -> None:
    text = (REPO / ".github/pull_request_template.md").read_text(encoding="utf-8")
    assert "## Acceptance PR checklist" in text
    for item in (
        "Quote present",
        "Arithmetic adds up",
        "Assumptions listed",
        "Glue asserts frozen values",
    ):
        assert item in text
