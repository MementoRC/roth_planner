"""Source-agnostic per-grant attribution of option exercises.

Two sources feed the same transient per-grant attributes on a
:class:`~models.ytd_income.YTDSnapshot`:

* the FinExtract option-exercise sync (``engine/portfolio_sync/exercises.py``)
  remaps its raw grant ids onto the household's with :func:`remap_grant_ids`
  and stashes them with :func:`stash_exercises`;
* the UBS per-order CSV import, whose stored orders are matched to grants by
  :func:`ubs_grant_exercises` and written by :func:`apply_ubs_grant_exercises`.

The per-grant keys are ``StockGrant.key()`` (the grant_id when set). The data
is household-wide: grants carry no owner, so it cannot say whose exercise it
was. Pure functions, no Streamlit, no I/O.
"""

from __future__ import annotations

import copy
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from engine.ubs_activity_csv import UbsActivityOrder, UbsExerciseLot
from models.exercise_schedule import ExerciseSchedule
from models.grants import StockGrant, aggregate_by_key
from models.household import Household
from models.ytd_income import YTDSnapshot

# A strike matches a lot's grant price within a cent.
_STRIKE_TOLERANCE = 0.01


def _normalize_grant_id(gid: str) -> str:
    """Normalize grant_id for tolerant matching: strip whitespace, uppercase, drop non-alphanumeric."""
    if not gid:
        return ""
    return "".join(ch for ch in str(gid).strip().upper() if ch.isalnum())


def _grant_id_substring_match(
    raw_norm: str, known_norm: dict[str, str]
) -> tuple[str | None, list[str]]:
    """Bidirectional substring match for grant_id prefix/suffix mismatches.

    Handles cases like UBS 'grant_number=123456' vs FinExtract
    'equity_awards.grant_id=N0000123456' (numeric core same, alpha-zero
    prefix differs). Matches the household grant_id whose normalized form
    contains (or is contained in) raw_norm, scoring candidates by the length
    of the KNOWN grant_id itself (``len(norm)``) so the genuinely longest
    household grant_id wins — NOT ``max(len(norm), len(raw_norm))``, which is
    constant across all candidates whenever raw_norm is the longer string
    (e.g. a custodian raw grant_number containing multiple known grant_ids as
    substrings) and so degenerates to picking whichever candidate is first in
    dict-iteration order (audit-0720 M7).

    Skips matches when EITHER side is shorter than 3 chars (too risky).

    Returns ``(matched_grant_id, ambiguous_grant_ids)``. ``matched_grant_id``
    is ``None`` when there is no match, OR when two-or-more DISTINCT
    household grant_ids genuinely tie for the longest match — that tie is
    real ambiguity, not a "longest match", so the caller must not silently
    attribute; ``ambiguous_grant_ids`` lists the tied candidates in that case
    so the caller can warn.
    """
    if not raw_norm or len(raw_norm) < 3:
        return None, []
    best_len = -1
    best_originals: list[str] = []
    for norm, original in known_norm.items():
        if not norm or len(norm) < 3:
            continue
        if raw_norm in norm or norm in raw_norm:
            score = len(norm)
            if score > best_len:
                best_len = score
                best_originals = [original]
            elif score == best_len and original not in best_originals:
                best_originals.append(original)
    if len(best_originals) == 1:
        return best_originals[0], []
    if len(best_originals) > 1:
        return None, best_originals
    return None, []


def known_grant_ids(grants: Iterable[StockGrant]) -> dict[str, str]:
    """Normalized grant_id -> household grant_id, for grants that carry one."""
    known: dict[str, str] = {}
    for g in grants:
        gid_val = getattr(g, "grant_id", None)
        if gid_val:
            known[_normalize_grant_id(str(gid_val))] = str(gid_val)
    return known


