"""UBS "ACTIVITY" CSV export parser -- NQO (non-qualified stock option)
same-day-sale exercises.

UBS's brokerage/equity-plan portal offers an "ACTIVITY" CSV export alongside
the PDF statement (see engine/brokerage_statement_pdf.py's UBS section) for
one order at a time. Layout as observed across several exports: each file
holds exactly one option-exercise order, laid out as THREE blank-line-
separated sections, each shaped as [COLUMN-HEADER row, SECTION-LABEL row,
one-or-more DATA rows]:

    ACTIVITY
    "Reference Number","Source",...,"Total Shares Delivered"   <- header FIRST
    "General Info",,,,,,,,,,,,,                                 <- label SECOND
    "FA...",...

    "Grant Number",...,"Funds Available Date (m/d/yyyy)"
    "Order Summary",,,,,,,,,,,,,
    "N...",...                                                  <- one row per grant lot

    "Exchange Event Date (m/d/yyyy)",...,"Event Message"
    "Exchange Events",,,,,
    "...",...

The header-row-before-label-row ordering is the OPPOSITE of what a reader
might expect from "General Info" / "Order Summary" / "Exchange Events"
reading like section titles -- they are not; they are the first DATA field
of a one-column-wide phantom row that UBS emits directly under its own
column headers. This module never assumes titles come first.

Column counts differ per section (order info: 13, grant lots: 12, exchange
events: 5) -- consistent across exports -- so nothing here assumes
a fixed row width across sections; each block is parsed using only its own
header's column count.

"Total" rows (an order-level subtotal, distinct from any individual grant
lot) appear INCONSISTENTLY: one export has one immediately before its
"Order Summary" label, another has one folded into its "Exchange Events"
section, a third has none at all. A "Total" row must never be read as a
grant lot -- it would double-count the order's totals as a fourth (bogus)
lot. Rather than special-case its position, every row across every section
is filtered by a single first-column sentinel check (see
_SENTINEL_FIRST_COLUMNS) that also catches the two section-label rows
("General Info", "Order Summary", "Exchange Events") the same way -- all
four strings only ever appear in that first column, never as genuine grant-
number/reference-number data.

Only NQO same-day-sale exercises (Transaction Type "SDS") have been observed
in an export. Any other transaction type is refused outright (see
KNOWN_TRANSACTION_TYPES) rather than silently run through this module's
same-day-sale bargain-element math, which has not been verified to hold for
a hold-to-expiry or cashless-hold exercise.

Withholding is a BLEND, not federal income tax alone
------------------------------------------------------
Every sampled lot's "Total Taxes" column reconciles to EXACTLY 29.65% of that
lot's bargain element (gross_proceeds - grant_price*execution_quantity) --
confirmed to the cent across all sampled lots. That blend decomposes as:

    22.00% federal supplemental-wage withholding (IRS Pub 15, flat rate for
           supplemental wages <= $1M in the calendar year)
  +  6.20% Social Security (OASDI)
  +  1.45% Medicare (HI)
  = 29.65%

(No state component in the sampled lots: they were withheld in a state with
no income tax.)

Only the FEDERAL 22.00% portion counts toward the IRC Section 6654
estimated-tax safe harbor; FICA withholding does not reduce an underpayment
penalty. :func:`federal_withholding` isolates that portion.

CRITICAL: the Social Security component STOPS once the filer's cumulative
wages for the calendar year cross the annual SS wage base. An exercise late
in the year, after that cap is already reached elsewhere in the filer's
income, can THEREFORE legitimately withhold only ~23.45% (22.00% federal +
1.45% Medicare, no SS) instead of 29.65% -- this is correct UBS behavior, not
a parsing bug. Never assume every order carries the full 29.65% blend; use
:func:`withholding_matches_expected_blend` to check, don't assume.

Reconciliation invariant
-------------------------
Every lot satisfies, exact to the cent:

    net_proceeds == gross_proceeds - strike_cost - total_fees - total_taxes

:func:`_build_order` validates this (tolerance 0.01) on every lot at parse
time and raises :class:`UbsActivityParseError` naming the lot and both sides
of the equation on failure -- silently trusting a malformed export's
net_proceeds would misstate a real cashflow.

A separate, looser quirk: reported gross_proceeds can differ from
execution_quantity * execution_price by a few cents (e.g. 4,999.95
reported vs. 5,000.10 computed) -- this is normal execution-price rounding
noise, not a parse error. This module treats every REPORTED figure as the
source of truth and never recomputes or overrides one from another; there is
therefore no cross-check against execution_quantity * execution_price here.

Pyodide-safe: this module is pure-Python text processing (the `csv` module
from the standard library only) -- no pdfplumber, no Streamlit, no I/O
inside any `parse_*` function.
"""

