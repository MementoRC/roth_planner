"""UBS SDS transaction worksheet PDF: parse, route, match and apply its tax rate.

All fixtures are SYNTHETIC (invented numbers, structure only).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import replace
from datetime import date
from unittest.mock import MagicMock, patch

import pytest

import engine.demo_mode as demo_mode
import engine.ubs_worksheet_apply as worksheet_apply_mod
from engine.pdf_import import DocKind, PdfImportResult, _dispatch_pdf, classify_pdf_text
from engine.store import StoreUnavailableError
from engine.ubs_activity_csv import parse_ubs_activity_text, reprice_estimated_lots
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
    undated_candidates,
)
from models.ytd_income import YTDSnapshot
from tests.test_ubs_activity_csv_na import (
    _BASIC_LOT_ROW,
    _BASIC_ORDER_ROW,
    _PENDING_LOT,
    _PENDING_UNDEDUCTED,
    _fixture,
)
from views import ubs_import as ubs_import_mod
from views import ubs_worksheet_review as review_mod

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
    date_col: str = "3/15/2026",
    jurisdictions: Sequence[tuple[str, str]] | None = None,
    overall: bool = True,
    overall_total: float | None = None,
) -> str:
    """*overall_total* is the true overall tax (default: the Total column's sum)."""
    rows = jurisdictions if jurisdictions is not None else [(total, total)] if total else []
    if overall_total is None:
        overall_total = (
            sum(float(t.replace("$", "").replace(",", "")) for _, t in rows)
            if rows
            else float(_TOTAL.replace("$", "").replace(",", ""))
        )
    overall_tax = overall_total + 8.0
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
    lines += [f"Jurisdiction Total Tax {alloc} {tot}" for alloc, tot in rows]
    lines += [
        "Commission $0.00",
        "Transaction Fee $0.00",
        "Processing & Handling $0.00",
        "Trading Exercise Fee $8.00",
    ]
    if overall:
        lines += [
            "Total Fee and Commission $8.00",
            f"Total Tax, Fee and Commission ${overall_tax:,.2f}",
        ]
    lines += [
        "Total Amount Due $0.00",
        "These figures are approximate and for illustration only.",
        "UBS Financial Services Inc. Member FINRA/SIPC",
    ]
    return "\n".join(lines)


_PAGE2 = "Check Status\nPrint"


def _collapse(text: str) -> str:
    """Drop the spaces inside each line's label (up to its first figure), the way
    pdfplumber collapses some broker PDFs; the gaps between columns stay."""
    out = []
    for line in text.splitlines():
        cut = next((i for i, ch in enumerate(line) if ch in "$0123456789"), len(line))
        out.append(re.sub(r"[ \t]+", "", line[:cut]) + line[cut:])
    return "\n".join(out)


def _sheet(*, collapsed: bool = False, **kw):
    page = _page1(**kw)
    return parse_ubs_worksheet_text([_collapse(page) if collapsed else page, _PAGE2])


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
    assert sheet.worksheet_date == "2026-03-15"
    assert sheet.rate == pytest.approx(_RATE)


def test_unreadable_date_column_gives_no_date() -> None:
    assert _sheet(date_col="Dec 30").worksheet_date is None


def test_missing_jurisdiction_total_fails_the_parse_without_summing_components() -> None:
    with pytest.raises(UbsWorksheetParseError):
        _sheet(total=None)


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


def test_kept_worksheet_rate_is_not_reused_when_the_strike_changed() -> None:
    save_ubs_orders([_provisional()])
    apply_worksheet(_sheet())
    changed = _fixture(_BASIC_ORDER_ROW, _PENDING_UNDEDUCTED)
    # strike 90 -> 91 on 40 shares, net lowered by the same 40 so the figures reconcile
    changed = changed.replace('"90.00"', '"91.00"', 1).replace("3,592.15", "3,552.15")
    assert '"91.00"' in changed
    again = _reupload(changed)
    assert again.provisional_rate_source != WORKSHEET_SOURCE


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


# ======================================================= Codex r1 on PR #183


def _drop_rows(text: str, *prefixes: str) -> str:
    return "\n".join(ln for ln in text.splitlines() if not ln.startswith(prefixes))


_JURISDICTION = f"Jurisdiction Total Tax {_TOTAL} {_TOTAL}"


def test_unreadable_second_jurisdiction_row_without_overall_rows_fails() -> None:
    page = _page1(
        jurisdictions=[("$968.00", "$968.00"), ("$", "$")],  # second row: label, no figure
        overall=False,
        overall_total=968.0,
    )
    with pytest.raises(UbsWorksheetParseError):
        parse_ubs_worksheet_text([page, _PAGE2])


@pytest.mark.parametrize("placeholder", ["N/A", "-", "--"])
def test_placeholder_only_second_jurisdiction_row_without_overall_rows_fails(
    placeholder: str,
) -> None:
    page = _page1(
        jurisdictions=[("$968.00", "$968.00"), (placeholder, placeholder)],
        overall=False,
        overall_total=968.0,
    )
    with pytest.raises(UbsWorksheetParseError):
        parse_ubs_worksheet_text([page, _PAGE2])


def test_unreadable_jurisdiction_row_fails_even_with_overall_rows() -> None:
    page = _page1(jurisdictions=[("$968.00", "$968.00"), ("$", "$")], overall_total=1656.60)
    with pytest.raises(UbsWorksheetParseError):
        parse_ubs_worksheet_text([page, _PAGE2])


def test_an_exact_ten_percent_rate_passes() -> None:
    sheet = parse_ubs_worksheet_text([_page1(taxable="$10,001.00", total="$1,000.10"), _PAGE2])
    assert sheet.total_tax == pytest.approx(1000.10)
    assert round(sheet.rate, 4) == 0.10


# ---- 2. whitespace-insensitive detection and parsing


def test_collapsed_title_is_detected_and_not_a_brokerage_statement() -> None:
    page = _collapse(_page1())
    assert "TransactionWorksheet-SDSMethod" in page
    assert is_ubs_worksheet(page)
    assert classify_pdf_text([page, _PAGE2]) is DocKind.UBS_WORKSHEET


def test_collapsed_labels_parse_to_the_same_sheet() -> None:
    page = _collapse(_page1())
    assert "SharesExercised40.00" in page
    assert _sheet(collapsed=True) == _sheet()


def test_collapsed_page_dispatches_as_a_worksheet() -> None:
    result = PdfImportResult()
    pages = [_collapse(_page1()), _PAGE2]
    _dispatch_pdf(classify_pdf_text(pages), "w.pdf", pages, None, result)
    assert len(result.ubs_worksheets) == 1
    assert result.brokerage_records == []


def test_collapsed_date_column_is_read() -> None:
    assert _sheet(collapsed=True).worksheet_date == "2026-03-15"


# ---- 3. the overall total, money tokens only, jurisdiction sums, cross-check


@pytest.mark.parametrize("collapsed", [False, True])
def test_every_jurisdiction_row_is_summed(collapsed: bool) -> None:
    page = _page1(jurisdictions=[("$1,000.00", "$1,000.00"), ("$656.60", "$656.60")])
    page = _collapse(page) if collapsed else page
    assert parse_ubs_worksheet_text([page]).total_tax == pytest.approx(1656.60)


def test_a_state_jurisdiction_row_is_included_in_the_total() -> None:
    page = _page1(jurisdictions=[(_TOTAL, _TOTAL), ("$100.00", "$100.00")])
    assert parse_ubs_worksheet_text([page]).total_tax == pytest.approx(1756.60)


# ---- Codex r3: overall total tax, allocated-column reconciliation

_SPLIT = [("$660.00", "$1,100.00"), ("$440.00", "$1,100.00")]  # 60/40 of $1,100 total


def _split_page(**kw) -> str:
    return _page1(taxable="$5,000.00", jurisdictions=_SPLIT, overall_total=1100.0, **kw)


@pytest.mark.parametrize("collapsed", [False, True])
def test_a_60_40_split_uses_the_overall_total_not_the_total_column_sum(collapsed: bool) -> None:
    page = _split_page()
    sheet = parse_ubs_worksheet_text([_collapse(page) if collapsed else page])
    assert sheet.total_tax == pytest.approx(1100.0)
    assert sheet.rate == pytest.approx(0.22)


def test_allocated_sum_differing_from_the_overall_total_by_over_a_dollar_fails() -> None:
    page = _split_page().replace("$660.00 $1,100.00", "$662.00 $1,100.00")  # sum 1,102.00
    with pytest.raises(UbsWorksheetParseError, match="Allocated"):
        parse_ubs_worksheet_text([page])


def test_allocated_sum_within_a_dollar_of_the_overall_total_is_accepted() -> None:
    page = _split_page().replace("$660.00 $1,100.00", "$660.50 $1,100.00")
    assert parse_ubs_worksheet_text([page]).total_tax == pytest.approx(1100.0)


def test_single_jurisdiction_without_the_overall_rows_falls_back_to_its_allocated_value() -> None:
    page = _page1(jurisdictions=[(_TOTAL, _TOTAL)], overall=False)
    assert "Total Fee and Commission" not in page
    assert parse_ubs_worksheet_text([page]).total_tax == pytest.approx(1656.60)


def test_multiple_jurisdictions_without_the_overall_rows_fail() -> None:
    with pytest.raises(UbsWorksheetParseError):
        parse_ubs_worksheet_text([_split_page(overall=False)])


def test_only_one_of_the_two_overall_rows_is_not_enough_for_several_jurisdictions() -> None:
    page = _split_page().replace("Total Fee and Commission $8.00\n", "")
    with pytest.raises(UbsWorksheetParseError):
        parse_ubs_worksheet_text([page])


def test_spaced_longer_labels_do_not_claim_a_component_row() -> None:
    page = _page1().replace(
        f"Federal Tax {_FEDERAL} {_FEDERAL}",
        f"Federal Tax Withheld $999.00 $999.00\nFederal Tax {_FEDERAL} {_FEDERAL}",
    )
    page = page.replace(
        f"FICA {_FICA} {_FICA}", f"FICA Allocated $1.00 $1.00\nFICA {_FICA} {_FICA}"
    )
    page = page.replace(
        f"Medicare {_MEDICARE} {_MEDICARE}",
        f"Medicare Surtax $2.00 $2.00\nMedicare {_MEDICARE} {_MEDICARE}",
    )
    sheet = parse_ubs_worksheet_text([page])
    assert (sheet.federal_tax, sheet.fica, sheet.medicare) == (1320.0, 272.8, 63.8)


def test_a_spaced_percent_sign_is_never_a_value() -> None:
    page = _page1().replace(_JURISDICTION, f"{_JURISDICTION} 30.00 %")
    page = page.replace(f"Federal Tax {_FEDERAL} {_FEDERAL}", f"Federal Tax {_FEDERAL} 30.00 %")
    sheet = parse_ubs_worksheet_text([page])
    assert sheet.total_tax == pytest.approx(1656.60)
    assert sheet.federal_tax == 1320.0


def test_footnote_digits_and_percentages_are_not_values() -> None:
    page = _page1().replace(_JURISDICTION, f"{_JURISDICTION} 2")
    page = re.sub(
        r"(?m)^Total Tax, Fee and Commission .*$",
        "Total Tax, Fee and Commission $1,664.60 37.65%",
        page,
    )
    page = page.replace(
        f"Federal Tax {_FEDERAL} {_FEDERAL}", f"Federal Tax {_FEDERAL} {_FEDERAL} 1"
    )
    sheet = parse_ubs_worksheet_text([page])
    assert sheet.total_tax == pytest.approx(1656.60)
    assert sheet.federal_tax == 1320.0


# ---- 5. the worksheet date bounds the match


@pytest.mark.parametrize(
    ("date_col", "expected"),
    [
        ("3/15/2026", "applied"),  # same day as the execution
        ("3/5/2026", "applied"),  # executed 10 days after: the boundary
        ("3/4/2026", "no_match"),  # 11 days
        ("3/16/2026", "no_match"),  # executed BEFORE the worksheet was made
        ("3/15/2025", "no_match"),  # a year-old worksheet
    ],
)
def test_match_is_bounded_by_the_worksheet_date(date_col: str, expected: str) -> None:
    save_ubs_orders([_provisional()])  # executed 2026-03-15
    before = ubs_orders_fingerprint()
    outcome = apply_worksheet(_sheet(date_col=date_col))
    assert outcome.status == expected
    if expected == "no_match":
        assert ubs_orders_fingerprint() == before


def test_an_older_sole_match_is_not_silently_repriced() -> None:
    older = replace(_provisional(), execution_date=date(2025, 3, 15))
    assert matching_orders([older], _sheet()) == []


def test_an_undated_worksheet_produces_no_automatic_candidates() -> None:
    undated = _sheet(date_col="Dec 30")
    assert matching_orders([_provisional()], undated) == []
    save_ubs_orders([_provisional()])
    before = ubs_orders_fingerprint()
    assert apply_worksheet(undated, today=date(2026, 3, 20)).status == "no_match"
    assert ubs_orders_fingerprint() == before


def test_an_undated_worksheet_lists_recent_orders_to_pick_from() -> None:
    undated = _sheet(date_col="Dec 30")
    order = _provisional()  # executed 2026-03-15
    assert undated_candidates([order], undated, today=date(2026, 5, 1)) == [order]  # 47 days
    assert undated_candidates([order], undated, today=date(2026, 5, 20)) == []  # 66 days
    assert undated_candidates([order], undated, today=date(2026, 3, 1)) == []  # not yet executed


def test_an_undated_refusal_cites_the_60_day_rule_not_the_10_day_one() -> None:
    undated = _sheet(date_col="Dec 30")
    save_ubs_orders([_provisional()])
    outcome = apply_worksheet(undated, reference_number="FA209912315000", today=date(2026, 9, 1))
    assert outcome.status == "no_match"
    assert "60 days" in outcome.message
    assert "10 days" not in outcome.message


def test_a_dated_refusal_still_cites_the_10_day_rule() -> None:
    save_ubs_orders([])
    outcome = apply_worksheet(_sheet())
    assert "10 days" in outcome.message


def test_the_undated_no_match_notice_cites_the_60_day_rule() -> None:
    undated = review_mod.no_match_notice(undated=True)
    assert "60 days" in undated
    assert "10 days" not in undated
    assert "10 days" in review_mod.no_match_notice(undated=False)


def test_an_undated_worksheet_applies_only_to_the_chosen_recent_order() -> None:
    undated = _sheet(date_col="Dec 30")
    save_ubs_orders([_provisional()])
    old = apply_worksheet(undated, reference_number="FA209912315000", today=date(2026, 9, 1))
    assert old.status == "no_match"
    chosen = apply_worksheet(undated, reference_number="FA209912315000", today=date(2026, 4, 1))
    assert chosen.status == "applied"
    [stored] = load_ubs_orders()
    assert stored.provisional_rate_source == WORKSHEET_SOURCE


# ---- 6. apply touches only estimated lots; label and value never disagree

_SETTLED_LOT = (
    '"S1234567891","2/1/2020","90.00","10","10","0","0","2.00","150.00","1,800.00",'
    '"748.00","3/19/2026"'
)


def _mixed_csv() -> str:
    row = _BASIC_ORDER_ROW.replace('"40","MKT"', '"50","MKT"')
    return _fixture(row, _PENDING_UNDEDUCTED, _SETTLED_LOT)


def test_apply_leaves_lots_with_reported_taxes_alone() -> None:
    order = parse_ubs_activity_text(_mixed_csv())
    assert order.taxes_provisional
    save_ubs_orders([order])
    assert apply_worksheet(_sheet(shares="50.00")).status == "applied"
    [stored] = load_ubs_orders()
    estimated, reported = stored.lots
    assert estimated.total_taxes == round(estimated.bargain_element * _RATE, 2)
    assert reported.total_taxes == 150.0


def test_apply_leaves_tax_already_deducted_from_net_proceeds_alone() -> None:
    deducted = parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW, _PENDING_LOT))
    assert deducted.taxes_provisional
    assert deducted.lots[0].total_taxes == 1067.44
    save_ubs_orders([deducted])
    before = ubs_orders_fingerprint()
    assert apply_worksheet(_sheet()).status == "no_match"
    assert ubs_orders_fingerprint() == before


