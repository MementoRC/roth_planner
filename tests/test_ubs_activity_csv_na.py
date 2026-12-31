"""'N/A' cells in a UBS ACTIVITY export must not reject the whole file.

All fixtures are SYNTHETIC.
"""

from __future__ import annotations

from contextlib import ExitStack
from datetime import date
from unittest.mock import MagicMock, patch

import pytest

from engine.store import StoreUnavailableError
from engine.ubs_activity_csv import (
    DEFAULT_UBS_WITHHOLDING_RATE,
    UbsActivityParseError,
    latest_settled_withholding_rate,
    parse_ubs_activity_text,
    withholding_matches_expected_blend,
)
from engine.ubs_activity_store import (
    ignored_provisional_orders,
    merge_ubs_orders,
    order_from_dict,
    order_to_dict,
)
from engine.ubs_exercise_ytd import apply_ubs_exercise_income
from models.ytd_income import YTDSnapshot
from tests.test_ubs_activity_csv import (
    _BASIC_LOT_ROW,
    _BASIC_ORDER_ROW,
    _LOT_HEADER,
    _LOT_ROW_A,
    _LOT_ROW_B,
    _ORDER_HEADER,
    _wrap,
)
from views import ubs_import as ubs_import_mod
from views.ytd_income._partials import _sync_scan as sync_scan_mod


def _fixture(order_row: str = _BASIC_ORDER_ROW, *lot_rows: str, order_header: str = _ORDER_HEADER):
    lots = "\n".join(lot_rows or (_BASIC_LOT_ROW,))
    return _wrap(
        f'{order_header}\n"General Info",,,,,,,,,,,,,\n{order_row}',
        f'{_LOT_HEADER}\n"Order Summary",,,,,,,,,,,,\n{lots}',
    )


def test_na_in_unknown_type_row_reports_type_not_float_error() -> None:
    row = _BASIC_ORDER_ROW.replace('"SDS"', '"LMT"').replace('"180.00"', '"N/A"')
    with pytest.raises(UbsActivityParseError, match="Unrecognized transaction type"):
        parse_ubs_activity_text(_fixture(row))


def test_na_in_optional_quantity_field_defaults_to_zero() -> None:
    lot = _BASIC_LOT_ROW.replace('"0","0","8.00"', '"N/A","N/A","8.00"')
    order = parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW, lot))
    assert len(order.lots) == 1
    assert order.lots[0].open_quantity == 0
    assert order.warnings == ()


def test_na_fee_in_one_lot_drops_the_whole_order() -> None:
    bad = _LOT_ROW_A.replace('"4.00"', '"N/A"')
    with pytest.raises(UbsActivityParseError) as info:
        parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW, bad, _LOT_ROW_B))
    assert "row 1" in str(info.value)
    assert "Total Fees (USD)" in str(info.value)


def test_na_in_required_price_drops_the_whole_order() -> None:
    bad = _LOT_ROW_B.replace('"75.50"', '"N/A"')
    with pytest.raises(UbsActivityParseError) as info:
        parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW, _LOT_ROW_A, bad))
    assert "row 2" in str(info.value)
    assert "Grant Price (USD)" in str(info.value)


_PENDING_LOT = _BASIC_LOT_ROW.replace('"1,067.44"', '"N/A"')


def test_pending_taxes_na_gives_provisional_tax_from_gross_net_fees() -> None:
    # Limit Price "N/A" (market order) AND Total Taxes "N/A" (unsettled order).
    order = parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW, _PENDING_LOT))
    assert order.limit_price is None
    assert len(order.lots) == 1
    assert order.taxes_provisional is True
    # gross 7200.15 - strike 3600.00 - fees 8.00 - net 2524.71
    assert order.lots[0].total_taxes == pytest.approx(1067.44)
    assert order.lots[0].net_proceeds == pytest.approx(2524.71)
    assert len(order.warnings) == 1
    assert (
        "UBS has not reported taxes for this order yet; provisional estimate" in (order.warnings[0])
    )


# Unsettled order: net is still gross - strike - fees (UBS has deducted no tax yet).
_PENDING_UNDEDUCTED = _PENDING_LOT.replace('"2,524.71"', '"3,592.15"')
_BARGAIN = 7200.15 - 3600.00


