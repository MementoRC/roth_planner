"""Rows match record: the values the spec rows assert equal the derivation record."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from scripts.acceptance_gate import literals
from scripts.acceptance_gate.config import Config
from scripts.acceptance_gate.gherkin_rows import Scenario, SpecError, find_scenario
from scripts.acceptance_gate.record import Record, Row


def _input_keys(value: object) -> set[literals.Key]:
    keys: set[literals.Key] = set()
    if isinstance(value, str):
        keys.update(lit.key for lit in literals.find_literals(value))
    elif isinstance(value, dict):
        for item in value.values():
            keys |= _input_keys(item)
    elif isinstance(value, list):
        for item in value:
            keys |= _input_keys(item)
    return keys


def _fmt(keys: Iterable[literals.Key]) -> str:
    return "[" + ", ".join(f"{kind}:{value}" for kind, value in keys) + "]"


def check_row(row: Row, scenario: Scenario) -> list[str]:
    errors = []
    asserted = scenario.keys("then")
    try:
        recorded = sorted(literals.key_of(v) for v in (*row.expected, *row.probes))
    except ValueError as exc:
        return [f"{row.row_id}: record value is not a literal: {exc}"]
    if asserted != recorded:
        errors.append(
            f"{row.row_id}: Then steps assert {_fmt(asserted)} but the record has {_fmt(recorded)}"
        )
    missing = sorted(set(scenario.keys("given", "when")) - _input_keys(row.inputs))
    if missing:
        errors.append(
            f"{row.row_id}: Given/When values {_fmt(missing)} are not in the record inputs"
        )
    return errors


def check(repo: Path, cfg: Config, records: Iterable[Record]) -> list[str]:
    errors: list[str] = []
    for rec in records:
        for row in rec.rows:
            try:
                errors += check_row(row, find_scenario(repo, cfg, row.row_id))
            except SpecError as exc:
                errors.append(str(exc))
    return errors
