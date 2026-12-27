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
from engine.ubs_grants import VESTED_CAPTION, build_ubs_grants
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


def _row(
    gid: str,
    issued: str,
    granted: str,
    outstanding: str,
    kind: str = "NQO",
    today: str = "",
    avail: str = "",
) -> str:
    return (
        f'"{gid}","{issued}","{kind}","Vested","{granted}","{outstanding}","{today}","{avail}",""'
    )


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


# The export UBS really produces: ONE shared header row near the top, then the
# section label rows (the header is NOT repeated under each label).
HEADER_FIRST_TEXT = "\n".join(
    [
        '"HOLDINGS"',
        '"Filtered by - Issue Date: All, Outstanding: Include 0 Outstanding",,,,,,,,',
        HEADER,
        '"TOTAL","","","","9,999.00","9,999.00","","",""',
        '"Awards",,,,,,,,',
        '"Restricted Stock Awards/Units",,,,,,,,',
        _row("R-1", "1/2/2022", "50.00", "50.00", "RSU"),
        '"SUBTOTAL","","","","50.00","50.00","","",""',
        "",
        '"Stock Options",,,,,,,,',
        _row("N-100", "3/5/2017", "1,000.00", "600.00"),
        _row("N-200", "4/6/2019", "2,000.00", "1,000.00"),
        '"SUBTOTAL","","","","3,000.00","1,600.00","","",""',
        "",
        '"Filtered by - Acquisition Date: All, Shares Available: Include",,,,,,,',
        '"Source","Acquisition Date (m/d/yyyy)","Shares Available","Shares Unavailable","Action"',
        '"ESPP","1/1/2024","10.00","0.00",""',
        '"Employee Stock Purchase Plan",,,,',
        _row("E-1", "2/2/2024", "7.00", "7.00", "ESPP"),
        "",
    ]
)


def test_holdings_with_one_shared_header_row_parses_the_options_block() -> None:
    parsed = parse_ubs_holdings_text(HEADER_FIRST_TEXT, date(2026, 12, 26))
    assert [g.grant_id for g in parsed.grants] == ["N-100", "N-200"]
    assert parsed.warnings == ()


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
    assert (by_id["N-100"].strike, by_id["N-100"].strike_source) == (50.0, "exercise order")
    assert (by_id["N-200"].strike, by_id["N-200"].strike_source) == (70.0, "your entry")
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
    priced = UbsHoldings(
        (UbsHoldingsGrant("P-1", date(2020, 1, 1), 5, 5, todays_value=20.0, price=10.0),), None
    )
    save_ubs_holdings(priced)
    assert load_ubs_holdings() == priced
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
        '"Reference Number","Source","Entry Date (m/d/yyyy)","Execution Date (m/d/yyyy)","Quantity","Order Type",'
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
    # An added "Filtered by" line never makes a per-order file a history file,
    # and both of them carry the "ACTIVITY" title.
    filtered = ORDER_TEXT.replace('"ACTIVITY"', '"ACTIVITY"\n"Filtered by - Entry Date"', 1)
    assert classify_ubs_csv_text(filtered) == "order"
    assert ORDER_TEXT.startswith('"ACTIVITY"')
    assert HISTORY_TEXT.startswith('"ACTIVITY"')
    assert classify_ubs_csv_text('\ufeff"HOLDINGS"\n"x"') == "holdings"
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


# --- post-as-of lots, as-of unknown ------------------------------------------


def _start(build, gid: str) -> int:
    return next(r for r in build.rows if r.grant_id == gid).start_shares


def test_post_as_of_lot_does_not_add_to_start_shares_and_netting_stays_correct() -> None:
    early = _order("R1", date(2026, 5, 1), date(2026, 5, 1), _lot("N-100", 50.0, 100))
    late = _order("R2", date(2026, 12, 30), date(2026, 12, 30), _lot("N-100", 50.0, 40))
    build = build_ubs_grants(_holdings(), [early, late], {}, BASE_YEAR)
    assert _start(build, "N-100") == 600 + 100  # only the pre-as-of lot is out of Outstanding
    assert sum("after the holdings as-of date" in w for w in build.warnings) == 1
    hh = Household(base_year=BASE_YEAR, grants=list(build.grants), stock_price_now=100.0)
    exercised = ubs_grant_exercises([early, late], hh.grants, BASE_YEAR)
    schedule = household_with_exercised(hh, exercised).effective_schedule()
    assert schedule.shares("N-100", 2027) == 600 - 40  # Outstanding minus the post-as-of lot