def test_reupload_with_tax_now_deducted_drops_the_worksheet_label() -> None:
    save_ubs_orders([_provisional()])
    apply_worksheet(_sheet())
    again = _reupload(_fixture(_BASIC_ORDER_ROW, _PENDING_LOT))
    assert again.lots[0].total_taxes == 1067.44
    assert again.provisional_rate is None
    assert again.provisional_rate_source is None


def test_reupload_of_the_mixed_order_reuses_the_rate_for_the_estimated_lot_only() -> None:
    order = parse_ubs_activity_text(_mixed_csv())
    save_ubs_orders([order])
    apply_worksheet(_sheet(shares="50.00"))
    again = _reupload(_mixed_csv())
    estimated, reported = again.lots
    assert again.provisional_rate == pytest.approx(_RATE)
    assert estimated.total_taxes == round(estimated.bargain_element * _RATE, 2)
    assert reported.total_taxes == 150.0


# ---- 7. a stale CSV parse cannot erase a committed worksheet rate


def test_a_csv_parsed_before_the_worksheet_was_applied_keeps_the_worksheet_rate() -> None:
    stale = parse_ubs_activity_text(_fixture(_BASIC_ORDER_ROW, _PENDING_UNDEDUCTED))
    assert stale.provisional_rate is None
    save_ubs_orders([stale])
    apply_worksheet(_sheet())  # the other session commits first
    ubs_import_mod.save_orders_only([stale])  # then this session saves its earlier parse
    [stored] = load_ubs_orders()
    assert stored.provisional_rate == pytest.approx(_RATE)
    assert stored.provisional_rate_source == WORKSHEET_SOURCE
    assert stored.lots[0].total_taxes == _rounded(stored, _RATE)


