"""Money and percent literals: find, key, nudge."""

from __future__ import annotations

from decimal import Decimal

import pytest

from scripts.acceptance_gate import literals


def test_finds_money_and_percent_in_order() -> None:
    found = literals.find_literals("Then the MAGI is $218,000 and 20% of $1,000.50, in 2027")
    assert [f.text for f in found] == ["$218,000", "20%", "$1,000.50"]
    assert [f.key for f in found] == [
        ("money", Decimal("218000")),
        ("percent", Decimal("20")),
        ("money", Decimal("1000.50")),
    ]


def test_trailing_punctuation_is_not_part_of_the_literal() -> None:
    assert [f.text for f in literals.find_literals("is $136,200, then $5.")] == ["$136,200", "$5"]


def test_negative_money() -> None:
    assert literals.key_of("-$3,000") == ("money", Decimal("-3000"))


@pytest.mark.parametrize("text", ["136200", "$1 and $2", "about $5", ""])
def test_key_of_rejects_non_literals(text: str) -> None:
    with pytest.raises(ValueError, match="not a single"):
        literals.key_of(text)


def test_is_literal() -> None:
    assert literals.is_literal("$42")
    assert not literals.is_literal(42)


def test_nudge_money_uses_ten_dollars_or_one_percent() -> None:
    assert literals.nudge(literals.find_literals("$400")[0], 1) == "$410"
    assert literals.nudge(literals.find_literals("$218,000")[0], -1) == "$215,820"
    assert literals.nudge(literals.find_literals("$202.90")[0], 1) == "$212.90"


def test_nudge_percent_moves_one_point() -> None:
    assert literals.nudge(literals.find_literals("20%")[0], -1) == "19%"
