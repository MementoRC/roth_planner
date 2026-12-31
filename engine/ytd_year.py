"""Which tax year a YTD snapshot is for, and whether it applies to the base year (#129).

A snapshot left over from another tax year must never be merged into the base
year. A snapshot whose year is unknown (None) is applied as before.
"""

from dataclasses import fields

from models.household import Household
from models.ytd_income import YTDSnapshot


def ytd_year_mismatch(hh: Household, ytd: YTDSnapshot | None) -> int | None:
    """The snapshot's tax year when it differs from ``hh.base_year``, else None."""
    year: int | None = getattr(ytd, "tax_year", None)
    if year is None or year == hh.base_year:
        return None
    return year


def applicable_ytd(hh: Household, ytd: YTDSnapshot | None) -> YTDSnapshot | None:
    """``ytd`` if it is for the base year (or its year is unknown), else None."""
    return None if ytd_year_mismatch(hh, ytd) is not None else ytd


def ytd_year_warning(hh: Household, ytd: YTDSnapshot | None) -> str | None:
    """The warning for a saved YTD snapshot from another tax year, else None (#129)."""
    year = ytd_year_mismatch(hh, ytd)
    if year is None:
        return None
    return (
        f"The year-to-date figures are from tax year {year} and are not applied to "
        f"base year {hh.base_year}."
    )


def prepare_manual_snapshot(hh: Household, ytd: YTDSnapshot) -> tuple[YTDSnapshot, int | None]:
    """``(snapshot, other_year)`` for the manual-entry form (#129).

    A snapshot with no amounts is simply dated to the base year. One that holds
    amounts is NEVER relabelled: that would carry another year's figures into
    the base year. It comes back unchanged with its own year as ``other_year``.
    """
    other_year = ytd_year_mismatch(hh, ytd)
    if other_year is None:
        return ytd, None
    if ytd_is_blank(ytd):
        return ytd.overlay(tax_year=hh.base_year), None
    return ytd, other_year


def ytd_is_blank(ytd: YTDSnapshot) -> bool:
    """True when the snapshot holds no amounts, events or per-owner entries."""
    for f in fields(ytd):
        if f.name.endswith("_ytd") and getattr(ytd, f.name):
            return False
    return not (ytd.income_events or ytd.gain_events or ytd.by_owner or ytd.manual_marks)
