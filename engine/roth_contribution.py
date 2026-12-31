"""Direct Roth IRA contribution rules and the per-year allowance (IRC §408A(c), §219).

The tables, CPI indexing and phase-out math live here so the Roth Eligibility
page and Income Control share one source of truth. NO Streamlit imports.

The per-person allowance follows IRS Pub 590-A exactly:

* Worksheet 2-1 (Roth MAGI): AGI (line 1) less the income from conversions
  (line 2), plus the traditional IRA deduction (line 4). It starts from
  ``YearResult.magi`` (AGI + tax-exempt interest, taxable SS, option exercises,
  IRA distributions, dividends, realized gains) and removes the planned
  conversions, the YTD conversions and the YTD tax-exempt interest (muni
  interest is not AGI), then adds back the YTD deductible IRA contribution.
  Student-loan interest, foreign earned income/housing, savings-bond interest
  and adoption benefits (lines 5-9) are not modelled.
* Worksheet 2-2 (reduced limit): line 6 = lesser of the limit and compensation;
  lines 7-8 reduce it by the phase-out fraction, round UP to $10, $200
  minimum; line 10 = line 6 less the traditional IRA contributions for the
  year (line 9); line 11 = lesser of lines 8 and 10.

Compensation (Pub 590-A "What Is Compensation?") = wages + option-exercise
(W-2) income + net self-employment earnings less the deductible half of SE
tax. Wages are each person's projected part-time wages (engine/earnings.py)
plus, in the base year, the YTD wages; 1099-NEC comes from the YTD snapshot
(base year only) and option income from the exercise schedule. Grants carry no
owner, so forecast option income is attributed to "you" except the realized
YTD exercises, which follow their owner. Unattributed YTD figures are "you"'s.

Traditional IRA contributions (line 9): only the base year's YTD
``deductible_ira_contribution_ytd`` per person is recorded; nondeductible
traditional contributions and future-year traditional contributions are not
modelled, so later years assume none.

Spousal IRA (Pub 590-A "Kay Bailey Hutchison Spousal IRA Limit"): on a joint
return the spouse with less compensation may use the couple's combined
compensation less the other spouse's traditional and Roth contributions.
"""

from __future__ import annotations

from dataclasses import dataclass

from engine.earnings import owned_ytd
from engine.room_lines import living_flags
from engine.scenario_types import YearResult
from engine.tax_indexing import (
    BASE_YEAR,
    DEFAULT_CPI,
    index_value_floor,
    index_value_nearest,
)
from models.household import Household
from models.ytd_income import YTDSnapshot

# Per-year IRA contribution limits (IRC §219(b)(5)(A)).
# 2025 source: IRS Notice 2024-80.
# 2026 source: IRS IR-2025-111 / Notice 2025-67 (Nov 13 2025).
# 2027 source: IRS Notice 2026-66 ("remains $7,500"; 50+ catch-up "remains $1,100").
CONTRIB_LIMIT_BY_YEAR: dict[int, int] = {
    2025: 7_000,
    2026: 7_500,
    2027: 7_500,
}
CATCHUP_50_BY_YEAR: dict[int, int] = {
    2025: 1_000,  # total 50+ = $8,000
    2026: 1_100,  # total 50+ = $8,600
    2027: 1_100,  # total 50+ = $8,600 (Notice 2026-66)
}

# Roth MAGI phase-out by tax year (IRC §408A(c)(3)(A)).
# 2027 source: IRS Notice 2026-66 -- MFJ $250,000-$260,000; singles and heads of
# household $158,000-$173,000.
ROTH_PHASEOUT_BY_YEAR: dict[int, dict[str, tuple[int, int]]] = {
    2025: {
        "MFJ": (236_000, 246_000),
        "Single": (150_000, 165_000),
    },
    2026: {
        "MFJ": (242_000, 252_000),
        "Single": (153_000, 168_000),
    },
    2027: {
        "MFJ": (250_000, 260_000),
        "Single": (158_000, 173_000),
    },
}

# Social Security contribution and benefit base (SE tax, IRC §1402(b)(1)).
# 2025: $176,100; 2026: $184,500 (SSA COLA fact sheets). Later years are an
# estimate: CPI-indexed and rounded to $300 (42 U.S.C. 430(b)(2) rounding).
SS_WAGE_BASE_BY_YEAR: dict[int, int] = {2025: 176_100, 2026: 184_500}
SE_EARNINGS_FACTOR = 0.9235  # Schedule SE line 4a: 92.35% of net profit
SE_SS_RATE = 0.124
SE_MEDICARE_RATE = 0.029
SE_MIN_EARNINGS = 400.0  # Schedule SE: no SE tax under $400 of net earnings

CATCHUP_AGE = 50
REASON_PHASEOUT = "income above phase-out"
REASON_NO_EARNED_INCOME = "no earned income"
REASON_TRADITIONAL = "traditional IRA contributions use the limit"


