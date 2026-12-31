"""'N/A' cells in a UBS ACTIVITY export must not reject the whole file.

All fixtures are SYNTHETIC.
"""

from __future__ import annotations

import pytest

from engine.ubs_activity_csv import UbsActivityParseError, parse_ubs_activity_text
from engine.ubs_activity_store import merge_ubs_orders, order_from_dict, order_to_dict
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


def test_na_fee_drops_row_with_warning_and_keeps_others() -> None:
    bad = _LOT_ROW_A.replace('"4.00"', '"N/A"')
    order = parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW, bad, _LOT_ROW_B))
    assert [lot.grant_number for lot in order.lots] == ["S1000000002"]
    assert len(order.warnings) == 1
    assert "row 1" in order.warnings[0]
    assert "Total Fees (USD)" in order.warnings[0]


def test_na_in_required_price_drops_row_with_warning() -> None:
    bad = _LOT_ROW_B.replace('"75.50"', '"N/A"')
    order = parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW, _LOT_ROW_A, bad))
    assert [lot.grant_number for lot in order.lots] == ["S1000000001"]
    assert "row 2" in order.warnings[0]
    assert "Grant Price (USD)" in order.warnings[0]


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


@pytest.mark.parametrize("column", ['"7,200.15"', '"2,524.71"'])
def test_gross_or_net_na_too_falls_back_to_zero_taxes_with_flag(column: str) -> None:
    lot = _PENDING_LOT.replace(column, '"N/A"')
    order = parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW, lot))
    assert order.taxes_provisional is True
    assert order.lots[0].total_taxes == 0.0
    assert "provisional estimate" in order.warnings[0]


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
    with pytest.raises(UbsActivityParseError, match="skipped"):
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
