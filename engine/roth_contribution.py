"""Direct Roth IRA contribution rules and the per-year allowance (IRC §408A(c), §219).

The tables, CPI indexing and phase-out math live here so the Roth Eligibility
page and Income Control share one source of truth. NO Streamlit imports.

Roth MAGI for a projected year (IRC §408A(c)(3)(B)(i)) is the year's AGI-based
MAGI EXCLUDING that year's Roth conversion. It starts from ``YearResult.magi``
(AGI + tax-exempt interest, taxable SS, option exercises, IRA distributions,
dividends, realized gains) and removes: the planned conversions (remaining
``your_conversion`` + ``spouse_conversion``), the conversions already done this
year (YTD) and the YTD tax-exempt interest (muni interest is not AGI). The
Roth Eligibility page does the same from a 1040 AGI less conversions. Foreign
earned income exclusion is not modelled (the projection has none).

Compensation (§219(f)(1)) = wages + net self-employment income + option-exercise
(W-2) income. Wages are each person's projected part-time wages (engine/earnings.py)
plus, in the base year, the YTD wages; 1099-NEC comes from the YTD snapshot (base
year only) and option income from the exercise schedule. Grants carry no owner,
so forecast option income is attributed to "you" except the realized YTD
exercises, which follow their owner. Unattributed YTD wages/NEC are likewise
attributed to "you".
"""

from __future__ import annotations

from dataclasses import dataclass

from engine.earnings import owned_ytd
from engine.room_lines import living_flags
from engine.scenario_types import YearResult
from engine.tax_indexing import DEFAULT_CPI, index_value_floor, index_value_nearest
from models.household import Household
from models.ytd_income import YTDSnapshot

# Per-year IRA contribution limits.
# 2025 source: IRS Notice 2024-80.
# 2026 source: IRS IR-2025-111 / Notice 2025-67 (Nov 13 2025).
CONTRIB_LIMIT_BY_YEAR: dict[int, int] = {
    2025: 7_000,
    2026: 7_500,
}
CATCHUP_50_BY_YEAR: dict[int, int] = {
    2025: 1_000,  # total 50+ = $8,000
    2026: 1_100,  # total 50+ = $8,600
}

# Roth MAGI phase-out by tax year.
ROTH_PHASEOUT_BY_YEAR: dict[int, dict[str, tuple[int, int]]] = {
    2025: {
        "MFJ": (236_000, 246_000),
        "Single": (150_000, 165_000),
    },
    2026: {
        "MFJ": (242_000, 252_000),
        "Single": (153_000, 168_000),
    },
}

CATCHUP_AGE = 50
REASON_PHASEOUT = "income above phase-out"
REASON_NO_EARNED_INCOME = "no earned income"


def indexed_phaseout(base: tuple[int, int], tax_year: int, cpi: float) -> tuple[float, float]:
    """Index a phase-out range past 2026: the threshold is rounded to the nearest
    $1,000 and the statutory width stays fixed (IRC §408A(c)(3)(A), §219(g)(3)(B));
    only the starting threshold is inflation-adjusted, never the width."""
    low, high = base
    new_low = index_value_nearest(float(low), tax_year, cpi, 1_000.0)
    return (new_low, new_low + (high - low))


def contrib_limit_for_year(tax_year: int, cpi: float = DEFAULT_CPI) -> float:
    """Roth/IRA elective contribution limit (IRC §219(b)(5)). Exact for published years;
    past 2026 the CPI increase is rounded DOWN to a multiple of $500 (§219(b)(5)(C))."""
    if tax_year in CONTRIB_LIMIT_BY_YEAR:
        return CONTRIB_LIMIT_BY_YEAR[tax_year]
    if tax_year > 2026:
        return index_value_floor(CONTRIB_LIMIT_BY_YEAR[2026], tax_year, cpi, 500.0)
    return CONTRIB_LIMIT_BY_YEAR[min(CONTRIB_LIMIT_BY_YEAR)]