from __future__ import annotations

import csv
import io
import math
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from pathlib import Path

# --- Withholding-rate constants ---------------------------------------------
# Each rate is its own named constant (never a single hard-coded 29.65%
# blend) precisely because the blend is not a constant -- see the module
# docstring's Social Security wage-base caveat.
FEDERAL_SUPPLEMENTAL_RATE = 0.22  # IRS Pub 15 supplemental wage rate (<= $1M)
SOCIAL_SECURITY_RATE = 0.062
MEDICARE_RATE = 0.0145

_ACTIVITY_TITLE = "ACTIVITY"

# First-column values that mark a row as a SECTION LABEL or an order-level
# SUBTOTAL, never a real data row -- see module docstring's "Total" row
# paragraph. All four strings are only ever observed in this position.
_SENTINEL_FIRST_COLUMNS = frozenset({"General Info", "Order Summary", "Exchange Events", "Total"})

_ORDER_HEADER_FIRST_COLUMN = "Reference Number"
_LOT_HEADER_FIRST_COLUMN = "Grant Number"

# Transaction types this module knows how to model. "SDS" (same-day sale) is
# the only one observed in exports so far -- see module docstring.
KNOWN_TRANSACTION_TYPES = frozenset({"SDS"})

_NET_PROCEEDS_TOLERANCE = 0.01


class UbsActivityParseError(Exception):
    """Raised when a UBS ACTIVITY CSV export cannot be parsed, carries an
    unmodeled transaction type, or fails its net-proceeds reconciliation
    check (see module docstring)."""


@dataclass(frozen=True)
class UbsExerciseLot:
    """One grant lot within a UBS option-exercise order's "Order Summary"
    section. An order can span several lots (e.g. 3 in a single export)
    when its exercised shares are drawn from more than one
    grant.
    """

    grant_number: str
    grant_date: date
    grant_price: float
    grant_quantity: int
    execution_quantity: int
    open_quantity: int
    cancel_quantity: int
    total_fees: float
    total_taxes: float
    gross_proceeds: float
    net_proceeds: float
    funds_available_date: date | None

    @property
    def strike_cost(self) -> float:
        """What exercising this lot cost at the grant's strike price."""
        return self.grant_price * self.execution_quantity

    @property
    def bargain_element(self) -> float:
        """Ordinary income from this lot's exercise: the spread between what
        the shares sold for (gross_proceeds) and what they cost to exercise
        (strike_cost). This is the NQO ordinary-income recognition event,
        not a capital gain."""
        return self.gross_proceeds - self.strike_cost


@dataclass(frozen=True)
class UbsActivityOrder:
    """One UBS option-exercise order -- the "ACTIVITY" section of one
    ACTIVITY CSV export, plus every grant lot it drew from."""

    reference_number: str
    source: str
    entry_date: date
    execution_date: date
    quantity: int
    order_type: str
    transaction_type: str
    limit_price: float | None
    execution_price: float
    entered_through: str
    proceeds_method: str
    funds_available_date: date | None
    total_shares_delivered: int
    lots: tuple[UbsExerciseLot, ...]
    warnings: tuple[str, ...] = field(default=(), compare=False)
    taxes_provisional: bool = False
    # The rate behind a provisional estimate when it came from outside this CSV
    # (a UBS worksheet), kept so a CSV re-upload of the same order reuses it.
    provisional_rate: float | None = None
    provisional_rate_source: str | None = None

    @property
    def bargain_element(self) -> float:
        """Total ordinary income across every lot this order drew from."""
        return sum(lot.bargain_element for lot in self.lots)


_ESTIMATE_TOLERANCE = 1.0  # dollars


