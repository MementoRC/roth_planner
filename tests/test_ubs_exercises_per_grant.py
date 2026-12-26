"""UBS-imported exercises as the per-grant base for the tax year.

All data is SYNTHETIC: made-up grant ids, strikes, shares and prices.
"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pytest
import streamlit as st

from engine import exercise_optimizer
from engine.exercise_optimizer import optimize_exercises
from engine.income_control import build_income_control
from engine.option_exercise_attribution import (
    GrantExercises,
    apply_ubs_grant_exercises,
    household_with_exercised,
    scheduled_shares,
    ubs_grant_exercises,
)
from engine.scenario_types import ConversionPlan
from engine.ubs_activity_csv import UbsActivityOrder, UbsExerciseLot
from models.grants import StockGrant
from models.household import Household
from models.ytd_income import YTDSnapshot
from views import _exercised, optimizer_panel
from views import _shared as shared

TAX_YEAR = 2026
PRICE = 200.0


def _lot(grant_number: str, grant_year: int, strike: float, qty: int) -> UbsExerciseLot:
    gross = PRICE * qty
    return UbsExerciseLot(
        grant_number=grant_number,
        grant_date=date(grant_year, 3, 1),
        grant_price=strike,
        grant_quantity=1000,
        execution_quantity=qty,
        open_quantity=0,
        cancel_quantity=0,
        total_fees=0.0,
        total_taxes=0.0,
        gross_proceeds=gross,
        net_proceeds=gross,
        funds_available_date=None,
    )


def _order(ref: str, when: date, *lots: UbsExerciseLot) -> UbsActivityOrder:
    return UbsActivityOrder(
        reference_number=ref,
        source="Options",
        entry_date=when,
        execution_date=when,
        quantity=sum(lot.execution_quantity for lot in lots),
        order_type="MKT",
        transaction_type="SDS",
        limit_price=None,
        execution_price=PRICE,
        entered_through="WEB",
        proceeds_method="",
        funds_available_date=None,
        total_shares_delivered=0,
        lots=lots,
    )


GRANT_LATE = StockGrant(year=2019, strike=100.0, shares=1000, expiry_year=2030, grant_id="N000111")
GRANT_SOON = StockGrant(year=2020, strike=130.0, shares=1000, expiry_year=2027, grant_id="N000222")


def _hh(*grants: StockGrant) -> Household:
    return Household(
        your_age=60,
        spouse_age=54,
        base_year=TAX_YEAR,
        grants=list(grants),
        stock_price_now=PRICE,
    )


# --- matching -------------------------------------------------------------


def test_lot_matches_grant_by_id_with_tolerant_rules() -> None:
    order = _order("R1", date(TAX_YEAR, 5, 1), _lot("111", 2019, 100.0, 400))
    result = ubs_grant_exercises([order], [GRANT_LATE, GRANT_SOON], TAX_YEAR)
    assert result.shares_by_grant == {"N000111": 400}
    assert result.dollars_by_grant == {"N000111": pytest.approx(40_000.0)}
    assert result.warnings == ()


def test_lot_falls_back_to_year_and_strike_when_grant_id_empty() -> None:
    grant = StockGrant(year=2019, strike=100.0, shares=1000, expiry_year=2030)
    order = _order("R1", date(TAX_YEAR, 5, 1), _lot("999999", 2019, 100.004, 250))
    result = ubs_grant_exercises([order], [grant], TAX_YEAR)
    assert result.shares_by_grant == {grant.key(): 250}
    assert result.warnings == ()


def test_lot_with_unmatched_id_uses_year_and_strike() -> None:
    order = _order("R1", date(TAX_YEAR, 5, 1), _lot("777777", 2020, 130.0, 100))
    result = ubs_grant_exercises([order], [GRANT_LATE, GRANT_SOON], TAX_YEAR)
    assert result.shares_by_grant == {"N000222": 100}


def test_unmatched_lot_warns_and_is_not_applied() -> None:
    order = _order("R1", date(TAX_YEAR, 5, 1), _lot("555555", 2018, 77.0, 100))
    result = ubs_grant_exercises([order], [GRANT_LATE, GRANT_SOON], TAX_YEAR)
    assert result.is_empty()
    assert len(result.warnings) == 1
    assert "555555" in result.warnings[0]
    assert "R1" in result.warnings[0]


def test_ambiguous_year_and_strike_warns_and_is_not_applied() -> None:
    twins = [
        StockGrant(year=2019, strike=100.0, shares=500, expiry_year=2029),
        StockGrant(year=2019, strike=100.0, shares=500, expiry_year=2030),
    ]
    order = _order("R1", date(TAX_YEAR, 5, 1), _lot("999999", 2019, 100.0, 100))
    result = ubs_grant_exercises([order], twins, TAX_YEAR)
    assert result.is_empty()
    assert "share its grant year and strike" in result.warnings[0]


def test_ambiguous_grant_number_warns_and_is_not_applied() -> None:
    grants = [
        StockGrant(year=2019, strike=100.0, shares=500, expiry_year=2029, grant_id="AB12345"),
        StockGrant(year=2019, strike=100.0, shares=500, expiry_year=2030, grant_id="CD12345"),
    ]
    order = _order("R1", date(TAX_YEAR, 5, 1), _lot("12345", 2019, 100.0, 100))
    result = ubs_grant_exercises([order], grants, TAX_YEAR)
    assert result.is_empty()
    assert "several grants" in result.warnings[0]


def test_other_year_orders_are_ignored() -> None:
    order = _order("R1", date(TAX_YEAR - 1, 12, 20), _lot("N000111", 2019, 100.0, 400))
    assert ubs_grant_exercises([order], [GRANT_LATE], TAX_YEAR).is_empty()


# --- ytd attributes -------------------------------------------------------


def test_apply_assigns_replacing_finextract_data_and_survives_copy() -> None:
    ytd = YTDSnapshot(tax_year=TAX_YEAR)
    ytd._option_exercises_by_grant = {"OLD": 1.0}  # type: ignore[attr-defined]
    order = _order("R1", date(TAX_YEAR, 5, 1), _lot("N000111", 2019, 100.0, 400))
    apply_ubs_grant_exercises(ytd, [order], [GRANT_LATE])
    assert ytd._option_exercises_by_grant == {"N000111": pytest.approx(40_000.0)}  # type: ignore[attr-defined]
    copy = ytd.overlay()
    assert copy._option_exercised_shares_by_grant == {"N000111": 400}  # type: ignore[attr-defined]


def test_apply_leaves_ytd_alone_without_orders_in_its_year() -> None:
    ytd = YTDSnapshot(tax_year=TAX_YEAR)
    ytd._option_exercises_by_grant = {"KEEP": 5.0}  # type: ignore[attr-defined]
    apply_ubs_grant_exercises(ytd, [], [GRANT_LATE])
    assert ytd._option_exercises_by_grant == {"KEEP": 5.0}  # type: ignore[attr-defined]


def test_data_is_rebuilt_after_reload(monkeypatch: pytest.MonkeyPatch) -> None:
    order = _order("R1", date(TAX_YEAR, 5, 1), _lot("N000111", 2019, 100.0, 400))
    monkeypatch.setattr(_exercised, "load_ubs_orders", lambda: [order])
    reloaded = YTDSnapshot(tax_year=TAX_YEAR)  # a reload has no transient attrs
    assert getattr(reloaded, "_option_exercised_shares_by_grant", None) is None
    rebuilt = _exercised.ytd_with_exercised(reloaded, _hh(GRANT_LATE))
    assert rebuilt is not None
    assert rebuilt._option_exercised_shares_by_grant == {"N000111": 400}  # type: ignore[attr-defined]
    monkeypatch.setattr(st, "session_state", {"ytd_snapshot": reloaded})
    assert _exercised.exercised_this_year(_hh(GRANT_LATE)).shares_by_grant == {"N000111": 400}


# --- optimizer ------------------------------------------------------------

EXERCISED = GrantExercises({"N000111": 40_000.0}, {"N000111": 400})


def _shares(result: exercise_optimizer.OptimizerResult, key: str, year: int) -> int:
    return result.best.schedule.shares(key, year)


def test_exercised_shares_leave_remaining_and_floor_lands_on_that_grant() -> None:
    hh = _hh(GRANT_LATE, GRANT_SOON)
    plain = optimize_exercises(hh)
    result = optimize_exercises(hh, ytd=None, exercised=EXERCISED)  # toggle off: no ytd
    assert _shares(result, "N000111", TAX_YEAR) >= 400
    total = sum(_shares(result, "N000111", y) for y in range(TAX_YEAR, 2031))
    assert total <= 1000
    assert _shares(result, "N000111", 2030) <= 600
    # The soonest-expiring grant is not topped up to cover the exercised grant.
    assert _shares(result, "N000222", TAX_YEAR) == _shares(plain, "N000222", TAX_YEAR)


def test_toggle_on_does_not_count_the_same_dollars_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    floors: list[float] = []
    real = exercise_optimizer._build_candidate_schedule

    def spy(*args: object, **kwargs: float) -> object:
        floors.append(float(kwargs["option_income_floor"]))
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(exercise_optimizer, "_build_candidate_schedule", spy)
    hh = _hh(GRANT_LATE, GRANT_SOON)
    optimize_exercises(hh, ytd=None, exercised=EXERCISED)
    off = set(floors)
    floors.clear()
    ytd = YTDSnapshot(tax_year=TAX_YEAR, nqo_exercise_ytd=40_000.0)
    optimize_exercises(hh, ytd=ytd, exercised=EXERCISED)
    assert off == set(floors) == {40_000.0}


def test_per_grant_floor_is_not_spread_over_the_soonest_expiring_grant() -> None:
    grants = [GRANT_LATE, GRANT_SOON]
    no_room = dict.fromkeys(range(TAX_YEAR, 2031), 0.0)

    def build(**kwargs: object) -> exercise_optimizer.ExerciseSchedule:
        schedule, _ = exercise_optimizer._build_candidate_schedule(
            grants,
            TAX_YEAR,
            no_room,
            {},
            lambda _year: PRICE,
            option_income_floor=40_000.0,
            **kwargs,  # type: ignore[arg-type]
        )
        return schedule

    generic = build()  # dollar floor only: spread over the soonest-expiring grant
    attributed = build(floor_by_grant={"N000111": 40_000.0}, exercised_shares={"N000111": 400})
    assert generic.shares("N000222", TAX_YEAR) > 0
    assert attributed.shares("N000222", TAX_YEAR) == 0
    assert attributed.shares("N000111", TAX_YEAR) == 400
    assert attributed.shares("N000111", 2030) == 600


def test_default_schedule_nets_exercised_shares() -> None:
    hh = _hh(GRANT_LATE, GRANT_SOON)
    net = household_with_exercised(hh, EXERCISED)
    assert net is not hh
    assert hh.exercise_schedule is None
    schedule = net.effective_schedule()
    assert schedule.shares("N000111", 2030) == 600
    assert schedule.shares("N000111", TAX_YEAR) == 400
    assert schedule.shares("N000222", 2027) == 1000
    assert net.option_income(2030) < hh.option_income(2030)
    assert net.option_income(TAX_YEAR) == pytest.approx(40_000.0)


def test_income_control_forced_exercise_drops_exercised_shares() -> None:
    hh = _hh(GRANT_LATE)
    without = build_income_control(hh, ConversionPlan(), plan_label="p")
    with_ex = build_income_control(hh, ConversionPlan(), plan_label="p", exercised=EXERCISED)
    forced = {row.year: row.forced_exercise for row in without.years}
    forced_ex = {row.year: row.forced_exercise for row in with_ex.years}
    assert forced_ex[2030] < forced[2030]
    assert forced_ex[2030] == pytest.approx((hh.projected_stock_price(2030) - 100.0) * 600)


def test_scheduled_shares_counts_at_least_the_exercised_in_base_year() -> None:
    assert scheduled_shares({2026: 100, 2027: 300}, 2026, 400) == 700
    assert scheduled_shares({2026: 500, 2027: 300}, 2026, 400) == 800
    assert scheduled_shares({}, 2026, 0) == 0


# --- cache signature ------------------------------------------------------


def test_optimizer_signature_changes_when_exercised_data_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(optimizer_panel, "optimizer_settings", lambda: (0.0, 0.22))
    monkeypatch.setattr(optimizer_panel, "manual_nii", lambda: 0.0)
    hh = _hh(GRANT_LATE)
    plan = ConversionPlan()
    other = GrantExercises({"N000111": 40_000.0}, {"N000111": 401})
    base = optimizer_panel._signature(hh, None, plan, EXERCISED)
    assert base != optimizer_panel._signature(hh, None, plan, other)
    assert base == optimizer_panel._signature(hh, None, plan, EXERCISED)


# --- Sync everything ------------------------------------------------------


def test_sync_everything_portfolio_leg_skips_the_exercise_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import views.setup.portfolio as portfolio_view

    seen: dict[str, object] = {}

    def fake_sync(hh: Household, **kwargs: object) -> SimpleNamespace:
        seen.update(kwargs)
        return SimpleNamespace(snap=SimpleNamespace(server_available=False, error="down"))

    monkeypatch.setattr(portfolio_view, "sync_portfolio_from_finextract", fake_sync)
    shared._sync_portfolio_source(_hh(GRANT_LATE))
    assert seen == {"include_option_exercises": False}
