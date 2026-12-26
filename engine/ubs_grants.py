"""Option grants from the UBS holdings export, the per-order lots and manual strikes.

``StockGrant.shares`` holds the shares held at the START of the base year:
the holdings' Outstanding (as of the export) PLUS the shares exercised in the
base year according to the stored per-order lots. The Option Exercises
netting subtracts those exercised shares again, so it must start from this.

Strike: a stored lot's grant price for that grant ID, else the manual
override, else unknown -- a grant with an unknown strike is left out of the
projection grants and named in a warning. Expiry is derived: issue year + 10.

Pure functions, no Streamlit, no I/O.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date

from engine.option_exercise_attribution import _normalize_grant_id, resolve_grant_id
from engine.ubs_activity_csv import UbsActivityOrder
from engine.ubs_holdings_csv import UbsHoldings
from models.grants import StockGrant

EXPIRY_YEARS_AFTER_ISSUE = 10
EXPIRY_LABEL = "derived (issue + 10 yrs)"

STRIKE_LOTS = "lots"
STRIKE_OVERRIDE = "override"
STRIKE_UNKNOWN = "unknown"


@dataclass(frozen=True)
class UbsGrantRow:
    """One grant for display: the holdings figures plus what was derived."""

    grant_id: str
    issue_date: date
    granted: int
    outstanding: int
    exercised_base_year: int
    start_shares: int
    strike: float | None
    strike_source: str
    expiry_year: int


@dataclass(frozen=True)
class UbsGrantBuild:
    rows: tuple[UbsGrantRow, ...] = ()
    grants: tuple[StockGrant, ...] = ()  # the rows with a known strike
    warnings: tuple[str, ...] = ()
    as_of: date | None = None


def build_ubs_grants(
    holdings: UbsHoldings,
    orders: Sequence[UbsActivityOrder],
    strike_overrides: Mapping[str, float],
    base_year: int,
) -> UbsGrantBuild:
    """Turn *holdings* into grants for *base_year* (see the module docstring)."""
    known = {_normalize_grant_id(g.grant_id): g.grant_id for g in holdings.grants}
    exercised: dict[str, int] = {}
    lot_strike: dict[str, tuple[date, float]] = {}
    warnings: list[str] = []
    unmatched: set[str] = set()
    for order in orders:
        for lot in order.lots:
            gid, _, _ = resolve_grant_id(lot.grant_number, known)
            in_base_year = order.execution_date.year == base_year
            if gid is None:
                if in_base_year and lot.grant_number not in unmatched:
                    unmatched.add(lot.grant_number)
                    warnings.append(
                        f"UBS order {order.reference_number}: grant {lot.grant_number} is not "
                        "in the holdings file, so its exercised shares start no grant."
                    )
                continue
            seen = lot_strike.get(gid)
            if seen is None or order.execution_date >= seen[0]:
                lot_strike[gid] = (order.execution_date, lot.grant_price)
            if in_base_year:
                exercised[gid] = exercised.get(gid, 0) + lot.execution_quantity
                if holdings.as_of is not None and order.execution_date > holdings.as_of:
                    warnings.append(
                        f"UBS order {order.reference_number} ({order.execution_date.isoformat()}) "
                        f"is after the holdings as-of date {holdings.as_of.isoformat()}; "
                        f"grant {gid} start-of-year shares may be overstated."
                    )

    rows: list[UbsGrantRow] = []
    for h in holdings.grants:
        done = exercised.get(h.grant_id, 0)
        start = h.outstanding + done
        if start <= 0:
            continue
        if h.grant_id in lot_strike:
            strike: float | None = lot_strike[h.grant_id][1]
            source = STRIKE_LOTS
        elif strike_overrides.get(h.grant_id, 0) > 0:
            strike = float(strike_overrides[h.grant_id])
            source = STRIKE_OVERRIDE
        else:
            strike, source = None, STRIKE_UNKNOWN
            warnings.append(
                f"Grant {h.grant_id} (issued {h.issue_date.isoformat()}, {start:,} shares) has "
                "no known strike price and is left out of the projections. Enter its strike "
                "in the grants table."
            )
        rows.append(
            UbsGrantRow(
                grant_id=h.grant_id,
                issue_date=h.issue_date,
                granted=h.granted,
                outstanding=h.outstanding,
                exercised_base_year=done,
                start_shares=start,
                strike=strike,
                strike_source=source,
                expiry_year=h.issue_date.year + EXPIRY_YEARS_AFTER_ISSUE,
            )
        )
    grants = tuple(
        StockGrant(
            year=r.issue_date.year,
            strike=r.strike,
            shares=r.start_shares,
            expiry_year=r.expiry_year,
            grant_id=r.grant_id,
        )
        for r in rows
        if r.strike is not None
    )
    return UbsGrantBuild(tuple(rows), grants, tuple(warnings), holdings.as_of)