def _indexed_year(year: int, latest: int) -> int:
    """The year to pass to tax_indexing so a value published for *latest* is
    indexed by ``year - latest`` years (tax_indexing indexes from BASE_YEAR)."""
    return BASE_YEAR + (year - latest)


def indexed_phaseout(base: tuple[int, int], tax_year: int, cpi: float) -> tuple[float, float]:
    """Index a phase-out range past 2026: the threshold is rounded to the nearest
    $1,000 and the statutory width stays fixed (IRC §408A(c)(3)(A), §219(g)(3)(B));
    only the starting threshold is inflation-adjusted, never the width."""
    low, high = base
    new_low = index_value_nearest(float(low), tax_year, cpi, 1_000.0)
    return (new_low, new_low + (high - low))


def contrib_limit_for_year(tax_year: int, cpi: float = DEFAULT_CPI) -> float:
    """Roth/IRA elective contribution limit (IRC §219(b)(5)). Exact for published years;
    later the CPI increase is rounded DOWN to a multiple of $500 (§219(b)(5)(C))."""
    if tax_year in CONTRIB_LIMIT_BY_YEAR:
        return CONTRIB_LIMIT_BY_YEAR[tax_year]
    latest = max(CONTRIB_LIMIT_BY_YEAR)
    if tax_year > latest:
        base = CONTRIB_LIMIT_BY_YEAR[latest]
        return index_value_floor(base, _indexed_year(tax_year, latest), cpi, 500.0)
    return CONTRIB_LIMIT_BY_YEAR[min(CONTRIB_LIMIT_BY_YEAR)]


def catchup_50_for_year(tax_year: int, cpi: float = DEFAULT_CPI) -> float:
    """Age-50 IRA catch-up (IRC §219(b)(5)(B)). Exact for published years; later
    the CPI increase is rounded DOWN to a multiple of $100 (§219(b)(5)(C)(ii))."""
    if tax_year in CATCHUP_50_BY_YEAR:
        return CATCHUP_50_BY_YEAR[tax_year]
    latest = max(CATCHUP_50_BY_YEAR)
    if tax_year > latest:
        base = CATCHUP_50_BY_YEAR[latest]
        return index_value_floor(base, _indexed_year(tax_year, latest), cpi, 100.0)
    return CATCHUP_50_BY_YEAR[min(CATCHUP_50_BY_YEAR)]


def roth_phaseout_for_year(
    tax_year: int, filing_status: str, cpi: float = DEFAULT_CPI
) -> tuple[float, float]:
    """Roth contribution MAGI phase-out range (IRC §408A(c)(3)). Exact for published years;
    later the threshold is CPI-indexed and rounded to $1,000 with a fixed width
    ($10,000 MFJ / $15,000 single)."""
    if tax_year in ROTH_PHASEOUT_BY_YEAR:
        low, high = ROTH_PHASEOUT_BY_YEAR[tax_year][filing_status]
        return (float(low), float(high))
    latest = max(ROTH_PHASEOUT_BY_YEAR)
    if tax_year > latest:
        base = ROTH_PHASEOUT_BY_YEAR[latest][filing_status]
        return indexed_phaseout(base, _indexed_year(tax_year, latest), cpi)
    low, high = ROTH_PHASEOUT_BY_YEAR[min(ROTH_PHASEOUT_BY_YEAR)][filing_status]
    return (float(low), float(high))


