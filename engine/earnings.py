"""Projected part-time W-2 wages per person (Setup > Household). NO Streamlit imports.

Each person enters an annual amount earned through an end age
(``Household.part_time_wages``). The projection adds it to ordinary income,
AGI and MAGI, and Roth contribution compensation counts it.

Base year: the YTD snapshot's wages are already in the year's income, so only
the part of the projection above that person's YTD wages is added. The year's
wages are then ``max(projected, YTD)``, the same rule as option income
(scheduled vs realized exercises). Unattributed YTD wages belong to "you".
"""

from __future__ import annotations

from models.household import Household
from models.ytd_income import YTDSnapshot


def owned_ytd(ytd: YTDSnapshot, owner: str, field_name: str) -> float:
    """*owner*'s share of a YTD field; an unattributed snapshot belongs to "you"."""
    if ytd.by_owner:
        return ytd.owner_value(owner, field_name)
    return float(getattr(ytd, field_name)) if owner == "you" else 0.0


def projected_wages(
    hh: Household,
    year: int,
    ytd: YTDSnapshot | None = None,
    alive: tuple[bool, bool] = (True, True),
) -> tuple[float, float]:
    """``(you, spouse)`` projected wages in *year* not already in *ytd* (base year only)."""
    out: list[float] = []
    for person, living in zip(("you", "spouse"), alive, strict=True):
        wages = hh.part_time_wages(person, year) if living else 0.0
        if ytd is not None:
            wages = max(wages - max(owned_ytd(ytd, person, "wages_ytd"), 0.0), 0.0)
        out.append(wages)
    return out[0], out[1]
