"""UBS holdings CSV -> option grants, the history cross-check and the FinExtract
grant retirement. All data is SYNTHETIC: made-up ids, dates and quantities."""

from __future__ import annotations

from datetime import date, datetime

import pytest

from engine.data_sources.candidate_store import CandidateStore
from engine.data_sources.resolver import GRANTS_KEY
from engine.data_sources.snapshot_ingest import apply_snapshot_overwrite, record_snapshot_candidates
from engine.option_exercise_attribution import household_with_exercised, ubs_grant_exercises
from engine.portfolio_sync import EquityGrant, PortfolioSnapshot
from engine.ubs_activity_csv import (
    UbsActivityOrder,
    UbsExerciseLot,
    classify_ubs_csv_text,
    load_ubs_activity_folder,
)
from engine.ubs_grants import build_ubs_grants
from engine.ubs_history_csv import cross_check_history, parse_ubs_history_text
from engine.ubs_holdings_csv import (
    UbsHoldings,
    UbsHoldingsGrant,
    as_of_from_filename,
    parse_ubs_holdings_text,
)
from engine.ubs_holdings_store import (
    load_strike_overrides,
    load_ubs_grant_build,
    load_ubs_history,
    load_ubs_holdings,
    save_strike_override,
    save_ubs_history,
    save_ubs_holdings,
)
from models.household import Household

BASE_YEAR = 2026
HEADER = (
    '"ID","Issue Date (m/d/yyyy)","Type","Status","Granted","Outstanding",'
    '"Today\'s Value @10.00 (USD)","Available Value @10.00 (USD)","Action"'
)


def _row(gid: str, issued: str, granted: str, outstanding: str, kind: str = "NQO") -> str:
    return f'"{gid}","{issued}","{kind}","Active","{granted}","{outstanding}","1.00","1.00",""'


HOLDINGS_TEXT = "\n".join(
    [
        '"HOLDINGS"',
        '"Filtered by - Issue Date / Outstanding"',
        "",
        '"Awards"',
        '"Restricted Stock Awards/Units"',
        HEADER,
        '"TOTAL","","","","9,999.00","9,999.00","","",""',
        _row("R-1", "1/2/2022", "50.00", "50.00", "RSU"),
        '"SUBTOTAL","","","","50.00","50.00","","",""',
        "",
        '"Stock Options"',
        HEADER,
        '"TOTAL","","","","3,000.00","1,600.00","","",""',
        _row("N-100", "3/5/2017", "1,000.00", "600.00"),
        _row("N-200", "4/6/2019", "2,000.00", "1,000.00"),
        _row("N-300", "5/7/2015", "500.00", "0.00"),
        '"SUBTOTAL","","","","3,500.00","1,600.00","","",""',
        "",
        '"Filtered by - Acquisition Date / Shares Available"',
        '"Source","Acquisition Date (m/d/yyyy)","Shares Available","Shares Unavailable","Action"',
        '"ESPP","1/1/2024","10.00","0.00",""',
        "",
    ]
)


