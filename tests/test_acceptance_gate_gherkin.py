"""Row ID -> Gherkin scenario, with steps split by section."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.acceptance_gate import gherkin_rows
from tests import acceptance_gate_helpers as h


def _write(root: Path, text: str = h.ROWS_FEATURE) -> None:
    (root / "demo.feature").write_text(text, encoding="utf-8")


def test_finds_the_scenario_and_splits_sections(tmp_path: Path) -> None:
    _write(tmp_path)
    scenario = gherkin_rows.find_scenario(tmp_path, h.demo_config(), "D7a")
    assert scenario.name == "D7a: A row"
    assert [s.section for s in scenario.steps] == [
        "given",
        "given",
        "given",
        "when",
        "then",
        "then",
    ]
    assert scenario.section("then")[0].line == 10
    assert scenario.section("then")[1].text == "the rate is 15%"
    assert [lit.text for lit in scenario.literals("then")] == ["$40,000", "15%"]
    assert [lit.text for lit in scenario.literals("given", "when")] == ["$50,000", "20%"]


def test_missing_and_duplicate_rows_raise(tmp_path: Path) -> None:
    _write(tmp_path)
    with pytest.raises(gherkin_rows.SpecError, match="found 0"):
        gherkin_rows.find_scenario(tmp_path, h.demo_config(), "D9z")
    _write(tmp_path, h.ROWS_FEATURE + "\n  Scenario: D7a: Again\n    Given nothing\n")
    with pytest.raises(gherkin_rows.SpecError, match="found 2"):
        gherkin_rows.find_scenario(tmp_path, h.demo_config(), "D7a")


def test_scenario_outline_rows_are_rejected(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "Feature: O\n\n  Scenario Outline: D8a: Outline\n    Given <x>\n\n"
        "    Examples:\n      | x |\n      | 1 |\n",
    )
    with pytest.raises(gherkin_rows.SpecError, match="Scenario Outline"):
        gherkin_rows.find_scenario(tmp_path, h.demo_config(), "D8a")


@pytest.mark.parametrize(
    "bad", ["D7a; rm -rf /", "D7a\n", "D7a -k x", "$(id)", "", "d7a", "../D7a"]
)
def test_row_ids_outside_the_adapter_pattern_are_rejected(tmp_path: Path, bad: str) -> None:
    _write(tmp_path)
    with pytest.raises(gherkin_rows.SpecError, match="does not match"):
        gherkin_rows.find_scenario(tmp_path, h.demo_config(), bad)


def test_symlinked_feature_files_are_rejected(tmp_path: Path) -> None:
    real = tmp_path / "elsewhere.txt"
    real.write_text(h.ROWS_FEATURE, encoding="utf-8")
    (tmp_path / "demo.feature").symlink_to(real)
    with pytest.raises(gherkin_rows.SpecError, match="symlink"):
        gherkin_rows.find_scenario(tmp_path, h.demo_config(), "D7a")


def test_dangling_feature_symlinks_are_rejected(tmp_path: Path) -> None:
    (tmp_path / "demo.feature").symlink_to(tmp_path / "nowhere.txt")
    with pytest.raises(gherkin_rows.SpecError, match="symlink"):
        gherkin_rows.find_scenario(tmp_path, h.demo_config(), "D7a")


def test_unparsable_and_oversized_feature_files_raise_spec_error(tmp_path: Path) -> None:
    _write(tmp_path, "Scenario: D7a: A\n  Given x\n")
    with pytest.raises(gherkin_rows.SpecError, match="demo.feature"):
        gherkin_rows.find_scenario(tmp_path, h.demo_config(), "D7a")
    _write(tmp_path, "#" * (gherkin_rows.MAX_FEATURE_BYTES + 1))
    with pytest.raises(gherkin_rows.SpecError, match="too large"):
        gherkin_rows.find_scenario(tmp_path, h.demo_config(), "D7a")
