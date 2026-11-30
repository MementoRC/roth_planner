"""Money and percent literals in spec and record text: find, key, nudge."""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal

LITERAL_RE = re.compile(
    r"(?<![\w,.])(?:"
    r"(?P<money>-?\$(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?!\d|,\d))"
    r"|(?P<pct>-?\d+(?:\.\d+)?%)"
    r")",
    re.ASCII,
)
_MIN_MONEY_NUDGE = Decimal(10)

Key = tuple[str, Decimal]


@dataclass(frozen=True)
class Literal:
    kind: str  # "money" or "percent"
    value: Decimal
    text: str
    start: int
    end: int

    @property
    def key(self) -> Key:
        return (self.kind, self.value)


def _value(text: str) -> Decimal:
    digits = text.replace("$", "").replace(",", "").replace("%", "").replace("-", "")
    value = Decimal(digits)
    return -value if text.startswith("-") else value


def find_literals(text: str) -> list[Literal]:
    """Every money ($1,234.50) or percent (20%) literal in *text*, in order."""
    return [
        Literal(
            "money" if match.group("money") else "percent",
            _value(match.group(0)),
            match.group(0),
            match.start(),
            match.end(),
        )
        for match in LITERAL_RE.finditer(text)
    ]


def key_of(text: str) -> Key:
    """The key of a string that is exactly one literal; ValueError otherwise."""
    stripped = text.strip()
    found = find_literals(stripped)
    if len(found) != 1 or found[0].text != stripped:
        raise ValueError(f"not a single money or percent literal: {text!r}")
    return found[0].key


def is_literal(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        key_of(value)
    except ValueError:
        return False
    return True


def _decimals(text: str) -> int:
    _, dot, frac = text.partition(".")
    return len(frac) if dot else 0


def format_money(value: Decimal, decimals: int) -> str:
    sign = "-" if value < 0 else ""
    return f"{sign}${abs(value):,.{decimals}f}"


def nudge(lit: Literal, direction: int) -> str:
    """The literal moved one step: 1 percentage point, or max($10, 1%) for money."""
    if direction not in (1, -1):
        raise ValueError(f"direction must be 1 or -1, got {direction!r}")
    if lit.kind == "percent":
        return f"{lit.value + direction:f}%"
    # quantize uses the default ROUND_HALF_EVEN context ($1,050 -> step 10).
    step = max(_MIN_MONEY_NUDGE, (abs(lit.value) / 100).quantize(Decimal(1)))
    return format_money(lit.value + direction * step, _decimals(lit.text))