def test_a_csv_carrying_another_rate_never_overwrites_the_worksheet_rate() -> None:
    save_ubs_orders([_provisional()])
    apply_worksheet(_sheet())
    other = reprice_estimated_lots(_provisional(), 0.2965, "same-year settled order")
    assert other.provisional_rate == pytest.approx(0.2965)
    ubs_import_mod.save_orders_only([other])
    [stored] = load_ubs_orders()
    assert stored.provisional_rate == pytest.approx(_RATE)
    assert stored.provisional_rate_source == WORKSHEET_SOURCE
    assert stored.lots[0].total_taxes == _rounded(stored, _RATE)


def test_save_orders_only_with_a_changed_strike_does_not_reuse_the_worksheet_rate() -> None:
    save_ubs_orders([_provisional()])
    apply_worksheet(_sheet())
    changed = _provisional(grant_price="999.00")
    ubs_import_mod.save_orders_only([changed])
    [stored] = load_ubs_orders()
    assert stored.lots[0].grant_price == 999.0
    assert stored.provisional_rate is None
    assert stored.provisional_rate_source != WORKSHEET_SOURCE


def test_save_orders_only_is_one_transaction_against_a_concurrent_worksheet_apply() -> None:
    import threading

    from engine.ubs_activity_store import merge_ubs_orders

    stale = _provisional()
    save_ubs_orders([stale])
    before = ubs_orders_fingerprint()
    attempting = threading.Event()
    finished = threading.Event()
    real_get_store = worksheet_apply_mod.get_store

    class _Announcing:
        """The real store, but it announces the worker's transaction attempt."""

        def transaction(self):
            attempting.set()
            return real_get_store().transaction()

    def _apply_then_signal() -> None:
        try:
            apply_worksheet(_sheet())
        finally:
            finished.set()

    worker = threading.Thread(target=_apply_then_signal)
    blocked_inside_merge: list[bool] = []

    def merge_with_a_concurrent_apply(existing, new):
        worker.start()
        # Barrier: the worker is confirmed to be at its transaction attempt (the
        # transaction held by this merge keeps it from loading or saving).
        assert attempting.wait(timeout=10)
        # With the outer transaction the worker stays blocked and has written nothing;
        # without it the worker would finish and write here.
        blocked_inside_merge.append(not finished.is_set() and ubs_orders_fingerprint() == before)
        return merge_ubs_orders(existing, new)

    with (
        patch.object(worksheet_apply_mod, "get_store", _Announcing),
        patch.object(ubs_import_mod, "merge_ubs_orders", merge_with_a_concurrent_apply),
    ):
        ubs_import_mod.save_orders_only([stale])
        assert finished.wait(timeout=5)
        worker.join(timeout=5)
    assert blocked_inside_merge == [True]  # the outer transaction held the worker back
    [stored] = load_ubs_orders()
    assert stored.provisional_rate == pytest.approx(_RATE)
    assert stored.provisional_rate_source == WORKSHEET_SOURCE