def resolve_grant_id(raw_gid: str, known_norm: dict[str, str]) -> tuple[str | None, list[str], str]:
    """Match a source's raw grant id to a household grant_id.

    Literal, then normalized, then bidirectional substring. Returns
    ``(household_gid | None, ambiguous_candidates, normalized_raw)``.
    """
    if raw_gid in known_norm.values():
        return raw_gid, [], _normalize_grant_id(raw_gid)
    norm = _normalize_grant_id(raw_gid)
    if norm and norm in known_norm:
        return known_norm[norm], [], norm
    matched, ambiguous = _grant_id_substring_match(norm, known_norm)
    return matched, ambiguous, norm


def remap_grant_ids(
    by_grant_id: Mapping[str, float], grants: Iterable[StockGrant], warnings: list[str]
) -> dict[str, float]:
    """Remap a source's by-grant-id spreads to household grant_id format where
    a tolerant match exists. Ambiguous or unmatched ids keep their raw key and
    append a warning to *warnings*."""
    known_norm = known_grant_ids(grants)
    remapped: dict[str, float] = {}
    for raw_gid, spread in by_grant_id.items():
        matched, ambiguous, norm = resolve_grant_id(raw_gid, known_norm)
        if matched:
            remapped[matched] = remapped.get(matched, 0.0) + spread
            continue
        remapped[raw_gid] = remapped.get(raw_gid, 0.0) + spread
        if ambiguous:
            # Two-or-more distinct household grant_ids genuinely tie for the
            # longest substring match — do NOT silently guess (audit-0720 M7).
            warnings.append(
                f"grant_id {raw_gid} ambiguously matches multiple household "
                f"grants {sorted(ambiguous)} (normalized: {norm}); not "
                "attributed to any single grant"
            )
        else:
            warnings.append(
                f"grant_id {raw_gid} not matched in household grants (normalized: {norm})"
            )
    return remapped


def stash_exercises(
    ytd: YTDSnapshot, by_grant: Mapping[str, float], sale_info: Mapping[str, object]
) -> None:
    """Stash per-grant spread and sale info as transient attributes on *ytd*
    (not dataclass fields, so save/load is unaffected)."""
    ytd._option_exercises_by_grant = dict(by_grant)  # type: ignore[attr-defined]  # noqa: SLF001
    ytd._option_exercises_sale_info = dict(sale_info)  # type: ignore[attr-defined]  # noqa: SLF001


@dataclass(frozen=True)
class GrantExercises:
    """Options exercised this tax year, per grant key (``StockGrant.key()``)."""

    dollars_by_grant: dict[str, float] = field(default_factory=dict)
    shares_by_grant: dict[str, int] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()

    @property
    def total_dollars(self) -> float:
        return sum(self.dollars_by_grant.values())

    def is_empty(self) -> bool:
        return not self.dollars_by_grant and not self.shares_by_grant


def _match_lot(
    lot: UbsExerciseLot, grants: Sequence[StockGrant], known_norm: dict[str, str]
) -> tuple[StockGrant | None, str]:
    """The one grant *lot* belongs to, or ``(None, reason)``.

    First the lot's grant number against ``grant_id`` (same tolerant rules as
    the FinExtract remap); when that finds nothing, the grant year and strike
    (within a cent). More than one candidate is never guessed at.
    """
    gid, ambiguous, _ = resolve_grant_id(lot.grant_number, known_norm)
    if gid:
        return next(g for g in grants if g.grant_id == gid), ""
    if ambiguous:
        return None, f"its grant number matches several grants {sorted(ambiguous)}"
    candidates = [
        g
        for g in grants
        if g.year == lot.grant_date.year and abs(g.strike - lot.grant_price) <= _STRIKE_TOLERANCE
    ]
    if len(candidates) == 1:
        return candidates[0], ""
    if candidates:
        return None, f"{len(candidates)} grants share its grant year and strike"
    return None, "no grant has its grant number, or its grant year and strike"