def test_same_day_lot_counts_as_already_in_outstanding() -> None:
    same_day = _order("R1", date(2026, 12, 26), date(2026, 12, 26), _lot("N-100", 50.0, 100))
    build = build_ubs_grants(_holdings(), [same_day], {}, BASE_YEAR)
    assert _start(build, "N-100") == 700
    assert not any("after the holdings as-of date" in w for w in build.warnings)


def test_unknown_as_of_warns_once_and_counts_every_base_year_lot() -> None:
    holdings = UbsHoldings(_holdings().grants, None)
    orders = [
        _order("R1", date(2026, 5, 1), date(2026, 5, 1), _lot("N-100", 50.0, 100)),
        _order("R2", date(2026, 12, 30), date(2026, 12, 30), _lot("N-100", 50.0, 40)),
    ]
    build = build_ubs_grants(holdings, orders, {}, BASE_YEAR)
    assert _start(build, "N-100") == 740
    assert sum("UNVERIFIED" in w for w in build.warnings) == 1


def test_unmatched_lot_warning_is_deduplicated() -> None:
    orders = [
        _order("R1", date(2026, 5, 1), date(2026, 5, 1), _lot("ZZZ999", 5.0, 10)),
        _order("R2", date(2026, 6, 1), date(2026, 6, 1), _lot("ZZZ999", 5.0, 10)),
    ]
    build = build_ubs_grants(_holdings(), orders, {}, BASE_YEAR)
    assert sum("ZZZ999" in w for w in build.warnings) == 1


# --- type, status, expiry ------------------------------------------------------


def test_parser_records_the_status_and_type_values_seen() -> None:
    parsed = _holdings()
    assert parsed.statuses == ("Vested",)
    assert parsed.award_types == ("NQO",)


def _with_row(gid: str, issued: str, kind: str, status: str) -> UbsHoldings:
    row = f'"{gid}","{issued}","{kind}","{status}","100.00","100.00","","",""'
    text = "\n".join(['"HOLDINGS"', '"Stock Options"', HEADER, row])
    return parse_ubs_holdings_text(text, date(2026, 12, 26))


def test_non_nqo_type_and_unexercisable_status_each_warn_once() -> None:
    holdings = _with_row("X-9", "1/2/2020", "ISO", "Unvested")
    build = build_ubs_grants(holdings, [], {"X-9": 5.0}, BASE_YEAR)
    assert sum("'ISO' is not a recognised non-qualified" in w for w in build.warnings) == 1
    assert sum("'Unvested' is not a recognised vested" in w for w in build.warnings) == 1
    assert len(build.grants) == 1  # warned about, not dropped


def test_recognised_type_and_status_do_not_warn() -> None:
    holdings = _with_row("X-9", "1/2/2020", "Non-Qualified Option", "Vested/Exercisable")
    build = build_ubs_grants(holdings, [], {"X-9": 5.0}, BASE_YEAR)
    assert build.warnings == ()


def test_accepted_nqo_grant_produces_no_status_or_type_warning() -> None:
    holdings = _with_row("X-9", "1/2/2020", "NQO", "Accepted")
    build = build_ubs_grants(holdings, [], {"X-9": 5.0}, BASE_YEAR)
    assert build.warnings == ()


def test_grant_expired_before_the_base_year_is_dropped_with_a_warning() -> None:
    old = _with_row("OLD-1", "1/2/2010", "NQO", "Vested")  # expiry 2020
    build = build_ubs_grants(old, [], {"OLD-1": 5.0}, BASE_YEAR)
    assert build.rows == ()
    assert any("OLD-1" in w and "expired in 2020" in w for w in build.warnings)


def test_grants_table_carries_the_vested_assumption_caption() -> None:
    import inspect

    from views.ubs_import import render_ubs_grants_table

    assert VESTED_CAPTION == "Outstanding is assumed vested and exercisable."
    assert "VESTED_CAPTION" in inspect.getsource(render_ubs_grants_table)


# --- strikes ---------------------------------------------------------------------


def test_saved_strike_disagreeing_with_a_lot_warns_and_the_lot_wins() -> None:
    orders = [_order("R1", date(2026, 5, 1), date(2026, 5, 1), _lot("N-100", 50.0, 10))]
    build = build_ubs_grants(_holdings(), orders, {"N-100": 99.0}, BASE_YEAR)
    row = next(r for r in build.rows if r.grant_id == "N-100")
    assert (row.strike, row.strike_source) == (50.0, "exercise order")
    assert sum("saved strike 99" in w for w in build.warnings) == 1


