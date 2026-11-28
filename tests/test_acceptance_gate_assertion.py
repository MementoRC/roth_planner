"""Nudging each expected value must turn the row red on its assertion."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from scripts.acceptance_gate import assertion_check, record, runner
from scripts.acceptance_gate.gherkin_rows import find_scenario
from tests import acceptance_gate_helpers as h

ROW = record.Row("D1a", ("$42",), (), {"number": "21"}, "none", {})


def _setup(tmp_path: Path, **files: str):
    work = h.write_files(tmp_path / "demo", h.demo_files(**files))
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    cfg = h.demo_config()
    return work, scratch, cfg, find_scenario(work, cfg, "D1a")


def _run(tmp_path: Path, **files: str) -> tuple[list[str], list[str]]:
    work, scratch, cfg, scenario = _setup(tmp_path, **files)
    return assertion_check.check_row(work, cfg.adapter, ROW, scenario, scratch)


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


def test_a_strict_assertion_kills_every_nudge(tmp_path: Path) -> None:
    errors, notes = _run(tmp_path)
    assert errors == []
    assert notes == []


def test_weakened_glue_survives_and_is_reported(tmp_path: Path) -> None:
    errors, _ = _run(tmp_path, steps=h.WEAK_STEPS)
    assert errors == ["D1a: nudging $42 on line 6 left the row green"]


def test_a_row_red_at_head_is_deferred(tmp_path: Path) -> None:
    errors, notes = _run(tmp_path, engine=h.ENGINE_WRONG)
    assert errors == []
    assert "deferred" in notes[0]


def test_the_feature_file_is_restored(tmp_path: Path) -> None:
    _run(tmp_path)
    assert (tmp_path / "demo" / "demo.feature").read_text(encoding="utf-8") == h.DEMO_FEATURE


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
    errors, _ = assertion_check.check_row(work, cfg.adapter, ROW, scenario, scratch)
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


def test_a_scenario_outside_the_work_tree_is_refused(tmp_path: Path) -> None:
    work, scratch, cfg, scenario = _setup(tmp_path)
    other = h.write_files(tmp_path / "other", h.demo_files())
    foreign = find_scenario(other, h.demo_config(), "D1a")
    before = foreign.path.read_bytes()
    with pytest.raises(ValueError, match="outside"):
        assertion_check.check_row(work, cfg.adapter, ROW, foreign, scratch)
    assert foreign.path.read_bytes() == before
    assert scenario.path.is_file()