def ubs_grant_exercises(
    orders: Sequence[UbsActivityOrder], grants: Sequence[StockGrant], tax_year: int
) -> GrantExercises:
    """Per-grant dollars (bargain element) and shares exercised in *tax_year*
    according to the stored UBS *orders*.

    A lot that matches no grant, or more than one, is left out of the per-grant
    figures and named in a warning -- never dropped silently.
    """
    lots = aggregate_by_key(list(grants))
    known_norm = known_grant_ids(lots)
    dollars: dict[str, float] = {}
    shares: dict[str, int] = {}
    warnings: list[str] = []
    for order in orders:
        if order.execution_date.year != tax_year:
            continue
        for lot in order.lots:
            grant, reason = _match_lot(lot, lots, known_norm)
            if grant is None:
                warnings.append(
                    f"UBS order {order.reference_number}, grant {lot.grant_number} "
                    f"({lot.grant_date.isoformat()}, strike {lot.grant_price:g}): "
                    f"{lot.execution_quantity:,} shares not applied to any grant -- {reason}."
                )
                continue
            key = grant.key()
            dollars[key] = dollars.get(key, 0.0) + lot.bargain_element
            shares[key] = shares.get(key, 0) + lot.execution_quantity
    return GrantExercises(dollars, shares, tuple(warnings))


def apply_ubs_grant_exercises(
    ytd: YTDSnapshot, orders: Sequence[UbsActivityOrder], grants: Sequence[StockGrant]
) -> GrantExercises:
    """ASSIGN the UBS per-grant data onto *ytd*'s transient attributes,
    replacing (never merging with) any FinExtract data. Leaves *ytd* alone
    when no stored order falls in its tax year. Returns what was assigned."""
    result = ubs_grant_exercises(orders, grants, ytd.tax_year)
    if any(o.execution_date.year == ytd.tax_year for o in orders):
        ytd._option_exercises_by_grant = dict(result.dollars_by_grant)  # type: ignore[attr-defined]  # noqa: SLF001
        ytd._option_exercised_shares_by_grant = dict(result.shares_by_grant)  # type: ignore[attr-defined]  # noqa: SLF001
    return result


def scheduled_shares(cells: Mapping[int, int], base_year: int, exercised: int) -> int:
    """Shares a grant's schedule uses in total, with the base year at least the
    *exercised* shares (already gone this year, scheduled or not)."""
    base_cell = cells.get(base_year, 0)
    return sum(cells.values()) - base_cell + max(base_cell, exercised)


def household_with_exercised(hh: Household, exercised: GrantExercises) -> Household:
    """*hh* with its hold-to-expiration default schedule net of the shares
    already exercised this year (a shallow copy; *hh* itself is untouched).

    Each grant that expires after the base year keeps ``shares - exercised``
    for its expiry year, and the exercised shares sit in the base year, so
    the income lands in the year it was realized and the expiry deadline no
    longer forces shares that are already gone. Grants expiring in the base
    year keep their full shares (the exercised ones are part of that lump).
    A household with a saved schedule is returned as is: the saved grid is
    the user's own plan.
    """
    if not exercised.shares_by_grant or (
        hh.exercise_schedule is not None and not hh.exercise_schedule.is_empty()
    ):
        return hh
    base = hh.base_year
    seeded = ExerciseSchedule()
    for g in aggregate_by_key(hh.grants):
        if g.expiry_year < base:
            continue
        key = g.key()
        done = max(min(exercised.shares_by_grant.get(key, 0), g.shares), 0)
        left = g.shares if g.expiry_year == base else g.shares - done
        if left > 0:
            seeded.set_shares(key, g.expiry_year, left)
            seeded.set_price(g.expiry_year, hh.projected_stock_price(g.expiry_year))
        if done > 0 and g.expiry_year != base:
            seeded.set_shares(key, base, done)
            seeded.set_price(base, hh.projected_stock_price(base))
    out = copy.copy(hh)
    out.exercise_schedule = seeded
    return out


def exercises_from_ytd(ytd: YTDSnapshot | None) -> GrantExercises:
    """The per-grant exercised dollars/shares carried on *ytd* (empty when none)."""
    if ytd is None:
        return GrantExercises()
    dollars = getattr(ytd, "_option_exercises_by_grant", None) or {}
    shares = getattr(ytd, "_option_exercised_shares_by_grant", None) or {}
    return GrantExercises(
        {str(k): float(v) for k, v in dollars.items()},
        {str(k): int(v) for k, v in shares.items()},
    )