def test_lots_with_different_strikes_warn_and_the_latest_wins() -> None:
    orders = [
        _order("R1", date(2025, 5, 1), date(2025, 5, 1), _lot("N-100", 40.0, 10)),
        _order("R2", date(2026, 5, 1), date(2026, 5, 1), _lot("N-100", 50.0, 10)),
    ]
    build = build_ubs_grants(_holdings(), orders, {}, BASE_YEAR)
    assert next(r for r in build.rows if r.grant_id == "N-100").strike == 50.0
    assert sum("different strikes" in w for w in build.warnings) == 1


def test_grant_without_a_strike_is_absent_from_option_income_and_income_control() -> None:
    from engine.income_control import build_income_control
    from engine.scenario_types import ConversionPlan

    orders = [_order("R1", date(2026, 5, 1), date(2026, 5, 1), _lot("N-100", 50.0, 400))]
    build = build_ubs_grants(_holdings(), orders, {}, BASE_YEAR)  # N-200 has no strike
    assert "N-200" in {r.grant_id for r in build.rows}
    assert "N-200" not in {g.grant_id for g in build.grants}
    hh = Household(base_year=BASE_YEAR, grants=list(build.grants), stock_price_now=100.0)
    only = Household(
        base_year=BASE_YEAR,
        grants=[g for g in build.grants if g.grant_id == "N-100"],
        stock_price_now=100.0,
    )
    assert hh.option_income(2027) == only.option_income(2027)
    n200_expiry = 2029  # issued 2019
    assert hh.option_income(n200_expiry) == 0.0
    control = build_income_control(hh, ConversionPlan(), plan_label="p")
    forced = {row.year: row.forced_exercise for row in control.years}
    assert forced[n200_expiry] == 0.0


# --- no-holdings fallback, review suppression, provenance -----------------------------


def _patch_exercised(monkeypatch: pytest.MonkeyPatch, orders: list[UbsActivityOrder]) -> None:
    import streamlit as st

    from views import _exercised

    monkeypatch.setattr(st, "session_state", {})
    monkeypatch.setattr(_exercised, "load_ubs_orders", lambda: list(orders))
    monkeypatch.setattr(_exercised, "ubs_orders_fingerprint", lambda: "p")


def test_without_a_holdings_import_nothing_is_netted_and_the_notice_shows(monkeypatch) -> None:
    from views import _exercised

    orders = [_order("R1", date(2026, 5, 1), date(2026, 5, 1), _lot("N-100", 50.0, 400))]
    _patch_exercised(monkeypatch, orders)
    from models.grants import StockGrant

    hh = Household(
        base_year=BASE_YEAR,
        grants=[StockGrant(2017, 50.0, 600, 2027, "N-100")],
        stock_price_now=100.0,
    )
    assert _exercised.exercised_this_year(hh).is_empty()
    assert _exercised.holdings_missing_notice(hh) == (
        "Import your UBS holdings CSV so this year's exercises are counted correctly."
    )
    assert _exercised.effective_household(hh).effective_schedule().shares("N-100", 2027) == 600
    # The notice only shows when there are exercises this year.
    _patch_exercised(monkeypatch, [])
    assert _exercised.holdings_missing_notice(hh) is None


def test_with_a_holdings_import_the_exercises_are_netted(monkeypatch) -> None:
    from views import _exercised

    orders = [_order("R1", date(2026, 5, 1), date(2026, 5, 1), _lot("N-100", 50.0, 400))]
    _patch_exercised(monkeypatch, orders)
    build = build_ubs_grants(_holdings(), orders, {}, BASE_YEAR)
    hh = Household(
        base_year=BASE_YEAR,
        grants=list(build.grants),
        grants_from_ubs_holdings=True,
        stock_price_now=100.0,
    )
    assert _exercised.exercised_this_year(hh).shares_by_grant == {"N-100": 400}
    assert _exercised.holdings_missing_notice(hh) is None
    assert _exercised.effective_household(hh).effective_schedule().shares("N-100", 2027) == 600


def test_grants_review_is_suppressed_only_when_holdings_supply_the_grants() -> None:
    from engine.ubs_grants import without_grants_review

    build = build_ubs_grants(_holdings(), [], {"N-100": 1.0}, BASE_YEAR)
    assert without_grants_review({"grants", "your_ira"}, build) == {"your_ira"}
    assert without_grants_review({"grants", "your_ira"}, None) == {"grants", "your_ira"}


def test_holdings_grants_are_sourced_so_data_status_is_ok() -> None:
    from engine.data_status import compute_data_completeness
    from engine.ubs_grants import sourced_grants
    from models.sourced import SourcedList

    build = build_ubs_grants(_holdings(), [], {"N-100": 1.0, "N-200": 1.0}, BASE_YEAR)
    hh = Household(base_year=BASE_YEAR, grants=sourced_grants(build))
    assert isinstance(hh.grants, SourcedList)
    assert hh.grants.prov[0].detail == "UBS holdings CSV (as of 2026-12-26)"
    result = compute_data_completeness(hh, [GRANTS_KEY], set(), now=datetime(2026, 12, 27))
    assert result.issues == ()