def lot_tax_is_estimate(lot: UbsExerciseLot) -> bool:
    """True when *lot*'s tax is a rate estimate: it is not what the lot's own net
    proceeds imply (``gross - strike cost - fees - net``). A settled lot, or a
    lot whose tax UBS already deducted, always equals that figure."""
    implied = lot.gross_proceeds - lot.strike_cost - lot.total_fees - lot.net_proceeds
    return abs(lot.total_taxes - implied) > _ESTIMATE_TOLERANCE


def reprice_estimated_lots(order: UbsActivityOrder, rate: float, source: str) -> UbsActivityOrder:
    """*order* with every rate-estimated lot's tax set to ``round(bargain * rate, 2)`` and
    the rate and its *source* recorded. Lots with reported or already deducted taxes are
    untouched; with no estimated lot the order is returned as it was, label included
    (a label must never describe a value it did not produce)."""
    if not order.taxes_provisional or not any(lot_tax_is_estimate(lot) for lot in order.lots):
        return order
    lots = tuple(
        replace(lot, total_taxes=max(0.0, round(lot.bargain_element * rate, 2)))
        if lot_tax_is_estimate(lot)
        else lot
        for lot in order.lots
    )
    return replace(order, lots=lots, provisional_rate=rate, provisional_rate_source=source)


# ---------------------------------------------------------------------------
# Field parsing helpers
# ---------------------------------------------------------------------------


_MISSING_CELLS = frozenset({"", "N/A", "NA", "-", "--"})


class _MissingFieldError(ValueError):
    """A required cell is blank or "N/A"; carries the column name."""

    def __init__(self, column: str) -> None:
        super().__init__(f"missing value in column {column!r}")
        self.column = column


def _is_missing(raw: str) -> bool:
    return raw.strip().upper() in _MISSING_CELLS


def _parse_date(raw: str) -> date:
    return datetime.strptime(raw.strip(), "%m/%d/%Y").date()


def _parse_optional_date(raw: str) -> date | None:
    if _is_missing(raw):
        return None
    return _parse_date(raw)


def _parse_number(raw: str) -> float | None:
    """Convert a numeric cell to float; ``None`` when the cell is missing
    ("N/A", "NA", "-", "--", blank). Strips "$" and thousands commas (csv
    already removed the quotes) and reads "(1,234.50)" as negative."""
    if _is_missing(raw):
        return None
    text = raw.strip().replace("$", "").replace(",", "")
    negative = text.startswith("(") and text.endswith(")")
    value = float(text[1:-1] if negative else text)
    return -value if negative else value


def _parse_optional_money(raw: str) -> float | None:
    """UBS renders a market order's Limit Price as the literal string "N/A"
    rather than leaving it blank -- both are treated as "no limit price"."""
    return _parse_number(raw)


_MAX_MAGNITUDE = 1e12


class _InvalidFieldError(ValueError):
    """A cell holds a value that cannot be trusted (non-finite, oversized or a
    fractional quantity); carries the column name."""

    def __init__(self, column: str, reason: str) -> None:
        super().__init__(f"{reason} in column {column!r}")
        self.column = column


def _checked(value: float, column: str) -> float:
    if not math.isfinite(value) or abs(value) > _MAX_MAGNITUDE:
        raise _InvalidFieldError(column, "non-finite or oversized value")
    return value


def _checked_quantity(value: float, column: str) -> int:
    _checked(value, column)
    if value != int(value):
        raise _InvalidFieldError(column, "fractional quantity")
    return int(value)


def _required_number(row: list[str], index: int, header: list[str]) -> float:
    value = _parse_number(row[index])
    if value is None:
        raise _MissingFieldError(header[index])
    return _checked(value, header[index])


def _required_quantity(row: list[str], index: int, header: list[str]) -> int:
    value = _parse_number(row[index])
    if value is None:
        raise _MissingFieldError(header[index])
    return _checked_quantity(value, header[index])


def _required_date(row: list[str], index: int, header: list[str]) -> date:
    if _is_missing(row[index]):
        raise _MissingFieldError(header[index])
    return _parse_date(row[index])