def is_estimated_year(tax_year: int) -> bool:
    """True when the year's Roth phase-out range is a CPI estimate, not published."""
    return tax_year not in ROTH_PHASEOUT_BY_YEAR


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

    Pub 590-A Worksheet 2-2 lines 3-8 (``limit`` is line 6):
    - line 5: (MAGI - lower) / (upper - lower); line 7: line 6 x line 5;
    - line 8: line 6 - line 7, rounded UP to the next $10 (round_up_to_10);
      if the result is less than $200, enter $200.
    The $200 minimum is decided on the unrounded positive amount, so cent
    rounding can never erase a positive reduced limit. A fully-phased-out
    result (MAGI at or above ``upper``) stays $0.
    """
    if magi <= lower:
        return limit
    if magi >= upper:
        return 0.0
    reduced = limit * (upper - magi) / (upper - lower)
    if reduced <= 0.0:
        return 0.0
    return max(round_up_to_10(reduced), 200.0)


def roth_allowed(
    magi: float,
    lower: float,
    upper: float,
    limit: float,
    remaining: float,
) -> float:
    """Allowable direct Roth contribution after phase-out and prior Trad IRA contributions.

    Pub 590-A Worksheet 2-2 line 11: the lesser of line 8 (the phase-out applied
    to line 6) and line 10 (``remaining`` = line 6 less traditional contributions).
    """
    return min(phase_out(magi, lower, upper, limit), remaining)


def reduced_roth_limit(
    magi: float,
    lower: float,
    upper: float,
    limit: float,
    compensation: float,
    traditional: float = 0.0,
) -> float:
    """Pub 590-A Worksheet 2-2 for one person: line 11."""
    line6 = max(min(limit, compensation), 0.0)  # lesser of limit and compensation
    line10 = max(line6 - traditional, 0.0)  # line 6 less line 9
    if line6 <= 0.0:
        return 0.0
    return min(phase_out(magi, lower, upper, line6), line10)


def ss_wage_base_for_year(tax_year: int, cpi: float = DEFAULT_CPI) -> float:
    """Social Security wage base; past the published years a CPI estimate rounded to $300."""
    if tax_year in SS_WAGE_BASE_BY_YEAR:
        return float(SS_WAGE_BASE_BY_YEAR[tax_year])
    latest = max(SS_WAGE_BASE_BY_YEAR)
    if tax_year > latest:
        base = float(SS_WAGE_BASE_BY_YEAR[latest])
        return index_value_nearest(base, _indexed_year(tax_year, latest), cpi, 300.0)
    return float(SS_WAGE_BASE_BY_YEAR[min(SS_WAGE_BASE_BY_YEAR)])


def se_tax_deduction(
    net_profit: float, ss_wages: float, tax_year: int, cpi: float = DEFAULT_CPI
) -> float:
    """Deductible half of self-employment tax (Schedule SE; Schedule 1 line 15).

    Net SE earnings are 92.35% of net profit; none under $400. The 12.4% Social
    Security part applies only up to the wage base less the person's SS wages;
    the 2.9% Medicare part has no cap. Additional Medicare tax is not deductible.
    """
    earnings = max(net_profit, 0.0) * SE_EARNINGS_FACTOR
    if earnings < SE_MIN_EARNINGS:
        return 0.0
    ss_room = max(ss_wage_base_for_year(tax_year, cpi) - max(ss_wages, 0.0), 0.0)
    tax = SE_SS_RATE * min(earnings, ss_room) + SE_MEDICARE_RATE * earnings
    return tax / 2.0


# ---------------------------------------------------------------------------
# Projected-year allowance
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PersonRothContribution:
    """One person's direct Roth allowance for a year."""

    person: str  # "you" | "spouse"
    limit: float  # statutory limit incl. any 50+ catch-up
    compensation: float  # compensation used on Worksheet 2-2 line 6 (spousal rule applied)
    allowed: float
    reason: str | None  # why ``allowed`` is 0; None when anything is allowed
    traditional: float = 0.0  # traditional IRA contributions for the year (line 9)
    spousal: bool = False  # True when the spouse's joint compensation made it possible


@dataclass(frozen=True)
class RothContributionYear:
    year: int
    filing_status: str
    roth_magi: float
    phaseout_start: float
    phaseout_end: float
    persons: tuple[PersonRothContribution, ...]
    estimated: bool = False  # phase-out range is a CPI estimate (not yet published)

    @property
    def room_to_phaseout(self) -> float:
        """Roth MAGI left before the phase-out starts; negative = already inside it."""
        return self.phaseout_start - self.roth_magi


def _ytd_conversions(ytd: YTDSnapshot | None) -> float:
    return 0.0 if ytd is None else ytd.ira_conversions_ytd + ytd.spouse_ira_conversions_ytd


def roth_magi_for_year(yr: YearResult, ytd: YTDSnapshot | None = None) -> float:
    """Pub 590-A Worksheet 2-1 from ``yr.magi``: less the year's conversions
    (line 2: planned remainder + YTD done) and YTD tax-exempt interest, plus the
    YTD traditional IRA deduction (line 4)."""
    muni = 0.0 if ytd is None else ytd.tax_exempt_interest_ytd
    ira_deduction = 0.0 if ytd is None else ytd.deductible_ira_contribution_ytd
    conversions = yr.your_conversion + yr.spouse_conversion + _ytd_conversions(ytd)
    return max(0.0, yr.magi - conversions - muni + ira_deduction)


def _ytd_owned(ytd: YTDSnapshot | None, owner: str, field_name: str) -> float:
    return 0.0 if ytd is None else owned_ytd(ytd, owner, field_name)


def _person_compensation(w2: float, nec: float, year: int, cpi: float) -> float:
    """Wages/option income plus net SE earnings less half SE tax; a net SE loss
    does not reduce wages (Pub 590-A "Compensation")."""
    nec = max(nec, 0.0)
    return max(w2, 0.0) + max(nec - se_tax_deduction(nec, w2, year, cpi), 0.0)


