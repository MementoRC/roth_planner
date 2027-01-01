"""UBS SDS transaction worksheet PDF: parse, route, match and apply its tax rate.

All fixtures are SYNTHETIC (invented numbers, structure only).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from unittest.mock import patch

import pytest

import engine.demo_mode as demo_mode
from engine.pdf_import import DocKind, PdfImportResult, _dispatch_pdf, classify_pdf_text
from engine.store import StoreUnavailableError
from engine.ubs_activity_csv import parse_ubs_activity_text
from engine.ubs_activity_store import (
    load_ubs_orders,
    order_from_dict,
    order_to_dict,
    save_ubs_orders,
    ubs_orders_fingerprint,
)
from engine.ubs_exercise_ytd import apply_ubs_exercise_income
from engine.ubs_option_worksheet_pdf import (
    UbsWorksheetParseError,
    is_ubs_worksheet,
    parse_ubs_worksheet_text,
)
from engine.ubs_worksheet_apply import (
    WORKSHEET_SOURCE,
    apply_worksheet,
    matching_orders,
)
from models.ytd_income import YTDSnapshot
from tests.test_ubs_activity_csv_na import (
    _BASIC_LOT_ROW,
    _BASIC_ORDER_ROW,
    _PENDING_UNDEDUCTED,
    _fixture,
)
from views import ubs_import as ubs_import_mod

_FEDERAL = "$1,320.00"  # 30% of 4,400
_FICA = "$272.80"
_MEDICARE = "$63.80"
_TOTAL = "$1,656.60"  # 37.65% of 4,400
_RATE = 1656.60 / 4400.00


def _page1(
    *,
    shares: str = "40.00",
    price: str = "$90.00",
    taxable: str = "$4,400.00",
    total: str | None = _TOTAL,
    date_col: str = "12/30/2026",
) -> str:
    lines = [
        "Transaction Worksheet - SDS Method",
        "Current Market Price $200.00",
        f"Expressed in USD {date_col} Total (USD)",
        "Grant Type NQO NQO",
        f"Shares Exercised {shares} {shares}",
        f"Option Price {price} {price}",
        "Gross FMV $8,000.00 $8,000.00",
        "Option Cost $3,600.00 $3,600.00",
        f"Taxable Compensation {taxable} {taxable}",
        "Tax Code XX",
        "Allocation Percent 100.00% 100.00%",
        f"Allocated Taxable Compensation {taxable} {taxable}",
        f"Federal Tax {_FEDERAL} {_FEDERAL}",
        f"FICA {_FICA} {_FICA}",
        f"Medicare {_MEDICARE} {_MEDICARE}",
    ]
    if total is not None:
        lines.append(f"Jurisdiction Total Tax {total} {total}")
    lines += [
        "Commission $0.00",
        "Transaction Fee $0.00",
        "Processing & Handling $0.00",
        "Trading Exercise Fee $8.00",
        "Total Fee and Commission $8.00",
        f"Total Tax {total or _TOTAL}",
        "Total Amount Due $0.00",
        "These figures are approximate and for illustration only.",
        "UBS Financial Services Inc. Member FINRA/SIPC",
    ]
    return "\n".join(lines)


_PAGE2 = "Check Status\nPrint"


def _sheet(**kw):
    return parse_ubs_worksheet_text([_page1(**kw), _PAGE2])


# --------------------------------------------------------------- parsing


def test_detects_the_worksheet_title_only() -> None:
    assert is_ubs_worksheet(_page1())
    assert not is_ubs_worksheet("Monthly statement\nUBS Financial Services Inc.")


def test_parse_values_and_rate() -> None:
    sheet = _sheet()
    assert sheet.shares_exercised == 40.0
    assert sheet.option_price == 90.0
    assert sheet.taxable_compensation == 4400.0
    assert (sheet.federal_tax, sheet.fica, sheet.medicare) == (1320.0, 272.8, 63.8)
    assert sheet.total_tax == pytest.approx(1656.60)
    assert sheet.worksheet_date == "2026-12-30"
    assert sheet.rate == pytest.approx(_RATE)


def test_unreadable_date_column_gives_no_date() -> None:
    assert _sheet(date_col="Dec 30").worksheet_date is None


def test_missing_jurisdiction_total_falls_back_to_summing_components() -> None:
    sheet = _sheet(total=None)
    assert sheet.total_tax == pytest.approx(1320.0 + 272.8 + 63.8)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"total": "$100.00"},  # 2.3% -> below 10%
        {"total": "$3,000.00"},  # 68% -> above 60%
        {"taxable": "$0.00"},
        {"taxable": "$-5.00"},
        {"shares": "0.00"},
    ],
)
def test_implausible_worksheet_raises(kwargs: dict) -> None:
    with pytest.raises(UbsWorksheetParseError):
        _sheet(**kwargs)


def test_missing_required_row_raises() -> None:
    text = _page1().replace("Taxable Compensation $4,400.00 $4,400.00\n", "")
    with pytest.raises(UbsWorksheetParseError):
        parse_ubs_worksheet_text([text])


def test_non_worksheet_text_raises() -> None:
    with pytest.raises(UbsWorksheetParseError):
        parse_ubs_worksheet_text(["something else"])


# --------------------------------------------------------------- routing


def test_worksheet_is_not_treated_as_a_brokerage_statement() -> None:
    # The footer carries the full UBS legal name, which detect_broker matches.
    assert classify_pdf_text([_page1(), _PAGE2]) is DocKind.UBS_WORKSHEET
    result = PdfImportResult()
    _dispatch_pdf(DocKind.UBS_WORKSHEET, "w.pdf", [_page1(), _PAGE2], None, result)
    assert len(result.ubs_worksheets) == 1
    assert result.brokerage_records == []
    assert result.ubs_worksheets[0].rate == pytest.approx(_RATE)


# --------------------------------------------------------------- matching


def _provisional(reference: str = "FA209912315000", grant_price: str | None = None):
    row = _BASIC_ORDER_ROW.replace("FA209912315000", reference)
    order = parse_ubs_activity_text(_fixture(row, _PENDING_UNDEDUCTED))
    if grant_price is None:
        return order
    lots = tuple(replace(lot, grant_price=float(grant_price)) for lot in order.lots)
    return replace(order, lots=lots)


def _settled(reference: str = "FA209912319999"):
    lot = _BASIC_LOT_ROW
    row = _BASIC_ORDER_ROW.replace("FA209912315000", reference)
    return parse_ubs_activity_text(_fixture(row, lot))


def _rounded(order, rate: float) -> float:
    return round(order.bargain_element * rate, 2)


def test_single_match_uses_the_orders_bargain_times_worksheet_rate() -> None:
    order = _provisional()
    assert order.taxes_provisional
    save_ubs_orders([order])
    outcome = apply_worksheet(_sheet())
    assert outcome.status == "applied"
    [stored] = load_ubs_orders()
    assert stored.taxes_provisional is True
    assert stored.lots[0].total_taxes == _rounded(order, _RATE)
    assert stored.provisional_rate == pytest.approx(_RATE)
    assert stored.provisional_rate_source == WORKSHEET_SOURCE
    assert stored.lots[0].gross_proceeds == order.lots[0].gross_proceeds  # fill untouched


def test_no_match_writes_nothing_and_says_so() -> None:
    save_ubs_orders([_provisional(grant_price="91.00")])
    before = ubs_orders_fingerprint()
    outcome = apply_worksheet(_sheet())
    assert outcome.status == "no_match"
    assert outcome.message
    assert ubs_orders_fingerprint() == before


def test_quantity_mismatch_is_no_match() -> None:
    save_ubs_orders([_provisional()])
    before = ubs_orders_fingerprint()
    assert apply_worksheet(_sheet(shares="41.00")).status == "no_match"
    assert ubs_orders_fingerprint() == before


def test_ambiguous_match_writes_nothing_until_one_is_chosen() -> None:
    a, b = _provisional("FA209912315000"), _provisional("FA209912315001")
    save_ubs_orders([a, b])
    before = ubs_orders_fingerprint()
    outcome = apply_worksheet(_sheet())
    assert outcome.status == "ambiguous"
    assert {o.reference_number for o in outcome.candidates} == {
        a.reference_number,
        b.reference_number,
    }
    assert ubs_orders_fingerprint() == before
    chosen = apply_worksheet(_sheet(), reference_number=b.reference_number)
    assert chosen.status == "applied"
    by_ref = {o.reference_number: o for o in load_ubs_orders()}
    assert by_ref[b.reference_number].provisional_rate_source == WORKSHEET_SOURCE
    assert by_ref[a.reference_number] == a


def test_chosen_reference_outside_the_candidates_is_refused() -> None:
    save_ubs_orders([_provisional()])
    before = ubs_orders_fingerprint()
    assert apply_worksheet(_sheet(), reference_number="FA-NOPE").status == "no_match"
    assert ubs_orders_fingerprint() == before


def test_settled_order_is_never_modified() -> None:
    settled = _settled()
    assert not settled.taxes_provisional
    assert matching_orders([settled], _sheet()) == []
    save_ubs_orders([settled])
    before = ubs_orders_fingerprint()
    assert apply_worksheet(_sheet()).status == "no_match"
    assert ubs_orders_fingerprint() == before


# ------------------------------------------------------ re-upload and YTD


def _reupload(raw_order_text: str):
    captured: list = []
    ubs_import_mod.import_option_exercise_files(
        [("p.csv", raw_order_text.encode())],
        lambda orders: captured.extend(orders) or [],
        date(2026, 12, 31),
    )
    return captured[0]


def test_worksheet_rate_survives_a_csv_reupload_of_the_still_provisional_order() -> None:
    save_ubs_orders([_provisional()])
    apply_worksheet(_sheet())
    raw = _fixture(_BASIC_ORDER_ROW, _PENDING_UNDEDUCTED)
    again = _reupload(raw)
    assert again.taxes_provisional
    assert again.provisional_rate == pytest.approx(_RATE)
    assert again.provisional_rate_source == WORKSHEET_SOURCE
    assert again.lots[0].total_taxes == _rounded(again, _RATE)
    assert "UBS worksheet" in again.warnings[0]


def test_worksheet_rate_beats_the_same_year_settled_rate() -> None:
    save_ubs_orders([_settled(), _provisional()])
    apply_worksheet(_sheet())
    again = _reupload(_fixture(_BASIC_ORDER_ROW, _PENDING_UNDEDUCTED))
    assert again.lots[0].total_taxes == _rounded(again, _RATE)


def test_reupload_without_a_worksheet_keeps_the_existing_precedence() -> None:
    save_ubs_orders([_provisional()])  # provisional, no worksheet applied
    again = _reupload(_fixture(_BASIC_ORDER_ROW, _PENDING_UNDEDUCTED))
    assert again.provisional_rate is None
    assert "default 22% + 6.2% + 1.45%" in again.warnings[0]


def test_a_settled_csv_replaces_the_worksheet_estimate() -> None:
    save_ubs_orders([_provisional()])
    apply_worksheet(_sheet())
    settled = _reupload(_fixture(_BASIC_ORDER_ROW, _BASIC_LOT_ROW))
    assert not settled.taxes_provisional
    assert settled.provisional_rate is None


def test_ytd_warning_names_the_worksheet_source() -> None:
    save_ubs_orders([_provisional()])
    apply_worksheet(_sheet())
    ytd = YTDSnapshot(tax_year=2026)
    warnings = apply_ubs_exercise_income(ytd, load_ubs_orders(), owner="you")
    assert any("UBS worksheet" in w for w in warnings)


# ------------------------------------------------------------- round trip


def test_new_fields_round_trip_and_old_orders_still_load() -> None:
    order = replace(_provisional(), provisional_rate=0.31, provisional_rate_source="UBS worksheet")
    assert order_from_dict(order_to_dict(order)) == order
    plain = order_to_dict(_provisional())
    assert "provisional_rate" not in plain  # old payloads stay byte-identical
    loaded = order_from_dict(plain)
    assert loaded.provisional_rate is None
    assert loaded.provisional_rate_source is None


# --------------------------------------------------- demo mode and errors


def test_demo_mode_writes_nothing() -> None:
    save_ubs_orders([_provisional()])
    before = ubs_orders_fingerprint()
    demo_mode.begin_run(demo=True)
    with patch("engine.ubs_worksheet_apply.save_ubs_orders") as saver:
        outcome = apply_worksheet(_sheet())
    assert outcome.status == "demo"
    saver.assert_not_called()
    demo_mode.clear_run_binding()
    assert ubs_orders_fingerprint() == before


def test_store_error_is_reported_and_nothing_is_applied() -> None:
    save_ubs_orders([_provisional()])
    before = ubs_orders_fingerprint()
    err = StoreUnavailableError("db", "locked")
    with patch("engine.ubs_worksheet_apply.save_ubs_orders", side_effect=err):
        outcome = apply_worksheet(_sheet())
    assert outcome.status == "error"
    assert "locked" in outcome.message
    assert ubs_orders_fingerprint() == before


def test_unreadable_stored_orders_are_reported() -> None:
    err = StoreUnavailableError("db", "locked")
    with patch("engine.ubs_worksheet_apply.load_ubs_orders", side_effect=err):
        outcome = apply_worksheet(_sheet())
    assert outcome.status == "error"