def _lot(gid: str, strike: float, qty: int) -> UbsExerciseLot:
    gross = 100.0 * qty
    return UbsExerciseLot(
        grant_number=gid,
        grant_date=date(2017, 3, 5),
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


def _order(ref: str, entry: date, execution: date, *lots: UbsExerciseLot) -> UbsActivityOrder:
    return UbsActivityOrder(
        reference_number=ref,
        source="Options",
        entry_date=entry,
        execution_date=execution,
        quantity=sum(lot.execution_quantity for lot in lots),
        order_type="MKT",
        transaction_type="SDS",
        limit_price=None,
        execution_price=100.0,
        entered_through="WEB",
        proceeds_method="",
        funds_available_date=None,
        total_shares_delivered=0,
        lots=lots,
    )


# --- holdings parser --------------------------------------------------------


def test_holdings_parse_options_only_with_totals_skipped() -> None:
    parsed = parse_ubs_holdings_text("\ufeff" + HOLDINGS_TEXT, date(2026, 12, 26))
    assert [g.grant_id for g in parsed.grants] == ["N-100", "N-200", "N-300"]
    first = parsed.grants[0]
    assert (first.granted, first.outstanding) == (1000, 600)
    assert first.issue_date == date(2017, 3, 5)
    assert first.award_type == "NQO"
    assert parsed.as_of == date(2026, 12, 26)
    assert parsed.warnings == ()


def test_holdings_without_options_block_warns() -> None:
    rsu_row = _row("R-1", "1/2/2022", "5", "5")
    text = "\n".join(['"HOLDINGS"', '"Restricted Stock Awards/Units"', HEADER, rsu_row])
    parsed = parse_ubs_holdings_text(text, date(2026, 1, 1))
    assert parsed.grants == ()
    assert any("No Stock Options block" in w for w in parsed.warnings)


def test_holdings_as_of_from_file_name() -> None:
    assert as_of_from_filename("UBS_Holdings_12_26_2026.csv") == date(2026, 12, 26)
    assert as_of_from_filename("UBS_Holdings_12_26_2026 (1).csv") == date(2026, 12, 26)
    assert as_of_from_filename("holdings.csv") is None
    assert any("as-of" in w for w in parse_ubs_holdings_text(HOLDINGS_TEXT).warnings)


# --- builder ----------------------------------------------------------------


def _holdings() -> UbsHoldings:
    return parse_ubs_holdings_text(HOLDINGS_TEXT, date(2026, 12, 26))


def test_start_of_year_is_outstanding_plus_base_year_exercises() -> None:
    orders = [_order("R1", date(2026, 5, 1), date(2026, 5, 1), _lot("N-100", 50.0, 400))]
    build = build_ubs_grants(_holdings(), orders, {}, BASE_YEAR)
    row = next(r for r in build.rows if r.grant_id == "N-100")
    assert (row.outstanding, row.exercised_base_year, row.start_shares) == (600, 400, 1000)
    assert row.strike == 50.0
    assert row.expiry_year == 2027  # issue 2017 + 10
    grant = next(g for g in build.grants if g.grant_id == "N-100")
    assert (grant.shares, grant.year, grant.expiry_year, grant.strike) == (1000, 2017, 2027, 50.0)


def test_grant_fully_exercised_before_base_year_is_dropped() -> None:
    build = build_ubs_grants(_holdings(), [], {"N-100": 1.0, "N-200": 1.0}, BASE_YEAR)
    assert "N-300" not in {r.grant_id for r in build.rows}


def test_prior_year_lots_do_not_add_to_start_shares() -> None:
    orders = [_order("R0", date(2025, 5, 1), date(2025, 5, 1), _lot("N-100", 50.0, 400))]
    build = build_ubs_grants(_holdings(), orders, {}, BASE_YEAR)
    assert next(r for r in build.rows if r.grant_id == "N-100").start_shares == 600


def test_strike_from_lots_beats_override_and_unknown_is_excluded_and_warned() -> None:
    orders = [_order("R1", date(2026, 5, 1), date(2026, 5, 1), _lot("N-100", 50.0, 10))]
    build = build_ubs_grants(_holdings(), orders, {"N-100": 99.0, "N-200": 70.0}, BASE_YEAR)
    by_id = {r.grant_id: r for r in build.rows}
    assert (by_id["N-100"].strike, by_id["N-100"].strike_source) == (50.0, "lots")
    assert (by_id["N-200"].strike, by_id["N-200"].strike_source) == (70.0, "override")
    unknown = build_ubs_grants(_holdings(), [], {}, BASE_YEAR)
    assert unknown.grants == ()
    assert {r.strike_source for r in unknown.rows} == {"unknown"}
    assert any("N-200" in w and "no known strike" in w for w in unknown.warnings)


def test_lot_not_in_holdings_warns() -> None:
    orders = [_order("R1", date(2026, 5, 1), date(2026, 5, 1), _lot("ZZZ999", 5.0, 10))]
    build = build_ubs_grants(_holdings(), orders, {}, BASE_YEAR)
    assert any("ZZZ999" in w and "not in the holdings" in w for w in build.warnings)


def test_forced_exercise_at_expiry_equals_outstanding_without_double_subtraction() -> None:
    orders = [_order("R1", date(2026, 5, 1), date(2026, 5, 1), _lot("N-100", 50.0, 400))]
    build = build_ubs_grants(_holdings(), orders, {}, BASE_YEAR)
    hh = Household(
        your_age=60,
        spouse_age=54,
        base_year=BASE_YEAR,
        grants=list(build.grants),
        stock_price_now=100.0,
    )
    exercised = ubs_grant_exercises(orders, hh.grants, BASE_YEAR)
    schedule = household_with_exercised(hh, exercised).effective_schedule()
    assert schedule.shares("N-100", 2027) == 600  # outstanding, not outstanding - 400
    assert schedule.shares("N-100", BASE_YEAR) == 400  # the shares already exercised


def test_lot_matches_grant_by_exact_id_before_year_and_strike() -> None:
    orders = [_order("R1", date(2026, 5, 1), date(2026, 5, 1), _lot("N-200", 50.0, 10))]
    build = build_ubs_grants(_holdings(), orders, {"N-100": 50.0}, BASE_YEAR)
    result = ubs_grant_exercises(orders, build.grants, BASE_YEAR)
    assert result.shares_by_grant == {"N-200": 10}  # not N-100, which shares the 50.0 strike


# --- store ------------------------------------------------------------------


def test_holdings_import_replaces_and_overrides_persist() -> None:
    assert load_ubs_holdings() is None
    save_ubs_holdings(_holdings())
    first = load_ubs_holdings()
    assert first is not None
    assert len(first.grants) == 3
    assert first.as_of == date(2026, 12, 26)
    save_ubs_holdings(UbsHoldings((UbsHoldingsGrant("X-1", date(2020, 1, 1), 5, 5),), None))
    second = load_ubs_holdings()
    assert second is not None
    assert [g.grant_id for g in second.grants] == ["X-1"]
    save_strike_override("X-1", 12.5)
    assert load_strike_overrides() == {"X-1": 12.5}
    build = load_ubs_grant_build(BASE_YEAR)
    assert build is not None
    assert build.grants[0].strike == 12.5


# --- history ----------------------------------------------------------------

HISTORY_TEXT = "\n".join(
    [
        '"ACTIVITY"',
        '"Filtered by - Vest Date"',
        '"Vest Date (m/d/yyyy)","Shares Vest","Award Date (m/d/yyyy)","Tax Payment Method","Actions"',
        '"1/5/2026","10","1/5/2024","Sell",',
        "",
        '"Filtered by - Entry Date, Order Status, Order Type"',
        '"Stock Options Exercises"',
        '"Resulting in Cash"',
        '"Entry Date(m/d/yyyy)","Exercise Quantity","Order Status","Order Type","Limit Price(USD)",'
        '"Execution Price(USD)","Funds Available Date(m/d/yyyy)","Actions"',
        '"5/1/2026","1,400","Executed","Market","N/A","100.00","5/4/2026",',
        '"6/10/2026","200","Executed","Market","N/A","100.00","6/13/2026",',
        '"Total","1,600",,,,,,',
        '"[object Object]",,,,,,,',
        '"Cancelled/Expired"',
        '"Entry Date(m/d/yyyy)","Exercise Quantity","Order Status","Order Type","Limit Price(USD)",'
        '"Execution Price(USD)","Funds Available Date(m/d/yyyy)","Actions"',
        '"7/1/2026","300","Cancelled","Limit","90.00","0.00","",',
        "",
        '"Filtered by - Entry Date, Order Status"',
        '"Reference Number","Entry Date(m/d/yyyy)","Execution Date(m/d/yyyy)","Order Status","Actions"',
        '"S1","5/2/2026","5/2/2026","Executed",',
    ]
)


def test_history_parsed_by_header_names_skipping_other_blocks_and_junk_rows() -> None:
    history = parse_ubs_history_text(HISTORY_TEXT)
    assert [(e.entry_date, e.quantity) for e in history.exercises] == [
        (date(2026, 5, 1), 1400),
        (date(2026, 6, 10), 200),
    ]
    assert all(e.executed for e in history.exercises)
    assert "Executed" in history.statuses
    assert history.warnings == ()


def test_unrecognised_history_file_warns_instead_of_raising() -> None:
    history = parse_ubs_history_text('"ACTIVITY"\n"Filtered by - x"\n"a","b"\n"1","2"\n')
    assert history.exercises == ()
    assert "Unrecognised UBS history file" in history.warnings[0]


def test_history_cross_check_flags_missing_and_extra_orders() -> None:
    history = parse_ubs_history_text(HISTORY_TEXT)
    ok = _order("R1", date(2026, 5, 1), date(2026, 5, 3), _lot("N-100", 50.0, 1400))
    second = _order("R2", date(2026, 6, 10), date(2026, 6, 10), _lot("N-100", 50.0, 200))
    assert cross_check_history(history, [ok, second], BASE_YEAR) == []
    warnings = cross_check_history(history, [ok], BASE_YEAR)
    assert warnings == ["Exercise on 2026-06-10 for 200 shares is not in your per-order CSVs."]
    extra = _order("R9", date(2026, 8, 1), date(2026, 8, 1), _lot("N-100", 50.0, 5))
    late = _order("R3", date(2026, 6, 10), date(2026, 6, 20), _lot("N-100", 50.0, 200))
    out = cross_check_history(history, [ok, extra, late], BASE_YEAR)
    assert any("R9" in w and "no matching entry" in w for w in out)
    assert any("2026-06-10" in w for w in out)  # executed 10 days later: too late to match


def test_history_store_roundtrip() -> None:
    history = parse_ubs_history_text(HISTORY_TEXT)
    save_ubs_history(history)
    assert load_ubs_history() == history


# --- folder routing ---------------------------------------------------------

ORDER_TEXT = "\n".join(
    [
        '"ACTIVITY"',
        '"Reference Number","Source","Entry Date","Execution Date","Quantity","Order Type",'
        '"Transaction Type","Limit Price","Execution Price","Entered Through","Proceeds Method",'
        '"Funds Available Date","Total Shares Delivered"',
        '"General Info",,,,,,,,,,,,',
        '"FA1","Options","5/1/2026","5/1/2026","10","MKT","SDS","N/A","100.00","WEB","","5/4/2026","0"',
        "",
        '"Grant Number","Grant Date","Grant Price","Grant Quantity","Execution Quantity",'
        '"Open Quantity","Cancel Quantity","Total Fees","Total Taxes","Gross Proceeds",'
        '"Net Proceeds","Funds Available Date (m/d/yyyy)"',
        '"Order Summary",,,,,,,,,,,',
        '"N-100","3/5/2017","50.00","1000","10","0","0","0.00","0.00","1,000.00","500.00","5/4/2026"',
    ]
)


def test_classify_and_folder_loader_route_history_and_holdings(tmp_path) -> None:
    assert classify_ubs_csv_text(HOLDINGS_TEXT) == "holdings"
    assert classify_ubs_csv_text(HISTORY_TEXT) == "history"
    assert classify_ubs_csv_text(ORDER_TEXT) == "order"
    (tmp_path / "UBS_Activity_12_26_2026.csv").write_text(HISTORY_TEXT)
    holdings_file = tmp_path / "UBS_Holdings_12_26_2026.csv"
    holdings_file.write_text("\ufeff" + HOLDINGS_TEXT, encoding="utf-8")
    (tmp_path / "order.csv").write_text(ORDER_TEXT)
    result = load_ubs_activity_folder(tmp_path)
    assert [o.reference_number for o in result.orders] == ["FA1"]
    assert result.errors == ()
    assert dict(result.other_files) == {
        "UBS_Activity_12_26_2026.csv": "history",
        "UBS_Holdings_12_26_2026.csv": "holdings",
    }


# --- FinExtract no longer writes grants -------------------------------------


def _finextract_snapshot() -> PortfolioSnapshot:
    grant = EquityGrant(
        grant_id="N-100",
        grant_type="NQO",
        grant_date="2017-03-05",
        shares_granted=1000,
        outstanding=600,
        current_value=0.0,
    )
    return PortfolioSnapshot(equity_grants=[grant], server_available=True)


def test_finextract_snapshot_neither_overwrites_nor_records_grants() -> None:
    hh = Household()
    before = list(hh.grants)
    apply_snapshot_overwrite(hh, _finextract_snapshot())
    assert hh.grants == before
    store = CandidateStore()
    record_snapshot_candidates(store, _finextract_snapshot(), datetime(2026, 12, 26))
    assert store.candidates_for(GRANTS_KEY) == []


@pytest.mark.parametrize("path", ["views/_shared.py", "engine/data_sources/orchestrator.py"])
def test_sync_paths_do_not_pass_grant_strikes_to_finextract_ingest(path: str) -> None:
    from pathlib import Path

    source = (Path(__file__).resolve().parent.parent / path).read_text()
    assert "record_snapshot_candidates(store, outcome.snap, strikes" not in source
    assert "apply_snapshot_overwrite(base, snap, strikes)" not in source