def _settled_at(taxes: float, reference: str = "FA2090"):
    net = 7200.15 - 3600.00 - 8.00 - taxes
    lot = _BASIC_LOT_ROW.replace('"1,067.44"', f'"{taxes:.2f}"').replace(
        '"2,524.71"', f'"{net:,.2f}"'
    )
    return parse_ubs_activity_text(
        _fixture(_BASIC_ORDER_ROW.replace("FA2099", reference), lot),
    )


def test_undeducted_pending_order_uses_default_rate_without_settled_order() -> None:
    order = parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW, _PENDING_UNDEDUCTED))
    assert order.taxes_provisional is True
    assert order.lots[0].total_taxes == pytest.approx(
        round(_BARGAIN * DEFAULT_UBS_WITHHOLDING_RATE, 2)
    )
    assert order.lots[0].net_proceeds == pytest.approx(3592.15)
    assert "default 22% + 6.2% + 1.45%" in order.warnings[0]
    assert "bargain" in order.warnings[0]


def test_default_rate_is_federal_plus_fica() -> None:
    assert pytest.approx(0.22 + 0.062 + 0.0145) == DEFAULT_UBS_WITHHOLDING_RATE


def test_last_settled_order_rate_is_used_and_named() -> None:
    settled = _settled_at(900.04)  # 25% of the bargain element
    rate = latest_settled_withholding_rate([settled], 2026)
    assert rate == pytest.approx(0.25, abs=1e-4)
    order = parse_ubs_activity_text(
        _fixture(_BASIC_ORDER_ROW, _PENDING_UNDEDUCTED), withholding_rate=rate
    )
    assert order.lots[0].total_taxes == pytest.approx(round(_BARGAIN * rate, 2))
    assert "your last settled order" in order.warnings[0]
    assert "default" not in order.warnings[0]


def test_latest_settled_rate_ignores_provisional_and_takes_most_recent() -> None:
    older = _settled_at(900.04, "FA2090")  # 25%
    newer_row = _BASIC_ORDER_ROW.replace("FA2099", "FA2091").replace('"3/15/2026"', '"4/15/2026"')
    lot = _BASIC_LOT_ROW.replace('"1,067.44"', '"720.03"').replace('"2,524.71"', '"2,872.12"')
    newer = parse_ubs_activity_text(_fixture(newer_row, lot))  # 20%
    provisional = parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW, _PENDING_LOT))
    assert latest_settled_withholding_rate([older, newer, provisional], 2026) == pytest.approx(
        0.2, abs=1e-4
    )
    assert latest_settled_withholding_rate([provisional], 2026) is None
    assert latest_settled_withholding_rate([], 2026) is None


@pytest.mark.parametrize("rate", [0.05, 0.75, 0.0, -0.1])
def test_out_of_range_observed_rate_falls_back_to_default(rate: float) -> None:
    order = parse_ubs_activity_text(
        _fixture(_BASIC_ORDER_ROW, _PENDING_UNDEDUCTED), withholding_rate=rate
    )
    assert order.lots[0].total_taxes == pytest.approx(
        round(_BARGAIN * DEFAULT_UBS_WITHHOLDING_RATE, 2)
    )
    assert "default 22% + 6.2% + 1.45%" in order.warnings[0]


def test_positive_residual_is_used_as_is_even_with_a_rate() -> None:
    order = parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW, _PENDING_LOT), withholding_rate=0.25)
    assert order.lots[0].total_taxes == pytest.approx(1067.44)
    assert "1,067.44" in order.warnings[0]


def test_import_step_feeds_the_stored_settled_rate_to_the_parser() -> None:
    settled = _settled_at(900.04)
    raw = _fixture(_BASIC_ORDER_ROW, _PENDING_UNDEDUCTED).encode()
    with patch.object(ubs_import_mod, "load_ubs_orders", return_value=[settled]):
        captured: list = []
        ubs_import_mod.import_option_exercise_files(
            [("p.csv", raw)], lambda orders: captured.extend(orders) or [], date(2026, 6, 1)
        )
    assert captured[0].lots[0].total_taxes == pytest.approx(round(_BARGAIN * 0.25, 2), abs=0.05)
    assert "your last settled order" in captured[0].warnings[0]


@pytest.mark.parametrize(
    ("column", "name"),
    [('"7,200.15"', "Gross Proceeds"), ('"2,524.71"', "Net Proceeds")],
)
def test_gross_or_net_na_with_pending_taxes_drops_the_order(column: str, name: str) -> None:
    lot = _PENDING_LOT.replace(column, '"N/A"')
    with pytest.raises(UbsActivityParseError) as info:
        parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW, lot))
    assert "row 1" in str(info.value)
    assert name in str(info.value)