def _optional_int(raw: str, column: str) -> int:
    """Quantity fields the math never reads: missing counts as 0."""
    value = _parse_number(raw)
    return 0 if value is None else _checked_quantity(value, column)


# ---------------------------------------------------------------------------
# Row/section splitting
# ---------------------------------------------------------------------------


def _rows(text: str) -> list[list[str]]:
    return list(csv.reader(io.StringIO(text)))


def _split_blocks(rows: list[list[str]]) -> list[list[list[str]]]:
    """Group *rows* into blank-line-separated blocks, dropping the leading
    bare "ACTIVITY" title row (which precedes the first section's header with
    no blank line of its own -- see module docstring's layout diagram).

    ``csv.reader`` yields ``[]`` for a genuinely blank line -- that is the
    section separator this function groups on.
    """
    blocks: list[list[list[str]]] = []
    current: list[list[str]] = []
    for row in rows:
        if not row:
            if current:
                blocks.append(current)
                current = []
            continue
        if row == [_ACTIVITY_TITLE]:
            continue
        current.append(row)
    if current:
        blocks.append(current)
    return blocks


def _data_rows(block: list[list[str]]) -> list[list[str]]:
    """A block's rows after its header (block[0]), excluding every
    section-label / "Total" subtotal row (see _SENTINEL_FIRST_COLUMNS)."""
    return [row for row in block[1:] if row and row[0] not in _SENTINEL_FIRST_COLUMNS]


# ---------------------------------------------------------------------------
# Row -> dataclass builders
# ---------------------------------------------------------------------------


def _build_lot(
    row: list[str],
    header: list[str],
    withholding_rate: float | None = None,
    rate_source: str | None = None,
) -> tuple[UbsExerciseLot, str | None]:
    """Price, execution quantity, fees, taxes, gross and net proceeds are all
    required: the reconciliation invariant reads every one of them, and an
    absent fee is not known to be zero. grant/open/cancel quantity are not
    read by any math, so a missing one counts as 0.

    Exception: Total Taxes "N/A" means UBS has not settled the order yet. The
    lot's taxes are then PROVISIONAL (second return value is the basis note,
    else None). While taxes are N/A UBS has usually NOT deducted them, so the
    residual ``gross - strike - fees - net`` is ~0 and the estimate is
    ``bargain * rate`` (see :func:`_resolve_rate`). A clearly positive residual
    (> $1) means UBS already deducted tax: the residual is then the better
    number. Gross and net must both be present; a residual below -$1 means the
    figures are inconsistent.
    """
    pending = _is_missing(row[8])
    price = _required_number(row, 2, header)
    quantity = _required_quantity(row, 4, header)
    fees = _required_number(row, 7, header)
    gross = _required_number(row, 9, header)
    net = _required_number(row, 10, header)
    note: str | None = None
    if pending:
        residual = round(gross - price * quantity - fees - net, 2)
        if residual < -_PROVISIONAL_RESIDUAL_FLOOR:
            raise _InvalidFieldError(
                header[10],
                f"inconsistent provisional figures (gross - strike*shares - fees - net "
                f"= {residual:.2f})",
            )
        if residual > _PROVISIONAL_RESIDUAL_FLOOR:
            taxes = round(residual, 2)
            note = (
                "UBS has not reported taxes for this order yet; provisional estimate = "
                "gross - strike*shares - fees - net (UBS had already deducted tax). "
                "Re-import the settled report to replace it."
            )
        else:
            rate, source = _resolve_rate(withholding_rate, rate_source)
            taxes = max(0.0, round((gross - price * quantity) * rate, 2))
            note = (
                "UBS has not reported taxes for this order yet; provisional estimate = "
                f"bargain \u00d7 {rate:.1%} ({source}). "
                "Re-import the settled report to replace it."
            )
    else:
        taxes = _required_number(row, 8, header)
    lot = UbsExerciseLot(
        grant_number=row[0].strip(),
        grant_date=_required_date(row, 1, header),
        grant_price=price,
        grant_quantity=_optional_int(row[3], header[3]),
        execution_quantity=quantity,
        open_quantity=_optional_int(row[5], header[5]),
        cancel_quantity=_optional_int(row[6], header[6]),
        total_fees=fees,
        total_taxes=taxes,
        gross_proceeds=gross,
        net_proceeds=net,
        funds_available_date=_parse_optional_date(row[11]),
    )
    return lot, note


