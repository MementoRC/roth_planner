"""New rows must fail on their assertion at the base commit.

The feature file and glue exist ONLY in the head commit, under a directory overlay entry (as in
the real config), so a row is collected at base only if the overlay really copies the directory.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from scripts.acceptance_gate import config, gitutil, record, red_at_base
from tests import acceptance_gate_helpers as h

ROW = record.Row("D1a", ("$42",), (), {"number": "21"}, "none", {})

_BASE_FILES = {"pytest.ini": "[pytest]\npythonpath = .\n"}
_HEAD_FILES = {
    "acceptance/demo.feature": h.DEMO_FEATURE,
    "acceptance/test_demo.py": h.DEMO_STEPS,
    "derivations/9001.yaml": h.record_yaml(h.record_data()),
}


def _config(**overrides: Any) -> Any:
    data: dict[str, Any] = {
        "spec": {"format": "gherkin", "paths": ["acceptance/*.feature"]},
        "glue": {"paths": ["acceptance/test_*.py"]},
        "protected": {"paths": ["acceptance/**", "derivations/**"]},
        "red_at_base": {"overlay": ["acceptance", "derivations"]},
    }
    data.update(overrides)
    return h.demo_config(**data)


def _repo(tmp_path: Path, base_engine: str) -> Path:
    repo = h.init_repo(tmp_path / "repo")
    h.commit(repo, {**_BASE_FILES, "engine_demo.py": base_engine}, "base")
    h.git_run(repo, "checkout", "-q", "-b", "accept/9001-demo")
    h.commit(repo, _HEAD_FILES, "feature, glue and record")
    if base_engine != h.ENGINE_RIGHT:
        h.commit(repo, {"engine_demo.py": h.ENGINE_RIGHT}, "fix")
    return repo


def _scratch(tmp_path: Path) -> Path:
    scratch = tmp_path / "scratch"
    scratch.mkdir(exist_ok=True)
    return scratch


def _check(
    repo: Path, tmp_path: Path, cfg: Any = None, rows: Any = None, base: str = "main"
) -> Any:
    return red_at_base.check(
        repo,
        cfg or _config(),
        base_ref=base,
        rows=[ROW] if rows is None else rows,
        scratch=_scratch(tmp_path),
    )


def _worktrees(repo: Path) -> list[str]:
    out = h.git_run(repo, "worktree", "list", "--porcelain")
    return [line for line in out.splitlines() if line.startswith("worktree ")]


def test_the_fixture_has_the_feature_and_glue_only_at_head(tmp_path: Path) -> None:
    repo = _repo(tmp_path, h.ENGINE_WRONG)
    assert not gitutil.exists_at(repo, "main", "acceptance/demo.feature")
    assert not gitutil.exists_at(repo, "main", "acceptance/test_demo.py")
    assert gitutil.exists_at(repo, "HEAD", "acceptance/demo.feature")


def test_a_row_red_on_its_assertion_at_base_passes(tmp_path: Path) -> None:
    repo = _repo(tmp_path, h.ENGINE_WRONG)
    errors, runs = _check(repo, tmp_path)
    assert errors == []
    assert [(r.row_id, r.kind) for r in runs] == [("D1a", "assertion")]


def test_without_the_directory_overlay_the_row_is_not_collected(tmp_path: Path) -> None:
    repo = _repo(tmp_path, h.ENGINE_WRONG)
    cfg = _config(red_at_base={"overlay": ["derivations"]})
    errors, runs = _check(repo, tmp_path, cfg)
    assert [r.kind for r in runs] == ["not_collected"]
    assert "must fail on its assertion" in errors[0]


def test_an_import_error_at_base_is_not_red(tmp_path: Path) -> None:
    repo = _repo(tmp_path, h.ENGINE_MISSING)
    errors, runs = _check(repo, tmp_path)
    assert runs[0].kind == "error"
    assert "must fail on its assertion" in errors[0]


def test_a_row_green_at_base_fails(tmp_path: Path) -> None:
    repo = _repo(tmp_path, h.ENGINE_RIGHT)
    errors, _ = _check(repo, tmp_path)
    assert "got passed" in errors[0]


def test_no_rows_no_run(tmp_path: Path) -> None:
    assert red_at_base.check(
        tmp_path, h.demo_config(), base_ref="main", rows=[], scratch=tmp_path
    ) == ([], [])


def test_a_missing_base_sha_is_a_clear_error_and_runs_nothing(tmp_path: Path) -> None:
    repo = _repo(tmp_path, h.ENGINE_WRONG)
    errors, runs = _check(repo, tmp_path, base="0" * 40)
    assert runs == []
    assert len(errors) == 1
    assert "base" in errors[0]
    assert "not present" in errors[0]


def test_a_garbage_or_option_like_base_ref_is_a_clear_error(tmp_path: Path) -> None:
    repo = _repo(tmp_path, h.ENGINE_WRONG)
    for ref in ("no-such-ref", "--upload-pack=x", ""):
        errors, runs = _check(repo, tmp_path, base=ref)
        assert runs == []
        assert len(errors) == 1
        assert "cannot resolve base" in errors[0]


def test_a_base_with_no_merge_base_is_an_error(tmp_path: Path) -> None:
    repo = _repo(tmp_path, h.ENGINE_WRONG)
    h.git_run(repo, "checkout", "-q", "--orphan", "unrelated")
    h.commit(repo, {"other.txt": "x"}, "unrelated history")
    h.git_run(repo, "checkout", "-q", "-f", "accept/9001-demo")
    errors, runs = _check(repo, tmp_path, base="unrelated")
    assert runs == []
    assert "no merge base" in errors[0]


def test_a_branch_behind_a_moved_base_tip_runs_at_the_merge_base(tmp_path: Path) -> None:
    repo = _repo(tmp_path, h.ENGINE_WRONG)
    fork = h.git_run(repo, "rev-parse", "main").strip()
    h.git_run(repo, "checkout", "-q", "main")
    h.commit(repo, {"engine_demo.py": h.ENGINE_MISSING}, "the base moves on and breaks the engine")
    h.git_run(repo, "checkout", "-q", "accept/9001-demo")
    errors, runs = _check(repo, tmp_path)
    assert errors == []
    assert [r.kind for r in runs] == ["assertion"]
    assert red_at_base.merge_base(repo, "main") == (fork, "")


def test_an_unsafe_row_id_fails_closed_without_running(tmp_path: Path) -> None:
    repo = _repo(tmp_path, h.ENGINE_WRONG)
    bad = record.Row("../evil", ("$42",), (), {"number": "21"}, "none", {})
    errors, runs = _check(repo, tmp_path, rows=[bad])
    assert [(r.row_id, r.kind) for r in runs] == [("../evil", "error")]
    assert "must fail on its assertion" in errors[0]


def test_an_adapter_template_error_fails_closed(tmp_path: Path) -> None:
    repo = _repo(tmp_path, h.ENGINE_WRONG)
    for placeholder in ("{nope}", "{0}"):
        adapter = h.config_data()["adapter"]
        adapter["run"] = [*adapter["run"], placeholder]
        errors, runs = _check(repo, tmp_path, _config(adapter=adapter))
        assert [r.kind for r in runs] == ["error"]
        assert "must fail on its assertion" in errors[0]


def test_a_file_the_pr_deleted_under_the_overlay_is_removed_at_base(tmp_path: Path) -> None:
    """A base-only file under an overlay entry must not survive into the red-at-base tree."""
    repo = h.init_repo(tmp_path / "repo")
    stale = "raise RuntimeError('stale base-only conftest')\n"
    h.commit(
        repo,
        {**_BASE_FILES, "engine_demo.py": h.ENGINE_WRONG, "acceptance/conftest.py": stale},
        "base",
    )
    h.git_run(repo, "checkout", "-q", "-b", "accept/9001-demo")
    h.git_run(repo, "rm", "-q", "acceptance/conftest.py")
    h.commit(repo, _HEAD_FILES, "feature, glue and record; the stale conftest is gone")
    errors, runs = _check(repo, tmp_path)
    assert errors == []
    assert [(r.row_id, r.kind) for r in runs] == [("D1a", "assertion")]


def test_an_overlay_entry_missing_at_head_is_an_error(tmp_path: Path) -> None:
    repo = _repo(tmp_path, h.ENGINE_WRONG)
    cfg = _config(red_at_base={"overlay": ["acceptance", "acceptance/gone.feature"]})
    errors, runs = _check(repo, tmp_path, cfg)
    assert runs == []
    assert "missing at head" in errors[0]


def test_a_symlink_in_the_overlay_is_refused(tmp_path: Path) -> None:
    repo = _repo(tmp_path, h.ENGINE_WRONG)
    (repo / "acceptance" / "link.feature").symlink_to("/etc/hostname")
    h.git_run(repo, "add", "-A")
    h.git_run(repo, "commit", "-q", "-m", "add a symlink")
    errors, runs = _check(repo, tmp_path)
    assert runs == []
    assert "120000" in errors[0]


def test_an_overlay_entry_outside_the_acceptance_paths_is_refused(tmp_path: Path) -> None:
    repo = _repo(tmp_path, h.ENGINE_WRONG)
    for entry in ("engine/", "."):
        cfg = _config(red_at_base={"overlay": ["acceptance", entry]})
        errors, runs = _check(repo, tmp_path, cfg)
        assert runs == []
        assert "not an acceptance path" in errors[0]


def test_a_glob_wildcard_in_a_directory_segment_gives_no_prefix(tmp_path: Path) -> None:
    repo = _repo(tmp_path, h.ENGINE_WRONG)
    cfg = _config(
        glue={"paths": ["tests/**/test_*.py"]},
        red_at_base={"overlay": ["tests"]},
    )
    h.commit(repo, {"tests/helper.py": "x = 1\n"}, "a helper")
    errors, runs = _check(repo, tmp_path, cfg)
    assert runs == []
    assert "not an acceptance path" in errors[0]


def test_every_overlay_blob_must_itself_be_an_acceptance_path(tmp_path: Path) -> None:
    repo = _repo(tmp_path, h.ENGINE_WRONG)
    h.commit(repo, {"test_dir.py/x.txt": "x"}, "a directory named like glue")
    cfg = _config(
        spec={"format": "gherkin", "paths": ["demo.feature"]},
        glue={"paths": ["test_*.py"]},
        red_at_base={"overlay": ["test_dir.py"]},
    )
    errors, runs = _check(repo, tmp_path, cfg)
    assert runs == []
    assert "not an acceptance path" in errors[0]


def test_the_real_config_overlay_keeps_the_acceptance_helpers(tmp_path: Path) -> None:
    real = Path(__file__).resolve().parents[1] / ".acceptance.yml"
    cfg = config.parse_text(real.read_text(encoding="utf-8"))
    files = {
        f"tests/acceptance/{name}": "x\n"
        for name in (
            "__init__.py",
            "conftest.py",
            "driver.py",
            "dsl.py",
            "test_rows.py",
            "features/a.feature",
            "features/README.md",
            "derivations/1.yaml",
            "derivations/1/sources/doc.txt",
        )
    }
    repo = h.init_repo(tmp_path / "repo")
    head = h.commit(repo, files, "acceptance tree")
    overlay, error = red_at_base._expand_overlay(repo, cfg, head)
    assert error == ""
    assert sorted(overlay) == sorted(files)


def test_a_sibling_prefix_is_not_overlaid(tmp_path: Path) -> None:
    repo = _repo(tmp_path, h.ENGINE_WRONG)
    head = h.commit(repo, {"acceptance_x/evil.py": "x = 1\n"}, "a sibling directory")
    overlay, error = red_at_base._expand_overlay(repo, _config(), head)
    assert error == ""
    assert "acceptance_x/evil.py" not in overlay
    assert "acceptance/demo.feature" in overlay


def test_a_deeply_nested_symlink_is_refused(tmp_path: Path) -> None:
    repo = _repo(tmp_path, h.ENGINE_WRONG)
    deep = repo / "acceptance" / "a" / "b"
    deep.mkdir(parents=True)
    (deep / "link.txt").symlink_to("/etc/hostname")
    h.git_run(repo, "add", "-A")
    h.git_run(repo, "commit", "-q", "-m", "a nested symlink")
    errors, runs = _check(repo, tmp_path)
    assert runs == []
    assert "120000" in errors[0]


def test_a_submodule_entry_in_the_overlay_is_refused(tmp_path: Path) -> None:
    repo = _repo(tmp_path, h.ENGINE_WRONG)
    sha = h.git_run(repo, "rev-parse", "HEAD").strip()
    h.git_run(repo, "update-index", "--add", "--cacheinfo", f"160000,{sha},acceptance/sub")
    h.git_run(repo, "commit", "-q", "-m", "a gitlink")
    errors, runs = _check(repo, tmp_path)
    assert runs == []
    assert "160000" in errors[0]


def test_a_merge_base_that_is_not_40_hex_is_an_error(tmp_path: Path, monkeypatch: Any) -> None:
    repo = _repo(tmp_path, h.ENGINE_WRONG)
    real_git = gitutil.git

    def fake_git(repo_path: Path, *args: str) -> str:
        return "not-a-sha\n" if args[0] == "merge-base" else real_git(repo_path, *args)

    monkeypatch.setattr(gitutil, "git", fake_git)
    errors, runs = _check(repo, tmp_path)
    assert runs == []
    assert "no merge base" in errors[0]


def test_attribute_and_conversion_template_errors_fail_closed(tmp_path: Path) -> None:
    repo = _repo(tmp_path, h.ENGINE_WRONG)
    for placeholder in ("{row_id.x}", "{row_id!x}"):
        adapter = h.config_data()["adapter"]
        adapter["run"] = [*adapter["run"], placeholder]
        errors, runs = _check(repo, tmp_path, _config(adapter=adapter))
        assert [r.kind for r in runs] == ["error"]
        assert "must fail on its assertion" in errors[0]


def test_no_base_worktree_is_left_after_a_failing_run_or_an_overlay_error(tmp_path: Path) -> None:
    repo = _repo(tmp_path, h.ENGINE_RIGHT)
    scratch = _scratch(tmp_path)
    errors, _ = _check(repo, tmp_path)  # green at base: a failing run
    assert errors
    bad = _config(red_at_base={"overlay": ["acceptance", "engine/"]})
    errors, _ = _check(repo, tmp_path, bad)  # an overlay error
    assert errors
    assert len(_worktrees(repo)) == 1
    assert list(scratch.iterdir()) == []