def catchup_50_for_year(tax_year: int, cpi: float = DEFAULT_CPI) -> float:
    """Age-50 IRA catch-up (IRC §219(b)(5)(B)). Exact for published years; past 2026
    the CPI increase is rounded DOWN to a multiple of $100 (§219(b)(5)(C)(ii))."""
    if tax_year in CATCHUP_50_BY_YEAR:
        return CATCHUP_50_BY_YEAR[tax_year]
    if tax_year > 2026:
        return index_value_floor(CATCHUP_50_BY_YEAR[2026], tax_year, cpi, 100.0)
    return CATCHUP_50_BY_YEAR[min(CATCHUP_50_BY_YEAR)]


def roth_phaseout_for_year(
    tax_year: int, filing_status: str, cpi: float = DEFAULT_CPI
) -> tuple[float, float]:
    """Roth contribution MAGI phase-out range (IRC §408A(c)(3)). Exact for published years;
    past 2026 the threshold is CPI-indexed and rounded to $1,000 with a fixed width
    ($10,000 MFJ / $15,000 single)."""
    if tax_year in ROTH_PHASEOUT_BY_YEAR:
        low, high = ROTH_PHASEOUT_BY_YEAR[tax_year][filing_status]
        return (float(low), float(high))
    if tax_year > 2026:
        return indexed_phaseout(ROTH_PHASEOUT_BY_YEAR[2026][filing_status], tax_year, cpi)
    low, high = ROTH_PHASEOUT_BY_YEAR[min(ROTH_PHASEOUT_BY_YEAR)][filing_status]
    return (float(low), float(high))


