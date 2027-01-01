"""Use a UBS worksheet's tax RATE to re-price a pending (provisional) UBS order.

A worksheet has no reference number, so it is matched to a stored order by its
strike (to the cent), share count (to 0.01 share) and date: the order must have
executed on or after the worksheet date and within 10 days of it. An undated
worksheet matches nothing automatically: the user picks among the provisional
orders of the last 60 days. Only a still-provisional order is ever touched
and only its rate-estimated lots: a lot with a reported tax, or one UBS already
deducted (inferable from its net proceeds), keeps it. All lots must share the
worksheet's single strike. Exactly one match is applied, none or several write
nothing (several can be resolved by passing the chosen ``reference_number``).

The new tax is ``round(bargain * rate, 2)`` per estimated lot with the bargain
taken from the ORDER (gross - strike * shares), never from the worksheet's
quote. The order stays provisional and keeps the rate and its source, so a CSV
re-upload of the same order reuses it (views/ubs_import.py).

Pure I/O module -- no Streamlit. The read-update-write is one store transaction.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Literal

from engine.demo_mode import demo_for_run
from engine.store import StoreError, get_store
from engine.ubs_activity_csv import (
    SOURCE_UBS_WORKSHEET,
    UbsActivityOrder,
    lot_tax_is_estimate,
    reprice_estimated_lots,
)
from engine.ubs_activity_store import load_ubs_orders, save_ubs_orders
from engine.ubs_option_worksheet_pdf import UbsWorksheet

WORKSHEET_SOURCE = SOURCE_UBS_WORKSHEET
_QUANTITY_TOLERANCE = 0.01
MAX_DAYS_AFTER_WORKSHEET = 10
RECENT_ORDER_DAYS = 60

Status = Literal["applied", "no_match", "ambiguous", "demo", "error"]


@dataclass(frozen=True)
class ApplyOutcome:
    """What :func:`apply_worksheet` did; ``candidates`` lists an ambiguous match."""

    status: Status
    message: str
    candidates: tuple[UbsActivityOrder, ...] = ()


def _cents(value: float) -> int:
    return round(value * 100)


def _in_date_window(order: UbsActivityOrder, sheet: UbsWorksheet) -> bool:
    """The order executed on or after the worksheet date, within 10 days of it. A
    worksheet whose date could not be read never matches automatically."""
    if sheet.worksheet_date is None:
        return False
    lag = (order.execution_date - date.fromisoformat(sheet.worksheet_date)).days
    return 0 <= lag <= MAX_DAYS_AFTER_WORKSHEET


def _shape_matches(order: UbsActivityOrder, sheet: UbsWorksheet) -> bool:
    """Provisional, with an estimated lot, the worksheet's single strike and share count."""
    if not order.taxes_provisional or not order.lots:
        return False
    # Only rate-estimated lots are ever repriced; reported or deducted taxes are facts.
    if not any(lot_tax_is_estimate(lot) for lot in order.lots):
        return False
    strike = _cents(sheet.option_price)
    if any(_cents(lot.grant_price) != strike for lot in order.lots):
        return False
    shares = sum(lot.execution_quantity for lot in order.lots)
    return abs(shares - sheet.shares_exercised) <= _QUANTITY_TOLERANCE


def matching_orders(
    orders: Sequence[UbsActivityOrder], sheet: UbsWorksheet
) -> list[UbsActivityOrder]:
    """The provisional *orders* with the worksheet's strike, share count and date."""
    return [o for o in orders if _shape_matches(o, sheet) and _in_date_window(o, sheet)]


def undated_candidates(
    orders: Sequence[UbsActivityOrder], sheet: UbsWorksheet, today: date | None = None
) -> list[UbsActivityOrder]:
    """For a worksheet with no date: the provisional orders of the last
    ``RECENT_ORDER_DAYS`` days with its strike and share count, for the user to pick."""
    now = today or date.today()
    return [
        o
        for o in orders
        if _shape_matches(o, sheet) and 0 <= (now - o.execution_date).days <= RECENT_ORDER_DAYS
    ]


def reprice_order(order: UbsActivityOrder, sheet: UbsWorksheet) -> UbsActivityOrder:
    """*order* with each rate-estimated lot's tax set to ``round(bargain * rate, 2)``;
    it stays provisional and lots with reported or deducted taxes are untouched."""
    return reprice_estimated_lots(order, sheet.rate, WORKSHEET_SOURCE)


def describe_candidate(order: UbsActivityOrder) -> str:
    """One line naming a candidate order by execution date and quantity."""
    shares = sum(lot.execution_quantity for lot in order.lots)
    return f"{order.execution_date.isoformat()} - {shares:g} shares ({order.reference_number})"


def _plan(
    orders: Sequence[UbsActivityOrder],
    sheet: UbsWorksheet,
    reference_number: str | None,
    today: date | None = None,
) -> tuple[UbsActivityOrder | None, ApplyOutcome | None]:
    """The order to update, or the outcome that explains why none is."""
    if sheet.worksheet_date is None:
        if reference_number is None:
            return None, ApplyOutcome(
                "no_match",
                "This worksheet has no readable date, so no order is matched "
                "automatically. Nothing was changed; choose the order it belongs to.",
            )
        found = undated_candidates(orders, sheet, today)
    else:
        found = matching_orders(orders, sheet)
    if reference_number is not None:
        found = [o for o in found if o.reference_number == reference_number]
    if not found:
        window = (
            f"an execution date in the last {RECENT_ORDER_DAYS} days"
            if sheet.worksheet_date is None
            else f"an execution date within {MAX_DAYS_AFTER_WORKSHEET} days after the "
            "worksheet date"
        )
        return None, ApplyOutcome(
            "no_match",
            f"No pending UBS order has a {sheet.option_price:,.2f} strike, "
            f"{sheet.shares_exercised:g} shares and {window}. Nothing was changed; "
            "import the order CSV first.",
        )
    if len(found) > 1:
        return None, ApplyOutcome(
            "ambiguous",
            f"{len(found)} pending UBS orders match this worksheet. Nothing was changed; "
            "choose the order it belongs to.",
            tuple(sorted(found, key=lambda o: (o.execution_date, o.reference_number))),
        )
    return found[0], None


def apply_worksheet(
    sheet: UbsWorksheet, reference_number: str | None = None, today: date | None = None
) -> ApplyOutcome:
    """Apply *sheet*'s rate to the one matching provisional order (an undated
    worksheet needs the chosen *reference_number*).

    Demo mode and any store error leave the stored orders untouched (the
    load-update-save runs inside one transaction), and are reported in the outcome.
    """
    if demo_for_run():
        return ApplyOutcome("demo", "Demo mode: the worksheet rate was not applied or saved.")
    try:
        with get_store().transaction():
            orders = load_ubs_orders()
            target, refusal = _plan(orders, sheet, reference_number, today)
            if target is None:
                return refusal or ApplyOutcome("no_match", "No matching order.")
            updated = reprice_order(target, sheet)
            save_ubs_orders([updated if o is target else o for o in orders])
    except StoreError as exc:
        return ApplyOutcome("error", f"The worksheet rate was not applied: {exc}")
    tax = sum(lot.total_taxes for lot in updated.lots)
    return ApplyOutcome(
        "applied",
        f"Order {updated.reference_number}: provisional tax is now {tax:,.2f} "
        f"({sheet.rate:.1%}, {WORKSHEET_SOURCE}) on its estimated lots. YTD federal "
        "withholding still uses the supplemental rate on the bargain element.",
    )
