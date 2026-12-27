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

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal

from engine.ubs_activity_csv import UbsActivityOrder, UbsExerciseLot
from models.grants import StockGrant, aggregate_by_key
from models.household import Household
from models.ytd_income import YTDSnapshot

# A strike matches a lot's grant price within a cent (inclusive).
_STRIKE_TOLERANCE = Decimal("0.01")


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
    # Bargain dollars of lots no single grant could be matched to: base-year
    # option income that belongs to no grant (a household-level floor).
    unattributed_dollars: float = 0.0

    @property
    def total_dollars(self) -> float:
        """Dollars attributed to grants (not the unattributed ones)."""
        return sum(self.dollars_by_grant.values())

    @property
    def all_dollars(self) -> float:
        return self.total_dollars + self.unattributed_dollars

    def is_empty(self) -> bool:
        return (
            not self.dollars_by_grant and not self.shares_by_grant and not self.unattributed_dollars
        )


def strikes_match(a: float, b: float) -> bool:
    """True when two strikes are within one cent (inclusive), compared in Decimal."""
    return abs(Decimal(str(a)) - Decimal(str(b))) <= _STRIKE_TOLERANCE


def match_lot_to_grant(lot: UbsExerciseLot, grant_ids: Iterable[str]) -> tuple[str | None, str]:
    """The grant ID *lot* belongs to, or ``(None, reason)``.

    THE UBS attribution rule, shared by the holdings build (start-of-year shares)
    and the exercise netting: the lot's grant number must EQUAL a grant's ID
    (surrounding whitespace aside). No substring, no normalisation, no case
    folding and no year/strike fallback -- a near miss is unattributed.
    """
    number = lot.grant_number.strip()
    for gid in grant_ids:
        if number and gid.strip() == number:
            return gid, ""
    return None, "no grant has this exact grant number"


def ubs_grant_exercises(
    orders: Sequence[UbsActivityOrder], grants: Sequence[StockGrant], tax_year: int
) -> GrantExercises:
    """Per-grant dollars (bargain element) and shares exercised in *tax_year*
    according to the stored UBS *orders*.

    A lot that matches no grant, or more than one, is left out of the per-grant
    figures and named in a warning -- never dropped silently.
    """
    lots = aggregate_by_key(list(grants))
    grant_ids = [g.grant_id for g in lots if g.grant_id]
    strikes_by_key = {g.key(): g.strike for g in lots}
    dollars: dict[str, float] = {}
    shares: dict[str, int] = {}
    warnings: list[str] = []
    unattributed = 0.0
    for order in orders:
        if order.execution_date.year != tax_year:
            continue
        for lot in order.lots:
            key, reason = match_lot_to_grant(lot, grant_ids)
            # An underwater lot (sold below its strike) has no negative income:
            # it must never reduce the year's other option income.
            income = max(lot.bargain_element, 0.0)
            if key is not None and lot.grant_price <= 0:
                # A zero/negative lot price would overstate the spread: use the
                # grant's own resolved strike instead (no strike, no income).
                strike = strikes_by_key.get(key, 0.0)
                income = (
                    max(lot.gross_proceeds - strike * lot.execution_quantity, 0.0)
                    if strike > 0
                    else 0.0
                )
                if strike <= 0:
                    warnings.append(
                        f"UBS order {order.reference_number}, grant {lot.grant_number}: the lot "
                        "has no valid price and the grant has no valid strike, so its "
                        f"{lot.execution_quantity:,} shares are counted but no income."
                    )
            if key is None:
                unattributed += income
                warnings.append(
                    f"UBS order {order.reference_number}, grant {lot.grant_number} "
                    f"({lot.grant_date.isoformat()}, strike {lot.grant_price:g}): "
                    f"{lot.execution_quantity:,} shares not applied to any grant -- {reason}. "
                    f"Its {income:,.2f} of income still counts in {tax_year}."
                )
                continue
            dollars[key] = dollars.get(key, 0.0) + income
            shares[key] = shares.get(key, 0) + lot.execution_quantity
    for grant in lots:
        done = shares.get(grant.key(), 0)
        if done > grant.shares:
            warnings.append(
                f"UBS exercises for grant {grant.key()} total {done:,} shares, more than the "
                f"{grant.shares:,} shares held; only {grant.shares:,} are subtracted."
            )
    return GrantExercises(dollars, shares, tuple(warnings), unattributed)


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
    """*hh* whose ``effective_schedule()`` -- default or saved -- is net of
    the options already exercised this year (a shallow copy; *hh* and its
    saved schedule are untouched). See ``ExerciseSchedule.net_of_exercised``
    for the rule. Returned as is when there is nothing exercised."""
    if exercised.is_empty():
        return hh
    return hh.with_exercised(
        exercised.shares_by_grant, exercised.dollars_by_grant, exercised.unattributed_dollars
    )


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
