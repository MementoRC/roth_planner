"""Assertion check (spec 2026-11-27 Sec 5, Resolved P): nudge each expected value in the
feature file of a disposable work tree and run the row; the row must fail on its assertion
for the nudge up or the nudge down.

The feature text is data only: values are located with the literal scanner, never evaluated.
Only a "red" run of kind "assertion" counts as a kill; "error" and "not_collected" never do.
The file is rewritten in place (the glue binds to its path) and restored byte for byte on
every path. *work* must be a disposable copy, never the trusted checkout.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

from scripts.acceptance_gate import literals
from scripts.acceptance_gate.config import Adapter
from scripts.acceptance_gate.gherkin_rows import Scenario
from scripts.acceptance_gate.record import Row
from scripts.acceptance_gate.runner import run_row


def nudged_texts(
    feature_text: str, scenario: Scenario, expected: set[literals.Key]
) -> Iterator[tuple[str, list[str]]]:
    """Per expected literal in a Then step: (description, [text nudged up, text nudged down]).

    Raises ValueError when a step's text is not found on its reported line.
    """
    lines = feature_text.split("\n")  # "\r" stays on its line, so CRLF files round-trip
    for step in scenario.section("then"):
        index = step.line - 1
        line = lines[index] if 0 <= index < len(lines) else ""
        offset = line.find(step.text)
        if offset < 0:
            raise ValueError(f"line {step.line}: the Then step text is not on that line")
        for lit in literals.find_literals(step.text):
            if lit.key not in expected:
                continue
            start, end = offset + lit.start, offset + lit.end
            variants = [
                "\n".join(
                    [
                        *lines[:index],
                        line[:start] + literals.nudge(lit, d) + line[end:],
                        *lines[index + 1 :],
                    ]
                )
                for d in (1, -1)
            ]
            yield f"{lit.text} on line {step.line}", variants


def _kind(
    feature: Path, text: str, work: Path, adapter: Adapter, row_id: str, scratch: Path
) -> str:
    feature.write_text(text, encoding="utf-8", newline="")
    return run_row(work, adapter, row_id, scratch).kind


def _inside(work: Path, path: Path) -> bool:
    return not path.is_symlink() and path.resolve().is_relative_to(work.resolve())


def _survivor_message(row_id: str, description: str, kinds: list[str]) -> str:
    if set(kinds) == {"passed"}:
        return f"{row_id}: nudging {description} left the row green"
    return (
        f"{row_id}: nudging {description} did not turn the row red on its assertion "
        f"(up: {kinds[0]}, down: {kinds[1]})"
    )


def check_row(
    work: Path, adapter: Adapter, row: Row, scenario: Scenario, scratch: Path
) -> tuple[list[str], list[str]]:
    """(errors, notes) for one row; *work* is a disposable copy holding *scenario*'s file."""
    feature = scenario.path
    if not _inside(work, feature):
        raise ValueError(f"{feature} is outside the work tree {work} or is a symlink")
    baseline = run_row(work, adapter, row.row_id, scratch)
    if baseline.kind == "assertion":
        return [], [f"{row.row_id}: red at head (fix not merged yet); assertion check deferred"]
    if baseline.kind != "passed":
        return [f"{row.row_id}: at head the row is {baseline.kind}: {baseline.detail}"], []
    original = feature.read_bytes()
    expected = {literals.key_of(v) for v in row.expected}
    errors: list[str] = []
    try:
        text = original.decode("utf-8", errors="replace")
        for description, variants in nudged_texts(text, scenario, expected):
            kinds: list[str] = []
            for variant in variants:
                kinds.append(_kind(feature, variant, work, adapter, row.row_id, scratch))
                if kinds[-1] == "assertion":
                    break
            if kinds[-1] != "assertion":
                errors.append(_survivor_message(row.row_id, description, kinds))
    except ValueError as exc:
        errors.append(f"{row.row_id}: cannot nudge the feature file: {exc}")
    finally:
        feature.write_bytes(original)
    return errors, []
