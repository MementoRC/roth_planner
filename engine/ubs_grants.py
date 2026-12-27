"""Option grants from the UBS holdings export, the per-order lots and manual strikes.

``StockGrant.shares`` holds the shares held at the START of the base year:
the holdings' Outstanding (as of the export) PLUS the base-year shares already
out of that Outstanding, i.e. exercised on or before the as-of date. The
Option Exercises netting subtracts ALL base-year exercised shares again, so a
lot executed AFTER the as-of date (never in Outstanding) is correctly left out
of the start shares: start - exercised = Outstanding - post-as-of lots.

Strike: a stored lot's grant price for that grant ID (the most recent lot when
they differ), else the manual override, else the strike derived from the
holdings value (P - Today's Value / Outstanding), else unknown -- a grant with an unknown
strike is left out of the projection grants and named in a warning. Expiry is
derived: issue year + 10; a grant already expired before the base year is
dropped with a warning.

Outstanding is ASSUMED vested and exercisable: Type and Status are checked
against small allow-lists and anything else is warned about, never guessed.

Pure functions, no Streamlit, no I/O.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime

from engine.data_sources.resolver import GRANTS_KEY
from engine.option_exercise_attribution import (
    _STRIKE_TOLERANCE,
    _normalize_grant_id,
    resolve_grant_id,
)
from engine.ubs_activity_csv import UbsActivityOrder, UbsExerciseLot
from engine.ubs_holdings_csv import UbsHoldings, UbsHoldingsGrant
from models.grants import StockGrant
from models.sourced import Provenance, Source, SourcedList

EXPIRY_YEARS_AFTER_ISSUE = 10
EXPIRY_LABEL = "derived (issue + 10 yrs)"
VESTED_CAPTION = "Outstanding is assumed vested and exercisable."

STRIKE_LOTS = "exercise order"
STRIKE_OVERRIDE = "your entry"
STRIKE_DERIVED = "derived from holdings value"
STRIKE_UNKNOWN = "unknown"
_DERIVED_TOLERANCE = 0.01  # a derived strike this close to another source is a match

# Normalized (upper-case alphanumerics) Status values read as exercisable, and
# Type prefixes read as non-qualified options. Anything else is warned about.
EXERCISABLE_STATUSES = frozenset(
    {"VESTED", "EXERCISABLE", "VESTEDEXERCISABLE", "FULLYVESTED", "ACCEPTED"}
)
NQO_TYPE_PREFIXES = ("NQ", "NONQUAL", "NONSTAT")

NO_HOLDINGS_WARNING = "Import your UBS holdings CSV so this year's exercises are counted correctly."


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


def holdings_provenance(as_of: date | None) -> Provenance:
    """Provenance of grants built from a holdings import (a parsed document)."""
    when = datetime.combine(as_of, datetime.min.time()) if as_of else datetime.now()
    detail = f"UBS holdings CSV (as of {as_of.isoformat()})" if as_of else "UBS holdings CSV"
    return Provenance(Source.PDF, when, detail)


def sourced_grants(build: UbsGrantBuild) -> SourcedList:
    """The build's projection grants, each stamped with the holdings provenance."""
    prov = holdings_provenance(build.as_of)
    return SourcedList(list(build.grants), [prov] * len(build.grants))


def without_grants_review(pending: Iterable[str], build: UbsGrantBuild | None) -> set[str]:
    """*pending* review keys minus grants when a holdings import supplies them."""
    keys = set(pending)
    if build is not None:
        keys.discard(GRANTS_KEY)
    return keys


def _normalized(value: str) -> str:
    return "".join(ch for ch in value.upper() if ch.isalnum())


def _holdings_grant_id(
    lot: UbsExerciseLot,
    holdings: UbsHoldings,
    known: dict[str, str],
    overrides: Mapping[str, float],
) -> str | None:
    """The holdings grant a lot belongs to: its grant number first, then (as in
    the exercise attribution) the grant year and strike. The holdings carry no
    strike, so only a saved strike can stand in for it; more than one candidate
    is never guessed at."""
    gid, ambiguous, _ = resolve_grant_id(lot.grant_number, known)
    if gid or ambiguous:
        return gid
    candidates = [
        h.grant_id
        for h in holdings.grants
        if h.issue_date.year == lot.grant_date.year
        and overrides.get(h.grant_id, 0.0) > 0
        and abs(overrides[h.grant_id] - lot.grant_price) <= _STRIKE_TOLERANCE
    ]
    return candidates[0] if len(candidates) == 1 else None


def _scan_lots(
    holdings: UbsHoldings,
    orders: Sequence[UbsActivityOrder],
    base_year: int,
    warnings: list[str],
    overrides: Mapping[str, float] | None = None,
) -> tuple[dict[str, int], dict[str, dict[float, date]]]:
    """Per grant ID: base-year shares already out of Outstanding, and the
    strikes seen on lots (strike -> latest execution date)."""
    overrides = overrides or {}
    known = {_normalize_grant_id(g.grant_id): g.grant_id for g in holdings.grants}
    as_of = holdings.as_of
    exercised: dict[str, int] = {}
    strikes: dict[str, dict[float, date]] = {}
    unmatched: set[str] = set()
    late: set[str] = set()
    for order in orders:
        in_year = order.execution_date.year == base_year
        for lot in order.lots:
            gid = _holdings_grant_id(lot, holdings, known, overrides)
            if gid is None:
                if in_year and lot.grant_number not in unmatched:
                    unmatched.add(lot.grant_number)
                    warnings.append(
                        f"UBS order {order.reference_number}: grant {lot.grant_number} is not "
                        "in the holdings file, so its exercised shares start no grant."
                    )
                continue
            seen = strikes.setdefault(gid, {})
            price = round(lot.grant_price, 4)
            seen[price] = max(order.execution_date, seen.get(price, order.execution_date))
            if not in_year:
                continue
            if as_of is not None and order.execution_date > as_of:
                if gid not in late:
                    late.add(gid)
                    warnings.append(
                        f"Grant {gid}: exercised after the holdings as-of date "
                        f"{as_of.isoformat()} (order {order.reference_number}); those shares "
                        "are not in Outstanding, so they are not added to the start-of-year shares."
                    )
                continue
            exercised[gid] = exercised.get(gid, 0) + lot.execution_quantity
    return exercised, strikes


