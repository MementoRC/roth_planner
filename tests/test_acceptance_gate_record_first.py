"""The record is the first commit and changes later only in ruling commits."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.acceptance_gate import record_first
from tests import acceptance_gate_helpers as h

CFG = h.demo_config()
RECORD = "derivations/9001.yaml"


def _accept_branch(tmp_path: Path) -> Path:
    repo = h.init_repo(tmp_path / "repo")
    h.commit(repo, h.demo_files(), "base")
    h.git_run(repo, "checkout", "-q", "-b", "accept/9001-demo")
    return repo


def test_record_first_then_spec_passes(tmp_path: Path) -> None:
    repo = _accept_branch(tmp_path)
    h.commit(repo, {RECORD: h.record_yaml(h.record_data())}, "record")
    h.commit(repo, {"demo.feature": h.DEMO_FEATURE + "\n"}, "rows")
    assert record_first.check(repo, CFG, base="main", record_paths=[RECORD]) == []


def test_a_first_commit_that_also_adds_spec_fails(tmp_path: Path) -> None:
    repo = _accept_branch(tmp_path)
    h.commit(
        repo, {RECORD: h.record_yaml(h.record_data()), "demo.feature": h.DEMO_FEATURE + "\n"}, "all"
    )
    errors = record_first.check(repo, CFG, base="main", record_paths=[RECORD])
    assert "demo.feature" in errors[0]


def test_a_later_change_needs_a_ruling_url_and_only_derivations(tmp_path: Path) -> None:
    repo = _accept_branch(tmp_path)
    h.commit(repo, {RECORD: h.record_yaml(h.record_data())}, "record")
    h.commit(repo, {"demo.feature": h.DEMO_FEATURE + "\n"}, "rows")
    h.commit(repo, {RECORD: h.record_yaml(h.record_data(issue=9002))}, "silent edit")
    errors = record_first.check(repo, CFG, base="main", record_paths=[RECORD])
    assert any("without a ruling comment URL" in e for e in errors)


def test_a_ruling_commit_is_allowed(tmp_path: Path) -> None:
    repo = _accept_branch(tmp_path)
    h.commit(repo, {RECORD: h.record_yaml(h.record_data())}, "record")
    h.commit(repo, {RECORD: h.record_yaml(h.record_data(issue=9002))}, f"ruling: {h.COMMENT_URL}")
    assert record_first.check(repo, CFG, base="main", record_paths=[RECORD]) == []


def test_a_ruling_commit_touching_glue_fails(tmp_path: Path) -> None:
    repo = _accept_branch(tmp_path)
    h.commit(repo, {RECORD: h.record_yaml(h.record_data())}, "record")
    h.commit(
        repo,
        {RECORD: h.record_yaml(h.record_data(issue=9002)), "test_demo.py": h.WEAK_STEPS},
        f"ruling: {h.COMMENT_URL}",
    )
    errors = record_first.check(repo, CFG, base="main", record_paths=[RECORD])
    assert any("test_demo.py" in e for e in errors)


# --- additions beyond the plan -------------------------------------------------


def test_a_record_added_then_deleted_without_a_ruling_fails(tmp_path: Path) -> None:
    repo = _accept_branch(tmp_path)
    h.commit(repo, {RECORD: h.record_yaml(h.record_data())}, "record")
    h.git_run(repo, "rm", "-q", RECORD)
    h.git_run(repo, "commit", "-q", "-m", "drop the record")
    h.commit(repo, {"demo.feature": h.DEMO_FEATURE + "\n"}, "rows")
    errors = record_first.check(repo, CFG, base="main", record_paths=[RECORD])
    assert any("without a ruling comment URL" in e for e in errors)


def test_a_record_added_in_a_middle_commit_after_another_derivation_fails(tmp_path: Path) -> None:
    repo = _accept_branch(tmp_path)
    h.commit(repo, {"derivations/notes.yaml": "x: 1\n"}, "other derivation first")
    h.commit(
        repo,
        {RECORD: h.record_yaml(h.record_data()), "demo.feature": h.DEMO_FEATURE + "\n"},
        "record+spec",
    )
    errors = record_first.check(repo, CFG, base="main", record_paths=[RECORD])
    assert any("is not added by the first commit" in e for e in errors)


def test_a_spec_commit_before_the_record_fails(tmp_path: Path) -> None:
    repo = _accept_branch(tmp_path)
    h.commit(repo, {"demo.feature": h.DEMO_FEATURE + "\n"}, "rows first")
    h.commit(repo, {RECORD: h.record_yaml(h.record_data())}, "record second")
    errors = record_first.check(repo, CFG, base="main", record_paths=[RECORD])
    assert any("demo.feature" in e for e in errors)
    assert any("is not added by the first commit" in e for e in errors)


def test_commit_order_ignores_forged_dates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _accept_branch(tmp_path)
    monkeypatch.setenv("GIT_AUTHOR_DATE", "2001-01-01T00:00:00Z")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2001-01-01T00:00:00Z")
    h.commit(repo, {"demo.feature": h.DEMO_FEATURE + "\n"}, "rows, back-dated")
    monkeypatch.setenv("GIT_AUTHOR_DATE", "2035-01-01T00:00:00Z")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2035-01-01T00:00:00Z")
    h.commit(repo, {RECORD: h.record_yaml(h.record_data())}, "record, forward-dated")
    errors = record_first.check(repo, CFG, base="main", record_paths=[RECORD])
    assert any("demo.feature" in e for e in errors)


def test_a_branch_update_merge_that_misses_record_and_spec_passes(tmp_path: Path) -> None:
    repo = _accept_branch(tmp_path)
    h.commit(repo, {RECORD: h.record_yaml(h.record_data())}, "record")
    h.commit(repo, {"demo.feature": h.DEMO_FEATURE + "\n"}, "rows")
    h.git_run(repo, "checkout", "-q", "main")
    h.commit(repo, {"unrelated.txt": "x\n"}, "development moves on")
    h.git_run(repo, "checkout", "-q", "accept/9001-demo")
    h.git_run(repo, "merge", "-q", "--no-ff", "-m", "Update branch", "main")
    assert record_first.check(repo, CFG, base="main", record_paths=[RECORD]) == []


def test_a_merge_whose_second_parent_edits_the_record_is_a_record_change(tmp_path: Path) -> None:
    repo = _accept_branch(tmp_path)
    h.commit(repo, {RECORD: h.record_yaml(h.record_data())}, "record")
    h.git_run(repo, "checkout", "-q", "-b", "side")
    h.commit(repo, {RECORD: h.record_yaml(h.record_data(issue=9002))}, "edit on a side branch")
    h.git_run(repo, "checkout", "-q", "accept/9001-demo")
    h.commit(repo, {"demo.feature": h.DEMO_FEATURE + "\n"}, "rows")
    h.git_run(repo, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    errors = record_first.check(repo, CFG, base="main", record_paths=[RECORD])
    assert any("changed in" in e and "without a ruling comment URL" in e for e in errors)


def test_a_merge_bringing_in_the_spec_before_the_record_fails(tmp_path: Path) -> None:
    repo = _accept_branch(tmp_path)
    h.git_run(repo, "checkout", "-q", "-b", "side")
    h.commit(repo, {"demo.feature": h.DEMO_FEATURE + "\n"}, "rows on a side branch")
    h.git_run(repo, "checkout", "-q", "accept/9001-demo")
    h.git_run(repo, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    h.commit(repo, {RECORD: h.record_yaml(h.record_data())}, "record")
    errors = record_first.check(repo, CFG, base="main", record_paths=[RECORD])
    assert any("demo.feature" in e and "must add derivation files only" in e for e in errors)
    assert any("is not added by the first commit" in e for e in errors)


def test_a_record_that_exists_at_base_and_is_edited_fails(tmp_path: Path) -> None:
    repo = h.init_repo(tmp_path / "repo")
    h.commit(repo, {**h.demo_files(), RECORD: h.record_yaml(h.record_data())}, "base with record")
    h.git_run(repo, "checkout", "-q", "-b", "accept/9001-demo")
    h.commit(repo, {RECORD: h.record_yaml(h.record_data(issue=9002))}, "edit the old record")
    errors = record_first.check(repo, CFG, base="main", record_paths=[RECORD])
    assert any("already exists at the base" in e for e in errors)


def test_record_paths_without_any_commit_fail_closed(tmp_path: Path) -> None:
    repo = _accept_branch(tmp_path)
    errors = record_first.check(repo, CFG, base="main", record_paths=[RECORD])
    assert any("no commits on the branch" in e for e in errors)


def test_a_record_that_predates_the_branch_fails(tmp_path: Path) -> None:
    repo = h.init_repo(tmp_path / "repo")
    h.commit(repo, {**h.demo_files(), RECORD: h.record_yaml(h.record_data())}, "base with record")
    h.git_run(repo, "checkout", "-q", "-b", "accept/9001-demo")
    h.commit(repo, {"demo.feature": h.DEMO_FEATURE + "\n"}, "rows")
    errors = record_first.check(repo, CFG, base="main", record_paths=[RECORD])
    assert any("is not added by the first commit" in e for e in errors)


def test_an_unknown_base_raises(tmp_path: Path) -> None:
    repo = _accept_branch(tmp_path)
    h.commit(repo, {RECORD: h.record_yaml(h.record_data())}, "record")
    with pytest.raises(RuntimeError):
        record_first.check(repo, CFG, base="no-such-ref", record_paths=[RECORD])


def test_an_option_like_base_is_refused(tmp_path: Path) -> None:
    repo = _accept_branch(tmp_path)
    h.commit(repo, {RECORD: h.record_yaml(h.record_data())}, "record")
    with pytest.raises(ValueError, match="option"):
        record_first.check(repo, CFG, base="--all", record_paths=[RECORD])


def test_a_glob_in_a_record_path_is_taken_literally(tmp_path: Path) -> None:
    repo = _accept_branch(tmp_path)
    h.commit(repo, {RECORD: h.record_yaml(h.record_data())}, "record")
    errors = record_first.check(repo, CFG, base="main", record_paths=["derivations/*.yaml"])
    assert any("is not added by the first commit" in e for e in errors)