_PROVISIONAL_RESIDUAL_FLOOR = 1.0  # dollars

# Federal supplemental 22% + Social Security 6.2% + Medicare 1.45% = 29.65%.
DEFAULT_UBS_WITHHOLDING_RATE = FEDERAL_SUPPLEMENTAL_RATE + SOCIAL_SECURITY_RATE + MEDICARE_RATE
_MIN_OBSERVED_RATE = 0.10
_MAX_OBSERVED_RATE = 0.60

_SOURCE_OBSERVED = "rate from your last settled order"
_SOURCE_DEFAULT = "default 22% + 6.2% + 1.45%"


SOURCE_UBS_WORKSHEET = "UBS worksheet"


def _resolve_rate(observed: float | None, source: str | None = None) -> tuple[float, str]:
    """The withholding rate for a provisional lot and where it came from: the
    observed rate when it is plausible (10%-60%), else the default. *source*
    names an observed rate that did not come from a settled order."""
    if observed is not None and _MIN_OBSERVED_RATE <= observed <= _MAX_OBSERVED_RATE:
        return observed, source or _SOURCE_OBSERVED
    return DEFAULT_UBS_WITHHOLDING_RATE, _SOURCE_DEFAULT


def _build_lots(
    lot_rows: list[list[str]],
    header: list[str],
    withholding_rate: float | None = None,
    rate_source: str | None = None,
) -> tuple[tuple[UbsExerciseLot, ...], tuple[str, ...], bool]:
    """Build every lot. Any lot with a missing or invalid required cell drops
    the WHOLE order (a partial order could replace a complete stored one):
    raises :class:`UbsActivityParseError` naming each row and column. The last
    value is True when any lot's taxes are provisional."""
    lots: list[UbsExerciseLot] = []
    warnings: list[str] = []
    problems: list[str] = []
    provisional = False
    for number, row in enumerate(lot_rows, start=1):
        try:
            lot, note = _build_lot(row, header, withholding_rate, rate_source)
        except (_MissingFieldError, _InvalidFieldError) as exc:
            problems.append(f"Order Summary row {number}: {exc}")
            continue
        lots.append(lot)
        if note is not None:
            provisional = True
            warnings.append(
                f"Order Summary row {number}: {note} Provisional taxes: {lot.total_taxes:,.2f}."
            )
    if problems:
        raise UbsActivityParseError(
            "Order skipped (a partial order is never stored): " + "; ".join(problems) + "."
        )
    return tuple(lots), tuple(warnings), provisional


def _validate_settled_lots(
    reference_number: str, lots: tuple[UbsExerciseLot, ...], lot_rows: list[list[str]]
) -> None:
    """Enforce the reconciliation invariant documented in the module
    docstring on every SETTLED lot, with a 1-cent tolerance for float
    rounding. A provisional lot (Total Taxes "N/A") has no reported tax to
    check; its own residual check lives in :func:`_build_lot`."""
    for lot, row in zip(lots, lot_rows, strict=True):
        if _is_missing(row[8]):
            continue
        expected_net = lot.gross_proceeds - lot.strike_cost - lot.total_fees - lot.total_taxes
        if abs(expected_net - lot.net_proceeds) > _NET_PROCEEDS_TOLERANCE:
            raise UbsActivityParseError(
                f"Net proceeds reconciliation failed for grant {lot.grant_number!r} "
                f"(order {reference_number!r}): reported net_proceeds="
                f"{lot.net_proceeds:.2f}, but gross_proceeds({lot.gross_proceeds:.2f}) - "
                f"strike_cost({lot.strike_cost:.2f}) - total_fees({lot.total_fees:.2f}) - "
                f"total_taxes({lot.total_taxes:.2f}) = {expected_net:.2f}."
            )


