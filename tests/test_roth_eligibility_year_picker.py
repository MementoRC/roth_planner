"""Tax Year picker on the Roth eligibility page: options come from the tables."""

import pytest

from engine.roth_contribution import (
    CATCHUP_50_BY_YEAR,
    CONTRIB_LIMIT_BY_YEAR,
    ROTH_PHASEOUT_BY_YEAR,
)
from views.roth_eligibility import (
    _render_recharacterization,
    catchup_50_for_year,
    contrib_limit_for_year,
    default_year_index,
    roth_phaseout_for_year,
    tax_year_options,
    trad_deduction_estimate_note,
    trad_deduction_is_estimated,
    trad_deduction_phaseout_for_year,
)


def test_estimate_note_only_for_estimated_year_with_threshold():
    note = trad_deduction_estimate_note(2027, True)
    assert "2027" in note
    assert "estimated" in note
    assert "not the published IRS values" in note
    assert trad_deduction_estimate_note(2027, False) is None
    assert trad_deduction_estimate_note(2026, True) is None


@pytest.mark.parametrize(("year", "expect_caption"), [(2027, True), (2026, False)])
def test_recharacterization_shows_estimate_caption(monkeypatch, year, expect_caption):
    from unittest.mock import MagicMock

    fake_st = MagicMock()
    monkeypatch.setattr("views.roth_eligibility.st", fake_st)
    _render_recharacterization(
        "Tester", year, 1_000, 1_000.0, 300_000.0, "MFJ", 250_000.0, 260_000.0, True
    )
    captions = [c.args[0] for c in fake_st.caption.call_args_list]
    assert any("estimated" in c for c in captions) is expect_caption
    assert any("not the published IRS values" in c for c in captions) is expect_caption


def test_recharacterization_threshold_uses_household_cpi(monkeypatch):
    from unittest.mock import MagicMock

    cpi = 0.09
    _, upper = trad_deduction_phaseout_for_year(2027, "MFJ_active", cpi=cpi)
    _, default_upper = trad_deduction_phaseout_for_year(2027, "MFJ_active")
    assert upper != default_upper
    fake_st = MagicMock()
    monkeypatch.setattr("views.roth_eligibility.st", fake_st)

    def markdowns(magi):
        fake_st.reset_mock()
        _render_recharacterization(
            "Tester", 2027, 1_000, 1_000.0, magi, "MFJ", 250_000.0, 260_000.0, True, cpi=cpi
        )
        return " ".join(str(c.args[0]) for c in fake_st.markdown.call_args_list)

    assert "not deductible" in markdowns(upper + 1)
    assert "not deductible" not in markdowns(upper - 1)


@pytest.mark.parametrize(("year", "expected"), [(2025, False), (2026, False), (2027, True)])
def test_trad_deduction_is_estimated(year, expected):
    assert trad_deduction_is_estimated(year) is expected


def test_options_include_2027_and_come_from_tables():
    opts = tax_year_options()
    assert 2027 in opts
    assert opts == sorted(opts)
    assert opts == sorted(set(CONTRIB_LIMIT_BY_YEAR) & set(ROTH_PHASEOUT_BY_YEAR))


def test_options_restricted_to_years_with_both_tables(monkeypatch):
    monkeypatch.setitem(CONTRIB_LIMIT_BY_YEAR, 2099, 1)
    assert 2099 not in tax_year_options()


def test_year_added_to_both_tables_appears(monkeypatch):
    monkeypatch.setitem(CONTRIB_LIMIT_BY_YEAR, 2099, 1)
    monkeypatch.setitem(ROTH_PHASEOUT_BY_YEAR, 2099, {})
    assert tax_year_options()[-1] == 2099


def test_default_index_uses_base_year_when_listed():
    assert default_year_index([2025, 2026, 2027], 2026) == 1


@pytest.mark.parametrize("base_year", [2019, 2040])
def test_default_index_falls_back_to_latest(base_year):
    assert default_year_index([2025, 2026, 2027], base_year) == 2


@pytest.mark.parametrize("filing", ["MFJ", "Single", "MFS"])
def test_2027_lookups_do_not_raise(filing):
    lower, upper = roth_phaseout_for_year(2027, filing)
    assert upper > lower
    assert contrib_limit_for_year(2027) == CONTRIB_LIMIT_BY_YEAR[2027]
    assert catchup_50_for_year(2027) == CATCHUP_50_BY_YEAR[2027]


@pytest.mark.parametrize(
    ("filing", "expected"), [("MFJ", (250_000, 260_000)), ("Single", (158_000, 173_000))]
)
def test_2027_roth_phaseout_matches_table(filing, expected):
    assert roth_phaseout_for_year(2027, filing) == expected


@pytest.mark.parametrize("key", ["MFJ_active", "MFJ_spouse_only", "Single"])
def test_2027_trad_deduction_lookup_does_not_raise(key):
    lower, upper = trad_deduction_phaseout_for_year(2027, key)
    assert upper > lower