def _type_status_warnings(rows: Iterable[UbsHoldingsGrant]) -> list[str]:
    """One warning per distinct unrecognised Type / Status value, naming its grants."""
    bad_types: dict[str, list[str]] = {}
    bad_statuses: dict[str, list[str]] = {}
    for h in rows:
        if not _normalized(h.award_type).startswith(NQO_TYPE_PREFIXES):
            bad_types.setdefault(h.award_type, []).append(h.grant_id)
        if _normalized(h.status) not in EXERCISABLE_STATUSES:
            bad_statuses.setdefault(h.status, []).append(h.grant_id)
    out = [
        f"Type {value or '(blank)'!r} is not a recognised non-qualified option type "
        f"(grants {', '.join(ids)}); treated as NQO anyway."
        for value, ids in bad_types.items()
    ]
    out += [
        f"Status {value or '(blank)'!r} is not a recognised vested/exercisable status "
        f"(grants {', '.join(ids)}); Outstanding is assumed exercisable."
        for value, ids in bad_statuses.items()
    ]
    return out


def derive_strike(h: UbsHoldingsGrant, price: float | None) -> float | None:
    """The strike implied by the holdings value: P - value / Outstanding, to the cent.

    Today's Value is Outstanding x (P - strike); Available Value stands in when
    Today's is empty. None unless Outstanding and the value are positive and the
    result lies strictly between 0 and P.
    """
    value = h.todays_value if h.todays_value is not None else h.available_value
    if price is None or price <= 0 or h.outstanding <= 0 or value is None or value <= 0:
        return None
    derived = price - value / h.outstanding
    return round(derived, 2) if 0 < derived < price else None


def _pick_strike(
    h: UbsHoldingsGrant,
    lot_strikes: Mapping[float, date] | None,
    overrides: Mapping[str, float],
    warnings: list[str],
    derived: float | None = None,
) -> tuple[float | None, str]:
    override = overrides.get(h.grant_id, 0.0)
    if lot_strikes:
        if len(lot_strikes) > 1:
            warnings.append(
                f"Grant {h.grant_id}: lots show different strikes {sorted(lot_strikes)}; "
                "the most recent lot's strike is used."
            )
        strike = max(lot_strikes.items(), key=lambda item: item[1])[0]
        if override > 0 and abs(override - strike) > 0.005:
            warnings.append(
                f"Grant {h.grant_id}: the saved strike {override:g} differs from the "
                f"strike {strike:g} on its exercise lots; the lot strike is used."
            )
        if derived is not None and abs(derived - strike) > _DERIVED_TOLERANCE:
            warnings.append(
                f"Grant {h.grant_id}: the strike {strike:g} on its exercise lots differs from "
                f"the strike {derived:g} implied by the holdings value; the lot strike is used."
            )
        return strike, STRIKE_LOTS
    if override > 0:
        if derived is not None and abs(derived - override) > _DERIVED_TOLERANCE:
            warnings.append(
                f"Grant {h.grant_id}: your saved strike {override:g} differs from the strike "
                f"{derived:g} implied by the holdings value; your entry is used."
            )
        return float(override), STRIKE_OVERRIDE
    if derived is not None:
        return derived, STRIKE_DERIVED
    return None, STRIKE_UNKNOWN


def build_ubs_grants(
    holdings: UbsHoldings,
    orders: Sequence[UbsActivityOrder],
    strike_overrides: Mapping[str, float],
    base_year: int,
) -> UbsGrantBuild:
    """Turn *holdings* into grants for *base_year* (see the module docstring)."""
    warnings: list[str] = []
    if holdings.as_of is None:
        warnings.append(
            "The holdings as-of date is unknown, so the start-of-year share arithmetic is "
            "UNVERIFIED: every base-year exercise is assumed to be out of Outstanding already."
        )
    elif holdings.as_of.year < base_year:
        warnings.append(
            f"The holdings export is dated {holdings.as_of.isoformat()}, before {base_year}: "
            "exercises made since then are not in its Outstanding, so the share counts are "
            f"stale. Import a holdings export from {base_year}."
        )
    exercised, strikes = _scan_lots(holdings, orders, base_year, warnings, strike_overrides)

    rows: list[UbsGrantRow] = []
    kept: list[UbsHoldingsGrant] = []
    for h in holdings.grants:
        done = exercised.get(h.grant_id, 0)
        start = h.outstanding + done
        expiry = h.issue_date.year + EXPIRY_YEARS_AFTER_ISSUE
        if start <= 0:
            continue
        if expiry < base_year:
            warnings.append(
                f"Grant {h.grant_id} (issued {h.issue_date.isoformat()}) expired in {expiry}, "
                f"before {base_year}; it is left out."
            )
            continue
        kept.append(h)
        derived = derive_strike(h, holdings.price)
        strike, source = _pick_strike(
            h, strikes.get(h.grant_id), strike_overrides, warnings, derived
        )
        if strike is None:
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
                expiry_year=expiry,
            )
        )
    warnings.extend(_type_status_warnings(kept))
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