def _build_order(
    order_row: list[str],
    order_header: list[str],
    lot_rows: list[list[str]],
    lot_header: list[str],
    withholding_rate: float | None = None,
    rate_source: str | None = None,
) -> UbsActivityOrder:
    transaction_type = order_row[6].strip()
    if transaction_type not in KNOWN_TRANSACTION_TYPES:
        raise UbsActivityParseError(
            f"Unrecognized transaction type {transaction_type!r} for order "
            f"{order_row[0]!r} -- only {sorted(KNOWN_TRANSACTION_TYPES)} are modeled "
            "by this parser. Do not extend KNOWN_TRANSACTION_TYPES without first "
            "verifying this module's same-day-sale bargain-element math against a "
            "real export of the new type."
        )

    lots, warnings, provisional = _build_lots(lot_rows, lot_header, withholding_rate, rate_source)
    _validate_settled_lots(order_row[0].strip(), lots, lot_rows)
    _, used_source = _resolve_rate(withholding_rate, rate_source)
    # The label stays only while some lot's tax really came from that rate: a lot
    # whose tax UBS already deducted takes the deducted figure, never the estimate.
    kept_rate = (
        provisional
        and rate_source is not None
        and used_source == rate_source
        and any(lot_tax_is_estimate(lot) for lot in lots)
    )
    return UbsActivityOrder(
        reference_number=order_row[0].strip(),
        source=order_row[1].strip(),
        entry_date=_required_date(order_row, 2, order_header),
        execution_date=_required_date(order_row, 3, order_header),
        quantity=_required_quantity(order_row, 4, order_header),
        order_type=order_row[5].strip(),
        transaction_type=transaction_type,
        limit_price=_parse_optional_money(order_row[7]),
        execution_price=_required_number(order_row, 8, order_header),
        entered_through=order_row[9].strip(),
        proceeds_method=order_row[10].strip(),
        funds_available_date=_parse_optional_date(order_row[11]),
        total_shares_delivered=_optional_int(order_row[12], order_header[12]),
        lots=lots,
        warnings=warnings,
        taxes_provisional=provisional,
        provisional_rate=withholding_rate if kept_rate else None,
        provisional_rate_source=rate_source if kept_rate else None,
    )


# ---------------------------------------------------------------------------
# Public parse entry points
# ---------------------------------------------------------------------------


def parse_ubs_activity_text(
    text: str, withholding_rate: float | None = None, rate_source: str | None = None
) -> UbsActivityOrder:
    """Parse one UBS ACTIVITY CSV export's full text into a single
    :class:`UbsActivityOrder`. Pure -- no I/O.

    *withholding_rate* is the rate observed on the caller's last settled
    order; it prices a provisional (Total Taxes "N/A") lot when within
    10%-60%, else :data:`DEFAULT_UBS_WITHHOLDING_RATE` applies. *rate_source*
    names a rate that did not come from a settled order (e.g.
    :data:`SOURCE_UBS_WORKSHEET`); the order then keeps the rate and source.

    Locates the order-info section by its header's first column
    ("Reference Number") and the grant-lots section by its header's first
    column ("Grant Number"), rather than assuming a fixed section order --
    an "Exchange Events" section (or any future section this module does not
    model) is silently skipped, never treated as a parse failure.
    """
    try:
        blocks = _split_blocks(_rows(text))
    except csv.Error as exc:
        raise UbsActivityParseError(f"Not valid CSV: {exc}") from exc

    order_block: list[list[str]] | None = None
    lot_block: list[list[str]] | None = None
    for block in blocks:
        header = block[0]
        if not header:
            continue
        if header[0] == _ORDER_HEADER_FIRST_COLUMN:
            order_block = block
        elif header[0] == _LOT_HEADER_FIRST_COLUMN:
            lot_block = block
        # Any other section (e.g. Exchange Events) carries no fields this
        # module's dataclasses model -- intentionally not read further.

    if order_block is None:
        raise UbsActivityParseError(
            "No order-info section found (expected a header row starting with "
            f"{_ORDER_HEADER_FIRST_COLUMN!r})."
        )
    if lot_block is None:
        raise UbsActivityParseError(
            "No Order Summary (grant lots) section found (expected a header row "
            f"starting with {_LOT_HEADER_FIRST_COLUMN!r})."
        )

    order_rows = _data_rows(order_block)
    if len(order_rows) != 1:
        raise UbsActivityParseError(
            f"Expected exactly one order-info data row, found {len(order_rows)}."
        )
    lot_rows = _data_rows(lot_block)
    if not lot_rows:
        raise UbsActivityParseError("Order Summary section has no grant-lot data rows.")

    try:
        return _build_order(
            order_rows[0], order_block[0], lot_rows, lot_block[0], withholding_rate, rate_source
        )
    except (ValueError, IndexError) as exc:
        raise UbsActivityParseError(f"Malformed data row in UBS ACTIVITY export: {exc}") from exc


