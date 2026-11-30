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


def test_range_dash_is_not_a_sign() -> None:
    assert [f.text for f in literals.find_literals("10-20%")] == ["20%"]
    assert [f.text for f in literals.find_literals("well-$5")] == ["$5"]


def test_thousands_separator_fragments_are_not_literals() -> None:
    assert literals.find_literals("1,000%") == []
    assert literals.find_literals("$1,2345") == []


def test_non_ascii_digits_do_not_match() -> None:
    assert literals.find_literals("$٤٢ and ٢٠%") == []


def test_start_end_offsets() -> None:
    (found,) = literals.find_literals("xx $42 yy")
    assert (found.start, found.end) == (3, 6)


def test_nudge_rejects_bad_direction() -> None:
    with pytest.raises(ValueError, match="direction"):
        literals.nudge(literals.find_literals("$400")[0], 2)


def test_nudge_pins_half_even_step_and_floor() -> None:
    assert literals.nudge(literals.find_literals("$1,050")[0], 1) == "$1,060"
    assert literals.nudge(literals.find_literals("$1,000")[0], 1) == "$1,010"


def test_nudge_decimal_and_negative_values() -> None:
    assert literals.nudge(literals.find_literals("20.5%")[0], -1) == "19.5%"
    assert literals.nudge(literals.find_literals("-5%")[0], -1) == "-6%"
    assert literals.nudge(literals.find_literals("-$400")[0], 1) == "-$390"


def test_equal_keys_for_equal_values() -> None:
    assert literals.key_of("$1,000.50") == literals.key_of("$1000.5")


def test_about_prefix_is_not_a_literal() -> None:
    assert not literals.is_literal("about $5")
