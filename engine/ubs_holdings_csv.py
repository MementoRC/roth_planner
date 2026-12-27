"""UBS "HOLDINGS" CSV export parser -- the stock-option grants a household holds.

The export is a title row ("HOLDINGS"), "Filtered by - ..." rows, section
label rows ("Awards", "Restricted Stock Awards/Units", "Stock Options") and one
header row per block. Only the "Stock Options" block is read: the RSU block,
the acquisition-date/shares-available block (ESPP and awards) and "Other
Holdings" are ignored. A block's header names its columns, so columns are
found by NAME, never position. The two "Today's/Available Value @<price>"
headers embed a price P; each option row's two values are Outstanding x
(P - strike), which :mod:`engine.ubs_grants` uses to derive a missing strike.

Every cell is double-quoted, numbers carry thousands commas inside the quotes
and TOTAL / SUBTOTAL rows sit among the grant rows. A grant row is a row with
a non-empty ID and a parseable Issue Date -- everything else is skipped.

The export carries no strike price, no expiry and no as-of date. The as-of date
comes from the file name (``UBS_Holdings_MM_DD_YYYY.csv``) via
:func:`as_of_from_filename`.

Pure text processing (stdlib ``csv``): no Streamlit, no I/O.
"""

from __future__ import annotations

import csv
import io
import math
import re
from dataclasses import dataclass
from datetime import date, datetime

HOLDINGS_TITLE = "HOLDINGS"

ID_HEADER = "ID"
ISSUE_DATE_HEADER = "Issue Date"  # matched by prefix: "Issue Date (m/d/yyyy)"
TYPE_HEADER = "Type"
STATUS_HEADER = "Status"
GRANTED_HEADER = "Granted"
OUTSTANDING_HEADER = "Outstanding"
TODAYS_VALUE_HEADER = "Today's Value"  # matched by prefix: "Today's Value @P (USD)"
AVAILABLE_VALUE_HEADER = "Available Value"  # matched by prefix: "Available Value @P (USD)"
OPTIONS_LABEL = "stock options"  # lower-cased substring of the block's label row

_AMOUNT = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+"
_MONEY_RE = re.compile(rf"-?\$?(?:{_AMOUNT})")
_PRICE_RE = re.compile(
    re.escape(TODAYS_VALUE_HEADER) + rf"\s*@\s*(\$?(?:{_AMOUNT}))(?:\s*\([A-Za-z]{{3}}\))?"
)
_FILE_DATE_RE = re.compile(r"UBS_Holdings_(\d{1,2})_(\d{1,2})_(\d{4})", re.IGNORECASE)


@dataclass(frozen=True)
class UbsHoldingsGrant:
    """One row of the Stock Options block."""

    grant_id: str
    issue_date: date
    granted: int
    outstanding: int
    award_type: str = ""
    status: str = ""
    todays_value: float | None = None  # "Today's Value @P": Outstanding x (P - strike)
    available_value: float | None = None  # "Available Value @P": vested part only; display
    price: float | None = None  # P of this row's own "Today's Value @P (USD)" header

    def __post_init__(self) -> None:
        # The grant ID is canonical from here on (grouping, matching, emission and the
        # netting all see the same string): surrounding whitespace is stripped ONCE.
        object.__setattr__(self, "grant_id", self.grant_id.strip())


@dataclass(frozen=True)
class UbsHoldings:
    """Parsed holdings export: its option grants, as-of date and warnings."""

    grants: tuple[UbsHoldingsGrant, ...] = ()
    as_of: date | None = None
    warnings: tuple[str, ...] = ()
    statuses: tuple[str, ...] = ()  # distinct Status values seen, in file order
    award_types: tuple[str, ...] = ()  # distinct Type values seen, in file order


def as_of_from_filename(name: str) -> date | None:
    """The as-of date in a ``UBS_Holdings_MM_DD_YYYY.csv`` file name, or None."""
    match = _FILE_DATE_RE.search(name)
    if match is None:
        return None
    month, day, year = (int(g) for g in match.groups())
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _parse_date(raw: str) -> date | None:
    try:
        return datetime.strptime(raw.strip(), "%m/%d/%Y").date()
    except ValueError:
        return None


def _parse_shares(raw: str) -> int | None:
    try:
        return round(float(raw.strip().replace(",", "")))
    except (ValueError, OverflowError):  # OverflowError: "inf"
        return None


def _parse_money(raw: str) -> float | None:
    """A money cell as a float; None only for a whitespace-only cell. Raises
    ValueError when the token is malformed (checked BEFORE any normalising: an
    optional sign and ``$``, correct comma grouping, optional decimals) or too
    large -- a bad figure is never read as a blank."""
    token = raw.strip()
    if not token:
        return None
    if _MONEY_RE.fullmatch(token) is None:
        raise ValueError(f"not a valid amount: {raw!r}")
    try:
        value = float(token.replace(",", "").replace("$", ""))
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"not a valid amount: {raw!r}") from exc
    if not math.isfinite(value):
        raise ValueError(f"not a finite amount: {raw!r}")
    return value


