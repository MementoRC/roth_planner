"""Netting of saved/default schedules and projections by this year's UBS exercises.

All data is SYNTHETIC. Helpers come from test_ubs_exercises_per_grant.
"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pytest
import streamlit as st

from engine import exercise_optimizer
from engine.exercise_optimizer import optimize_exercises
from engine.option_exercise_attribution import (
    GrantExercises,
    scheduled_shares,
    ubs_grant_exercises,
)
from engine.scenario import run_scenario
from engine.scenario_types import ConversionPlan
from models.exercise_schedule import ExerciseSchedule
from models.grants import StockGrant
from models.household import Household
from models.ytd_income import YTDSnapshot
from tests.test_ubs_exercises_per_grant import (
    GRANT_LATE,
    GRANT_SOON,
    PRICE,
    TAX_YEAR,
    _hh,
    _lot,
    _order,
)
from views import _exercised, navigation
from views.option_exercise import _prep

A = "N000111"  # GRANT_LATE: 1000 sh, strike 100, expires 2030
B = "N000222"  # GRANT_SOON: 1000 sh, strike 130, expires 2027
EX = GrantExercises({A: 40_000.0}, {A: 400})


@pytest.fixture
def session(monkeypatch: pytest.MonkeyPatch) -> dict:
    state: dict = {}
    monkeypatch.setattr(st, "session_state", state)
    return state


def _store(monkeypatch: pytest.MonkeyPatch, *orders: object) -> None:
    monkeypatch.setattr(_exercised, "load_ubs_orders", lambda: list(orders))


# --- saved schedule netting ----------------------------------------------


def test_saved_schedule_with_empty_base_cell_is_netted_not_persisted() -> None:
    saved = ExerciseSchedule({A: {2030: 1000}})
    hh = _hh(GRANT_LATE)
    hh.exercise_schedule = saved
    net = hh.with_exercised(EX.shares_by_grant, EX.dollars_by_grant).effective_schedule()
    assert net.shares(A, TAX_YEAR) == 400
    assert net.shares(A, 2030) == 600
    assert saved.shares_by_grant_year == {A: {2030: 1000}}  # the stored one is untouched


def test_saved_schedule_already_holding_the_exercise_is_not_subtracted_twice() -> None:
    hh = _hh(GRANT_LATE)
    hh.exercise_schedule = ExerciseSchedule({A: {TAX_YEAR: 400, 2030: 600}})
    net = hh.with_exercised(EX.shares_by_grant, EX.dollars_by_grant).effective_schedule()
    assert (net.shares(A, TAX_YEAR), net.shares(A, 2030)) == (400, 600)
    again = hh.with_exercised(EX.shares_by_grant, EX.dollars_by_grant).effective_schedule()
    assert again.shares_by_grant_year == net.shares_by_grant_year


def test_excess_is_removed_from_the_latest_year_backwards() -> None:
    hh = _hh(GRANT_LATE)
    hh.exercise_schedule = ExerciseSchedule({A: {2028: 500, 2030: 800}})
    net = hh.with_exercised(EX.shares_by_grant, EX.dollars_by_grant).effective_schedule()
    # 400 + 500 + 800 = 1700 > 1000: 700 comes off, 2030 first (800 -> 100).
    assert net.shares_by_grant_year[A] == {TAX_YEAR: 400, 2028: 500, 2030: 100}


def test_grant_expiring_in_the_base_year_keeps_its_lump() -> None:
    expiring = StockGrant(year=2019, strike=100.0, shares=1000, expiry_year=TAX_YEAR, grant_id=A)
    hh = _hh(expiring).with_exercised({A: 300}, {A: 30_000.0})
    schedule = hh.effective_schedule()
    assert schedule.shares_by_grant_year == {A: {TAX_YEAR: 1000}}
    price = hh.projected_stock_price(TAX_YEAR)
    assert hh.option_income(TAX_YEAR) == pytest.approx(30_000.0 + (price - 100.0) * 700)


def test_fully_exercised_grant_leaves_nothing_for_expiry() -> None:
    hh = _hh(GRANT_LATE).with_exercised({A: 1000}, {A: 100_000.0})
    schedule = hh.effective_schedule()
    assert schedule.shares_by_grant_year == {A: {TAX_YEAR: 1000}}
    assert hh.option_income(2030) == 0.0
    assert hh.option_income(TAX_YEAR) == pytest.approx(100_000.0)


def test_base_year_income_uses_actual_dollars_not_the_projection() -> None:
    hh = _hh(GRANT_LATE).with_exercised({A: 400}, {A: 12_345.0})
    assert hh.option_income(TAX_YEAR) == pytest.approx(12_345.0)


# --- grid seed and review -------------------------------------------------


def test_grid_seed_and_remaining_are_netted_and_non_negative(
    monkeypatch: pytest.MonkeyPatch, session: dict
) -> None:
    _store(monkeypatch, _order("R1", date(TAX_YEAR, 5, 1), _lot(A, 2019, 100.0, 400)))
    hh = _hh(GRANT_LATE, GRANT_SOON)  # no saved schedule: the default is hold-to-expiry
    schedule, _years, explicit, _prices = _prep(hh)
    assert explicit is None
    assert schedule.shares(A, 2030) == 600
    assert schedule.shares(A, TAX_YEAR) == 400
    assert schedule.shares(B, 2027) == 1000
    for grant in (GRANT_LATE, GRANT_SOON):
        used = scheduled_shares(
            schedule.shares_by_grant_year.get(grant.key(), {}),
            TAX_YEAR,
            EX.shares_by_grant.get(grant.key(), 0),
        )
        assert grant.shares - used >= 0


# --- optimizer baseline ---------------------------------------------------


def test_optimizer_baseline_candidate_is_netted() -> None:
    hh = _hh(GRANT_LATE, GRANT_SOON)
    result = optimize_exercises(hh, ytd=None, exercised=EX)
    current = next(c for c in result.candidates if c.ceiling_label == "current")
    assert current.schedule.shares(A, 2030) == 600
    assert current.schedule.shares(A, TAX_YEAR) == 400


def test_optimizer_baseline_nets_a_saved_schedule_too() -> None:
    hh = _hh(GRANT_LATE)
    hh.exercise_schedule = ExerciseSchedule({A: {2030: 1000}})
    result = optimize_exercises(hh, ytd=None, exercised=EX)
    current = next(c for c in result.candidates if c.ceiling_label == "current")
    assert current.schedule.shares(A, 2030) == 600
    assert hh.exercise_schedule.shares(A, 2030) == 1000


# --- tax year -------------------------------------------------------------


def test_prior_year_order_is_ignored(monkeypatch: pytest.MonkeyPatch, session: dict) -> None:
    _store(monkeypatch, _order("R0", date(TAX_YEAR - 1, 12, 20), _lot(A, 2019, 100.0, 400)))
    assert _exercised.exercised_this_year(_hh(GRANT_LATE)).is_empty()


def test_stale_prior_year_snapshot_is_ignored(
    monkeypatch: pytest.MonkeyPatch, session: dict
) -> None:
    order = _order("R1", date(TAX_YEAR, 5, 1), _lot(A, 2019, 100.0, 400))
    _store(monkeypatch, order)
    stale = YTDSnapshot(tax_year=TAX_YEAR - 1)
    session["ytd_snapshot"] = stale
    # The lots count for the household's base year whatever the snapshot says...
    assert _exercised.exercised_this_year(_hh(GRANT_LATE)).shares_by_grant == {A: 400}
    # ...and a snapshot of another year is never given this year's lots.
    out = _exercised.ytd_with_exercised(stale, _hh(GRANT_LATE))
    assert getattr(out, "_option_exercised_shares_by_grant", None) is None


# --- toggle on / off at the income level ----------------------------------


def _base_year_option_income(hh: Household, ytd: YTDSnapshot | None) -> float:
    result = run_scenario(hh, ConversionPlan(), end_age=70, ytd=ytd)
    return next(y for y in result.years if y.year == TAX_YEAR).option_income


def test_toggle_on_does_not_double_count_exercised_income() -> None:
    hh = _hh(GRANT_LATE, GRANT_SOON).with_exercised(EX.shares_by_grant, EX.dollars_by_grant)
    off = _base_year_option_income(hh, None)
    on = _base_year_option_income(hh, YTDSnapshot(tax_year=TAX_YEAR, nqo_exercise_ytd=40_000.0))
    assert off == pytest.approx(40_000.0)
    assert on == pytest.approx(off)


def test_unmatched_lots_count_as_household_dollars_toggle_off_and_not_twice_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order = _order("R1", date(TAX_YEAR, 5, 1), _lot("555555", 2018, 77.0, 100))
    result = ubs_grant_exercises([order], [GRANT_LATE], TAX_YEAR)
    assert result.unattributed_dollars == pytest.approx((PRICE - 77.0) * 100)
    assert result.warnings
    hh = _hh(GRANT_LATE).with_exercised({}, {}, result.unattributed_dollars)
    off = _base_year_option_income(hh, None)
    on = _base_year_option_income(
        hh, YTDSnapshot(tax_year=TAX_YEAR, nqo_exercise_ytd=result.unattributed_dollars)
    )
    assert off == pytest.approx(12_300.0)
    assert on == pytest.approx(off)

    floors: list[float] = []
    real = exercise_optimizer._build_candidate_schedule

    def spy(*args: object, **kwargs: float) -> object:
        floors.append(float(kwargs["option_income_floor"]))
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(exercise_optimizer, "_build_candidate_schedule", spy)
    ytd = YTDSnapshot(tax_year=TAX_YEAR, nqo_exercise_ytd=result.unattributed_dollars)
    optimize_exercises(_hh(GRANT_LATE), ytd=ytd, exercised=result)
    assert set(floors) == {0.0}  # the schedule carries the dollars; the floor adds none


def test_over_exercise_warns_and_caps() -> None:
    order = _order("R1", date(TAX_YEAR, 5, 1), _lot(A, 2019, 100.0, 700), _lot(A, 2019, 100.0, 500))
    result = ubs_grant_exercises([order], [GRANT_LATE], TAX_YEAR)
    assert any("more than the 1,000 shares held" in w for w in result.warnings)
    hh = _hh(GRANT_LATE).with_exercised(result.shares_by_grant, result.dollars_by_grant)
    assert hh.effective_schedule().shares_by_grant_year == {A: {TAX_YEAR: 1000}}


# --- candidate ceiling, floor clamp ----------------------------------------


def _base_year_shares(unattributed: float) -> int:
    schedule, _ = exercise_optimizer._build_candidate_schedule(
        [GRANT_LATE],
        TAX_YEAR,
        dict.fromkeys(range(TAX_YEAR, 2031), 10_000.0),  # room for 100 sh at $100 spread
        {},
        lambda _year: PRICE,
        unattributed_dollars=unattributed,
    )
    return schedule.shares(A, TAX_YEAR)


def test_unattributed_income_uses_up_base_year_ceiling_room() -> None:
    assert _base_year_shares(0.0) == 100
    assert _base_year_shares(10_000.0) == 0
    assert _base_year_shares(4_000.0) == 60


def test_optimizer_passes_unattributed_dollars_to_every_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[float] = []
    real = exercise_optimizer._build_candidate_schedule

    def spy(*args: object, **kwargs: float) -> object:
        seen.append(float(kwargs["unattributed_dollars"]))
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(exercise_optimizer, "_build_candidate_schedule", spy)
    optimize_exercises(_hh(GRANT_LATE), exercised=GrantExercises(unattributed_dollars=7_000.0))
    assert set(seen) == {7_000.0}


def test_negative_exercised_dollars_never_make_a_negative_floor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    floors: list[float] = []
    real = exercise_optimizer._build_candidate_schedule

    def spy(*args: object, **kwargs: float) -> object:
        floors.append(float(kwargs["option_income_floor"]))
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(exercise_optimizer, "_build_candidate_schedule", spy)
    underwater = GrantExercises({A: -500.0}, {A: 10})
    optimize_exercises(_hh(GRANT_LATE), ytd=None, exercised=underwater)
    assert floors
    assert min(floors) == 0.0


# --- raw household for data pages, cached orders ---------------------------


def test_data_pages_get_the_raw_household(monkeypatch: pytest.MonkeyPatch, session: dict) -> None:
    _store(monkeypatch, _order("R1", date(TAX_YEAR, 5, 1), _lot(A, 2019, 100.0, 400)))
    for page_id in navigation.ROUTES:
        seen: list[Household] = []
        monkeypatch.setattr(navigation, "route_target", lambda _page, seen=seen: seen.append)
        raw = _hh(GRANT_LATE)
        navigation.render_routed_page(page_id, raw)
        netted = seen[0] is not raw
        assert netted == (page_id in navigation.NETTED_PAGES), page_id
    for page_id in ("income", "household", "assumptions", "holdings", "import", "review", "backup"):
        assert page_id not in navigation.NETTED_PAGES
    for page_id in ("room", "overview", "conversions", "control", "options", "sweet", "rmd"):
        assert page_id in navigation.NETTED_PAGES


def test_orders_are_not_reparsed_while_the_store_is_unchanged(
    monkeypatch: pytest.MonkeyPatch, session: dict
) -> None:
    loads: list[int] = []

    def loader() -> list[object]:
        loads.append(1)
        return [_order("R1", date(TAX_YEAR, 5, 1), _lot(A, 2019, 100.0, 400))]

    monkeypatch.setattr(_exercised, "load_ubs_orders", loader)
    monkeypatch.setattr(_exercised, "ubs_orders_fingerprint", lambda: "payload-1")
    hh = _hh(GRANT_LATE)
    first = _exercised.exercised_this_year(hh)
    assert _exercised.exercised_this_year(hh) is first
    assert loads == [1]
    monkeypatch.setattr(_exercised, "ubs_orders_fingerprint", lambda: "payload-2")
    _exercised.exercised_this_year(hh)
    assert loads == [1, 1]


# --- FinExtract legacy path ------------------------------------------------


def test_legacy_finextract_sync_still_runs_the_exercise_sync(
    monkeypatch: pytest.MonkeyPatch, session: dict
) -> None:
    import views.setup.portfolio as portfolio_view
    from engine.portfolio_sync import OptionExercisesSnapshot, PortfolioSnapshot

    calls: list[int] = []

    def fake_exercises(*_a: object, **_k: object) -> OptionExercisesSnapshot:
        calls.append(1)
        return OptionExercisesSnapshot(server_available=False)

    monkeypatch.setattr(
        portfolio_view, "fetch_portfolio", lambda **_k: PortfolioSnapshot(server_available=True)
    )
    monkeypatch.setattr(
        portfolio_view, "fetch_dividends_rollup", lambda: SimpleNamespace(server_available=False)
    )
    monkeypatch.setattr(portfolio_view, "load_snapshot", lambda: None)
    monkeypatch.setattr(portfolio_view, "save_snapshot", lambda _s: None)
    monkeypatch.setattr(
        portfolio_view,
        "fetch_ytd_snapshot",
        lambda: SimpleNamespace(manually_entered=False, snapshot_date=""),
    )
    monkeypatch.setattr(portfolio_view, "fetch_option_exercises_with_cache", fake_exercises)
    monkeypatch.setattr(st, "session_state", _AttrDict())
    portfolio_view.sync_portfolio_from_finextract(_hh(GRANT_LATE))
    assert calls == [1]
    portfolio_view.sync_portfolio_from_finextract(_hh(GRANT_LATE), include_option_exercises=False)
    assert calls == [1]


class _AttrDict(dict):
    def __getattr__(self, name: str) -> object:
        return self[name]

    def __setattr__(self, name: str, value: object) -> None:
        self[name] = value


# --- every page ------------------------------------------------------------


@pytest.mark.parametrize(
    ("page_id", "module"),
    [
        ("conversions", "views.planner"),
        ("overview", "views.dashboard"),
        ("sweet", "views.sweet_spot"),
    ],
)
def test_planner_dashboard_and_sweet_spot_get_the_effective_household(
    monkeypatch: pytest.MonkeyPatch, session: dict, page_id: str, module: str
) -> None:
    _store(monkeypatch, _order("R1", date(TAX_YEAR, 5, 1), _lot(A, 2019, 100.0, 400)))
    seen: list[Household] = []
    assert navigation.ROUTES[page_id].startswith(module + ":")
    monkeypatch.setattr(navigation, "route_target", lambda _page: seen.append)
    raw = _hh(GRANT_LATE)
    navigation.render_routed_page(page_id, raw)
    assert seen[0].effective_schedule().shares(A, 2030) == 600
    assert raw.effective_schedule().shares(A, 2030) == 1000  # the caller's household is untouched
