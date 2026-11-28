"""Running one row through the adapter and classifying how it ended."""

from __future__ import annotations

import dataclasses
import os
import sys
import time
from pathlib import Path

import pytest

from scripts.acceptance_gate import gitutil, runner
from tests import acceptance_gate_helpers as h


def _case(body: str) -> str:
    return f'<testsuites><testsuite tests="1"><testcase name="t">{body}</testcase></testsuite></testsuites>'


@pytest.mark.parametrize(
    ("xml", "code", "kind"),
    [
        (_case(""), 0, "passed"),
        (_case('<failure message="assert 42 == 52.0">E   assert</failure>'), 1, "assertion"),
        (_case('<failure message="AssertionError: (1, 2)">x</failure>'), 1, "assertion"),
        (
            _case(
                '<failure message="pytest_bdd.exceptions.StepDefinitionNotFoundError: nope">x</failure>'
            ),
            1,
            "missing_step",
        ),
        (_case('<error message="collection failure">ImportError</error>'), 2, "error"),
        (_case('<failure message="ZeroDivisionError: division by zero">x</failure>'), 1, "crash"),
        (_case('<skipped message="skip"/>'), 0, "skipped"),
        ('<testsuites><testsuite tests="0"/></testsuites>', 5, "not_collected"),
        (None, 2, "error"),
    ],
)
def test_classify(xml: str | None, code: int, kind: str) -> None:
    assert runner.classify(xml, code)[0] == kind


def test_the_worst_case_wins() -> None:
    xml = (
        "<testsuites><testsuite>"
        '<testcase name="a"/><testcase name="b"><failure message="assert 1 == 2">x</failure></testcase>'
        "</testsuite></testsuites>"
    )
    assert runner.classify(xml, 1)[0] == "assertion"


def test_run_row_on_the_demo_project(tmp_path: Path) -> None:
    work = h.write_files(tmp_path / "demo", h.demo_files())
    adapter = h.demo_config().adapter
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    assert runner.run_row(work, adapter, "D1a", scratch).kind == "passed"
    assert runner.run_row(work, adapter, "D1b", scratch).kind == "missing_step"
    assert runner.run_row(work, adapter, "D1c", scratch).kind == "crash"
    assert runner.run_row(work, adapter, "D9z", scratch).kind == "not_collected"


def test_worktree_is_created_and_removed(tmp_path: Path) -> None:
    repo = h.init_repo(tmp_path / "repo")
    h.commit(repo, h.demo_files(), "base")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    with runner.worktree(repo, "HEAD", scratch) as work:
        assert (work / "demo.feature").is_file()
        kept = work
    assert not kept.exists()


# --- hardening: fail closed on junit ---------------------------------------


@pytest.mark.parametrize(
    "xml",
    [
        "",
        "<testsuites><testsuite>",
        "not xml at all",
        '<!DOCTYPE x [<!ENTITY a "aaaa">]><testsuites><testsuite><testcase name="t">&a;</testcase></testsuite></testsuites>',
    ],
)
def test_malformed_or_hostile_junit_is_an_error_not_a_pass(xml: str) -> None:
    assert runner.classify(xml, 0)[0] == "error"


def test_an_oversized_junit_report_is_an_error() -> None:
    padding = "x" * (runner.MAX_JUNIT_BYTES + 1)
    assert runner.classify(_case(f"<system-out>{padding}</system-out>"), 0)[0] == "error"


@pytest.mark.parametrize("kind_xml", [_case(""), _case('<skipped message="s"/>')])
def test_a_green_report_with_a_nonzero_exit_is_an_error(kind_xml: str) -> None:
    assert runner.classify(kind_xml, 3)[0] == "error"


def test_no_testcases_with_exit_zero_is_an_error() -> None:
    assert runner.classify("<testsuites><testsuite tests='0'/></testsuites>", 0)[0] == "error"


# --- hardening: process control --------------------------------------------


def _adapter(*code: str) -> object:
    base = h.demo_config().adapter
    return dataclasses.replace(base, run=(sys.executable, "-c", *code), run_extra=())


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_timeout_kills_the_whole_process_group(tmp_path: Path) -> None:
    pid_file = tmp_path / "child.pid"
    code = (
        "import subprocess, sys, time\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(p.pid))\n"
        "time.sleep(60)\n"
    )
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    result = runner.run_row(tmp_path, _adapter(code), "D1a", scratch, timeout=2)
    assert result.kind == "error"
    assert "timed out" in result.detail
    grandchild = int(pid_file.read_text())
    for _ in range(50):
        if not _alive(grandchild):
            break
        time.sleep(0.1)
    assert not _alive(grandchild)


