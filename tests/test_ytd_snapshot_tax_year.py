"""A YTD snapshot is applied to the base year only when it is for that tax year (#129)."""

from engine.scenario import ConversionPlan, run_scenario
from models.household import Household
from models.ytd_income import YTDSnapshot


def _run(ytd: YTDSnapshot | None, **hh_kwargs):
    hh = Household(living_expenses=0.0, **hh_kwargs)
    return hh, run_scenario(hh, ConversionPlan(), "t", end_age=65, ytd=ytd)


def test_mismatched_year_snapshot_is_ignored_and_flagged():
    hh = Household()
    stale = YTDSnapshot(tax_year=hh.base_year - 1, ltcg_ytd=200_000, wages_ytd=90_000)
    _, ignored = _run(stale)
    _, baseline = _run(None)

    assert ignored.ytd_ignored_tax_year == hh.base_year - 1
    assert ignored.years[0].magi == baseline.years[0].magi
    assert ignored.years[0].ytd_ltcg == 0.0
    assert ignored.years[0].ytd_wages == 0.0


def test_matching_year_snapshot_is_applied_and_not_flagged():
    hh = Household()
    ytd = YTDSnapshot(tax_year=hh.base_year, ltcg_ytd=200_000)
    _, result = _run(ytd)

    assert result.ytd_ignored_tax_year is None
    assert result.years[0].ytd_ltcg == 200_000
    assert result.years[0].magi > 200_000


def test_no_snapshot_is_not_flagged():
    _, result = _run(None)
    assert result.ytd_ignored_tax_year is None


def test_legacy_snapshot_without_year_keeps_applying():
    ytd = YTDSnapshot(ltcg_ytd=200_000)
    ytd.tax_year = None  # type: ignore[assignment]  # legacy payload with no year
    _, result = _run(ytd)

    assert result.ytd_ignored_tax_year is None
    assert result.years[0].ytd_ltcg == 200_000