def test_partial_order_is_never_returned() -> None:
    bad = _LOT_ROW_B.replace('"1,432.50"', '"N/A"')
    with pytest.raises(UbsActivityParseError, match="partial order"):
        parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW, _LOT_ROW_A, bad))


def test_mixed_settled_and_provisional_lots_still_reconcile_the_settled_one() -> None:
    pending_b = _LOT_ROW_B.replace('"88.95"', '"N/A"')
    order = parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW, _LOT_ROW_A, pending_b))
    assert order.taxes_provisional is True
    assert order.lots[1].total_taxes == pytest.approx(88.95)
    wrong_net = _LOT_ROW_A.replace('"277.40"', '"300.00"')
    with pytest.raises(UbsActivityParseError, match="reconciliation failed"):
        parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW, wrong_net, pending_b))


def test_negative_provisional_residual_drops_the_order() -> None:
    inconsistent = _PENDING_LOT.replace('"2,524.71"', '"4,000.00"')
    with pytest.raises(UbsActivityParseError, match="inconsistent provisional"):
        parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW, inconsistent))


def test_tiny_negative_provisional_residual_is_not_an_error() -> None:
    near = _PENDING_LOT.replace('"2,524.71"', '"0.50"').replace('"7,200.15"', '"3,608.00"')
    order = parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW, near))
    assert order.lots[0].total_taxes == pytest.approx(round(8.0 * DEFAULT_UBS_WITHHOLDING_RATE, 2))


@pytest.mark.parametrize("bad", ['"20.5"', '"inf"', '"nan"', '"1e999"', '"2,000,000,000,000"'])
def test_fractional_or_nonfinite_quantity_is_rejected(bad: str) -> None:
    lot = _BASIC_LOT_ROW.replace('"40","40","0"', f'"40",{bad},"0"')
    with pytest.raises(UbsActivityParseError, match="Execution Quantity"):
        parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW, lot))


def test_fractional_optional_quantity_is_rejected() -> None:
    lot = _BASIC_LOT_ROW.replace('"0","0","8.00"', '"0.5","0","8.00"')
    with pytest.raises(UbsActivityParseError, match="Open Quantity"):
        parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW, lot))


def test_ignored_provisional_upload_is_reported() -> None:
    provisional = parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW, _PENDING_LOT))
    settled = parse_ubs_activity_text(_fixture())
    assert ignored_provisional_orders([settled], [provisional]) == [provisional]
    assert ignored_provisional_orders([provisional], [settled]) == []
    assert ignored_provisional_orders([provisional], [provisional]) == []


def test_order_equals_itself_after_store_round_trip() -> None:
    order = parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW, _PENDING_LOT))
    assert order.warnings
    assert order_from_dict(order_to_dict(order)) == order


def test_provisional_flag_round_trips_and_is_absent_tolerant() -> None:
    order = parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW, _PENDING_LOT))
    data = order_to_dict(order)
    assert order_from_dict(data).taxes_provisional is True
    del data["taxes_provisional"]
    assert order_from_dict(data).taxes_provisional is False


def test_settled_reupload_replaces_provisional_but_not_vice_versa() -> None:
    provisional = parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW, _PENDING_LOT))
    settled = parse_ubs_activity_text(_fixture())
    assert merge_ubs_orders([provisional], [settled]) == [settled]
    assert merge_ubs_orders([settled], [provisional]) == [settled]
    assert merge_ubs_orders([provisional], [provisional]) == [provisional]


@pytest.mark.parametrize("settled_first", [True, False])
def test_settled_beats_provisional_within_one_batch(settled_first: bool) -> None:
    provisional = parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW, _PENDING_LOT))
    settled = parse_ubs_activity_text(_fixture())
    batch = [settled, provisional] if settled_first else [provisional, settled]
    assert merge_ubs_orders([], batch) == [settled]
    assert ignored_provisional_orders([], batch) == [provisional]


@pytest.mark.parametrize("stored_settled", [True, False])
def test_corrected_settled_in_batch_with_provisional_is_not_skipped(stored_settled: bool) -> None:
    provisional = parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW, _PENDING_LOT))
    old = parse_ubs_activity_text(_fixture())
    corrected = parse_ubs_activity_text(
        _fixture(_BASIC_ORDER_ROW.replace('"3/15/2026"', '"3/14/2026"', 1))
    )
    assert corrected != old
    stored = [old] if stored_settled else [provisional]
    assert merge_ubs_orders(stored, [provisional, corrected]) == [corrected]