def test_output_is_bounded_and_not_unbounded_in_memory(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    code = "import sys; sys.stdout.write('y' * 5_000_000); sys.stderr.write('z' * 5_000_000)"
    result = runner.run_row(tmp_path, _adapter(code), "D1a", scratch)
    assert result.kind == "error"
    assert len(result.output_tail) <= runner.MAX_OUTPUT_BYTES
    assert not any(p.suffix == ".log" for p in scratch.iterdir())


def test_the_child_does_not_inherit_ci_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("GITHUB_TOKEN", "GH_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_TOKEN", "MY_API_SECRET"):
        monkeypatch.setenv(name, "s3cret")
    monkeypatch.setenv("KEEP_ME", "visible")
    seen = tmp_path / "env.txt"
    code = (
        "import os\n"
        f"open({str(seen)!r}, 'w').write(repr(sorted(k for k in os.environ if k in "
        "('GITHUB_TOKEN','GH_TOKEN','ACTIONS_ID_TOKEN_REQUEST_TOKEN','MY_API_SECRET','KEEP_ME','PATH'))))\n"
    )
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    runner.run_row(tmp_path, _adapter(code), "D1a", scratch)
    assert seen.read_text() == "['KEEP_ME', 'PATH']"


def test_the_command_runs_without_a_shell(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    marker = tmp_path / "pwned"
    base = h.demo_config().adapter
    adapter = dataclasses.replace(
        base, run=(sys.executable, "-c", "pass", f"; touch {marker}"), run_extra=()
    )
    runner.run_row(tmp_path, adapter, "D1a", scratch)
    assert not marker.exists()


# --- hardening: worktree ---------------------------------------------------


def _worktrees(repo: Path) -> list[str]:
    out = gitutil.git(repo, "worktree", "list", "--porcelain")
    return [line for line in out.splitlines() if line.startswith("worktree ")]


def _repo(tmp_path: Path) -> tuple[Path, Path]:
    repo = h.init_repo(tmp_path / "repo")
    h.commit(repo, h.demo_files(), "base")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    return repo, scratch


def test_worktree_is_removed_and_pruned_when_the_body_raises(tmp_path: Path) -> None:
    repo, scratch = _repo(tmp_path)
    kept: list[Path] = []

    def body() -> None:
        with runner.worktree(repo, "HEAD", scratch) as work:
            kept.append(work)
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        body()
    assert not kept[0].exists()
    assert len(_worktrees(repo)) == 1
    assert list(scratch.iterdir()) == []


def test_worktree_is_detached_at_the_exact_sha(tmp_path: Path) -> None:
    repo, scratch = _repo(tmp_path)
    sha = gitutil.rev_parse(repo, "HEAD")
    h.commit(repo, {"later.txt": "x"}, "later")
    with runner.worktree(repo, sha, scratch) as work:
        assert gitutil.rev_parse(work, "HEAD") == sha
        assert gitutil.git(work, "branch", "--show-current").strip() == ""


@pytest.mark.parametrize("ref", ["--detach", "0" * 40, "no-such-ref"])
def test_worktree_rejects_a_bad_ref_and_leaves_nothing(tmp_path: Path, ref: str) -> None:
    repo, scratch = _repo(tmp_path)
    with pytest.raises((RuntimeError, ValueError)), runner.worktree(repo, ref, scratch):
        pytest.fail("body must not run")
    assert list(scratch.iterdir()) == []
    assert len(_worktrees(repo)) == 1


def test_worktree_is_removed_after_a_timed_out_row(tmp_path: Path) -> None:
    repo, scratch = _repo(tmp_path)
    with runner.worktree(repo, "HEAD", scratch) as work:
        kept = work
        result = runner.run_row(
            work, _adapter("import time; time.sleep(60)"), "D1a", scratch, timeout=1
        )
    assert result.kind == "error"
    assert not kept.exists()
    assert len(_worktrees(repo)) == 1
