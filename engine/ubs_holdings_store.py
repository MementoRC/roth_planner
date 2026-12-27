"""Persistence for the imported UBS holdings snapshot, the manual strike
overrides and the history cross-check file (document-store namespaces
``ubs_holdings``, ``ubs_strike_overrides`` and ``ubs_history``).

A new holdings import REPLACES the previous snapshot. Strike overrides are
kept per grant ID and survive a re-import. Unreadable saved rows raise
:class:`UbsHoldingsStoreError` -- never a silent "nothing saved".

Pure I/O module -- no Streamlit.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from engine.store import CorruptDocumentError, CorruptStoreError, get_store
from engine.store.namespaces import UBS_HISTORY, UBS_HOLDINGS, UBS_STRIKE_OVERRIDES
from engine.ubs_activity_store import load_ubs_orders
from engine.ubs_grants import UbsGrantBuild, build_ubs_grants
from engine.ubs_history_csv import UbsHistory, UbsHistoryExercise
from engine.ubs_holdings_csv import UbsHoldings, UbsHoldingsGrant


class UbsHoldingsStoreError(CorruptDocumentError):
    """The saved UBS holdings, strike overrides or history cannot be read."""


def _iso(value: date | None) -> str | None:
    return value.isoformat() if value is not None else None


def _read(namespace: str, label: str) -> Any:
    try:
        return get_store().get(namespace)
    except CorruptStoreError as exc:
        raise UbsHoldingsStoreError(f"Could not read the saved UBS {label}: {exc}") from exc


def save_ubs_holdings(holdings: UbsHoldings) -> None:
    """Persist *holdings*, replacing whatever snapshot was saved."""
    get_store().put(
        UBS_HOLDINGS,
        {
            "as_of": _iso(holdings.as_of),
            "price": holdings.price,
            "grants": [
                {
                    "grant_id": g.grant_id,
                    "issue_date": g.issue_date.isoformat(),
                    "granted": g.granted,
                    "outstanding": g.outstanding,
                    "award_type": g.award_type,
                    "status": g.status,
                    "todays_value": g.todays_value,
                    "available_value": g.available_value,
                }
                for g in holdings.grants
            ],
        },
    )


def load_ubs_holdings() -> UbsHoldings | None:
    """The saved holdings snapshot, or ``None`` when none was imported."""
    data = _read(UBS_HOLDINGS, "holdings")
    if data is None:
        return None
    try:
        as_of = date.fromisoformat(data["as_of"]) if data["as_of"] else None
        grants = tuple(
            UbsHoldingsGrant(
                grant_id=str(g["grant_id"]),
                issue_date=date.fromisoformat(g["issue_date"]),
                granted=int(g["granted"]),
                outstanding=int(g["outstanding"]),
                award_type=str(g.get("award_type", "")),
                status=str(g.get("status", "")),
                todays_value=_opt_float(g.get("todays_value")),
                available_value=_opt_float(g.get("available_value")),
            )
            for g in data["grants"]
        )
        price = _opt_float(data.get("price"))
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise UbsHoldingsStoreError(f"The saved UBS holdings are malformed: {exc!r}") from exc
    return UbsHoldings(grants=grants, as_of=as_of, price=price)


def _opt_float(raw: str | float | None) -> float | None:
    return None if raw is None else float(raw)


def load_strike_overrides() -> dict[str, float]:
    """Manual strikes, ``{grant_id: strike}``."""
    data = _read(UBS_STRIKE_OVERRIDES, "strike overrides")
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise UbsHoldingsStoreError("The saved UBS strike overrides are not a mapping")
    try:
        return {str(k): float(v) for k, v in data.items()}
    except (TypeError, ValueError) as exc:
        raise UbsHoldingsStoreError(
            f"The saved UBS strike overrides are malformed: {exc!r}"
        ) from exc


def save_strike_override(grant_id: str, strike: float) -> None:
    """Remember *strike* for *grant_id* (a strike <= 0 clears the override)."""
    store = get_store()
    # One write transaction: a concurrent session's override for another grant
    # is read back inside it, never overwritten by a stale mapping.
    with store.transaction():
        overrides = load_strike_overrides()
        if strike > 0:
            overrides[grant_id] = float(strike)
        else:
            overrides.pop(grant_id, None)
        store.put(UBS_STRIKE_OVERRIDES, overrides)


def load_ubs_grant_build(base_year: int) -> UbsGrantBuild | None:
    """The grants built from the saved holdings, orders and strike overrides
    for *base_year*, or ``None`` when no holdings file was imported."""
    # Read the three documents in one transaction so a concurrent import cannot
    # make the build mix two states of the store.
    with get_store().transaction():
        holdings = load_ubs_holdings()
        if holdings is None:
            return None
        orders = load_ubs_orders()
        overrides = load_strike_overrides()
    return build_ubs_grants(holdings, orders, overrides, base_year)


def save_ubs_history(history: UbsHistory) -> None:
    """Persist the parsed history file, replacing the previous one."""
    get_store().put(
        UBS_HISTORY,
        {
            "statuses": list(history.statuses),
            "warnings": list(history.warnings),
            "exercises": [
                {
                    "entry_date": e.entry_date.isoformat(),
                    "quantity": e.quantity,
                    "status": e.status,
                    "executed": e.executed,
                }
                for e in history.exercises
            ],
        },
    )


def load_ubs_history() -> UbsHistory | None:
    """The saved history cross-check file, or ``None`` when none was imported."""
    data = _read(UBS_HISTORY, "history")
    if data is None:
        return None
    try:
        return UbsHistory(
            exercises=tuple(
                UbsHistoryExercise(
                    entry_date=date.fromisoformat(e["entry_date"]),
                    quantity=int(e["quantity"]),
                    status=str(e["status"]),
                    executed=bool(e["executed"]),
                )
                for e in data["exercises"]
            ),
            statuses=tuple(data["statuses"]),
            warnings=tuple(data["warnings"]),
        )
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise UbsHoldingsStoreError(f"The saved UBS history is malformed: {exc!r}") from exc
