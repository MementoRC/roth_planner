"""'N/A' cells in a UBS ACTIVITY export must not reject the whole file.

All fixtures are SYNTHETIC.
"""

from __future__ import annotations

import pytest

from engine.ubs_activity_csv import UbsActivityParseError, parse_ubs_activity_text
from engine.ubs_activity_store import (
    ignored_provisional_orders,
    merge_ubs_orders,
    order_from_dict,
    order_to_dict,
)
from tests.test_ubs_activity_csv import (
    _BASIC_LOT_ROW,
    _BASIC_ORDER_ROW,
    _LOT_HEADER,
    _LOT_ROW_A,
    _LOT_ROW_B,
    _ORDER_HEADER,
    _wrap,
)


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
        "UBS has not reported taxes for this order yet; using a provisional" in (order.warnings[0])
    )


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


def test_tiny_negative_provisional_residual_is_tolerated_as_zero_taxes() -> None:
    near = _PENDING_LOT.replace('"2,524.71"', '"0.50"').replace('"7,200.15"', '"3,608.00"')
    order = parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW, near))
    assert order.lots[0].total_taxes == 0.0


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


def test_clean_file_has_no_warnings() -> None:
    assert parse_ubs_activity_text(_fixture()).warnings == ()
