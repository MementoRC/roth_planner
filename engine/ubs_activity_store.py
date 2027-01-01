"""Persistence for parsed UBS ACTIVITY CSV orders (:class:`UbsActivityOrder`).

This is NOT mere convenience -- it is required for CORRECTNESS. The STCG
phantom-income correction in :mod:`engine.ubs_exercise_ytd`
(``correct_ubs_option_basis``) is re-derived from the persisted order ledger
on EVERY scan, not stored as a one-time delta. If the parsed orders are lost
(a page refresh, a new Streamlit session, a restart) the next scan has no
record of which bargain element to subtract back out of the UBS statement's
reported short-term capital gain, and silently restores the phantom STCG that
double-counts the NQO spread as both ordinary income and a capital gain. This
store exists solely to prevent that.

Pure I/O module -- no Streamlit; the orders live in the document store
namespace ``ubs_activity``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict
from datetime import date
from typing import Any

from engine.store import SINGLE_KEY, CorruptDocumentError, CorruptStoreError, get_store
from engine.store.namespaces import UBS_ACTIVITY
from engine.ubs_activity_csv import (
    KNOWN_TRANSACTION_TYPES,
    UbsActivityOrder,
    UbsExerciseLot,
    reprice_estimated_lots,
)


class UbsActivityStoreError(CorruptDocumentError):
    """Raised when the saved UBS activity orders exist but cannot be read.

    Deliberately NOT swallowed into an empty list: a silently-returned ``[]``
    here is indistinguishable from "no exercises this year" and would
    reintroduce the exact phantom-STCG failure this store exists to prevent,
    with no signal that anything went wrong.
    """


def same_exercise_shape(a: UbsActivityOrder, b: UbsActivityOrder) -> bool:
    """Same strikes (to the cent) and total share count: a kept worksheet rate only
    applies to an order that still has the shape the worksheet was matched on."""
    strikes = {round(lot.grant_price * 100) for lot in a.lots}
    if strikes != {round(lot.grant_price * 100) for lot in b.lots}:
        return False
    shares_a = sum(lot.execution_quantity for lot in a.lots)
    shares_b = sum(lot.execution_quantity for lot in b.lots)
    return abs(shares_a - shares_b) <= 0.01


def merge_ubs_orders(
    existing: Sequence[UbsActivityOrder], new: Sequence[UbsActivityOrder]
) -> list[UbsActivityOrder]:
    """Merge *new* orders into *existing*, deduped by ``reference_number``.

    Never a wholesale replace: each CSV export holds exactly ONE order, and a
    browser's repeated downloads (``name.csv``, ``name (1).csv``, ...) parse to
    DISTINCT orders, so dropping earlier ones would understate the STCG
    correction. A *new* order sharing an *existing* order's reference number
    wins, as a corrected re-upload of the same order. Duplicates inside *new*
    are resolved first (:func:`_resolve_batch`): a settled order beats a
    provisional one whatever the upload order, and between two of the same
    kind the later one wins.

    A provisional *new* order that replaces a still-provisional stored order
    holding a UBS worksheet rate keeps the stored rate, whatever rate the upload
    carries (its estimated lots are re-priced with it): the upload may have been
    parsed before the worksheet was applied, and must not erase it. Run inside the
    caller's load-merge-save transaction, this reads the stored rate atomically.
    """
    merged = {o.reference_number: o for o in existing}
    settled = {o.reference_number for o in existing if not o.taxes_provisional}
    for order in _resolve_batch(new).values():
        # A provisional-tax order never displaces a settled one.
        if order.taxes_provisional and order.reference_number in settled:
            continue
        prior = merged.get(order.reference_number)
        # A worksheet-derived rate is replaced only by a newer worksheet apply or
        # by settled taxes, never by a CSV re-upload, whatever rate that CSV carries.
        if (
            prior is not None
            and order.taxes_provisional
            and prior.taxes_provisional
            and prior.provisional_rate is not None
            and prior.provisional_rate_source
            and same_exercise_shape(prior, order)
        ):
            keep = reprice_estimated_lots(
                order, prior.provisional_rate, prior.provisional_rate_source
            )
        else:
            keep = order
        merged[order.reference_number] = keep
    return list(merged.values())


def _resolve_batch(new: Sequence[UbsActivityOrder]) -> dict[str, UbsActivityOrder]:
    """One order per reference number from an upload batch."""
    best: dict[str, UbsActivityOrder] = {}
    for order in new:
        prior = best.get(order.reference_number)
        if prior is not None and order.taxes_provisional and not prior.taxes_provisional:
            continue
        best[order.reference_number] = order
    return best


def ignored_provisional_orders(
    existing: Sequence[UbsActivityOrder], new: Sequence[UbsActivityOrder]
) -> list[UbsActivityOrder]:
    """The *new* provisional-tax orders that :func:`merge_ubs_orders` ignores
    because a settled order with the same reference number is already stored
    or sits in the same batch."""
    settled = {o.reference_number for o in existing if not o.taxes_provisional}
    settled |= {o.reference_number for o in new if not o.taxes_provisional}
    return [o for o in new if o.taxes_provisional and o.reference_number in settled]


def _lot_to_dict(lot: UbsExerciseLot) -> dict[str, Any]:
    data = asdict(lot)
    data["grant_date"] = lot.grant_date.isoformat()
    data["funds_available_date"] = (
        lot.funds_available_date.isoformat() if lot.funds_available_date is not None else None
    )
    return data


def _lot_from_dict(data: dict[str, Any]) -> UbsExerciseLot:
    return UbsExerciseLot(
        grant_number=data["grant_number"],
        grant_date=date.fromisoformat(data["grant_date"]),
        grant_price=data["grant_price"],
        grant_quantity=data["grant_quantity"],
        execution_quantity=data["execution_quantity"],
        open_quantity=data["open_quantity"],
        cancel_quantity=data["cancel_quantity"],
        total_fees=data["total_fees"],
        total_taxes=data["total_taxes"],
        gross_proceeds=data["gross_proceeds"],
        net_proceeds=data["net_proceeds"],
        funds_available_date=(
            date.fromisoformat(data["funds_available_date"])
            if data["funds_available_date"] is not None
            else None
        ),
    )


def order_to_dict(order: UbsActivityOrder) -> dict[str, Any]:
    """Serialize *order* to a JSON-safe dict. Dates become ISO strings via
    ``.isoformat()``; ``None`` (e.g. no limit price, no funds-available date)
    stays ``None``."""
    data = _order_core_dict(order)
    # Written only when set, so an order without a worksheet rate serialises as before.
    if order.provisional_rate is not None:
        data["provisional_rate"] = order.provisional_rate
        data["provisional_rate_source"] = order.provisional_rate_source
    return data


def _order_core_dict(order: UbsActivityOrder) -> dict[str, Any]:
    return {
        "reference_number": order.reference_number,
        "source": order.source,
        "entry_date": order.entry_date.isoformat(),
        "execution_date": order.execution_date.isoformat(),
        "quantity": order.quantity,
        "order_type": order.order_type,
        "transaction_type": order.transaction_type,
        "limit_price": order.limit_price,
        "execution_price": order.execution_price,
        "entered_through": order.entered_through,
        "proceeds_method": order.proceeds_method,
        "funds_available_date": (
            order.funds_available_date.isoformat()
            if order.funds_available_date is not None
            else None
        ),
        "total_shares_delivered": order.total_shares_delivered,
        "lots": [_lot_to_dict(lot) for lot in order.lots],
        "taxes_provisional": order.taxes_provisional,
    }


def order_from_dict(data: dict[str, Any]) -> UbsActivityOrder:
    """Inverse of :func:`order_to_dict`."""
    return UbsActivityOrder(
        reference_number=data["reference_number"],
        source=data["source"],
        entry_date=date.fromisoformat(data["entry_date"]),
        execution_date=date.fromisoformat(data["execution_date"]),
        quantity=data["quantity"],
        order_type=data["order_type"],
        transaction_type=data["transaction_type"],
        limit_price=data["limit_price"],
        execution_price=data["execution_price"],
        entered_through=data["entered_through"],
        proceeds_method=data["proceeds_method"],
        funds_available_date=(
            date.fromisoformat(data["funds_available_date"])
            if data["funds_available_date"] is not None
            else None
        ),
        total_shares_delivered=data["total_shares_delivered"],
        lots=tuple(_lot_from_dict(lot) for lot in data["lots"]),
        taxes_provisional=bool(data.get("taxes_provisional", False)),
        provisional_rate=data.get("provisional_rate"),
        provisional_rate_source=data.get("provisional_rate_source"),
    )


_MAX_MAGNITUDE = 1e12


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def validate_order(order: UbsActivityOrder) -> None:
    """Raise ``ValueError`` unless every field of *order* has the type the
    STCG correction does arithmetic on (``order_from_dict`` copies values as-is,
    so a string amount would otherwise surface later as a ``TypeError``)."""
    texts: list[Any] = [
        order.reference_number,
        order.source,
        order.order_type,
        order.transaction_type,
        order.entered_through,
        order.proceeds_method,
    ]
    # Quantities, prices, fees and taxes cannot be negative; proceeds can be.
    unsigned = [order.quantity, order.execution_price, order.total_shares_delivered]
    signed: list[Any] = []
    if order.limit_price is not None:
        unsigned.append(order.limit_price)
    if order.provisional_rate is not None:
        unsigned.append(order.provisional_rate)
    if order.provisional_rate_source is not None:
        texts.append(order.provisional_rate_source)
    dates = [order.entry_date, order.execution_date]
    if order.funds_available_date is not None:
        dates.append(order.funds_available_date)
    for lot in order.lots:
        texts.append(lot.grant_number)
        unsigned += [
            lot.grant_price,
            lot.grant_quantity,
            lot.execution_quantity,
            lot.open_quantity,
            lot.cancel_quantity,
            lot.total_fees,
            lot.total_taxes,
        ]
        signed += [lot.gross_proceeds, lot.net_proceeds]
        dates.append(lot.grant_date)
        if lot.funds_available_date is not None:
            dates.append(lot.funds_available_date)
    if not (
        all(isinstance(t, str) for t in texts)
        and all(_is_number(n) for n in unsigned + signed)
        and all(isinstance(d, date) for d in dates)
    ):
        raise ValueError("UBS order has a field of the wrong type")
    if order.transaction_type not in KNOWN_TRANSACTION_TYPES:
        raise ValueError(
            f"UBS order has an unsupported transaction type {order.transaction_type!r}"
        )
    # NaN and inf fail the bound comparison; the bound also rejects absurd ints.
    if not all(0 <= n <= _MAX_MAGNITUDE for n in unsigned) or not all(
        abs(n) <= _MAX_MAGNITUDE for n in signed
    ):
        raise ValueError("UBS order has a non-finite, negative or oversized number")
    if order.provisional_rate is not None and not 0 <= order.provisional_rate <= 1:
        raise ValueError("UBS order has a provisional rate outside 0-1")


def save_ubs_orders(orders: Sequence[UbsActivityOrder]) -> None:
    """Persist *orders*, replacing whatever was saved.

    Refuses (raises :class:`UbsActivityStoreError`) when the saved orders
    cannot be read: callers merge new orders into the loaded ones, so a write
    over an unreadable row would replace orders it never saw (audit-1008
    F-70). The unreadable row is left as it is.
    """
    load_ubs_orders()
    get_store().put(UBS_ACTIVITY, [order_to_dict(o) for o in orders])


def ubs_orders_fingerprint() -> str | None:
    """The saved orders' raw payload (``None`` when nothing is saved): a cheap
    stand-in for their content, so callers can tell whether the orders changed
    without parsing them."""
    row = get_store().backend.get(UBS_ACTIVITY, SINGLE_KEY)
    return None if row is None else row.payload


def load_ubs_orders() -> list[UbsActivityOrder]:
    """The saved UBS activity orders.

    Returns ``[]`` when nothing has been saved yet (nothing scanned -- a
    legitimate state, distinct from "scanned and found nothing"). Saved orders
    that cannot be read raise :class:`UbsActivityStoreError` rather than
    returning ``[]`` -- see that class's docstring for why a silent empty-list
    fallback here would be actively dangerous.
    """
    try:
        data = get_store().get(UBS_ACTIVITY)
    except CorruptStoreError as exc:
        raise UbsActivityStoreError(f"Could not read the saved UBS activity orders: {exc}") from exc
    if data is None:
        return []
    # Valid JSON of the wrong shape is just as unreadable as broken JSON.
    if not isinstance(data, list):
        raise UbsActivityStoreError("The saved UBS activity orders are not a list of orders")
    try:
        return [order_from_dict(d) for d in data]
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise UbsActivityStoreError(
            f"The saved UBS activity orders hold a malformed order: {exc!r}"
        ) from exc