def load_ubs_activity_csv(path: Path) -> UbsActivityOrder:
    """Read and parse one UBS ACTIVITY CSV export from disk."""
    return parse_ubs_activity_text(path.read_text())


KIND_ORDER = "order"
KIND_HOLDINGS = "holdings"
KIND_HISTORY = "history"

_HOLDINGS_TITLE = "HOLDINGS"
_HISTORY_EXERCISE_COLUMN = "Exercise Quantity"
_HISTORY_ENTRY_COLUMN = "Entry Date(m/d/yyyy)"  # no space, unlike the per-order header


def classify_ubs_csv_text(text: str) -> str:
    """Which UBS export *text* is: ``"holdings"``, ``"history"`` or ``"order"``.

    Per-order and history files share the "ACTIVITY" title (never used here)
    and a "Reference Number" header, so the history file is told apart ONLY by
    its option-exercise header row: one row holding both "Entry Date(m/d/yyyy)"
    and "Exercise Quantity". A holdings file's first row is "HOLDINGS".
    Anything else is treated as a per-order file, so the per-order parser
    still reports what is wrong with it.
    """
    try:
        rows = [r for r in csv.reader(io.StringIO(text.lstrip("\ufeff"))) if r]
    except csv.Error:
        return KIND_ORDER
    if rows and rows[0][0].strip() == _HOLDINGS_TITLE:
        return KIND_HOLDINGS
    for row in rows:
        cells = [c.strip() for c in row]
        if _HISTORY_ENTRY_COLUMN in cells and _HISTORY_EXERCISE_COLUMN in cells:
            return KIND_HISTORY
    return KIND_ORDER


@dataclass(frozen=True)
class UbsActivityScanResult:
    """Outcome of scanning a folder of UBS ACTIVITY CSV exports.

    Mirrors engine/pdf_import.py::PdfImportResult: one bad file must not kill
    the batch, but it must never vanish either. Every per-file failure is
    reported in :attr:`errors` as ``(filename, reason)`` so a caller can say
    "3 of 4 files imported, 1 failed: ..." instead of quietly importing less
    than the user put in the folder. Holdings and history exports found in the
    folder are not orders and are not errors: they are listed in
    :attr:`other_files` as ``(filename, kind)`` for the caller to route.
    """

    orders: tuple[UbsActivityOrder, ...] = ()
    errors: tuple[tuple[str, str], ...] = ()
    other_files: tuple[tuple[str, str], ...] = ()


def load_ubs_activity_folder(folder: Path) -> UbsActivityScanResult:
    """Parse every ``*.csv`` file in *folder* (sorted) into a
    :class:`UbsActivityScanResult`.

    Browser downloads of repeated exports land as ``name.csv``,
    ``name (1).csv``, ``name (2).csv`` -- these are DISTINCT ORDERS, not
    duplicates of one export, and are never deduped by filename. Dedup
    happens only on ``reference_number``: if two files genuinely describe the
    same order, the first one encountered in sorted-filename order wins.

    A single unparseable file does not abort the scan, but it is never
    silently dropped either -- it is reported in the result's ``errors``.
    Silently skipping would make a foreign file dropped in the folder and a
    real defect in this module's own row parsing indistinguishable, each
    presenting as "fewer orders than expected" with no way to tell which.

    Only two failures are treated as per-file and recoverable: ``OSError``
    (the file could not be read at all) and :class:`UbsActivityParseError`
    (content this module recognizes as something it refuses to model). Any
    OTHER exception is a defect in this module and deliberately propagates
    rather than being logged as if the user's file were at fault.
    """
    orders: dict[str, UbsActivityOrder] = {}
    errors: list[tuple[str, str]] = []
    other: list[tuple[str, str]] = []
    for csv_path in sorted(folder.glob("*.csv")):
        try:
            text = csv_path.read_text(encoding="utf-8-sig")
            kind = classify_ubs_csv_text(text)
            if kind != KIND_ORDER:
                other.append((csv_path.name, kind))
                continue
            order = parse_ubs_activity_text(text)
        except UbsActivityParseError as exc:
            errors.append((csv_path.name, str(exc)))
            continue
        except OSError as exc:
            errors.append((csv_path.name, f"could not read file: {exc}"))
            continue
        orders.setdefault(order.reference_number, order)
    return UbsActivityScanResult(
        orders=tuple(orders.values()), errors=tuple(errors), other_files=tuple(other)
    )


