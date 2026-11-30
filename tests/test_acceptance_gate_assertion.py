"""Nudging each expected value must turn the row red on its assertion."""

from __future__ import annotations

import dataclasses
import os
import stat
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from scripts.acceptance_gate import assertion_check, record, runner
from scripts.acceptance_gate.gherkin_rows import Scenario, find_scenario
from tests import acceptance_gate_helpers as h

ROW = record.Row("D1a", ("$42",), (), {"number": "21"}, "none", {})
HUGE = "$99999999999999999999999999999999999"


def _row(*expected: str, row_id: str = "D1a") -> record.Row:
    return record.Row(row_id, expected, (), {"number": "21"}, "none", {})


def _errors(result: Any) -> list[str]:
    return result[0]


def _notes(result: Any) -> list[str]:
    return result[1]


def _tree(root: Path, **files: str) -> Path:
    """A synthetic demo project whose .git is a file, like a linked worktree's."""
    work = h.write_files(root, h.demo_files(**files))
    (work / ".git").write_text("gitdir: /nonexistent/worktree\n", encoding="utf-8")
    return work


def _setup(
    tmp_path: Path, feature: str | None = None, **files: str
) -> tuple[Path, Path, Any, Scenario]:
    work = _tree(tmp_path / "demo", **files)
    if feature is not None:
        (work / "demo.feature").write_text(feature, encoding="utf-8")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    cfg = h.demo_config()
    return work, scratch, cfg, find_scenario(work, cfg, "D1a")


def _check(tmp_path: Path, row: record.Row = ROW, **files: str) -> Any:
    work, scratch, cfg, scenario = _setup(tmp_path, **files)
    return assertion_check.check_row(work, cfg.adapter, row, scenario, scratch)


def _run(tmp_path: Path, **files: str) -> tuple[list[str], list[str]]:
    result = _check(tmp_path, **files)
    return _errors(result), _notes(result)


def test_nudged_texts_change_only_the_then_value(tmp_path: Path) -> None:
    work = h.write_files(tmp_path / "demo", h.demo_files())
    scenario = find_scenario(work, h.demo_config(), "D1a")
    variants = list(
        assertion_check.nudged_texts(h.DEMO_FEATURE, scenario, {("money", Decimal(42))})
    )
    assert len(variants) == 1
    description, texts = variants[0]
    assert description == "$42 on line 6"
    assert "Then the result is $52" in texts[0]
    assert "Then the result is $32" in texts[1]
    assert "Given the number 21" in texts[0]


def test_a_value_repeated_on_one_line_is_nudged_twice(tmp_path: Path) -> None:
    feature = h.DEMO_FEATURE.replace("is $42", "is $42 and $42", 1)
    _work, _scratch, _cfg, scenario = _setup(tmp_path, feature=feature)
    variants = list(assertion_check.nudged_texts(feature, scenario, {("money", Decimal(42))}))
    assert [d for d, _ in variants] == ["$42 on line 6", "$42 on line 6"]
    assert "is $52 and $42" in variants[0][1][0]
    assert "is $42 and $52" in variants[1][1][0]


def test_a_strict_assertion_kills_every_nudge(tmp_path: Path) -> None:
    errors, notes = _run(tmp_path)
    assert errors == []
    assert notes == []


def test_a_strict_assertion_kills_the_up_nudge_and_the_down_nudge_alone(tmp_path: Path) -> None:
    work, scratch, cfg, scenario = _setup(tmp_path)
    original = scenario.path.read_text(encoding="utf-8")
    ((_, texts),) = assertion_check.nudged_texts(original, scenario, {("money", Decimal(42))})
    for text in texts:
        scenario.path.write_text(text, encoding="utf-8")
        assert runner.run_row(work, cfg.adapter, "D1a", scratch).kind == "assertion"
    scenario.path.write_text(original, encoding="utf-8")


