"""UBS "Transaction Worksheet - SDS Method" PDF parser (a tax RATE source only).

The worksheet is a PRE-execution quote: it prices the same-day sale at the
"Current Market Price", so its dollar figures are not the fill. Only the RATE
(total tax / taxable compensation) is used, to improve the provisional tax of a
pending UBS order; the activity CSV keeps providing the real bargain element.

Layout (2 pages, extractable text; page 2 only holds "Check Status" / "Print"
buttons): a table headed "Expressed in USD | <date> | Total (USD)" with Grant
Type, Shares Exercised, Option Price, Gross FMV, Option Cost and Taxable
Compensation rows; then a "Tax Code" block whose rows carry an Allocated and a
Total column (Allocation Percent, Allocated Taxable Compensation, Federal Tax,
FICA, Medicare, Jurisdiction Total Tax); then the fee rows and a disclaimer.
There is no reference number and no grant number, so a worksheet can only be
matched to an order by its strike and share count.

Pure: works on already-extracted page strings, no pdfplumber, no Streamlit.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime


class UbsWorksheetParseError(ValueError):
    """A UBS worksheet was recognized but cannot be read or fails validation."""


MIN_RATE = 0.10
MAX_RATE = 0.60

_TITLE_RE = re.compile(r"Transaction Worksheet\s*-\s*SDS Method", re.IGNORECASE)
_NUMBER_RE = re.compile(r"-?\$?\(?[\d,]*\d(?:\.\d+)?\)?")
_DATE_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b")


@dataclass(frozen=True)
class UbsWorksheet:
    """The fields of one worksheet that feed the provisional-tax rate."""

    shares_exercised: float
    option_price: float
    taxable_compensation: float
    federal_tax: float
    fica: float
    medicare: float
    total_tax: float
    worksheet_date: str | None  # ISO date of the date column, None when not readable

    @property
    def rate(self) -> float:
        """Total tax as a share of the taxable compensation."""
        return self.total_tax / self.taxable_compensation


def is_ubs_worksheet(text: str) -> bool:
    """True when *text* is a UBS SDS-method transaction worksheet."""
    return bool(_TITLE_RE.search(text))


def _to_number(token: str) -> float:
    negative = token.startswith("(") and token.endswith(")")
    cleaned = token.strip("()").replace("$", "").replace(",", "")
    value = float(cleaned)
    return -value if negative else value


def _row_total(text: str, label: str) -> float | None:
    """The last number on the first line starting with *label* (the Total column)."""
    match = re.search(rf"^[ \t]*{label}\b(.*)$", text, re.IGNORECASE | re.MULTILINE)
    if match is None:
        return None
    tokens = _NUMBER_RE.findall(match.group(1))
    return _to_number(tokens[-1]) if tokens else None


def _worksheet_date(text: str) -> str | None:
    match = re.search(r"^[ \t]*Expressed in USD\b(.*)$", text, re.IGNORECASE | re.MULTILINE)
    found = _DATE_RE.search(match.group(1)) if match else None
    if found is None:
        return None
    month, day, year = (int(g) for g in found.groups())
    try:
        return datetime(year, month, day).date().isoformat()
    except ValueError:
        return None


def parse_ubs_worksheet_text(pages: Sequence[str]) -> UbsWorksheet:
    """Parse the worksheet's per-page text. Raises :class:`UbsWorksheetParseError`
    when a required figure is missing or the result is implausible."""
    text = "\n".join(pages)
    if not is_ubs_worksheet(text):
        raise UbsWorksheetParseError("not a UBS transaction worksheet")
    try:
        shares = _row_total(text, "Shares Exercised")
        price = _row_total(text, "Option Price")
        taxable = _row_total(text, "Taxable Compensation")
        federal = _row_total(text, "Federal Tax")
        fica = _row_total(text, "FICA")
        medicare = _row_total(text, "Medicare")
        total = _row_total(text, "Jurisdiction Total Tax")
    except ValueError as exc:
        raise UbsWorksheetParseError(f"unreadable number in the worksheet: {exc}") from exc
    if shares is None or price is None or taxable is None:
        raise UbsWorksheetParseError(
            "worksheet is missing Shares Exercised, Option Price or Taxable Compensation"
        )
    parts = (federal or 0.0, fica or 0.0, medicare or 0.0)
    if total is None:
        if federal is None and fica is None and medicare is None:
            raise UbsWorksheetParseError(
                "worksheet has no Jurisdiction Total Tax or tax components"
            )
        total = sum(parts)
    sheet = UbsWorksheet(
        shares_exercised=shares,
        option_price=price,
        taxable_compensation=taxable,
        federal_tax=parts[0],
        fica=parts[1],
        medicare=parts[2],
        total_tax=total,
        worksheet_date=_worksheet_date(text),
    )
    _validate(sheet)
    return sheet


def _validate(sheet: UbsWorksheet) -> None:
    figures = (
        sheet.shares_exercised,
        sheet.option_price,
        sheet.taxable_compensation,
        sheet.federal_tax,
        sheet.fica,
        sheet.medicare,
        sheet.total_tax,
    )
    if not all(math.isfinite(v) for v in figures):
        raise UbsWorksheetParseError("worksheet holds a non-finite figure")
    if sheet.shares_exercised <= 0 or sheet.option_price < 0:
        raise UbsWorksheetParseError("worksheet shares or option price are not usable")
    if sheet.taxable_compensation <= 0:
        raise UbsWorksheetParseError("worksheet taxable compensation is not positive")
    if not MIN_RATE <= sheet.rate <= MAX_RATE:
        raise UbsWorksheetParseError(
            f"worksheet tax rate {sheet.rate:.1%} is outside {MIN_RATE:.0%}-{MAX_RATE:.0%}"
        )
