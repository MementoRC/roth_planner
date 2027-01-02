"""Tax Year picker on the Roth eligibility page: options come from the tables."""

import pytest

from engine.roth_contribution import CONTRIB_LIMIT_BY_YEAR, ROTH_PHASEOUT_BY_YEAR
from views.roth_eligibility import (
    catchup_50_for_year,
    contrib_limit_for_year,
    default_year_index,
    roth_phaseout_for_year,
    tax_year_options,
    trad_deduction_is_estimated,
    trad_deduction_phaseout_for_year,
)


@pytest.mark.parametrize(("year", "expected"), [(2025, False), (2026, False), (2027, True)])
def test_trad_deduction_is_estimated(year, expected):
    assert trad_deduction_is_estimated(year) is expected


def test_options_include_2027_and_come_from_tables():
    opts = tax_year_options()
    assert 2027 in opts
    assert opts == sorted(opts)
    assert set(opts) <= set(CONTRIB_LIMIT_BY_YEAR)
    assert set(opts) <= set(ROTH_PHASEOUT_BY_YEAR)


def test_options_restricted_to_years_with_both_tables(monkeypatch):
    monkeypatch.setitem(CONTRIB_LIMIT_BY_YEAR, 2099, 1)
    assert 2099 not in tax_year_options()


def test_default_index_uses_base_year_when_listed():
    assert default_year_index([2025, 2026, 2027], 2026) == 1


@pytest.mark.parametrize("base_year", [2019, 2040])
def test_default_index_falls_back_to_latest(base_year):
    assert default_year_index([2025, 2026, 2027], base_year) == 2


@pytest.mark.parametrize("filing", ["MFJ", "Single", "MFS"])
def test_2027_lookups_do_not_raise(filing):
    lower, upper = roth_phaseout_for_year(2027, filing)
    assert upper > lower
    assert contrib_limit_for_year(2027) > 0
    assert catchup_50_for_year(2027) > 0


@pytest.mark.parametrize("key", ["MFJ_active", "MFJ_spouse_only", "Single"])
def test_2027_trad_deduction_lookup_does_not_raise(key):
    lower, upper = trad_deduction_phaseout_for_year(2027, key)
    assert upper > lower