@pytest.mark.parametrize("operator", [">=", "<="])
def test_a_glue_failing_on_one_nudge_direction_only_still_kills(
    tmp_path: Path, operator: str
) -> None:
    steps = h.DEMO_STEPS.replace('box["result"] == float(', f'box["result"] {operator} float(')
    assert steps != h.DEMO_STEPS
    errors, notes = _run(tmp_path, steps=steps)
    assert errors == []
    assert notes == []


def test_weakened_glue_survives_and_is_reported(tmp_path: Path) -> None:
    errors, _ = _run(tmp_path, steps=h.WEAK_STEPS)
    assert errors == ["D1a: nudging $42 on line 6 left the row green"]


def test_a_row_red_at_head_is_deferred(tmp_path: Path) -> None:
    result = _check(tmp_path, engine=h.ENGINE_WRONG)
    assert _errors(result) == []
    assert "deferred" in _notes(result)[0]
    assert result.deferred is True


def test_a_checked_row_is_not_deferred(tmp_path: Path) -> None:
    assert _check(tmp_path).deferred is False


def test_the_feature_file_is_restored(tmp_path: Path) -> None:
    _run(tmp_path)
    assert (tmp_path / "demo" / "demo.feature").read_text(encoding="utf-8") == h.DEMO_FEATURE
    assert [p for p in (tmp_path / "demo").iterdir() if p.name.endswith(".tmp")] == []


def test_a_baseline_that_is_not_green_is_an_error(tmp_path: Path) -> None:
    errors, notes = _run(tmp_path, steps=h.DEMO_STEPS.replace("it is doubled", "it is halved"))
    assert notes == []
    assert len(errors) == 1
    assert errors[0].startswith("D1a: at head the row is ")


def test_an_error_or_uncollected_nudge_is_not_a_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work, scratch, cfg, scenario = _setup(tmp_path)
    calls = []

    def fake(*_args: object, **_kw: object) -> runner.RowRun:
        calls.append(1)
        kind = "passed" if len(calls) == 1 else ("error" if len(calls) == 2 else "not_collected")
        return runner.RowRun("D1a", kind, "")

    monkeypatch.setattr(assertion_check, "run_row", fake)
    errors = _errors(assertion_check.check_row(work, cfg.adapter, ROW, scenario, scratch))
    assert len(errors) == 1
    assert "$42 on line 6" in errors[0]
    assert "green" not in errors[0]


def test_the_file_is_restored_byte_for_byte_when_a_run_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work, scratch, cfg, scenario = _setup(tmp_path)
    feature = scenario.path
    feature.write_bytes(h.DEMO_FEATURE.replace("\n", "\r\n").encode("utf-8"))
    original = feature.read_bytes()
    calls = []

    def fake(*_args: object, **_kw: object) -> runner.RowRun:
        calls.append(feature.read_bytes())
        if len(calls) == 1:
            return runner.RowRun("D1a", "passed", "")
        raise RuntimeError("boom")

    monkeypatch.setattr(assertion_check, "run_row", fake)
    with pytest.raises(RuntimeError, match="boom"):
        assertion_check.check_row(work, cfg.adapter, ROW, scenario, scratch)
    assert calls[1] != original  # the nudge really was on disk during the run
    assert feature.read_bytes() == original


def test_the_file_is_restored_after_a_runner_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slow = h.DEMO_STEPS.replace(
        "def _result(box, amount):\n",
        "def _result(box, amount):\n    import time\n"
        "    if '$42' not in open('demo.feature').read():\n        time.sleep(60)\n",
    )
    work, scratch, cfg, scenario = _setup(tmp_path, steps=slow)
    original = scenario.path.read_bytes()
    real, calls = runner.run_row, []

    def short(*args: Any, **kw: Any) -> runner.RowRun:
        calls.append(1)
        return real(*args, **kw) if len(calls) == 1 else real(*args, timeout=3, **kw)

    monkeypatch.setattr(assertion_check, "run_row", short)
    errors = _errors(assertion_check.check_row(work, cfg.adapter, ROW, scenario, scratch))
    assert len(errors) == 1
    assert "up: error, down: error" in errors[0]
    assert scenario.path.read_bytes() == original