_ZERO_SPREAD_LOT = (
    _BASIC_LOT_ROW.replace('"1,067.44"', '"N/A"')
    .replace('"7,200.15"', '"3,600.00"')
    .replace('"2,524.71"', '"-8.00"')
)


def test_zero_spread_provisional_order_never_raises() -> None:
    order = parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW, _ZERO_SPREAD_LOT))
    assert order.bargain_element == 0.0
    assert withholding_matches_expected_blend(order) is True
    assert apply_ubs_exercise_income(YTDSnapshot(tax_year=2026), [order]) is not None


def test_provisional_withholding_mismatch_is_labelled_provisional_not_observed() -> None:
    lot = _PENDING_LOT.replace('"2,524.71"', '"2,000.00"')
    order = parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW, lot))
    assert not withholding_matches_expected_blend(order)
    text = " ".join(apply_ubs_exercise_income(YTDSnapshot(tax_year=2026), [order]))
    assert "provisional" in text
    assert "observed" not in text
    assert "Social Security" not in text


def test_provisional_parse_warning_shows_the_rounded_estimate() -> None:
    order = parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW, _PENDING_LOT))
    assert "1,067.44" in order.warnings[0]


def test_ytd_import_with_zero_spread_saves_companions_and_counts_only_imported() -> None:
    zero = parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW, _ZERO_SPREAD_LOT))
    companion = parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW.replace("FA2099", "FA2098")))
    settled = parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW.replace("FA2099", "FA2097")))
    provisional = parse_ubs_activity_text(
        _fixture(_BASIC_ORDER_ROW.replace("FA2099", "FA2097"), _PENDING_LOT)
    )
    mock_st = MagicMock()
    state: dict = {"ytd_snapshot": YTDSnapshot(tax_year=2026)}
    mock_st.session_state.get.side_effect = lambda key, default=None: state.get(key, default)
    mock_st.session_state.__setitem__.side_effect = state.__setitem__
    mock_st.session_state.__contains__.side_effect = state.__contains__
    with ExitStack() as stack:
        stack.enter_context(patch.object(sync_scan_mod, "st", mock_st))
        stack.enter_context(patch.object(sync_scan_mod, "load_ubs_orders", return_value=[settled]))
        mock_save = stack.enter_context(patch.object(sync_scan_mod, "save_ubs_orders"))
        stack.enter_context(patch.object(sync_scan_mod, "derive_brokerage_totals", return_value={}))
        stack.enter_context(
            patch.object(sync_scan_mod, "correct_ubs_option_basis", return_value=({}, []))
        )
        stack.enter_context(patch.object(sync_scan_mod, "apply_brokerage_totals"))
        stack.enter_context(patch.object(sync_scan_mod, "save_ytd_snapshot"))
        stack.enter_context(
            patch.object(sync_scan_mod, "auto_deselect_manual_entry", return_value=True)
        )
        notices = sync_scan_mod._import_ubs_orders([zero, companion, provisional], {})
    saved = {o.reference_number for o in mock_save.call_args.args[0]}
    assert {zero.reference_number, companion.reference_number} <= saved
    success = next(text for kind, text in notices if kind == "success")
    assert "Imported 2 exercise order(s)" in success
    assert not any(kind == "error" for kind, _ in notices)


def test_every_row_dropped_is_rejected() -> None:
    bad = _BASIC_LOT_ROW.replace('"7,200.15"', '"N/A"')
    with pytest.raises(UbsActivityParseError, match="skipped"):  # whole order dropped
        parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW, bad))


def test_na_execution_price_names_the_column() -> None:
    row = _BASIC_ORDER_ROW.replace('"180.00"', '"N/A"')
    with pytest.raises(UbsActivityParseError, match="Execution Price"):
        parse_ubs_activity_text(_fixture(row))


def test_bad_header_still_rejected() -> None:
    text = _fixture().replace("Reference Number", "Ref No")
    with pytest.raises(UbsActivityParseError, match="No order-info section"):
        parse_ubs_activity_text(text)


def _settled_in_year(year: int, taxes: float = 900.04, reference: str = "FA2090"):
    order = _settled_at(taxes, reference)
    moved = order_to_dict(order)
    moved["execution_date"] = order.execution_date.replace(year=year).isoformat()
    return order_from_dict(moved)