# --- strike derived from the holdings value (synthetic P = 10.00) ---------------


def _derived(
    *rows: str, overrides: dict[str, float] | None = None, orders=(), header: str = HEADER
):
    text = "\n".join(['"HOLDINGS"', '"Stock Options"', header, *rows])
    holdings = parse_ubs_holdings_text(text, date(2026, 12, 26))
    return holdings, build_ubs_grants(holdings, list(orders), overrides or {}, BASE_YEAR)


def _header(today_name: str, avail_name: str = "Available Value @10.00 (USD)") -> str:
    return (
        '"ID","Issue Date (m/d/yyyy)","Type","Status","Granted","Outstanding",'
        f'"{today_name}","{avail_name}","Action"'
    )


def test_holdings_header_price_and_value_columns_are_parsed() -> None:
    holdings, _ = _derived(_row("D-1", "3/5/2020", "1,000", "600", today="1,200.00", avail="300"))
    assert holdings.grants[0].price == 10.0
    assert (holdings.grants[0].todays_value, holdings.grants[0].available_value) == (1200.0, 300.0)
    empty, _ = _derived(_row("D-2", "3/5/2020", "1,000", "600"))
    assert (empty.grants[0].todays_value, empty.grants[0].available_value) == (None, None)


def test_strike_is_derived_from_todays_value() -> None:
    _, build = _derived(_row("D-1", "3/5/2020", "1,000", "600", today="1,200.00"))
    row = build.rows[0]
    assert (row.strike, row.strike_source) == (8.0, "derived from holdings value")
    assert build.grants[0].strike == 8.0


def test_derived_strike_rounds_to_the_cent() -> None:
    _, build = _derived(_row("D-1", "3/5/2020", "1,000", "700", today="1,000.00"))
    assert build.rows[0].strike == round(10 - 1000 / 700, 2)


def test_available_value_alone_never_derives_a_strike() -> None:
    # Available Value covers only the vested part, so it cannot be divided by all Outstanding.
    holdings, build = _derived(_row("D-1", "3/5/2020", "1,000", "700", avail="1,000.00"))
    assert holdings.grants[0].available_value == 1000.0
    assert build.rows[0].strike_source == "unknown"
    assert build.grants == ()


def test_derived_strike_rounding_to_p_is_not_a_strike() -> None:
    _, build = _derived(_row("D-1", "3/5/2020", "1,000", "1,000,000", today="0.004"))
    assert build.rows[0].strike_source == "unknown"


def test_each_row_is_bound_to_the_price_of_its_own_header() -> None:
    later = _header("Today's Value @20.00 (USD)", "Available Value @20.00 (USD)")
    holdings, build = _derived(
        _row("D-1", "3/5/2020", "1,000", "600", today="1,200.00"),
        later,
        _row("D-2", "3/5/2020", "1,000", "600", today="6,000.00"),
    )
    assert [g.price for g in holdings.grants] == [10.0, 20.0]
    assert [r.strike for r in build.rows] == [8.0, 10.0]


@pytest.mark.parametrize(
    "name",
    [
        "Today's Value (USD)",
        "Today's Value @ (USD)",
        "Today's Value @10.00abc (USD)",
        "Today's Value @1O.00",
    ],
)
def test_unpriced_or_malformed_header_leaves_the_price_unset(name: str) -> None:
    text = "\n".join(
        [
            '"HOLDINGS"',
            HEADER,
            '"Stock Options"',
            _header(name),
            _row("D-1", "3/5/2020", "1", "600", today="1,200.00"),
        ]
    )
    holdings = parse_ubs_holdings_text(text, date(2026, 12, 26))
    assert holdings.grants[0].price is None
    build = build_ubs_grants(holdings, [], {}, BASE_YEAR)
    assert build.rows[0].strike_source == "unknown"


@pytest.mark.parametrize("bad", ["abc", "inf", "nan", "1,2x"])
def test_malformed_todays_value_is_an_error_not_a_blank(bad: str) -> None:
    holdings, build = _derived(_row("D-1", "3/5/2020", "1,000", "600", today=bad))
    assert holdings.grants[0].todays_value is None
    assert any("D-1" in w and "Today's Value" in w for w in holdings.warnings)
    assert build.rows[0].strike_source == "unknown"


def test_blank_todays_value_is_not_an_error() -> None:
    holdings, _ = _derived(_row("D-1", "3/5/2020", "1,000", "600"))
    assert not any("Today's Value" in w for w in holdings.warnings)