def compensation_for_year(
    yr: YearResult, ytd: YTDSnapshot | None = None, cpi: float = DEFAULT_CPI
) -> tuple[float, float]:
    """``(you, spouse)`` compensation: wages + option-exercise income + net SE
    earnings less the deductible half of SE tax.

    ``yr.your_wages`` / ``yr.spouse_wages`` are the projected wages beyond the YTD
    wages (engine/earnings.py), so adding them to the YTD figures counts once."""
    spouse_nqo = max(_ytd_owned(ytd, "spouse", "nqo_exercise_ytd"), 0.0)
    realized = 0.0 if ytd is None else max(ytd.nqo_exercise_ytd, 0.0)
    # Realized exercises can exceed the schedule; the larger one is the year's income.
    options = max(yr.option_income, realized)
    w2_you = _ytd_owned(ytd, "you", "wages_ytd") + yr.your_wages + options - spouse_nqo
    w2_spouse = _ytd_owned(ytd, "spouse", "wages_ytd") + yr.spouse_wages + spouse_nqo
    nec_you = _ytd_owned(ytd, "you", "nec_income_ytd")
    nec_spouse = _ytd_owned(ytd, "spouse", "nec_income_ytd")
    return (
        _person_compensation(w2_you, nec_you, yr.year, cpi),
        _person_compensation(w2_spouse, nec_spouse, yr.year, cpi),
    )


def _reason(phased: float, compensation: float, allowed: float) -> str | None:
    if allowed > 0.0:
        return None
    if phased <= 0.0:
        return REASON_PHASEOUT
    return REASON_NO_EARNED_INCOME if compensation <= 0.0 else REASON_TRADITIONAL


@dataclass(frozen=True)
class _Inputs:
    magi: float
    lower: float
    upper: float
    limits: dict[str, float]
    comp: dict[str, float]
    traditional: dict[str, float]


def _person(p: str, x: _Inputs, comp: float) -> PersonRothContribution:
    """Worksheet 2-2 for *p* with compensation *comp* (own, or the spousal figure)."""
    allowed = reduced_roth_limit(x.magi, x.lower, x.upper, x.limits[p], comp, x.traditional[p])
    own = reduced_roth_limit(x.magi, x.lower, x.upper, x.limits[p], x.comp[p], x.traditional[p])
    phased = phase_out(x.magi, x.lower, x.upper, x.limits[p])
    return PersonRothContribution(
        p,
        x.limits[p],
        comp,
        allowed,
        _reason(phased, comp, allowed),
        x.traditional[p],
        allowed > own,
    )


def _persons(x: _Inputs, joint: bool) -> dict[str, PersonRothContribution]:
    """Worksheet 2-2 per person; on a joint return the lower earner then uses the
    combined compensation less the higher earner's traditional + Roth amounts."""
    order = sorted(x.comp, key=lambda p: -x.comp[p])  # stable: "you" first on a tie
    out: dict[str, PersonRothContribution] = {}
    used = 0.0
    total = sum(x.comp.values())
    for p in order:
        comp = max(x.comp[p], total - used) if joint and out else x.comp[p]
        out[p] = _person(p, x, comp)
        used += out[p].allowed + x.traditional[p]
    return out


def roth_contribution_for_year(
    hh: Household, yr: YearResult, ytd: YTDSnapshot | None = None
) -> RothContributionYear:
    """Direct Roth IRA contribution each living person may make in ``yr``.

    ``ytd`` is the base year's snapshot (None for later years). See the module
    doc for Worksheets 2-1/2-2, compensation and the spousal rule.
    """
    status = yr.filing_status or hh.filing_status
    cpi = hh.cpi_assumption
    lower, upper = roth_phaseout_for_year(yr.year, status, cpi)
    base = contrib_limit_for_year(yr.year, cpi)
    catchup = catchup_50_for_year(yr.year, cpi)
    you_alive, spouse_alive = living_flags(hh, yr)
    ages = {"you": (you_alive, yr.your_age), "spouse": (spouse_alive, yr.spouse_age)}
    living = [p for p, (alive, _age) in ages.items() if alive]
    comp_you, comp_spouse = compensation_for_year(yr, ytd, cpi)
    comp_all = {"you": comp_you, "spouse": comp_spouse}
    inputs = _Inputs(
        magi=roth_magi_for_year(yr, ytd),
        lower=lower,
        upper=upper,
        limits={p: base + (catchup if ages[p][1] >= CATCHUP_AGE else 0.0) for p in living},
        comp={p: comp_all[p] for p in living},
        traditional={
            p: max(_ytd_owned(ytd, p, "deductible_ira_contribution_ytd"), 0.0) for p in living
        },
    )
    by_person = _persons(inputs, joint=status != "Single" and len(living) > 1)
    persons = tuple(by_person[p] for p in living)
    return RothContributionYear(
        yr.year, status, inputs.magi, lower, upper, persons, is_estimated_year(yr.year)
    )