def test_a_scenario_outside_the_work_tree_is_refused(tmp_path: Path) -> None:
    work, scratch, cfg, scenario = _setup(tmp_path)
    other = _tree(tmp_path / "other")
    foreign = find_scenario(other, h.demo_config(), "D1a")
    before = foreign.path.read_bytes()
    with pytest.raises(ValueError, match="outside"):
        assertion_check.check_row(work, cfg.adapter, ROW, foreign, scratch)
    assert foreign.path.read_bytes() == before
    assert scenario.path.is_file()


def test_a_symlink_to_a_file_inside_the_tree_is_refused(tmp_path: Path) -> None:
    work, scratch, cfg, scenario = _setup(tmp_path)
    real = work / "real.feature"
    real.write_bytes(scenario.path.read_bytes())
    scenario.path.unlink()
    scenario.path.symlink_to(real)
    with pytest.raises(ValueError, match="symlink"):
        assertion_check.check_row(work, cfg.adapter, ROW, scenario, scratch)
    assert real.read_bytes() == h.DEMO_FEATURE.encode("utf-8")


def test_a_symlink_swapped_in_while_the_row_runs_is_replaced_not_followed(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside.feature"
    outside.write_text(h.DEMO_FEATURE, encoding="utf-8")
    swap = (
        "    import os\n"
        '    os.remove("demo.feature")\n'
        f'    os.symlink({str(outside)!r}, "demo.feature")\n'
    )
    work, scratch, cfg, scenario = _setup(tmp_path, steps=h.DEMO_STEPS + swap)
    before = outside.read_bytes()
    errors = _errors(assertion_check.check_row(work, cfg.adapter, ROW, scenario, scratch))
    assert errors
    assert outside.read_bytes() == before
    assert not scenario.path.is_symlink()
    assert scenario.path.read_text(encoding="utf-8") == h.DEMO_FEATURE


def test_a_work_tree_with_a_git_directory_is_refused(tmp_path: Path) -> None:
    work, scratch, cfg, scenario = _setup(tmp_path)
    (work / ".git").unlink()
    (work / ".git").mkdir()
    with pytest.raises(ValueError, match="worktree"):
        assertion_check.check_row(work, cfg.adapter, ROW, scenario, scratch)
    assert scenario.path.read_text(encoding="utf-8") == h.DEMO_FEATURE


def test_an_expected_value_missing_from_the_then_steps_is_an_error(tmp_path: Path) -> None:
    result = _check(tmp_path, _row("$42", "$99"))
    assert _errors(result) == ["D1a: expected value $99 not found in any Then step"]


def test_an_expected_value_only_in_a_given_step_is_an_error(tmp_path: Path) -> None:
    feature = h.DEMO_FEATURE.replace(
        "Given the number 21", "Given the number 21 and a fee of $7", 1
    )
    work, scratch, cfg, scenario = _setup(tmp_path, feature=feature)
    result = assertion_check.check_row(work, cfg.adapter, _row("$7"), scenario, scratch)
    assert _errors(result) == ["D1a: expected value $7 not found in any Then step"]
    assert scenario.path.read_text(encoding="utf-8") == feature


def test_an_empty_expected_list_is_an_error(tmp_path: Path) -> None:
    assert _errors(_check(tmp_path, _row())) == ["D1a: the row has no expected values"]


def test_an_unparseable_expected_value_is_a_row_error(tmp_path: Path) -> None:
    errors = _errors(_check(tmp_path, _row("not a literal")))
    assert len(errors) == 1
    assert errors[0].startswith("D1a: cannot nudge the feature file: ")


def test_an_unnudgeable_literal_is_a_row_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    feature = h.DEMO_FEATURE.replace("$42", HUGE, 1)
    work, scratch, cfg, scenario = _setup(tmp_path, feature=feature)
    monkeypatch.setattr(
        assertion_check, "run_row", lambda *_a, **_k: runner.RowRun("D1a", "passed", "")
    )
    result = assertion_check.check_row(work, cfg.adapter, _row(HUGE), scenario, scratch)
    assert len(_errors(result)) == 1
    assert _errors(result)[0].startswith("D1a: cannot nudge the feature file: ")


def test_a_step_that_is_not_on_its_line_is_a_row_error(tmp_path: Path) -> None:
    work, scratch, cfg, scenario = _setup(tmp_path)
    shifted = dataclasses.replace(
        scenario, steps=tuple(dataclasses.replace(s, line=s.line + 1) for s in scenario.steps)
    )
    errors = _errors(assertion_check.check_row(work, cfg.adapter, ROW, shifted, scratch))
    assert len(errors) == 1
    assert errors[0].startswith("D1a: cannot nudge the feature file: line 7")


def test_a_bad_row_id_from_the_runner_propagates(tmp_path: Path) -> None:
    work, scratch, cfg, scenario = _setup(tmp_path)
    with pytest.raises(ValueError, match="file-name"):
        assertion_check.check_row(work, cfg.adapter, _row("$42", row_id="../x"), scenario, scratch)
    assert scenario.path.read_text(encoding="utf-8") == h.DEMO_FEATURE


def test_a_value_error_from_a_nudge_run_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work, scratch, cfg, scenario = _setup(tmp_path)
    calls = []

    def fake(*_args: object, **_kw: object) -> runner.RowRun:
        calls.append(1)
        if len(calls) == 1:
            return runner.RowRun("D1a", "passed", "")
        raise ValueError("row id rejected")

    monkeypatch.setattr(assertion_check, "run_row", fake)
    with pytest.raises(ValueError, match="row id rejected"):
        assertion_check.check_row(work, cfg.adapter, ROW, scenario, scratch)
    assert scenario.path.read_text(encoding="utf-8") == h.DEMO_FEATURE


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_the_file_mode_survives_the_nudges_and_the_restore(tmp_path: Path) -> None:
    work, scratch, cfg, scenario = _setup(tmp_path)
    scenario.path.chmod(0o600)
    result = assertion_check.check_row(work, cfg.adapter, ROW, scenario, scratch)
    assert _errors(result) == []
    assert _mode(scenario.path) == 0o600
    assert scenario.path.read_text(encoding="utf-8") == h.DEMO_FEATURE


def test_the_file_mode_is_kept_while_a_nudge_is_on_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work, scratch, cfg, scenario = _setup(tmp_path)
    scenario.path.chmod(0o640)
    seen = []

    def fake(*_args: object, **_kw: object) -> runner.RowRun:
        seen.append(_mode(scenario.path))
        return runner.RowRun("D1a", "assertion" if len(seen) > 1 else "passed", "")

    monkeypatch.setattr(assertion_check, "run_row", fake)
    assertion_check.check_row(work, cfg.adapter, ROW, scenario, scratch)
    assert seen == [0o640, 0o640]


def test_a_git_symlink_is_not_a_linked_worktree(tmp_path: Path) -> None:
    work, scratch, cfg, scenario = _setup(tmp_path)
    (work / ".git").unlink()
    target = tmp_path / "gitfile"
    target.write_text("gitdir: /nonexistent/worktree\n", encoding="utf-8")
    (work / ".git").symlink_to(target)
    with pytest.raises(ValueError, match="worktree"):
        assertion_check.check_row(work, cfg.adapter, ROW, scenario, scratch)


def test_a_feature_that_is_not_utf8_is_a_row_error_and_stays_intact(tmp_path: Path) -> None:
    work, scratch, cfg, scenario = _setup(tmp_path)
    data = h.DEMO_FEATURE.encode("utf-8") + b"# caf\xe9\n"
    scenario.path.write_bytes(data)
    errors = _errors(assertion_check.check_row(work, cfg.adapter, ROW, scenario, scratch))
    assert len(errors) == 1
    assert errors[0].startswith("D1a: the feature file is not valid UTF-8")
    assert scenario.path.read_bytes() == data


def test_read_original_never_follows_a_symlink(tmp_path: Path) -> None:
    target = tmp_path / "target.feature"
    target.write_text("secret", encoding="utf-8")
    link = tmp_path / "link.feature"
    link.symlink_to(target)
    with pytest.raises(ValueError, match="regular file"):
        assertion_check._read_original(link)


def test_a_symlink_at_nudge_time_is_refused_with_its_own_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work, scratch, cfg, scenario = _setup(tmp_path)
    outside = tmp_path / "outside.feature"
    outside.write_text("untouched", encoding="utf-8")

    def swap(*_args: object, **_kw: object) -> runner.RowRun:
        scenario.path.unlink()
        scenario.path.symlink_to(outside)
        return runner.RowRun("D1a", "passed", "")

    monkeypatch.setattr(assertion_check, "run_row", swap)
    errors = _errors(assertion_check.check_row(work, cfg.adapter, ROW, scenario, scratch))
    assert any("no longer a plain file" in e for e in errors)
    assert outside.read_text(encoding="utf-8") == "untouched"
    assert not scenario.path.is_symlink()
    assert scenario.path.read_text(encoding="utf-8") == h.DEMO_FEATURE


def test_no_temp_file_is_left_when_the_replace_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work, scratch, cfg, scenario = _setup(tmp_path)

    def boom(*_args: object, **_kw: object) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(
        assertion_check, "run_row", lambda *_a, **_k: runner.RowRun("D1a", "passed", "")
    )
    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="replace failed"):
        assertion_check.check_row(work, cfg.adapter, ROW, scenario, scratch)
    assert [p.name for p in work.iterdir() if p.name.endswith(".tmp")] == []
    assert scenario.path.read_text(encoding="utf-8") == h.DEMO_FEATURE