def test_one_cent_difference_between_money_amounts_does_not_warn() -> None:
    header = _header("Today's Value @200.00 (USD)", "Available Value @200.00 (USD)")
    row = _row("D-1", "3/5/2020", "1,000", "600", today="60,000.00")  # derived 100.00
    orders = [_order("R1", date(2026, 5, 1), date(2026, 5, 1), _lot("D-1", 100.01, 10))]
    _, build = _derived(row, orders=orders, header=header)
    assert not any("implied by the holdings value" in w for w in build.warnings)
    _, entry = _derived(row, overrides={"D-1": 100.01}, header=header)
    assert not any("implied by the holdings value" in w for w in entry.warnings)


def test_saved_entry_is_checked_against_derived_even_when_a_lot_wins() -> None:
    orders = [_order("R1", date(2026, 5, 1), date(2026, 5, 1), _lot("D-1", 8.0, 10))]
    row = _row("D-1", "3/5/2020", "1,000", "600", today="1,200.00")
    _, build = _derived(row, orders=orders, overrides={"D-1": 7.0})
    assert any(
        "saved strike 7" in w and "implied by the holdings value" in w for w in build.warnings
    )


def test_saving_an_untouched_prefill_does_not_create_an_entry() -> None:
    from views.ubs_import import strike_to_save

    assert strike_to_save(8.0, 8.0) is None
    assert strike_to_save(0.0, 8.0) is None
    assert strike_to_save(9.5, 8.0) == 9.5
    assert strike_to_save(9.5, None) == 9.5


def test_a_deliberate_edit_is_saved_even_when_it_rounds_to_the_same_cent() -> None:
    from views.ubs_import import strike_to_save

    assert strike_to_save(8.004, 8.0) == 8.004  # differs at full precision
    assert strike_to_save(8.0, 8.0, edited=True) == 8.0  # the widget was edited


# --- single lot attribution for the holdings build and the netting ----------------


def _orders(*lots: UbsExerciseLot) -> list[UbsActivityOrder]:
    return [_order("R1", date(2026, 5, 1), date(2026, 5, 1), *lots)]


def test_a_lot_matches_a_grant_only_by_its_exact_id() -> None:
    from engine.option_exercise_attribution import ubs_grant_exercises

    orders = _orders(_lot("D-1", 7.5, 5))
    _, build = _derived(_row("D-1", "3/5/2017", "1,000", "600", today="1,200.00"), orders=orders)
    assert (build.rows[0].exercised_base_year, build.rows[0].start_shares) == (5, 605)
    assert ubs_grant_exercises(orders, list(build.grants), BASE_YEAR).shares_by_grant == {"D-1": 5}


@pytest.mark.parametrize("number", ["12345", "N12345", "N0012345", "n-12345", "N 12345", "N-1234"])
def test_a_near_miss_id_does_not_match_and_is_unattributed_with_a_warning(number: str) -> None:
    from engine.option_exercise_attribution import ubs_grant_exercises

    # same year and strike as the grant: only the exact ID may match
    orders = _orders(_lot(number, 8.0, 5))
    row = _row("N-12345", "3/5/2017", "1,000", "600", today="1,200.00")
    _, build = _derived(row, orders=orders)
    assert build.rows[0].exercised_base_year == 0
    assert any(number in w and "not in the holdings" in w for w in build.warnings)
    netted = ubs_grant_exercises(orders, list(build.grants), BASE_YEAR)
    assert netted.shares_by_grant == {}
    assert netted.unattributed_dollars > 0
    assert any(number in w for w in netted.warnings)


def test_a_pruned_grants_lots_are_unattributed_with_a_warning() -> None:
    from engine.option_exercise_attribution import ubs_grant_exercises

    # no known strike: the grant is pruned, so its lot must not move shares in the netting
    orders = _orders(_lot("U-1", 0.0, 5))
    _, build = _derived(_row("U-1", "3/5/2017", "100", "50"), orders=orders)
    assert build.grants == ()
    assert any("U-1" in w and "unattributed" in w for w in build.warnings)
    assert ubs_grant_exercises(orders, list(build.grants), BASE_YEAR).shares_by_grant == {}


def test_a_zero_priced_lot_nets_its_shares_but_does_not_set_the_strike() -> None:
    from engine.option_exercise_attribution import ubs_grant_exercises

    orders = _orders(_lot("D-1", 0.0, 5))
    _, build = _derived(_row("D-1", "3/5/2017", "1,000", "600", today="1,200.00"), orders=orders)
    row = build.rows[0]
    assert (row.exercised_base_year, row.start_shares) == (5, 605)
    assert (row.strike, row.strike_source) == (8.0, "derived from holdings value")
    assert any("D-1" in w and "zero or negative" in w for w in build.warnings)
    netted = ubs_grant_exercises(orders, list(build.grants), BASE_YEAR)
    assert netted.shares_by_grant == {"D-1": 5}


