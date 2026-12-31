"""A YTD snapshot is applied to the base year only when it is for that tax year (#129)."""

from engine.scenario import (
    ConversionPlan,
    ProjectionState,
    project_year_step,
    project_year_with_draw,
    run_scenario,
)
from engine.ytd_year import prepare_manual_snapshot, ytd_year_warning
from models.household import Household
from models.ytd_income import YTDSnapshot


def _first_year_magi(hh: Household, ytd: YTDSnapshot | None) -> float:
    return run_scenario(hh, ConversionPlan(), "t", end_age=65, ytd=ytd).years[0].magi


def test_mismatched_year_snapshot_is_not_applied():
    hh = Household()
    stale = YTDSnapshot(tax_year=hh.base_year - 1, ltcg_ytd=200_000, wages_ytd=90_000)
    assert _first_year_magi(hh, stale) == _first_year_magi(hh, None)


def test_matching_year_snapshot_is_applied():
    hh = Household()
    current = YTDSnapshot(tax_year=hh.base_year, ltcg_ytd=200_000)
    assert _first_year_magi(hh, current) > _first_year_magi(hh, None) + 100_000


def test_snapshot_with_no_year_is_applied_as_before():
    hh = Household()
    legacy = YTDSnapshot(ltcg_ytd=200_000)
    legacy.tax_year = None  # type: ignore[assignment]  # legacy payload with no year
    assert _first_year_magi(hh, legacy) > _first_year_magi(hh, None) + 100_000


def test_project_year_step_ignores_a_mismatched_snapshot():
    hh = Household()
    plan = ConversionPlan()
    stale = YTDSnapshot(tax_year=hh.base_year - 1, ltcg_ytd=200_000, wages_ytd=90_000)
    with_stale = project_year_step(0, hh, plan, stale, 0.0, ProjectionState.initial(hh))
    without = project_year_step(0, hh, plan, None, 0.0, ProjectionState.initial(hh))
    assert with_stale.yr.magi == without.yr.magi


def test_project_year_with_draw_ignores_a_mismatched_snapshot():
    hh = Household()
    plan = ConversionPlan()
    stale = YTDSnapshot(tax_year=hh.base_year - 1, ltcg_ytd=200_000, wages_ytd=90_000)
    with_stale = project_year_with_draw(0, hh, plan, stale, 0.0, ProjectionState.initial(hh), None)
    without = project_year_with_draw(0, hh, plan, None, 0.0, ProjectionState.initial(hh), None)
    assert with_stale.yr.magi == without.yr.magi


def test_manual_entry_never_relabels_a_snapshot_with_amounts():
    hh = Household()
    held = YTDSnapshot(tax_year=hh.base_year - 1, wages_ytd=9_000.0)
    kept, other_year = prepare_manual_snapshot(hh, held)
    assert kept.tax_year == hh.base_year - 1
    assert kept.wages_ytd == 9_000.0
    assert other_year == hh.base_year - 1


def test_manual_entry_dates_a_blank_snapshot_to_the_base_year():
    hh = Household()
    blank, other_year = prepare_manual_snapshot(hh, YTDSnapshot(tax_year=hh.base_year - 1))
    assert blank.tax_year == hh.base_year
    assert other_year is None


def test_warning_helper_returns_the_mismatch():
    hh = Household()
    message = ytd_year_warning(hh, YTDSnapshot(tax_year=hh.base_year - 1, wages_ytd=1.0))
    assert message is not None
    assert str(hh.base_year - 1) in message
    assert str(hh.base_year) in message
    assert ytd_year_warning(hh, YTDSnapshot(tax_year=hh.base_year)) is None
    assert ytd_year_warning(hh, None) is None
