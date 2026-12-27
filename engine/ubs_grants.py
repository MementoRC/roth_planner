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
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from engine.data_sources.resolver import GRANTS_KEY
from engine.option_exercise_attribution import (
    GrantRef,
    _normalize_grant_id,
    match_lot_to_grant,
    resolve_grant_id,
    strikes_match,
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
_MAX_PASSES = 10  # cap on the attribution fixed-point iteration (it shrinks, so it converges)
_NO_CONVERGENCE_WARNING = (
    "The exercise orders could not be attributed to the grants consistently, so no exercised "
    "shares were added to the start-of-year shares; their income still counts as unattributed."
)
_CENT = Decimal("0.01")
_DERIVED_TOLERANCE = _CENT  # strikes within a cent of each other agree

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


def _latest_strike(lots: Mapping[float, date] | None) -> float | None:
    return max(lots.items(), key=lambda item: item[1])[0] if lots else None


@dataclass
class _Scan:
    """What the lots say: per grant ID the base-year shares already out of
    Outstanding, the strikes seen on ID-matched lots (strike -> latest execution
    date), and the warnings raised."""

    exercised: dict[str, int]
    strikes: dict[str, dict[float, date]]
    warnings: list[str]


def _final_strikes(
    grants: Sequence[UbsHoldingsGrant],
    strikes: Mapping[str, Mapping[float, date]],
    overrides: Mapping[str, float],
    derived: Mapping[str, float | None],
) -> dict[str, float]:
    """Per grant ID the strike that will be used: lot > saved entry > derived."""
    final: dict[str, float] = {}
    for h in grants:
        lot = _latest_strike(strikes.get(h.grant_id))
        pick = lot if lot is not None else (overrides.get(h.grant_id, 0.0) or derived[h.grant_id])
        if pick:
            final[h.grant_id] = float(pick)
    return final


def _scan_lots(
    grants: Sequence[UbsHoldingsGrant],
    orders: Sequence[UbsActivityOrder],
    base_year: int,
    as_of: date | None,
    overrides: Mapping[str, float],
    derived: Mapping[str, float | None],
) -> _Scan:
    """Attribute every lot over the eligible *grants* (see ``build_ubs_grants``).

    Lots are matched by grant number first; those strikes are then FROZEN with
    the saved entries and derived strikes (lot > entry > derived). Only after
    that does the shared rule ``match_lot_to_grant`` place the remaining
    in-year lots by grant year and frozen strike, so matching never changes a
    strike, and the start-of-year shares agree with the exercise netting.
    """
    scan = _Scan({}, {}, [])
    known = {_normalize_grant_id(g.grant_id): g.grant_id for g in grants}
    unmatched: set[str] = set()
    late: set[str] = set()

    def add_shares(gid: str, order: UbsActivityOrder, lot: UbsExerciseLot) -> None:
        if order.execution_date.year != base_year:
            return
        if as_of is not None and order.execution_date > as_of:
            if gid not in late:
                late.add(gid)
                scan.warnings.append(
                    f"Grant {gid}: exercised after the holdings as-of date "
                    f"{as_of.isoformat()} (order {order.reference_number}); those shares "
                    "are not in Outstanding, so they are not added to the start-of-year shares."
                )
            return
        scan.exercised[gid] = scan.exercised.get(gid, 0) + lot.execution_quantity

    rest: list[tuple[UbsActivityOrder, UbsExerciseLot]] = []
    for order in orders:
        for lot in order.lots:
            gid, ambiguous, _ = resolve_grant_id(lot.grant_number, known)
            if gid is None or ambiguous:
                rest.append((order, lot))
                continue
            seen = scan.strikes.setdefault(gid, {})
            price = round(lot.grant_price, 4)
            seen[price] = max(order.execution_date, seen.get(price, order.execution_date))
            add_shares(gid, order, lot)

    final = _final_strikes(grants, scan.strikes, overrides, derived)
    refs = [
        GrantRef(h.grant_id, h.issue_date.year, final[h.grant_id])
        for h in grants
        if h.grant_id in final
    ]
    for order, lot in rest:
        if order.execution_date.year != base_year:
            continue
        key, _ = match_lot_to_grant(lot, refs, known)
        if key is not None:
            add_shares(key, order, lot)
        elif lot.grant_number not in unmatched:
            unmatched.add(lot.grant_number)
            scan.warnings.append(
                f"UBS order {order.reference_number}: grant {lot.grant_number} is not "
                "in the holdings file, so its exercised shares start no grant."
            )
    return scan


def _merge_repeated_ids(
    rows: Sequence[UbsHoldingsGrant], warnings: list[str]
) -> tuple[list[UbsHoldingsGrant], dict[str, float | None]]:
    """One grant per grant ID (rows repeated across blocks are summed) plus its
    derived strike. Rows of one ID that disagree on the issue date or the
    derived strike are left out with a warning."""
    groups: dict[str, list[UbsHoldingsGrant]] = {}
    for h in rows:
        groups.setdefault(h.grant_id, []).append(h)
    merged: list[UbsHoldingsGrant] = []
    derived: dict[str, float | None] = {}
    for gid, group in groups.items():
        if len({h.issue_date for h in group}) > 1:
            warnings.append(
                f"Grant {gid} appears more than once with a different issue date; it is left out."
            )
            continue
        strikes = {s for s in (derive_strike(h) for h in group) if s is not None}
        if strikes and not strikes_match(min(strikes), max(strikes)):
            warnings.append(
                f"Grant {gid} appears more than once with conflicting strikes implied by the "
                "holdings values; the holdings-implied strike is not used."
            )
            strikes = set()
        derived[gid] = min(strikes) if strikes else None
        if len(group) == 1:
            merged.append(group[0])
            continue
        merged.append(
            replace(
                group[0],
                granted=sum(h.granted for h in group),
                outstanding=sum(h.outstanding for h in group),
                todays_value=None,
                available_value=None,
            )
        )
    return merged, derived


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


def _dec(amount: float) -> Decimal:
    return Decimal(str(amount))


def derive_strike(h: UbsHoldingsGrant) -> float | None:
    """The strike implied by the holdings value: P - Today's Value / Outstanding.

    Today's Value is Outstanding x (P - strike) for the row's own header price P.
    (Available Value covers only the vested part, so it is never used.) Rounded to
    the cent, then None unless Outstanding and the value are positive and the
    rounded strike lies strictly between 0 and P.
    """
    value, price = h.todays_value, h.price
    if price is None or price <= 0 or h.outstanding <= 0 or value is None or value <= 0:
        return None
    try:
        strike = (_dec(price) - _dec(value) / h.outstanding).quantize(_CENT, ROUND_HALF_UP)
    except (InvalidOperation, ValueError, OverflowError):
        return None  # oversized or non-finite input: no strike, never an exception
    return float(strike) if 0 < strike < _dec(price) else None


def _differs(a: float, b: float) -> bool:
    """True when two money amounts differ by MORE than one cent (exact decimal compare)."""
    return abs(_dec(a) - _dec(b)) > _DERIVED_TOLERANCE


def _strike_warnings(
    grant_id: str,
    lot: float | None,
    override: float,
    derived: float | None,
    warnings: list[str],
) -> None:
    """Warn about every pair of strike sources that disagree, whichever one wins."""
    if lot is not None and override > 0 and _differs(override, lot):
        warnings.append(
            f"Grant {grant_id}: the saved strike {override:g} differs from the "
            f"strike {lot:g} on its exercise lots; the lot strike is used."
        )
    if derived is None:
        return
    if lot is not None and _differs(lot, derived):
        warnings.append(
            f"Grant {grant_id}: the strike {lot:g} on its exercise lots differs from "
            f"the strike {derived:g} implied by the holdings value; the lot strike is used."
        )
    if override > 0 and _differs(override, derived):
        used = "the lot strike is used" if lot is not None else "your entry is used"
        warnings.append(
            f"Grant {grant_id}: your saved strike {override:g} differs from the strike "
            f"{derived:g} implied by the holdings value; {used}."
        )


def _pick_strike(
    h: UbsHoldingsGrant,
    lot_strikes: Mapping[float, date] | None,
    overrides: Mapping[str, float],
    warnings: list[str],
    derived: float | None = None,
) -> tuple[float | None, str]:
    override = overrides.get(h.grant_id, 0.0)
    lot: float | None = None
    if lot_strikes:
        if len(lot_strikes) > 1:
            warnings.append(
                f"Grant {h.grant_id}: lots show different strikes {sorted(lot_strikes)}; "
                "the most recent lot's strike is used."
            )
        lot = max(lot_strikes.items(), key=lambda item: item[1])[0]
    _strike_warnings(h.grant_id, lot, override, derived, warnings)
    if lot is not None:
        return lot, STRIKE_LOTS
    if override > 0:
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
    merged, derived = _merge_repeated_ids(holdings.grants, warnings)
    live: list[UbsHoldingsGrant] = []
    for h in merged:
        expiry = h.issue_date.year + EXPIRY_YEARS_AFTER_ISSUE
        if expiry >= base_year:
            live.append(h)
        elif h.outstanding > 0:
            warnings.append(
                f"Grant {h.grant_id} (issued {h.issue_date.isoformat()}) expired in {expiry}, "
                f"before {base_year}; it is left out."
            )

    # ONE attribution, over the grants the exercise netting will see: live,
    # deduplicated, with shares and a strike. Repeat (freeze strikes -> attribute ->
    # drop the grants left with no shares or no strike) until the candidate set
    # equals the emitted grants, so a grant the netting cannot see never claims
    # (or blocks) a lot. The set only shrinks, so this converges; the cap is a
    # fail-safe that moves no shares and says so.
    def scan_over(grants: Sequence[UbsHoldingsGrant]) -> _Scan:
        return _scan_lots(grants, orders, base_year, holdings.as_of, strike_overrides, derived)

    candidates = live
    scan = scan_over(candidates)
    for _ in range(_MAX_PASSES):
        final = _final_strikes(candidates, scan.strikes, strike_overrides, derived)
        eligible = [
            h
            for h in candidates
            if h.grant_id in final and h.outstanding + scan.exercised.get(h.grant_id, 0) > 0
        ]
        if len(eligible) == len(candidates):
            break
        candidates = eligible
        scan = scan_over(candidates)
    else:
        scan = _Scan({}, scan.strikes, [*scan.warnings, _NO_CONVERGENCE_WARNING])
    warnings.extend(scan.warnings)
    exercised, strikes = scan.exercised, scan.strikes

    rows: list[UbsGrantRow] = []
    kept: list[UbsHoldingsGrant] = []
    for h in live:
        done = exercised.get(h.grant_id, 0)
        start = h.outstanding + done
        expiry = h.issue_date.year + EXPIRY_YEARS_AFTER_ISSUE
        if start <= 0:
            continue
        kept.append(h)
        strike, source = _pick_strike(
            h, strikes.get(h.grant_id), strike_overrides, warnings, derived[h.grant_id]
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