def test_grant_ids_are_canonical_once_so_padded_repeats_merge_into_one_grant() -> None:
    padded = UbsHoldingsGrant(
        " D-1 ", date(2017, 3, 5), 500, 100, "NQO", "Vested", 500.0, price=10.0
    )
    plain = UbsHoldingsGrant("D-1", date(2017, 3, 5), 500, 200, "NQO", "Vested", 1000.0, price=10.0)
    assert padded.grant_id == "D-1"
    orders = _orders(_lot("D-1", 5.0, 3))
    build = build_ubs_grants(
        UbsHoldings((padded, plain), date(2026, 12, 26)), orders, {}, BASE_YEAR
    )
    assert [(r.grant_id, r.outstanding, r.exercised_base_year) for r in build.rows] == [
        ("D-1", 300, 3)
    ]


def test_a_zero_priced_lot_takes_its_income_from_the_grants_resolved_strike() -> None:
    from engine.option_exercise_attribution import ubs_grant_exercises

    orders = _orders(_lot("D-1", 0.0, 5))  # gross 500
    _, build = _derived(_row("D-1", "3/5/2017", "1,000", "600", today="1,200.00"), orders=orders)
    netted = ubs_grant_exercises(orders, list(build.grants), BASE_YEAR)
    assert netted.shares_by_grant == {"D-1": 5}
    assert netted.dollars_by_grant == {"D-1": pytest.approx(500.0 - 8.0 * 5)}


def test_a_zero_priced_lot_of_a_grant_without_a_valid_strike_counts_shares_not_income() -> None:
    from engine.option_exercise_attribution import ubs_grant_exercises
    from models.grants import StockGrant

    grant = StockGrant(year=2017, strike=0.0, shares=1000, expiry_year=2027, grant_id="D-1")
    orders = _orders(_lot("D-1", 0.0, 5))
    netted = ubs_grant_exercises(orders, [grant], BASE_YEAR)
    assert netted.shares_by_grant == {"D-1": 5}
    assert netted.dollars_by_grant == {"D-1": 0.0}
    assert any("D-1" in w and "no valid strike" in w for w in netted.warnings)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_a_non_finite_saved_value_or_price_is_rejected_never_aborts_the_build(bad: float) -> None:
    on_value = UbsHoldingsGrant("N-1", date(2020, 1, 1), 5, 5, todays_value=bad, price=10.0)
    on_price = UbsHoldingsGrant("N-2", date(2020, 1, 1), 5, 5, todays_value=20.0, price=bad)
    build = build_ubs_grants(
        UbsHoldings((on_value, on_price), date(2026, 12, 26)), [], {}, BASE_YEAR
    )
    assert {r.strike_source for r in build.rows} == {"unknown"}
    assert any("N-1" in w and "not a finite" in w for w in build.warnings)
    assert any("N-2" in w and "not a finite" in w for w in build.warnings)


def test_the_build_warnings_show_even_when_every_grant_is_pruned(monkeypatch) -> None:
    import types

    import views.ubs_import as ubs_import

    _, build = _derived(_row("D-1", "3/5/2017", "100", "0", today="abc"))
    assert build.rows == ()
    build = ubs_import.UbsGrantBuild(build.rows, build.grants, ("kept warning",), build.as_of)
    shown: list[tuple[str, str]] = []

    class _Box:
        def info(self, text: str) -> None:
            shown.append(("info", text))

        def warning(self, text: str) -> None:
            shown.append(("warning", text))

    state = {ubs_import.BUILD_KEY: build}
    monkeypatch.setattr(ubs_import, "st", types.SimpleNamespace(session_state=state))
    assert ubs_import.render_ubs_grants_table(_Box(), BASE_YEAR)
    assert ("warning", "kept warning") in shown


def test_type_and_status_are_checked_on_every_row_of_a_repeated_id() -> None:
    first = _row("D-2", "3/5/2017", "500", "100", today="500.00")
    second = _row("D-2", "3/5/2017", "500", "200", today="1,000.00").replace("Vested", "Weird")
    _, build = _derived(first, second)
    assert any("Weird" in w and "D-2" in w for w in build.warnings)


