"""UBS activity HISTORY CSV -- a CROSS-CHECK on the per-order exercise files.

The history export lists every order by date in five blocks (RSU vestings,
option exercises, ESPP purchases, share sales, cash disbursements). Only the
option-exercise block is read. It has NO grant identifier, so the check is
per ORDER: each executed exercise entered in the tax year must have a stored
per-order file with the same share count executed 0-5 days after the entry
date, and each stored order must have a history entry. It never feeds amounts
into the plan.

Header names are matched exactly, with no space before "(m/d/yyyy)". The
executed entries sit under the "Resulting in Cash" sub-section; "Cancelled/
Expired" entries are ignored. Total, Subtotal and "[object Object]" rows are
skipped. An unrecognised file yields a warning, never an exception.

Pure text processing: no Streamlit, no I/O.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime

from engine.ubs_activity_csv import UbsActivityOrder

HISTORY_TITLE = "ACTIVITY"
FILTERED_BY_PREFIX = "Filtered by"
ENTRY_DATE_HEADER = "Entry Date(m/d/yyyy)"
QUANTITY_HEADER = "Exercise Quantity"
STATUS_HEADER = "Order Status"
EXECUTED_SECTION_LABEL = "resulting in cash"
CANCELLED_SECTION_LABEL = "cancelled/expired"
SKIP_FIRST_CELLS = frozenset({"total", "subtotal"})
PLACEHOLDER = "[object Object]"

# An order executes this many calendar days (inclusive) after its entry date.
MAX_EXECUTION_LAG_DAYS = 5

UNRECOGNISED_WARNING = (
    "Unrecognised UBS history file: no option-exercise block with the columns "
    f"{ENTRY_DATE_HEADER!r} and {QUANTITY_HEADER!r} was found."
)


@dataclass(frozen=True)
class UbsHistoryExercise:
    """One option-exercise entry of the history file."""

    entry_date: date
    quantity: int
    status: str
    executed: bool


@dataclass(frozen=True)
class UbsHistory:
    exercises: tuple[UbsHistoryExercise, ...] = ()
    statuses: tuple[str, ...] = ()  # every Order Status value seen
    warnings: tuple[str, ...] = ()


def _parse_date(raw: str) -> date | None:
    try:
        return datetime.strptime(raw.strip(), "%m/%d/%Y").date()
    except ValueError:
        return None


def _parse_quantity(raw: str) -> int | None:
    try:
        return round(float(raw.strip().replace(",", "")))
    except (ValueError, OverflowError):  # OverflowError: "inf"
        return None


def _is_label(row: list[str]) -> bool:
    return bool(row[0].strip()) and not any(c.strip() for c in row[1:])


def _entry(row: list[str], cols: dict[str, int], executed: bool) -> UbsHistoryExercise | None:
    first = row[0].strip()
    if first.lower() in SKIP_FIRST_CELLS or any(PLACEHOLDER in c for c in row):
        return None
    try:
        entry = _parse_date(row[cols[ENTRY_DATE_HEADER]])
        qty = _parse_quantity(row[cols[QUANTITY_HEADER]])
    except IndexError:
        return None
    if entry is None or qty is None:
        return None
    idx = cols.get(STATUS_HEADER)
    status = row[idx].strip() if idx is not None and idx < len(row) else ""
    return UbsHistoryExercise(entry, qty, status, executed)


def parse_ubs_history_text(text: str) -> UbsHistory:
    """Parse the option-exercise block of a UBS history export."""
    try:
        rows = list(csv.reader(io.StringIO(text.lstrip("\ufeff"))))
    except csv.Error as exc:
        return UbsHistory(warnings=(f"Unrecognised UBS history file: {exc}",))

    entries: list[UbsHistoryExercise] = []
    statuses: list[str] = []
    cols: dict[str, int] = {}
    in_block = False
    section: str | None = None
    for row in rows:
        if not row or not any(c.strip() for c in row):
            continue
        names = [c.strip() for c in row]
        if ENTRY_DATE_HEADER in names and QUANTITY_HEADER in names:
            cols = {name: i for i, name in reversed(list(enumerate(names)))}
            in_block = True
            continue
        if _is_label(row):
            label = names[0].lower()
            if label.startswith(FILTERED_BY_PREFIX.lower()):
                in_block, section = False, None
            elif label == EXECUTED_SECTION_LABEL:
                section = "executed"
            elif label == CANCELLED_SECTION_LABEL:
                section = "cancelled"
            continue
        if not in_block:
            continue
        status_idx = cols.get(STATUS_HEADER)
        executed = section == "executed"
        if section is None and status_idx is not None and status_idx < len(row):
            executed = "execut" in row[status_idx].lower()
        entry = _entry(row, cols, executed)
        if entry is None:
            continue
        if entry.status and entry.status not in statuses:
            statuses.append(entry.status)
        if section != "cancelled":
            entries.append(entry)

    if not cols:
        return UbsHistory(warnings=(UNRECOGNISED_WARNING,))
    return UbsHistory(tuple(entries), tuple(statuses))


def _order_quantity(order: UbsActivityOrder) -> int:
    return sum(lot.execution_quantity for lot in order.lots) or order.quantity


def cross_check_history(
    history: UbsHistory, orders: Sequence[UbsActivityOrder], tax_year: int
) -> list[str]:
    """Warnings where *history* and the stored per-order files disagree for *tax_year*."""
    warnings = list(history.warnings)
    free = sorted(orders, key=lambda o: o.execution_date)
    used: set[str] = set()
    for ex in sorted(history.exercises, key=lambda e: e.entry_date):
        # Every executed entry takes part in the matching, whatever its year: an
        # order entered in late December can execute in January of the tax year.
        # Only an entry of the tax year itself is reported when unmatched.
        if not ex.executed:
            continue
        match = next(
            (
                o
                for o in free
                if o.reference_number not in used
                and _order_quantity(o) == ex.quantity
                and 0 <= (o.execution_date - ex.entry_date).days <= MAX_EXECUTION_LAG_DAYS
            ),
            None,
        )
        if match is None:
            if ex.entry_date.year != tax_year:
                continue
            warnings.append(
                f"Exercise on {ex.entry_date.isoformat()} for {ex.quantity:,} shares "
                "is not in your per-order CSVs."
            )
        else:
            used.add(match.reference_number)
    for order in free:
        if order.execution_date.year == tax_year and order.reference_number not in used:
            warnings.append(
                f"UBS order {order.reference_number} ({order.execution_date.isoformat()}, "
                f"{_order_quantity(order):,} shares) has no matching entry in the history file."
            )
    return warnings