def test_a_settled_csv_still_replaces_the_worksheet_estimate_in_the_merge() -> None:
    save_ubs_orders([_provisional()])
    apply_worksheet(_sheet())
    ubs_import_mod.save_orders_only([_settled("FA209912315000")])
    [stored] = load_ubs_orders()
    assert not stored.taxes_provisional
    assert stored.provisional_rate is None


# ---- 4. queue: dedupe by file digest, unique keys, dismiss drops the digest


def test_queue_drops_a_second_copy_of_the_same_file() -> None:
    from views.ubs_worksheet_review import queue_worksheets

    sheet = replace(_sheet(), file_digest="d1")
    state: dict = {}
    assert queue_worksheets(state, [sheet]) == 1
    assert queue_worksheets(state, [replace(sheet)]) == 0
    assert state["ubs_worksheets"] == [sheet]


def test_queue_drops_an_identical_worksheet_without_a_digest() -> None:
    from views.ubs_worksheet_review import queue_worksheets

    state: dict = {}
    queue_worksheets(state, [_sheet(), _sheet()])
    assert len(state["ubs_worksheets"]) == 1


def test_queue_entry_ids_are_unique_even_for_equal_sheets() -> None:
    from views.ubs_worksheet_review import entry_ids

    sheet = _sheet()
    ids = entry_ids([sheet, sheet, replace(sheet, option_price=91.0)])
    assert len(set(ids)) == 3


