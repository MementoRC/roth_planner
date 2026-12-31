"""PR #174 Codex r1: a year funded only from Roth is priced like run_scenario.

The Sweet Spot base and draw solver count the taxable earnings of a Roth draw
as income and send a Roth-only shortfall through the draw solver, using the
ledgers the production replay (zero_conversion_roth_ledgers) builds.

Synthetic households only.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from engine.scenario_autofill import _conversion_for_draw, _RoomInputs, auto_fill_22
from engine.sweet_spot_compute import (
    base_income_for_year,
    forced_draw_fills,
    zero_conversion_ira_draws,
    zero_conversion_roth_ledgers,
    zero_conversion_years,
)
from engine.sweet_spot_draw_curve import _NO_EXTRA, _draw_solver
from engine.withdrawal_waterfall import WaterfallDraw
from models.household import Household

BASE_YEAR = 2026


def _roth_only_hh() -> Household:
    """No IRA, no brokerage: every dollar of living expenses comes from Roth."""
    return Household(
        your_age=50,
        spouse_age=48,
        base_year=BASE_YEAR,
        cpi_assumption=0.0,
        grants=[],
        brokerage_start=0.0,
        living_expenses=60_000.0,
        your_ira=0.0,
        spouse_ira=0.0,
        your_roth=250_000.0,
        spouse_roth=0.0,
        your_ss_fra=0.0,
        spouse_ss_fra=0.0,
    )


def _earnings_year(hh: Household) -> int:
    years = zero_conversion_years(hh)
    year = next((y for y, yr in sorted(years.items()) if yr.roth_earnings_income > 0.0), None)
    assert year is not None, "synthetic household must reach a taxable Roth-earnings year"
    return year


def test_roth_funded_year_with_no_ira_gets_zero_fill_in_every_year() -> None:
    hh = _roth_only_hh()
    draws = zero_conversion_ira_draws(hh)

    fills = forced_draw_fills(hh, ytd=None, net_inv_income=0.0, ira_draws=draws)

    assert fills
    assert all(fill == (0.0, 0.0) for fill in fills.values())


def test_partial_ira_left_after_the_draw_caps_the_fill() -> None:
    hh = _roth_only_hh()
    year = _earnings_year(hh)
    zero_years = dict(zero_conversion_years(hh))
    zero_years[year] = replace(
        zero_years[year], your_ira_begin=40_000.0, forced_your_ira_draw=10_000.0
    )
    draws = zero_conversion_ira_draws(hh)

    fills = forced_draw_fills(
        hh, ytd=None, net_inv_income=0.0, ira_draws=draws, zero_years=zero_years
    )

    assert fills[year][0] <= 30_000.0 + 1.0
    assert fills[year][1] == pytest.approx(30_000.0, abs=1.0)


def test_autofill_cell_is_zero_when_the_waterfall_draws_the_whole_ira() -> None:
    hh = _roth_only_hh()
    hh.your_ira = 30_000.0
    first = zero_conversion_years(hh)[BASE_YEAR]
    assert first.forced_your_ira_draw >= 30_000.0 - 1.0

    plan = auto_fill_22(hh)

    assert (plan.your_conversions.get(BASE_YEAR) or 0.0) == pytest.approx(0.0, abs=1.0)
    assert (plan.spouse_conversions.get(BASE_YEAR) or 0.0) == 0.0


def test_sweet_spot_base_magi_matches_run_scenario_in_a_roth_only_year() -> None:
    hh = _roth_only_hh()
    year = _earnings_year(hh)
    zero_year = zero_conversion_years(hh)[year]
    draws = zero_conversion_ira_draws(hh)

    base = base_income_for_year(hh, year, ira_draw=draws[year])

    assert zero_year.magi > 0.0
    assert base.base_magi == pytest.approx(zero_year.magi, abs=1.0)


def test_roth_only_shortfall_goes_through_the_solver_with_replayed_ledgers() -> None:
    hh = _roth_only_hh()
    year = _earnings_year(hh)
    years = zero_conversion_years(hh)
    draws = zero_conversion_ira_draws(hh)
    fills = forced_draw_fills(hh, ytd=None, net_inv_income=0.0, ira_draws=draws)
    base = base_income_for_year(hh, year, ira_draw=draws[year])
    ledgers = zero_conversion_roth_ledgers(hh, years, year)

    solve = _draw_solver(hh, base, 0.0, 0.0, years[year], fills, roth_ledgers=ledgers)

    assert solve is not None
    priced, extra = solve(50_000.0, _NO_EXTRA)
    assert extra.roth_income > 0.0
    assert extra.penalty > 0.0
    assert priced.magi > base.base_magi + 50_000.0


def test_autofill_room_shrinks_by_the_roth_earnings_the_draw_adds() -> None:
    inp = _RoomInputs(
        ordinary_gross=0.0,
        ytd_ordinary=None,
        other_fixed=0.0,
        combined_ss=0.0,
        ded_no_senior=0.0,
        phaseout_muni=0.0,
        ya_eff=50,
        sa_eff=48,
        year=BASE_YEAR,
        cpi=0.0,
        filing_status="MFJ",
    )

    def _room_fn(fixed_gross: float, ded: float, *_rest: object) -> float:
        return 100_000.0 - max(fixed_gross - ded, 0.0)

    draw = WaterfallDraw(0.0, 0.0, 0.0, 0.0, 0.0, 20_000.0, 0.0, 1, True, False)
    plain = _conversion_for_draw(inp, draw, _room_fn)
    with_earnings = _conversion_for_draw(inp, draw, _room_fn, roth_earnings=15_000.0)

    assert plain - with_earnings == pytest.approx(15_000.0, abs=1.0)