def _header_price(header: list[str]) -> float | None:
    """The price P in the "Today's Value @P (USD)" header name, or None when that
    header is missing, carries no price token or a malformed one."""
    for name in header:
        if name.strip().startswith(TODAYS_VALUE_HEADER):
            match = _PRICE_RE.fullmatch(name.strip())
            if match is None:
                return None
            try:
                price = _parse_money(match.group(1))
            except ValueError:
                return None
            return price if price is not None and price > 0 else None
    return None


def _is_label(row: list[str]) -> bool:
    return bool(row) and bool(row[0].strip()) and not any(c.strip() for c in row[1:])


def _column_map(header: list[str]) -> dict[str, int]:
    """Header name -> column index; the date header is stored under its prefix."""
    cols: dict[str, int] = {}
    for idx, name in enumerate(header):
        clean = name.strip()
        key = clean
        for prefix in (ISSUE_DATE_HEADER, TODAYS_VALUE_HEADER, AVAILABLE_VALUE_HEADER):
            if clean.startswith(prefix):
                key = prefix
        cols.setdefault(key, idx)
    return cols


def _cell(row: list[str], cols: dict[str, int], name: str) -> str:
    idx = cols.get(name)
    return row[idx].strip() if idx is not None and idx < len(row) else ""


def _row_values(
    row: list[str], cols: dict[str, int], grant_id: str, warnings: list[str]
) -> tuple[float | None, float | None]:
    """Today's and Available Value of a row. A malformed Today's Value is warned
    about (no strike is derived from it); a malformed Available one is display-only."""
    raw = _cell(row, cols, TODAYS_VALUE_HEADER)
    try:
        todays = _parse_money(raw)
    except ValueError:
        todays = None
        warnings.append(
            f"Grant {grant_id}: Today's Value {raw!r} is not a valid amount, so no strike "
            "is derived from the holdings value."
        )
    try:
        available = _parse_money(_cell(row, cols, AVAILABLE_VALUE_HEADER))
    except ValueError:
        available = None
    return todays, available


def _grant_from_row(
    row: list[str], cols: dict[str, int], price: float | None, warnings: list[str]
) -> UbsHoldingsGrant | None:
    grant_id = _cell(row, cols, ID_HEADER)
    issue = _parse_date(_cell(row, cols, ISSUE_DATE_HEADER))
    if not grant_id or issue is None:
        return None
    granted = _parse_shares(_cell(row, cols, GRANTED_HEADER))
    outstanding = _parse_shares(_cell(row, cols, OUTSTANDING_HEADER))
    if granted is None or outstanding is None:
        return None
    todays, available = _row_values(row, cols, grant_id, warnings)
    return UbsHoldingsGrant(
        grant_id=grant_id,
        issue_date=issue,
        granted=granted,
        outstanding=outstanding,
        award_type=_cell(row, cols, TYPE_HEADER),
        status=_cell(row, cols, STATUS_HEADER),
        todays_value=todays,
        available_value=available,
        price=price,
    )


def parse_ubs_holdings_text(text: str, as_of: date | None = None) -> UbsHoldings:
    """Parse a UBS HOLDINGS export's text into its option grants.

    *as_of* is the export's as-of date (from the file name or the upload date);
    a missing one is reported in the warnings. Never raises on a bad file:
    problems come back as warnings.
    """
    try:
        rows = list(csv.reader(io.StringIO(text.lstrip("\ufeff"))))
    except csv.Error as exc:
        return UbsHoldings(as_of=as_of, warnings=(f"Not a readable UBS holdings file: {exc}",))

    grants: list[UbsHoldingsGrant] = []
    warnings: list[str] = []
    label = ""
    cols: dict[str, int] = {}
    in_options = False
    options_header_seen = False
    price: float | None = None
    for row in rows:
        if not row or not any(c.strip() for c in row):
            continue
        if _is_label(row):
            label = row[0].strip().lower()
            # Real exports carry ONE shared header row above every section label;
            # an options label that follows an already-seen header opens the block.
            in_options = bool(cols) and OPTIONS_LABEL in label
            options_header_seen = options_header_seen or in_options
            continue
        if row[0].strip() == ID_HEADER:
            cols = _column_map(row)
            price = _header_price(row)
            in_options = OPTIONS_LABEL in label
            options_header_seen = options_header_seen or in_options
            continue
        if row[0].strip() == "Source":  # the acquisition-date block's header
            in_options = False
            cols = {}
            price = None
            continue
        if in_options:
            grant = _grant_from_row(row, cols, price, warnings)
            if grant is not None:
                grants.append(grant)

    if not options_header_seen:
        warnings.append("No Stock Options block found in the UBS holdings file.")
    elif not grants:
        warnings.append("The Stock Options block of the UBS holdings file has no grant rows.")
    if as_of is None:
        warnings.append("The holdings as-of date is unknown (file name has no date).")
    return UbsHoldings(
        grants=tuple(grants),
        as_of=as_of,
        warnings=tuple(warnings),
        statuses=tuple(dict.fromkeys(g.status for g in grants)),
        award_types=tuple(dict.fromkeys(g.award_type for g in grants)),
    )