def test_dismiss_also_forgets_the_file_digest() -> None:
    from views.ubs_worksheet_review import dismiss_worksheet

    sheet = replace(_sheet(), file_digest="d1")
    state = {"ubs_worksheets": [sheet], "_pdf_scanned_digests": {"d1", "d2"}}
    dismiss_worksheet(state, sheet)
    assert state["ubs_worksheets"] == []
    assert state["_pdf_scanned_digests"] == {"d2"}


def test_dispatch_records_the_file_digest_on_the_worksheet() -> None:
    result = PdfImportResult()
    _dispatch_pdf(
        DocKind.UBS_WORKSHEET, "w.pdf", [_page1(), _PAGE2], None, result, file_digest="abc"
    )
    assert result.ubs_worksheets[0].file_digest == "abc"


# ---- 1. "Sync everything" queues worksheets and counts them


def test_sync_everything_queues_worksheets_and_counts_them() -> None:
    from engine.data_sources.scan_ingest import _record_scan_result
    from views import _shared as shared

    sheet = _sheet()
    scanned = _record_scan_result(PdfImportResult(ubs_worksheets=[sheet]), recorded_at=None)
    assert scanned.files_scanned == 1
    state: dict = {}
    fake_st = MagicMock()
    fake_st.session_state = state
    with (
        patch.object(shared, "st", fake_st),
        patch("engine.brokerage_statement_pdf.load_statement_folder_path", return_value="/x"),
        patch.object(shared, "run_folder_scan", return_value=scanned),
    ):
        first = shared._sync_scan_source()
        shared._sync_scan_source()  # the same folder scanned twice
    assert first.error is None
    assert state["ubs_worksheets"] == [sheet]


# ---- LOW items


def test_bundle_validation_rejects_a_rate_outside_zero_to_one() -> None:
    from engine.ubs_activity_store import validate_order

    good = replace(_provisional(), provisional_rate=0.3765, provisional_rate_source="UBS worksheet")
    validate_order(good)
    for bad in (1.5, -0.1, float("nan")):
        with pytest.raises(ValueError, match="UBS order"):
            validate_order(replace(good, provisional_rate=bad))


def test_applied_message_does_not_tell_the_user_to_rescan() -> None:
    save_ubs_orders([_provisional()])
    message = apply_worksheet(_sheet()).message
    assert "Re-scan" not in message
    assert "supplemental" in message


def test_no_match_notice_explains_the_single_strike_limit() -> None:
    from views.ubs_worksheet_review import NO_MATCH_NOTICE

    assert "more than one strike" in NO_MATCH_NOTICE