def round_up_to_10(amount: float) -> float:
    """Round *amount* UP to the next multiple of $10, float-safe.

    The amount is first rounded to whole cents, so float noise just above an
    exact multiple of $10 (e.g. 3000.0000000000005) cannot add an extra $10;
    the ceiling is then taken in integer cents.
    """
    cents = round(amount * 100)
    return float(-(-cents // 1_000) * 10)


def phase_out(magi: float, lower: float, upper: float, limit: float) -> float:
    """Reduce limit linearly between lower and upper MAGI thresholds.

    Rounding per IRS Pub 590-A worksheet:
    - Round UP to the next $10 (not banker's round), see round_up_to_10.
    - If the result is positive but less than $200, raise it to $200 (minimum floor).
    - A fully-phased-out result of $0.0 stays $0 (floor does not apply).
    """
    if magi <= lower:
        return limit
    if magi >= upper:
        return 0.0
    rounded = round_up_to_10(limit * (upper - magi) / (upper - lower))
    # Apply $200 floor only for a positive (partially-phased-out) result.
    if 0 < rounded < 200:
        rounded = 200.0
    return rounded


def roth_allowed(
    magi: float,
    lower: float,
    upper: float,
    limit: float,
    remaining: float,
) -> float:
    """Allowable direct Roth contribution after phase-out and prior Trad IRA contributions.

    Per IRC §408A(c)(3) the phase-out fraction is applied to the FULL IRA
    contribution limit, then capped at the room still available after any
    Traditional IRA contribution made for the same year.
    """
    return min(phase_out(magi, lower, upper, limit), remaining)


# ---------------------------------------------------------------------------
# Projected-year allowance
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PersonRothContribution:
    """One person's direct Roth allowance for a year."""

    person: str  # "you" | "spouse"
    limit: float  # statutory limit incl. any 50+ catch-up
    compensation: float
    allowed: float
    reason: str | None  # why ``allowed`` is 0; None when anything is allowed


@dataclass(frozen=True)
class RothContributionYear:
    year: int
    filing_status: str
    roth_magi: float
    phaseout_start: float
    phaseout_end: float
    persons: tuple[PersonRothContribution, ...]

    @property
    def room_to_phaseout(self) -> float:
        """Roth MAGI left before the phase-out starts; negative = already inside it."""
        return self.phaseout_start - self.roth_magi


def _ytd_conversions(ytd: YTDSnapshot | None) -> float:
    return 0.0 if ytd is None else ytd.ira_conversions_ytd + ytd.spouse_ira_conversions_ytd


def roth_magi_for_year(yr: YearResult, ytd: YTDSnapshot | None = None) -> float:
    """MAGI for Roth contribution eligibility: ``yr.magi`` less the year's
    conversions (planned remainder + YTD done) and YTD tax-exempt interest."""
    muni = 0.0 if ytd is None else ytd.tax_exempt_interest_ytd
    conversions = yr.your_conversion + yr.spouse_conversion + _ytd_conversions(ytd)
    return max(0.0, yr.magi - conversions - muni)


def compensation_for_year(yr: YearResult, ytd: YTDSnapshot | None = None) -> tuple[float, float]:
    """``(you, spouse)`` compensation: wages + net SE income + option-exercise income.

    ``yr.your_wages`` / ``yr.spouse_wages`` are the projected wages beyond the YTD
    wages (engine/earnings.py), so adding them to the YTD figures counts once."""
    if ytd is None:
        return max(yr.option_income + yr.your_wages, 0.0), max(yr.spouse_wages, 0.0)
    spouse_nqo = max(owned_ytd(ytd, "spouse", "nqo_exercise_ytd"), 0.0)
    # Realized exercises can exceed the schedule; the larger one is the year's income.
    options = max(yr.option_income, max(ytd.nqo_exercise_ytd, 0.0))
    you = owned_ytd(ytd, "you", "wages_ytd") + owned_ytd(ytd, "you", "nec_income_ytd")
    spouse = owned_ytd(ytd, "spouse", "wages_ytd") + owned_ytd(ytd, "spouse", "nec_income_ytd")
    you += yr.your_wages
    spouse += yr.spouse_wages
    return max(you + options - spouse_nqo, 0.0), max(spouse + spouse_nqo, 0.0)


def _allocate(caps: dict[str, float], comp: dict[str, float], joint: bool) -> dict[str, float]:
    """Cap each person's phase-out allowance by compensation. Own compensation
    first; for a joint return the couple's unused compensation then covers the
    other spouse's shortfall (spousal IRA, §219(c))."""
    own = {p: min(caps[p], comp[p]) for p in caps}
    if not joint:
        return own
    pool = max(sum(comp.values()) - sum(own.values()), 0.0)
    out = dict(own)
    for p in caps:
        extra = min(caps[p] - own[p], pool)
        out[p] += extra
        pool -= extra
    return out


def _reason(cap: float, allowed: float) -> str | None:
    if allowed > 0.0:
        return None
    return REASON_PHASEOUT if cap <= 0.0 else REASON_NO_EARNED_INCOME


def roth_contribution_for_year(
    hh: Household, yr: YearResult, ytd: YTDSnapshot | None = None
) -> RothContributionYear:
    """Direct Roth IRA contribution each living person may make in ``yr``.

    ``ytd`` is the base year's snapshot (None for later years). Allowed =
    phase-out(limit [+ catch-up at 50+]) capped by compensation (see module doc
    for the spousal rule and the MAGI definition).
    """
    status = yr.filing_status or hh.filing_status
    cpi = hh.cpi_assumption
    lower, upper = roth_phaseout_for_year(yr.year, status, cpi)
    magi = roth_magi_for_year(yr, ytd)
    base = contrib_limit_for_year(yr.year, cpi)
    catchup = catchup_50_for_year(yr.year, cpi)
    you_alive, spouse_alive = living_flags(hh, yr)
    ages = {"you": (you_alive, yr.your_age), "spouse": (spouse_alive, yr.spouse_age)}
    living = {p: age for p, (alive, age) in ages.items() if alive}
    limits = {p: base + (catchup if age >= CATCHUP_AGE else 0.0) for p, age in living.items()}
    caps = {p: phase_out(magi, lower, upper, limit) for p, limit in limits.items()}
    comp_you, comp_spouse = compensation_for_year(yr, ytd)
    comp = {"you": comp_you, "spouse": comp_spouse}
    comp = {p: comp[p] for p in living}
    allowed = _allocate(caps, comp, joint=status != "Single" and len(living) > 1)
    persons = tuple(
        PersonRothContribution(p, limits[p], comp[p], allowed[p], _reason(caps[p], allowed[p]))
        for p in living
    )
    return RothContributionYear(yr.year, status, magi, lower, upper, persons)
