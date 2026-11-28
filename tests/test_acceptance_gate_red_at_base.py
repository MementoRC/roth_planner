"""New rows must fail on their assertion at the base SHA."""

from __future__ import annotations

from pathlib import Path

from scripts.acceptance_gate import record, red_at_base
from tests import acceptance_gate_helpers as h

ROW = record.Row("D1a", ("$42",), (), {"number": "21"}, "none", {})


def _repo(tmp_path: Path, base_engine: str) -> Path:
    repo = h.init_repo(tmp_path / "repo")
    h.commit(repo, h.demo_files(engine=base_engine), "base")
    h.git_run(repo, "checkout", "-q", "-b", "accept/9001-demo")
    h.commit(repo, {"derivations/9001.yaml": h.record_yaml(h.record_data())}, "record")
    if base_engine != h.ENGINE_RIGHT:
        h.commit(repo, {"engine_demo.py": h.ENGINE_RIGHT}, "fix")
    return repo


def _scratch(tmp_path: Path) -> Path:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    return scratch


def test_a_row_red_on_its_assertion_at_base_passes(tmp_path: Path) -> None:
    repo = _repo(tmp_path, h.ENGINE_WRONG)
    errors, runs = red_at_base.check(
        repo, h.demo_config(), base_ref="main", rows=[ROW], scratch=_scratch(tmp_path)
    )
    assert errors == []
    assert [(r.row_id, r.kind) for r in runs] == [("D1a", "assertion")]


def test_an_import_error_at_base_is_not_red(tmp_path: Path) -> None:
    repo = _repo(tmp_path, h.ENGINE_MISSING)
    errors, runs = red_at_base.check(
        repo, h.demo_config(), base_ref="main", rows=[ROW], scratch=_scratch(tmp_path)
    )
    assert runs[0].kind == "error"
    assert "must fail on its assertion" in errors[0]


def test_a_row_green_at_base_fails(tmp_path: Path) -> None:
    repo = _repo(tmp_path, h.ENGINE_RIGHT)
    errors, _ = red_at_base.check(
        repo, h.demo_config(), base_ref="main", rows=[ROW], scratch=_scratch(tmp_path)
    )
    assert "got passed" in errors[0]


def test_no_rows_no_run(tmp_path: Path) -> None:
    assert red_at_base.check(
        tmp_path, h.demo_config(), base_ref="main", rows=[], scratch=tmp_path
    ) == ([], [])


def test_a_missing_base_sha_is_a_clear_error_and_runs_nothing(tmp_path: Path) -> None:
    repo = _repo(tmp_path, h.ENGINE_WRONG)
    errors, runs = red_at_base.check(
        repo, h.demo_config(), base_ref="0" * 40, rows=[ROW], scratch=_scratch(tmp_path)
    )
    assert runs == []
    assert len(errors) == 1
    assert "base" in errors[0]
    assert "not present" in errors[0]


def test_a_garbage_or_option_like_base_ref_is_a_clear_error(tmp_path: Path) -> None:
    repo = _repo(tmp_path, h.ENGINE_WRONG)
    scratch = _scratch(tmp_path)
    for ref in ("no-such-ref", "--upload-pack=x", ""):
        errors, runs = red_at_base.check(
            repo, h.demo_config(), base_ref=ref, rows=[ROW], scratch=scratch
        )
        assert runs == []
        assert len(errors) == 1
        assert "cannot resolve base" in errors[0]


def test_a_base_that_is_not_an_ancestor_of_head_is_an_error(tmp_path: Path) -> None:
    repo = _repo(tmp_path, h.ENGINE_WRONG)
    h.git_run(repo, "checkout", "-q", "main")
    h.git_run(repo, "checkout", "-q", "-b", "other")
    h.commit(repo, {"other.txt": "x"}, "diverge")
    h.git_run(repo, "checkout", "-q", "accept/9001-demo")
    errors, runs = red_at_base.check(
        repo, h.demo_config(), base_ref="other", rows=[ROW], scratch=_scratch(tmp_path)
    )
    assert runs == []
    assert "not an ancestor" in errors[0]


def test_an_unsafe_row_id_fails_closed_without_running(tmp_path: Path) -> None:
    repo = _repo(tmp_path, h.ENGINE_WRONG)
    bad = record.Row("../evil", ("$42",), (), {"number": "21"}, "none", {})
    errors, runs = red_at_base.check(
        repo, h.demo_config(), base_ref="main", rows=[bad], scratch=_scratch(tmp_path)
    )
    assert [(r.row_id, r.kind) for r in runs] == [("../evil", "error")]
    assert "must fail on its assertion" in errors[0]
