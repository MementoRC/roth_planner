"""Glue lint: frozen literals and arithmetic on expected values; advisory formula heuristics."""

from __future__ import annotations

from decimal import Decimal

import pytest

from scripts.acceptance_gate import glue_lint

EXPECTED = {("money", Decimal("136200")), ("percent", Decimal("20"))}

GOOD = """
from pytest_bdd import parsers, then

from tests.acceptance import dsl


@then(parsers.parse("the 0% LTCG harvest is {amount}"))
def _harvest(ctx, amount):
    assert dsl.within_a_dollar(ctx["view"].amount, dsl.money(amount)), ctx["view"]
"""


def test_parsed_step_values_pass() -> None:
    assert glue_lint.literal_findings("t.py", GOOD, EXPECTED) == []


def test_frozen_number_fraction_and_string_are_flagged() -> None:
    src = 'X = 136200\nY = 0.2\n@then("the harvest is $136,200")\ndef _h(ctx):\n    assert ctx["v"] == X\n'
    found = sorted((f.line, f.rule) for f in glue_lint.literal_findings("t.py", src, EXPECTED))
    assert found == [(1, "frozen_literal"), (2, "frozen_literal"), (3, "frozen_literal")]


def test_arithmetic_on_a_step_value_is_flagged() -> None:
    src = (
        "\n"
        '@then(parsers.parse("MAGI falls by {amount}"))\n'
        "def _falls(ctx, amount):\n"
        "    loss = dsl.money(amount)\n"
        '    assert ctx["before"] - ctx["after"] == loss\n'
        '    assert ctx["after"] == ctx["before"] - loss\n'
    )
    found = [(f.line, f.rule) for f in glue_lint.literal_findings("t.py", src, set())]
    assert found == [(6, "arithmetic_on_expected")]


def test_formula_heuristics_only_warn() -> None:
    details = [
        f.detail
        for f in glue_lint.formula_warnings(
            "t.py", "def f(x):\n    return min(x, 3000) * 0.15 + 98900\n"
        )
    ]
    assert any("min()" in d for d in details)
    assert any("rate arithmetic" in d for d in details)
    assert any("98900" in d for d in details)


def test_syntax_error_becomes_a_blocking_finding() -> None:
    found = glue_lint.literal_findings("t.py", "def broken(:\n", EXPECTED)
    assert [(f.line, f.rule) for f in found] == [(1, "unparsable_glue")]
    assert glue_lint.formula_warnings("t.py", "def broken(:\n") == []


def test_deeply_nested_source_becomes_a_finding_not_a_crash() -> None:
    src = "x = " + "(" * 5000 + "1" + ")" * 5000 + "\n"
    found = glue_lint.literal_findings("t.py", src, EXPECTED)
    assert [f.rule for f in found] == ["unparsable_glue"]
    assert glue_lint.formula_warnings("t.py", src) == []


def test_recursion_error_becomes_a_finding() -> None:
    src = "x = " + "1+" * 90000 + "1"
    assert len(src) < glue_lint.MAX_SOURCE_CHARS
    found = glue_lint.literal_findings("t.py", src, EXPECTED)
    assert [(f.rule, f.detail) for f in found] == [("unparsable_glue", "nesting too deep to parse")]
    assert glue_lint.formula_warnings("t.py", src) == []


def test_memory_error_becomes_a_finding(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_args: object, **_kwargs: object) -> None:
        raise MemoryError

    monkeypatch.setattr(glue_lint.ast, "parse", boom)
    found = glue_lint.literal_findings("t.py", "x = 1\n", EXPECTED)
    assert [(f.rule, f.detail) for f in found] == [("unparsable_glue", "cannot parse: MemoryError")]
    assert glue_lint.formula_warnings("t.py", "x = 1\n") == []


def test_signed_constants_match_a_negative_expected_value() -> None:
    expected = {("money", Decimal("-500")), ("percent", Decimal("-20"))}
    src = "A = -500\nB = -0.2\nC = +500\nD = 500\nE = -(500)\n"
    found = [(f.line, f.rule) for f in glue_lint.literal_findings("t.py", src, expected)]
    assert found == [(1, "frozen_literal"), (2, "frozen_literal"), (5, "frozen_literal")]


def test_unsigned_operand_of_a_minus_is_not_matched_on_its_own() -> None:
    src = "A = -500\n"
    assert glue_lint.literal_findings("t.py", src, {("money", Decimal("500"))}) == []


def test_null_byte_becomes_a_finding() -> None:
    found = glue_lint.literal_findings("t.py", "x = 1\x00\n", EXPECTED)
    assert [f.rule for f in found] == ["unparsable_glue"]


def test_oversized_source_is_refused_without_parsing() -> None:
    src = "x = 1\n" * (glue_lint.MAX_SOURCE_CHARS // 6 + 1)
    found = glue_lint.literal_findings("t.py", src, EXPECTED)
    assert [(f.line, f.rule) for f in found] == [(0, "input_too_large")]
    assert glue_lint.formula_warnings("t.py", src) == []
