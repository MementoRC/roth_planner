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
FICA, Medicare, Jurisdiction Total Tax); then the fee rows, the overall
"Total Tax" row and a disclaimer. There is no reference number and no grant
number, so a worksheet can only be matched to an order by its strike, share
count and date.

The date in the "Expressed in USD" header is the only date on the sheet. It sits
beside a single "Total (USD)" column and the sheet has no separate grant-date
row, so it is read as the worksheet's own (quote) date, not a grant date. That
reading could not be checked against a real PDF from this repository.

pdfplumber strips the spaces inside labels in some broker PDFs (e.g.
"TransactionWorksheet-SDSMethod", "SharesExercised40.00"), so every label is
matched by EXACT equality with its whitespace removed and case ignored (no prefix
matching), and a figure may follow its label directly. The total tax is the overall
"Total Tax, Fee and Commission" minus "Total Fee and Commission", reconciled with
the sum of the ALLOCATED column of the "Jurisdiction Total Tax" rows (the Total
column repeats the overall figure on every jurisdiction row, so it is never summed).

Known limitation: label variants with a colon or a footnote marker (e.g.
"Total Tax:" or "Total Tax 1") are not recognised and fail the parse.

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
ALLOCATION_TOLERANCE = 1.00  # dollars between the allocated sum and the overall total


def _loose(label: str) -> str:
    """A regex for *label* that ignores any whitespace between its characters."""
    return r"\s*".join(re.escape(ch) for ch in label if not ch.isspace())


_TITLE_RE = re.compile(
    _loose("TransactionWorksheet") + r"\s*[-\u2013\u2014]?\s*" + _loose("SDSMethod"),
    re.IGNORECASE,
)
_DATE_HEADER_RE = re.compile(
    r"^[ \t]*" + _loose("ExpressedinUSD") + r"(.*)$", re.IGNORECASE | re.MULTILINE
)
# Any candidate figure; _is_money() then keeps only money-formatted ones.
_CANDIDATE_RE = re.compile(r"[-(]*\$?[-(]*\d[\d,]*(?:\.\d{2}(?!\d))?\)?%?")
_INTEGER_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")
_PLACEHOLDER_TAIL_RE = re.compile(r"(?:\s+(?:N/A|-{1,2}))+\s*$", re.IGNORECASE)
_DATE_RE = re.compile(r"(?<!\d)(\d{1,2})/(\d{1,2})/(\d{4})(?!\d)")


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
    # SHA-256 of the uploaded file, so the same file is queued (and scanned) once.
    file_digest: str | None = None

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


def _is_money(token: str) -> bool:
    """A dollar figure: carries a ``$`` or exactly two decimals."""
    return "$" in token or bool(re.search(r"\.\d{2}\)?$", token))


def _squash(label: str) -> str:
    """A label with all whitespace removed, lowercased."""
    return re.sub(r"\s+", "", label).lower()


def _split_row(line: str) -> tuple[str, str]:
    """A line as (label text up to its first figure, the rest)."""
    cut = next((i for i, ch in enumerate(line) if ch in "$0123456789("), len(line))
    return line[:cut], line[cut:]


def _money_tokens(rest: str, *, integers: bool) -> list[str]:
    """The figures of *rest*: money-formatted ones, never one followed by ``%``."""
    tokens: list[str] = []
    for match in _CANDIDATE_RE.finditer(rest):
        if rest[match.end() :].lstrip().startswith("%") or match.group().endswith("%"):
            continue
        tokens.append(match.group())
    money = [t for t in tokens if _is_money(t)]
    if not money and integers:
        return [t for t in tokens if _INTEGER_RE.fullmatch(t)]
    return money


def _row_values(text: str, label: str, *, integers: bool = False) -> list[list[float]]:
    """The figures of every line whose label EQUALS *label* (whitespace and case aside)."""
    wanted = _squash(label)
    rows: list[list[float]] = []
    for line in text.splitlines():
        head, rest = _split_row(line)
        # Placeholder cells (N/A, -, --) carry no figure but still mark the row recognized.
        head = _PLACEHOLDER_TAIL_RE.sub("", head)
        if _squash(head) == wanted:
            rows.append([_to_number(t) for t in _money_tokens(rest, integers=integers)])
    return rows


def _row_total(text: str, label: str, *, integers: bool = False) -> float | None:
    """The last figure (the Total column) of the first line labelled *label*."""
    for values in _row_values(text, label, integers=integers):
        if values:
            return values[-1]
    return None


def _overall_tax(text: str) -> float | None:
    """The overall tax: "Total Tax, Fee and Commission" minus "Total Fee and Commission"
    (both overall rows), cross-checked against the sum of the ALLOCATED column of every
    "Jurisdiction Total Tax" row. Without the overall rows it falls back to the allocated
    sum only for a single jurisdiction. None when there is no jurisdiction row."""
    recognized = _row_values(text, "Jurisdiction Total Tax")
    if not recognized:
        return None
    if any(not v for v in recognized):
        # A recognized jurisdiction row whose figures did not parse: the allocated
        # sum would be short, so no rate can be trusted from it.
        raise UbsWorksheetParseError("a Jurisdiction Total Tax row has no readable figure")
    rows = recognized
    allocated = sum(v[0] for v in rows)
    with_fees = _row_total(text, "Total Tax, Fee and Commission")
    fees = _row_total(text, "Total Fee and Commission")
    if with_fees is None or fees is None:
        if len(rows) != 1:
            raise UbsWorksheetParseError(
                "worksheet has several jurisdictions but no overall Total Tax, Fee and "
                "Commission / Total Fee and Commission rows"
            )
        return allocated
    overall = round(with_fees - fees, 2)
    if abs(allocated - overall) > ALLOCATION_TOLERANCE:
        raise UbsWorksheetParseError(
            f"worksheet Allocated jurisdiction taxes ({allocated:,.2f}) differ from the "
            f"overall total tax ({overall:,.2f})"
        )
    return overall


def _worksheet_date(text: str) -> str | None:
    match = _DATE_HEADER_RE.search(text)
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
        shares = _row_total(text, "Shares Exercised", integers=True)
        price = _row_total(text, "Option Price")
        taxable = _row_total(text, "Taxable Compensation")
        federal = _row_total(text, "Federal Tax")
        fica = _row_total(text, "FICA")
        medicare = _row_total(text, "Medicare")
        total = _overall_tax(text)
    except ValueError as exc:
        raise UbsWorksheetParseError(f"unreadable number in the worksheet: {exc}") from exc
    if shares is None or price is None or taxable is None:
        raise UbsWorksheetParseError(
            "worksheet is missing Shares Exercised, Option Price or Taxable Compensation"
        )
    if total is None:
        raise UbsWorksheetParseError("worksheet has no Jurisdiction Total Tax row")
    sheet = UbsWorksheet(
        shares_exercised=shares,
        option_price=price,
        taxable_compensation=taxable,
        federal_tax=federal or 0.0,
        fica=fica or 0.0,
        medicare=medicare or 0.0,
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
    if not MIN_RATE <= round(sheet.rate, 4) <= MAX_RATE:
        raise UbsWorksheetParseError(
            f"worksheet tax rate {sheet.rate:.1%} is outside {MIN_RATE:.0%}-{MAX_RATE:.0%}"
        )
