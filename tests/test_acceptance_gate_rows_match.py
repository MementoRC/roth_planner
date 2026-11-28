"""The values the spec row asserts equal the derivation record."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from scripts.acceptance_gate import record, rows_match
from scripts.acceptance_gate.gherkin_rows import Scenario, find_scenario
from tests import acceptance_gate_helpers as h

_INPUTS = {"wage": "$50,000", "turnover": "20%"}


def _scenario(tmp_path: Path) -> Scenario:
    (tmp_path / "demo.feature").write_text(h.ROWS_FEATURE, encoding="utf-8")
    return find_scenario(tmp_path, h.demo_config(), "D7a")


def _row(expected: tuple[str, ...], probes: tuple[str, ...] = (), inputs: Any = None) -> record.Row:
    return record.Row("D7a", expected, probes, inputs or _INPUTS, "none", {})


def test_matching_row_passes(tmp_path: Path) -> None:
    assert rows_match.check_row(_row(("$40,000", "15%")), _scenario(tmp_path)) == []


def test_probes_count_as_asserted(tmp_path: Path) -> None:
    assert rows_match.check_row(_row(("$40,000",), ("15%",)), _scenario(tmp_path)) == []


def test_a_changed_value_is_reported(tmp_path: Path) -> None:
    errors = rows_match.check_row(_row(("$41,000", "15%")), _scenario(tmp_path))
    assert len(errors) == 1
    assert "Then steps assert" in errors[0]


def test_equal_values_in_a_different_spelling_match(tmp_path: Path) -> None:
    assert rows_match.check_row(_row(("$40000.00", "15.0%")), _scenario(tmp_path)) == []


def test_inputs_must_cover_given_values(tmp_path: Path) -> None:
    errors = rows_match.check_row(
        _row(("$40,000", "15%"), inputs={"wage": "$50,000"}), _scenario(tmp_path)
    )
    assert len(errors) == 1
    assert "percent:20" in errors[0]


def test_check_reports_a_row_without_a_scenario(tmp_path: Path) -> None:
    _scenario(tmp_path)
    rec = record.Record(
        tmp_path / "x.yaml",
        9001,
        "a" * 40,
        {},
        (record.Row("D9z", ("$1",), (), {"a": "b"}, "none", {}),),
    )
    errors = rows_match.check(tmp_path, h.demo_config(), [rec])
    assert len(errors) == 1
    assert "found 0" in errors[0]