def test_a_repeated_grant_id_is_merged_and_an_exercise_added_once() -> None:
    first = _row("D-2", "3/5/2017", "500", "100", today="500.00")
    second = _row("D-2", "3/5/2017", "500", "200", today="1,000.00")
    _, build = _derived(first, second, orders=_orders(_lot("D-2", 5.0, 3)))
    assert [r.grant_id for r in build.rows] == ["D-2"]
    row = build.rows[0]
    assert (row.granted, row.outstanding, row.exercised_base_year) == (1000, 300, 3)
    assert (row.start_shares, row.strike) == (303, 5.0)


def test_a_repeated_grant_id_with_conflicting_issue_dates_is_excluded_and_warned() -> None:
    first = _row("D-2", "3/5/2017", "500", "100", today="500.00")
    second = _row("D-2", "3/5/2018", "500", "200", today="1,000.00")
    _, build = _derived(first, second)
    assert build.rows == ()
    assert any("D-2" in w and "issue date" in w for w in build.warnings)


def test_a_zero_outstanding_grant_takes_pre_snapshot_lots_by_exact_id() -> None:
    from engine.option_exercise_attribution import ubs_grant_exercises

    orders = _orders(_lot("Z-0", 30.0, 4))
    _, build = _derived(_row("Z-0", "3/5/2017", "100", "0"), orders=orders)
    assert [(r.grant_id, r.exercised_base_year, r.start_shares) for r in build.rows] == [
        ("Z-0", 4, 4)
    ]
    assert ubs_grant_exercises(orders, list(build.grants), BASE_YEAR).shares_by_grant == {"Z-0": 4}


def test_start_minus_netted_equals_outstanding_for_every_grant_in_a_mixed_fixture() -> None:
    from engine.option_exercise_attribution import ubs_grant_exercises

    rows = [
        _row("D-1", "3/5/2017", "1,000", "600", today="1,200.00"),  # derived 8.00
        _row("N-100", "3/5/2017", "1,000", "400"),  # strike from its own lot
        _row("Z-0", "3/5/2017", "100", "0"),  # zero Outstanding, strike from its lot
        _row("D-2", "3/5/2017", "500", "100", today="500.00"),  # repeated ID, derived 5.00
        _row("D-2", "3/5/2017", "500", "200", today="1,000.00"),
        _row("EXPIRED1", "3/5/2010", "100", "100"),
        _row("N-12345", "3/5/2017", "100", "50", today="100.00"),  # near-miss lot below
        _row("U-1", "3/5/2017", "100", "50"),  # no strike: pruned
    ]
    orders = _orders(
        _lot("D-1", 8.0, 5),
        _lot("N-100", 50.0, 10),
        _lot("Z-0", 30.0, 4),
        _lot("D-2", 5.0, 3),
        _lot("12345", 8.0, 6),  # near-miss of N-12345
        _lot("EXPIRED1", 8.0, 2),  # expired grant
        _lot("U-1", 0.0, 7),  # pruned grant: a zero price sets no strike
    )
    _, build = _derived(*rows, orders=orders)
    assert {g.grant_id for g in build.grants} == {"D-1", "N-100", "Z-0", "D-2", "N-12345"}
    netted = ubs_grant_exercises(orders, list(build.grants), BASE_YEAR)
    for row in build.rows:
        if row.strike is None:
            continue
        assert row.start_shares - netted.shares_by_grant.get(row.grant_id, 0) == row.outstanding
    # the near-miss, the expired grant's and the pruned grant's lots
    assert len(netted.warnings) == 3


def test_conflicting_derived_strikes_on_repeated_rows_defer_to_the_order_strike() -> None:
    first = _row("D-2", "3/5/2017", "500", "100", today="500.00")  # derived 5.00
    second = _row("D-2", "3/5/2017", "500", "200", today="1,200.00")  # derived 4.00
    orders = _orders(_lot("D-2", 5.0, 3))
    _, build = _derived(first, second, orders=orders)
    row = build.rows[0]
    assert (row.outstanding, row.strike, row.strike_source) == (300, 5.0, "exercise order")
    assert any("D-2" in w and "conflicting" in w for w in build.warnings)
    _, entry = _derived(first, second, overrides={"D-2": 6.0})
    assert (entry.rows[0].strike, entry.rows[0].strike_source) == (6.0, "your entry")
    _, none = _derived(first, second)
    assert (none.rows[0].outstanding, none.rows[0].strike_source) == (300, "unknown")
    assert none.grants == ()


def test_repeated_rows_one_cent_apart_keep_the_grant() -> None:
    header = _header("Today's Value @200.00 (USD)", "Available Value @200.00 (USD)")
    first = _row("D-2", "3/5/2020", "500", "600", today="60,000.00")  # derived 100.00
    second = _row("D-2", "3/5/2020", "500", "600", today="59,994.00")  # derived 100.01
    _, build = _derived(first, second, header=header)
    assert [(r.grant_id, r.strike_source) for r in build.rows] == [
        ("D-2", "derived from holdings value")
    ]
    assert not any("conflicting" in w for w in build.warnings)