# ---------------------------------------------------------------------------
# Withholding decomposition -- see module docstring
# ---------------------------------------------------------------------------


def federal_withholding(
    order: UbsActivityOrder,
    *,
    supplemental_rate: float = FEDERAL_SUPPLEMENTAL_RATE,
) -> float:
    """Return ONLY the federal-income-tax portion of *order*'s withholding:
    ``bargain_element * supplemental_rate``. This is the figure that counts
    toward the IRC Section 6654 estimated-tax safe harbor -- FICA does not.

    This function deliberately takes NO ``ss_rate``/``medicare_rate``. FICA is
    excluded from a federal-safe-harbor figure by definition, so such a
    parameter could never change the result -- and accepting one only invites
    a caller to believe it had. The concrete trap: passing ``ss_rate=0.0`` to
    model a late-in-year exercise whose Social Security component was already
    capped out (see the module docstring's wage-base caveat) would silently
    return exactly the same number, with nothing to signal that the argument
    was ignored. :data:`SOCIAL_SECURITY_RATE` and :data:`MEDICARE_RATE` remain
    module constants for :func:`withholding_matches_expected_blend`, which
    genuinely uses all three.
    """
    return order.bargain_element * supplemental_rate


_MIN_SPREAD = 0.01  # dollars; below this a withholding rate is meaningless


def observed_withholding_rate(order: UbsActivityOrder) -> float | None:
    """Return the BLENDED withholding rate UBS actually applied to *order*:
    total_taxes summed across every lot, divided by the order's total bargain
    element. Compare against ``FEDERAL_SUPPLEMENTAL_RATE + SOCIAL_SECURITY_RATE
    + MEDICARE_RATE`` (or use :func:`withholding_matches_expected_blend`) --
    never assume it equals that sum outright; see the module docstring's
    Social Security wage-base caveat for why it can legitimately differ.
    ``None`` when the order's spread is (near) zero: there is no rate to report.
    """
    total_taxes = sum(lot.total_taxes for lot in order.lots)
    if abs(order.bargain_element) < _MIN_SPREAD:
        return None
    return total_taxes / order.bargain_element


def latest_settled_withholding_rate(
    orders: Iterable[UbsActivityOrder], tax_year: int
) -> float | None:
    """:func:`observed_withholding_rate` of the most recently executed SETTLED
    order in *orders* that was executed in *tax_year* (withholding differs by
    year: the Social Security wage base resets). Ties on the execution date
    break on the reference number. Zero-spread orders carry no rate and are
    skipped; ``None`` when no order qualifies."""
    settled = sorted(
        (o for o in orders if not o.taxes_provisional and o.execution_date.year == tax_year),
        key=lambda o: (o.execution_date, o.reference_number),
        reverse=True,
    )
    for order in settled:
        rate = observed_withholding_rate(order)
        if rate is not None:
            return rate
    return None


def withholding_matches_expected_blend(order: UbsActivityOrder, tolerance: float = 0.005) -> bool:
    """True if *order*'s observed withholding rate matches the full
    federal+SS+Medicare blend within *tolerance* (default 0.5 percentage
    points). False when the Social Security component was capped mid-order
    (see module docstring) or the export is otherwise anomalous -- callers
    should not treat False as necessarily a parse defect.
    """
    observed = observed_withholding_rate(order)
    if observed is None:  # no spread: nothing to compare
        return True
    expected_blend = FEDERAL_SUPPLEMENTAL_RATE + SOCIAL_SECURITY_RATE + MEDICARE_RATE
    return abs(observed - expected_blend) <= tolerance