def test_a_failed_restore_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    work, scratch, cfg, scenario = _setup(tmp_path)
    calls = []

    def boom(*_a: object, **_k: object) -> None:
        raise OSError("disk gone")

    def fake(*_args: object, **_kw: object) -> runner.RowRun:
        calls.append(1)
        if len(calls) == 1:
            return runner.RowRun("D1a", "passed", "")
        monkeypatch.setattr(os, "replace", boom)
        return runner.RowRun("D1a", "assertion", "")

    monkeypatch.setattr(assertion_check, "run_row", fake)
    errors = _errors(assertion_check.check_row(work, cfg.adapter, ROW, scenario, scratch))
    assert len(errors) == 1
    assert errors[0].startswith("D1a: the feature file could not be restored")
    assert [p.name for p in work.iterdir() if p.name.endswith(".tmp")] == []


def test_one_non_affecting_occurrence_of_a_repeated_value_survives(tmp_path: Path) -> None:
    feature = h.DEMO_FEATURE.replace(
        "    Then the result is $42\n", "    Then the result is $42\n    And the label is $42\n", 1
    )
    label = '@then(parsers.parse("the label is {amount}"))\ndef _label(amount):\n    pass\n\n\n'
    result_step = '@then(parsers.parse("the result is'
    steps = h.DEMO_STEPS.replace(result_step, label + result_step)
    work, scratch, cfg, scenario = _setup(tmp_path, feature=feature, steps=steps)
    errors = _errors(assertion_check.check_row(work, cfg.adapter, ROW, scenario, scratch))
    assert errors == ["D1a: nudging $42 on line 7 left the row green"]
    assert scenario.path.read_text(encoding="utf-8") == feature


def test_a_parent_directory_swapped_for_a_symlink_is_refused(tmp_path: Path) -> None:
    work, _scratch, _cfg, _scenario = _setup(tmp_path)
    outside = tmp_path / "outside_dir"
    outside.mkdir()
    (work / "sub").symlink_to(outside, target_is_directory=True)
    with pytest.raises(assertion_check.UnsafeFeatureError):
        assertion_check._write(work, work / "sub" / "x.feature", b"data", 0o644)
    assert list(outside.iterdir()) == []