@pytest.mark.parametrize("bad", ["12$34", "1,,00", "1,23", "1.2.3", "--5", "1 000"])
def test_a_misplaced_symbol_or_grouping_is_invalid_not_normalised(bad: str) -> None:
    holdings, build = _derived(_row("D-1", "3/5/2020", "1,000", "600", today=bad))
    assert holdings.grants[0].todays_value is None
    assert any("D-1" in w and "Today's Value" in w for w in holdings.warnings)
    assert build.rows[0].strike_source == "unknown"


@pytest.mark.parametrize(
    ("good", "value"), [("$1,200.00", 1200.0), ("1,234.56", 1234.56), ("90", 90.0)]
)
def test_a_well_formed_money_token_parses(good: str, value: float) -> None:
    holdings, _ = _derived(_row("D-1", "3/5/2020", "1,000", "600", today=good))
    assert holdings.grants[0].todays_value == value
    assert not any("Today's Value" in w for w in holdings.warnings)


def test_a_whitespace_only_cell_is_blank_not_an_error() -> None:
    holdings, _ = _derived(_row("D-1", "3/5/2020", "1,000", "600", today="   "))
    assert holdings.grants[0].todays_value is None
    assert not any("Today's Value" in w for w in holdings.warnings)


def test_a_badly_grouped_header_price_is_rejected() -> None:
    header = _header("Today's Value @1,,00 (USD)")
    holdings, _ = _derived(_row("D-1", "3/5/2020", "1,000", "600", today="1,200.00"), header=header)
    assert holdings.grants[0].price is None


def test_oversized_inputs_never_raise() -> None:
    huge = UbsHoldingsGrant("H-1", date(2020, 1, 1), 5, 1, todays_value=1.0, price=1e300)
    build = build_ubs_grants(UbsHoldings((huge,), date(2026, 12, 26)), [], {}, BASE_YEAR)
    assert build.rows[0].strike_source == "unknown"
    holdings, _ = _derived(_row("D-1", "3/5/2020", "1,000", "600", today="9" * 400))
    assert holdings.grants[0].todays_value is None
    assert any("Today's Value" in w for w in holdings.warnings)


def test_a_successful_holdings_import_keeps_its_warnings(tmp_path) -> None:
    from views.ubs_import import import_holdings_text

    text = "\n".join(
        ['"HOLDINGS"', '"Stock Options"', HEADER, _row("D-1", "3/5/2020", "1", "6", today="abc")]
    )
    ok, message = import_holdings_text("UBS_Holdings_12_26_2026.csv", text, date(2026, 12, 27))
    assert ok
    assert "Today's Value" in message


def test_lot_strike_beats_derived_and_a_mismatch_warns() -> None:
    orders = [_order("R1", date(2026, 5, 1), date(2026, 5, 1), _lot("D-1", 6.0, 10))]
    _, build = _derived(_row("D-1", "3/5/2020", "1,000", "600", today="1,200.00"), orders=orders)
    assert (build.rows[0].strike, build.rows[0].strike_source) == (6.0, "exercise order")
    assert any("implied by the holdings value" in w for w in build.warnings)
    agree = [_order("R1", date(2026, 5, 1), date(2026, 5, 1), _lot("D-1", 8.0, 10))]
    _, quiet = _derived(_row("D-1", "3/5/2020", "1,000", "600", today="1,200.00"), orders=agree)
    assert not any("implied by the holdings value" in w for w in quiet.warnings)


def test_override_beats_derived_and_a_mismatch_warns() -> None:
    row = _row("D-1", "3/5/2020", "1,000", "600", today="1,200.00")
    _, build = _derived(row, overrides={"D-1": 7.0})
    assert (build.rows[0].strike, build.rows[0].strike_source) == (7.0, "your entry")
    assert any(
        "saved strike 7" in w and "implied by the holdings value" in w for w in build.warnings
    )


@pytest.mark.parametrize(
    ("outstanding", "today"),
    [("0", "100.00"), ("600", "0.00"), ("600", "-5.00"), ("600", "6,000.00"), ("600", "7,000.00")],
)
def test_no_derived_strike_when_inputs_or_result_are_out_of_range(
    outstanding: str, today: str
) -> None:
    _, build = _derived(_row("D-1", "3/5/2020", "1,000", outstanding, today=today))
    assert all(r.strike_source != "derived from holdings value" for r in build.rows)
    assert build.grants == ()
