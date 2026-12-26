"""Review follow-ups for the UBS per-grant exercise netting (PR 153).

All data is SYNTHETIC: made-up grant ids, strikes, shares and prices.
"""

from __future__ import annotations

from datetime import date, datetime

import pytest
import streamlit as st

from engine import exercise_optimizer
from engine.data_sources.candidate_store import CandidateStore
from engine.data_sources.resolver import GRANTS_KEY, resolve
from engine.exercise_optimizer import optimize_exercises
from engine.option_exercise_attribution import GrantExercises, ubs_grant_exercises
from engine.ubs_activity_csv import UbsActivityOrder, UbsExerciseLot
from engine.ubs_grants import build_ubs_grants
from engine.ubs_history_csv import UbsHistory, UbsHistoryExercise, cross_check_history
from engine.ubs_holdings_csv import UbsHoldings, UbsHoldingsGrant, parse_ubs_holdings_text
from engine.ubs_holdings_store import load_strike_overrides, save_strike_override
from models.exercise_schedule import ExerciseSchedule
from models.grants import StockGrant
from models.household import Household
from models.sourced import Provenance, Source
from views import _exercised

YEAR = 2026
PRICE = 200.0


def _lot(gid: str, grant_year: int, strike: float, qty: int) -> UbsExerciseLot:
    gross = PRICE * qty
    return UbsExerciseLot(
        grant_number=gid,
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


GRANT_A = StockGrant(year=2019, strike=100.0, shares=1000, expiry_year=2030, grant_id="N000111")


# --- grant ID, then year + strike, in the holdings scan ----------------------


def test_scan_lots_falls_back_to_year_and_saved_strike() -> None:
    grants = (UbsHoldingsGrant("N-100", date(2019, 3, 5), 1000, 600),)
    holdings = UbsHoldings(grants, date(2026, 12, 26))
    order = _order("R1", date(YEAR, 5, 1), _lot("ZZZ999", 2019, 100.0, 400))
    unsaved = build_ubs_grants(holdings, [order], {}, YEAR)
    assert unsaved.rows[0].start_shares == 600  # no strike to match on: left unmatched
    saved = build_ubs_grants(holdings, [order], {"N-100": 100.0}, YEAR)
    assert saved.rows[0].exercised_base_year == 400
    assert saved.rows[0].start_shares == 1000


def test_holdings_older_than_the_base_year_warn() -> None:
    grants = (UbsHoldingsGrant("N-100", date(2019, 3, 5), 1000, 600),)
    old = build_ubs_grants(UbsHoldings(grants, date(2025, 6, 1)), [], {"N-100": 100.0}, YEAR)
    assert any("stale" in w for w in old.warnings)
    fresh = build_ubs_grants(UbsHoldings(grants, date(2026, 1, 2)), [], {"N-100": 100.0}, YEAR)
    assert not any("stale" in w for w in fresh.warnings)


# --- underwater lots never reduce income -------------------------------------


def test_underwater_lot_adds_no_negative_income() -> None:
    sold_low = _order("R1", date(YEAR, 5, 1), _lot("N000111", 2019, 250.0, 100))
    result = ubs_grant_exercises([sold_low], [GRANT_A], YEAR)
    assert result.dollars_by_grant == {"N000111": 0.0}
    assert result.shares_by_grant == {"N000111": 100}
    stray = _order("R2", date(YEAR, 5, 2), _lot("555555", 2018, 250.0, 100))
    assert ubs_grant_exercises([stray], [GRANT_A], YEAR).unattributed_dollars == 0.0


# --- schedule netting ---------------------------------------------------------


def test_past_year_cells_do_not_consume_the_start_of_year_shares() -> None:
    schedule = ExerciseSchedule({"N000111": {2024: 900, 2030: 600}}, {})
    net = schedule.net_of_exercised([GRANT_A], YEAR, {"N000111": 400}, {"N000111": 40_000.0})
    assert net.shares("N000111", 2024) == 0
    assert net.shares("N000111", YEAR) == 400
    assert net.shares("N000111", 2030) == 600


def test_dollars_of_shares_beyond_the_held_count_are_kept() -> None:
    schedule = ExerciseSchedule()
    net = schedule.net_of_exercised([GRANT_A], YEAR, {"N000111": 1200}, {"N000111": 120_000.0})
    assert net.shares("N000111", YEAR) == 1000
    assert net.income_for(YEAR, [GRANT_A]) == pytest.approx(120_000.0)


# --- optimizer ------------------------------------------------------------------


def test_candidate_schedule_carries_actual_and_unattributed_dollars() -> None:
    schedule, _ = exercise_optimizer._build_candidate_schedule(
        [GRANT_A],
        YEAR,
        dict.fromkeys(range(YEAR, 2031), 0.0),
        {},
        lambda _year: PRICE,
        option_income_floor=5_000.0,
        floor_by_grant={"N000111": 5_000.0},
        exercised_shares={"N000111": 400},
        unattributed_dollars=700.0,
    )
    # 400 shares are worth 5,000 (not 400 * 100) and the unmatched 700 count too.
    assert schedule.income_for(YEAR, [GRANT_A]) == pytest.approx(5_700.0)


def test_exercised_shares_leave_remaining_when_their_dollars_are_zero() -> None:
    schedule, _ = exercise_optimizer._build_candidate_schedule(
        [GRANT_A],
        YEAR,
        dict.fromkeys(range(YEAR, 2031), 0.0),
        {},
        lambda _year: PRICE,
        option_income_floor=0.0,
        floor_by_grant={"N000111": 0.0},
        exercised_shares={"N000111": 400},
    )
    assert schedule.shares("N000111", YEAR) == 400
    assert schedule.shares("N000111", 2030) == 600


def test_optimizer_runs_with_underwater_exercises() -> None:
    hh = Household(
        your_age=60,
        spouse_age=54,
        base_year=YEAR,
        grants=[GRANT_A],
        grants_from_ubs_holdings=True,
        stock_price_now=PRICE,
    )
    result = optimize_exercises(hh, exercised=GrantExercises({"N000111": 0.0}, {"N000111": 400}))
    total = sum(result.best.schedule.shares("N000111", y) for y in range(YEAR, 2031))
    assert total <= 1000


# --- csv parsers -----------------------------------------------------------------


def test_holdings_csv_rejects_infinite_share_cells_without_raising() -> None:
    header = '"ID","Issue Date (m/d/yyyy)","Type","Status","Granted","Outstanding"'
    row = '"N-1","3/5/2019","NQO","Vested","inf","5"'
    text = "\n".join(['"HOLDINGS"', '"Stock Options"', header, row])
    parsed = parse_ubs_holdings_text(text, date(2026, 12, 26))
    assert parsed.grants == ()


def test_history_csv_rejects_infinite_quantity_without_raising() -> None:
    from engine.ubs_history_csv import parse_ubs_history_text

    text = "\n".join(
        [
            '"ACTIVITY"',
            '"Resulting in Cash"',
            '"Entry Date(m/d/yyyy)","Exercise Quantity","Order Status"',
            '"5/1/2026","inf","Executed"',
        ]
    )
    assert parse_ubs_history_text(text).exercises == ()


def test_history_entry_in_december_matches_an_order_executed_in_january() -> None:
    history = UbsHistory((UbsHistoryExercise(date(2025, 12, 30), 100, "Executed", True),))
    order = _order("R1", date(2026, 1, 2), _lot("N000111", 2019, 100.0, 100))
    assert cross_check_history(history, [order], 2026) == []


# --- store -------------------------------------------------------------------------


def test_strike_override_update_runs_inside_one_store_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from engine import ubs_holdings_store
    from engine.store import get_store

    depths: list[int] = []
    real = ubs_holdings_store.load_strike_overrides

    def spy() -> dict[str, float]:
        depths.append(getattr(get_store(), "_depth", 0))
        return real()

    monkeypatch.setattr(ubs_holdings_store, "load_strike_overrides", spy)
    save_strike_override("A-1", 10.0)
    save_strike_override("B-2", 20.0)
    assert load_strike_overrides() == {"A-1": 10.0, "B-2": 20.0}
    assert depths == [1, 1]  # the read half of the update happens inside the transaction


# --- retired FinExtract grant candidates ------------------------------------------


def test_stored_finextract_grant_candidates_are_ignored() -> None:
    store = CandidateStore()
    old = Provenance(Source.FINEXTRACT_LIVE, datetime(2026, 1, 1), "old sync")
    keep = Provenance(Source.BUNDLE, datetime(2026, 1, 1), "bundle")
    store.record_candidate(GRANTS_KEY, [GRANT_A], old)
    store.record_candidate(GRANTS_KEY, [GRANT_A], keep)
    store.record_candidate("your_ira", 5.0, old)
    reloaded = CandidateStore.from_json(store.to_json())
    sources = [c.prov.source for c in reloaded.candidates_for(GRANTS_KEY)]
    assert sources == [Source.BUNDLE]
    assert reloaded.candidates_for("your_ira")  # other FinExtract fields are untouched
    result = resolve(Household(), CandidateStore.from_json({}), {})
    assert GRANTS_KEY not in result.pending_review


# --- views ---------------------------------------------------------------------------


def test_unreadable_orders_are_reported_not_hidden(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> list[UbsActivityOrder]:
        raise _exercised.UbsActivityStoreError("saved orders unreadable")

    monkeypatch.setattr(_exercised, "load_ubs_orders", broken)
    for from_holdings in (False, True):
        hh = Household(base_year=YEAR, grants_from_ubs_holdings=from_holdings)
        assert _exercised.holdings_missing_notice(hh) == "saved orders unreadable"


def test_ytd_headroom_is_computed_on_the_household_net_of_exercises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from models.ytd_income import YTDSnapshot
    from views.ytd_income._partials import _analysis

    class StopError(Exception):
        pass

    seen: list[Household] = []
    netted = Household(base_year=YEAR)

    def fake_compute(hh: Household, *_args: object, **_kwargs: object) -> None:
        seen.append(hh)
        raise StopError

    monkeypatch.setattr(_analysis, "effective_household", lambda _hh: netted)
    monkeypatch.setattr(_analysis, "holdings_missing_notice", lambda _hh: None)
    monkeypatch.setattr(_analysis, "compute_headroom", fake_compute)
    monkeypatch.setattr(st, "session_state", {})
    with pytest.raises(StopError):
        _analysis.render_analysis_partial(Household(base_year=YEAR), YTDSnapshot(tax_year=YEAR))
    assert seen == [netted]