def test_prior_year_settled_order_is_ignored_and_default_used() -> None:
    prior = _settled_in_year(2025)
    assert latest_settled_withholding_rate([prior], 2026) is None
    raw = _fixture(_BASIC_ORDER_ROW, _PENDING_UNDEDUCTED).encode()
    captured: list = []
    with patch.object(ubs_import_mod, "load_ubs_orders", return_value=[prior]):
        ubs_import_mod.import_option_exercise_files(
            [("p.csv", raw)], lambda orders: captured.extend(orders) or [], date(2026, 6, 1)
        )
    assert captured[0].lots[0].total_taxes == pytest.approx(
        round(_BARGAIN * DEFAULT_UBS_WITHHOLDING_RATE, 2)
    )
    assert "default 22% + 6.2% + 1.45%" in captured[0].warnings[0]


def test_same_year_settled_order_rate_is_used() -> None:
    prior = _settled_in_year(2025, 1_000.0, "FA2080")
    same = _settled_in_year(2026, 900.04, "FA2081")
    assert latest_settled_withholding_rate([prior, same], 2026) == pytest.approx(0.25, abs=1e-4)


def test_same_day_settled_ties_break_by_reference_number() -> None:
    low = _settled_in_year(2026, 900.04, "FA2001")  # 25%
    high = _settled_in_year(2026, 720.03, "FA2002")  # 20%
    assert latest_settled_withholding_rate([high, low], 2026) == pytest.approx(0.2, abs=1e-3)
    assert latest_settled_withholding_rate([low, high], 2026) == pytest.approx(0.2, abs=1e-3)


def test_zero_spread_latest_settled_order_does_not_force_the_default() -> None:
    usable = _settled_in_year(2026, 900.04, "FA2001")
    zero_row = (
        _BASIC_LOT_ROW.replace('"1,067.44"', '"0.00"')
        .replace('"7,200.15"', '"3,600.00"')
        .replace('"2,524.71"', '"-8.00"')
    )
    zero = parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW.replace("FA2099", "FA2009"), zero_row))
    assert zero.bargain_element == 0.0
    assert latest_settled_withholding_rate([usable, zero], 2026) == pytest.approx(0.25, abs=1e-4)


def test_store_error_during_rate_lookup_does_not_abort_a_non_ubs_upload() -> None:
    err = StoreUnavailableError("db", "locked")
    captured: list = []
    with patch.object(ubs_import_mod, "load_ubs_orders", side_effect=err) as loader:
        notices, _ = ubs_import_mod.import_option_exercise_files(
            [("junk.csv", b"a,b\n1,2\n")], lambda o: captured.extend(o) or [], date(2026, 6, 1)
        )
    assert loader.call_count == 0
    assert [kind for kind, _ in notices] == ["error"]
    assert "junk.csv: not recognised" in notices[0][1]


def test_store_error_for_a_provisional_ubs_file_uses_default_with_a_warning() -> None:
    raw = _fixture(_BASIC_ORDER_ROW, _PENDING_UNDEDUCTED).encode()
    captured: list = []
    err = StoreUnavailableError("db", "locked")
    with patch.object(ubs_import_mod, "load_ubs_orders", side_effect=err):
        notices, _ = ubs_import_mod.import_option_exercise_files(
            [("p.csv", raw)], lambda o: captured.extend(o) or [], date(2026, 6, 1)
        )
    assert captured[0].lots[0].total_taxes == pytest.approx(
        round(_BARGAIN * DEFAULT_UBS_WITHHOLDING_RATE, 2)
    )
    assert any("default rate" in text for kind, text in notices if kind == "warning")


def test_provisional_order_at_default_rate_still_warns_provisional() -> None:
    order = parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW, _PENDING_UNDEDUCTED))
    assert withholding_matches_expected_blend(order)
    ytd = YTDSnapshot(tax_year=2026)
    text = " ".join(apply_ubs_exercise_income(ytd, [order]))
    assert "provisional" in text
    assert "observed" not in text
    assert ytd.ubs_withholding_by_owner  # the pending withholding is still credited


def test_residual_of_exactly_one_dollar_stays_in_the_rate_branch() -> None:
    lot = _PENDING_LOT.replace('"2,524.71"', '"3,591.15"')  # residual 1.00 at cent precision
    order = parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW, lot))
    assert order.lots[0].total_taxes == pytest.approx(
        round(_BARGAIN * DEFAULT_UBS_WITHHOLDING_RATE, 2)
    )


def test_clean_file_has_no_warnings() -> None:
    assert parse_ubs_activity_text(_fixture()).warnings == ()
