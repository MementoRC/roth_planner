"""Pure-Python exercise auto-optimizer: solve for the ExerciseSchedule that
minimizes the ranking score -- modeled lifetime TOTAL tax+cost (see
``_lifetime_total_cost``; audit-0721 C9: NOT the conversion-marginal
``yr.all_in_cost``) plus the tax still owed on pre-tax balances left at the end
of the projection (audit-1008 F-07), optionally discounted to the base year.
NO Streamlit imports (engine purity)."""

from __future__ import annotations

import copy
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace

from engine.aca import aca_ceiling_magi, is_pre_medicare_age, present_household_ages
from engine.irmaa import irmaa_tier1_threshold
from engine.option_exercise_attribution import (
    GrantExercises,
    exercises_from_ytd,
    household_with_exercised,
)
from engine.scenario import run_no_conversion, run_scenario
from engine.scenario_autofill import (
    auto_fill_12,
    auto_fill_22,
    auto_fill_24,
    auto_fill_aca,
    auto_fill_irmaa_safe,
)
from engine.scenario_types import ConversionPlan, YearResult
from engine.tax import room_to_12, room_to_22, room_to_24
from models.exercise_schedule import ExerciseSchedule
from models.grants import StockGrant, aggregate_by_key
from models.household import Household
from models.ytd_income import YTDSnapshot

_BRACKET_ROOM_FNS = {
    "top-of-12": room_to_12,
    "top-of-22": room_to_22,
    "top-of-24": room_to_24,
}
_MAGI_STRATEGIES = ("irmaa-safe", "aca-safe")

# audit-1008 F-07: tax rate applied to traditional / inherited IRA money still
# unspent at the end of the projection. That money is taxed as ordinary income
# whenever it comes out -- by the survivor or by heirs (who usually must empty
# an inherited IRA within 10 years) -- so a plan that leaves a large pre-tax
# balance has deferred tax, not avoided it. 24% is a mid-bracket assumption for
# the eventual recipient; callers can pass their own rate.
DEFAULT_TERMINAL_IRA_TAX_RATE = 0.24

# Step 3a: the two heir-bracket scenarios the optimizer is run under. Defaults
# the user can change in the optimizer panel (heirs in a low vs a high bracket).
HEIR_TAX_RATE_LOW = 0.12
HEIR_TAX_RATE_HIGH = 0.32


@dataclass
class OptimizedPlan:
    ceiling_label: str
    schedule: ExerciseSchedule
    conversions: ConversionPlan
    # audit-0721 C9: this is the LIFETIME TOTAL tax+cost (see _lifetime_total_cost),
    # NOT sum(yr.all_in_cost). all_in_cost is deliberately conversion-marginal-only
    # (excludes the base ordinary federal tax on RMDs/SS/option income), so a
    # schedule that dumps option income into a zero-conversion RMD-phase year would
    # look artificially cheap if this field only summed all_in_cost. The field name
    # is kept for API/UI stability; the VALUE now includes total federal tax.
    lifetime_all_in: float
    over_ceiling_years: list[int] = field(default_factory=list)
    # audit-1008 F-07: tax owed on pre-tax (traditional + inherited IRA)
    # balances left at the end of the projection, at the terminal rate.
    terminal_deferred_tax: float = 0.0
    # The value candidates are ranked on: each year's cost plus the terminal
    # deferred tax, discounted to the base year at the optimizer's discount
    # rate. With a 0 discount rate it equals lifetime_all_in +
    # terminal_deferred_tax.
    score: float = 0.0


@dataclass
class OptimizerResult:
    best: OptimizedPlan
    candidates: list[OptimizedPlan]
    baseline_cost: float
    # The baseline candidate's ranking score (see OptimizedPlan.score).
    baseline_score: float = 0.0


@dataclass
class _BaseProjection:
    """Per-year results of the conversion-free base projection (see
    ``_base_projection_detail``)."""

    base_ordinary: dict[int, float]
    magi_wedge: dict[int, float]
    # audit-1101 F-05: aca_magi - combined_gross. ACA MAGI (IRC §36B(d)(2)(B))
    # adds the non-taxable part of Social Security back, so the aca-safe ceiling
    # needs this wedge, not the IRMAA-MAGI one.
    aca_magi_wedge: dict[int, float]
    total_deductions: dict[int, float]
    filing_status: dict[int, str]


def _base_projection(
    hh: Household,
    end_age: int = 95,
    ytd: YTDSnapshot | None = None,
    net_inv_income: float = 0.0,
) -> tuple[dict[int, float], dict[int, float], dict[int, float], dict[int, str]]:
    """(base_ordinary, magi_wedge, total_deductions, filing_status) of
    ``_base_projection_detail``."""
    base = _base_projection_detail(hh, end_age=end_age, ytd=ytd, net_inv_income=net_inv_income)
    return base.base_ordinary, base.magi_wedge, base.total_deductions, base.filing_status


def _base_projection_detail(
    hh: Household,
    end_age: int = 95,
    ytd: YTDSnapshot | None = None,
    net_inv_income: float = 0.0,
) -> _BaseProjection:
    """Conversion-free base projection, as per-year dicts.
    base_ordinary nets option income out of ordinary gross (schedule-independent
    baseline); magi_wedge = magi - combined_gross (LTCG/dividends/muni delta
    above ordinary gross), used to put MAGI ceilings on the ordinary basis;
    aca_magi_wedge is the same for ACA MAGI, which also counts the non-taxable
    part of Social Security.

    The projection always runs the default hold-to-expiry schedule, never the
    household's stored one (issue #546): option cash funds living expenses, so
    a stored schedule moves the waterfall's forced IRA draws -- and with them
    base_ordinary -- in every year it touches. Applying a recommended schedule
    then freed room that the next run filled with yet more options.

    ``ytd`` is threaded through to ``run_no_conversion`` so realized base-year
    YTD income (e.g. wages already earned) reduces the base-year ordinary-income
    ceiling room, matching ``_score_candidate``'s ytd-aware scoring (audit-0720 M5).
    In the base year, realized NQO income (ytd.nqo_exercise_ytd) is excluded from
    base_ordinary: it is part of the year-total option income the candidate
    schedule plans (see _build_candidate_schedule's option_income_floor).

    ``net_inv_income`` is the manual "Additional NII" estimate, passed to the
    projection exactly as the planning pages pass it (issue #591).
    """
    hh_base = copy.deepcopy(hh)
    hh_base.exercise_schedule = None  # effective_schedule() -> default_at_expiry
    result = run_no_conversion(hh_base, end_age=end_age, ytd=ytd, net_inv_income=net_inv_income)
    realized_nqo = ytd.nqo_exercise_ytd if ytd is not None else 0.0
    base_ordinary: dict[int, float] = {}
    magi_wedge: dict[int, float] = {}
    aca_magi_wedge: dict[int, float] = {}
    total_deductions: dict[int, float] = {}
    filing_status: dict[int, str] = {}
    for yr in result.years:
        # Redesign PR 4a: in the base year combined_gross carries
        # max(scheduled, realized) option income (scenario.py ~431). Subtract
        # that same bounded amount, or realized option income stays in
        # base_ordinary AND is counted again when the candidate is scored --
        # the candidate then stops short of its ceiling by the realized amount.
        option_counted = (
            max(yr.option_income, realized_nqo) if yr.year == hh.base_year else yr.option_income
        )
        base_ordinary[yr.year] = yr.combined_gross - option_counted
        magi_wedge[yr.year] = yr.magi - yr.combined_gross
        aca_magi_wedge[yr.year] = yr.aca_magi - yr.combined_gross
        total_deductions[yr.year] = yr.total_deductions
        filing_status[yr.year] = yr.filing_status or hh.filing_status
    return _BaseProjection(
        base_ordinary, magi_wedge, aca_magi_wedge, total_deductions, filing_status
    )


def _ceiling_income_by_year(
    hh: Household,
    strategy: str,
    total_deductions: dict[int, float],
    magi_wedge: dict[int, float],
    filing_status: dict[int, str],
    *,
    aca_magi_wedge: dict[int, float] | None = None,
) -> dict[int, float]:
    """Per-year ORDINARY-income ceiling for a strategy. Bracket strategies:
    deductions + indexed bracket top (== room_to_X at gross 0). MAGI strategies:
    the MAGI ceiling converted to the ordinary basis by subtracting magi_wedge.

    audit-1101 F-05: the aca-safe cliff is an ACA-MAGI test, so in pre-Medicare
    years it subtracts ``aca_magi_wedge`` (which counts the non-taxable part of
    Social Security) when given; ``magi_wedge`` otherwise."""
    cpi = hh.cpi_assumption
    ceilings: dict[int, float] = {}
    if strategy in _BRACKET_ROOM_FNS:
        room_fn = _BRACKET_ROOM_FNS[strategy]
        for year, ded in total_deductions.items():
            ceilings[year] = room_fn(
                0.0, ded, year=year, cpi=cpi, filing_status=filing_status[year]
            )
        return ceilings
    if strategy not in _MAGI_STRATEGIES:
        raise ValueError(f"unknown strategy: {strategy}")
    for year, wedge in magi_wedge.items():
        fs = filing_status[year]
        if strategy == "irmaa-safe":
            magi_ceiling = irmaa_tier1_threshold(year, fs, cpi)
            ordinary_ceiling = magi_ceiling - wedge
            # Mirror auto_fill_irmaa_safe: also cap at the 22% bracket ordinary ceiling.
            bracket_cap = room_to_22(
                0.0, total_deductions[year], year=year, cpi=cpi, filing_status=fs
            )
            ceilings[year] = min(ordinary_ceiling, bracket_cap)
        elif _anyone_pre_medicare(hh, year):  # aca-safe
            aca_wedge = aca_magi_wedge[year] if aca_magi_wedge is not None else wedge
            ceilings[year] = aca_ceiling_magi(fs, year, cpi) - aca_wedge
        else:
            # aca-safe once nobody is under 65 falls back to IRMAA tier-1,
            # mirroring auto_fill_aca's _aca_room.
            ceilings[year] = irmaa_tier1_threshold(year, fs, cpi) - wedge
    return ceilings


def _top_up_to_floor(
    grants: list[StockGrant],
    year: int,
    price: float,
    floor: float,
    floor_by_grant: Mapping[str, float],
    schedule: ExerciseSchedule,
    remaining: dict[str, int],
    committed: dict[int, float],
    exercised_shares: Mapping[str, int] | None = None,
    unattributed: float = 0.0,
) -> None:
    """Raise ``year``'s scheduled option income to at least ``floor`` -- income
    already realized this year, which a year-total schedule must contain.

    Grants named in ``exercised_shares`` (grant key -> shares already
    exercised) get exactly those shares into the year first, so ``remaining``
    no longer counts them for the later years or the expiry deadline. Grants
    named only in ``floor_by_grant`` (grant key -> realized spread $) are
    topped up to their own realized amount; any shortfall left goes to the
    soonest-expiring in-the-money grants. Dollar share counts round UP, so
    the floor is met (over by less than one share's spread).
    """
    exercised = exercised_shares or {}

    def _add_shares(grant: StockGrant, n: int, per_share: float) -> None:
        key = grant.key()
        n = min(remaining[key], n)
        if n <= 0:
            return
        schedule.set_shares(key, year, schedule.shares(key, year) + n)
        schedule.set_price(year, price)
        committed[year] += per_share * n
        remaining[key] -= n

    def _add(grant: StockGrant, dollars: float) -> None:
        per_share = grant.per_share_spread(price)
        if dollars <= 0 or per_share <= 0 or year > grant.expiry_year:
            return
        _add_shares(grant, math.ceil(dollars / per_share), per_share)

    for grant in grants:
        key = grant.key()
        if key in exercised:
            # Exact shares exercised: valid even when the stock is now at or
            # below the strike, so no spread test and no expiry-year test.
            need = exercised[key] - schedule.shares(key, year)
            _add_shares(grant, need, grant.per_share_spread(price))
            continue
        realized = floor_by_grant.get(key, 0.0)
        already = grant.per_share_spread(price) * schedule.shares(key, year)
        _add(grant, realized - already)

    target = floor
    if exercised:
        # Dollars the per-grant data already accounts for are not spread again.
        attributed_keys = set(floor_by_grant) | set(exercised)
        attributed = sum(floor_by_grant.get(k, 0.0) for k in attributed_keys)
        placed = sum(
            g.per_share_spread(price) * schedule.shares(g.key(), year)
            for g in grants
            if g.key() in attributed_keys
        )
        target = placed + max(floor - attributed, 0.0)
    # ``committed`` already holds the unattributed dollars (seeded by the
    # caller), so the target must too or the spread would come up short.
    target += unattributed
    for grant in sorted(grants, key=lambda g: g.expiry_year):
        _add(grant, target - committed[year])


def _build_candidate_schedule(
    grants: list[StockGrant],
    base_year: int,
    ceiling_income_by_year: dict[int, float],
    base_ex_option_by_year: dict[int, float],
    price_for_year: Callable[[int], float],
    *,
    option_income_floor: float = 0.0,
    floor_by_grant: Mapping[str, float] | None = None,
    exercised_shares: Mapping[str, int] | None = None,
    unattributed_dollars: float = 0.0,
) -> tuple[ExerciseSchedule, list[int]]:
    """Spread each grant's exercises across [base_year, expiry] filling to each
    year's ordinary-income room, then FORCE all remaining shares into the grant's
    expiry year (hold-to-expiration deadline). Returns the schedule and the list
    of years whose committed option income was pushed past the ceiling (only the
    forced expiry lumps can do this). ``committed`` is per-year; grants compete
    soonest-expiry-first for each year's room. ``price_for_year(year)`` supplies
    that year's stock price (e.g. ``hh.projected_stock_price``), so later exercise
    years are valued at their own grown price rather than a single flat price.

    ``option_income_floor`` / ``floor_by_grant``: option income already realized
    in base_year (ytd.nqo_exercise_ytd, and per grant key when known); the base
    year is topped up to it after the room fill (see _top_up_to_floor). Floor
    shares are not flagged over-ceiling: that income is already realized.
    ``exercised_shares`` (grant key -> shares already exercised this year, from
    the UBS import) are placed in the base year exactly, which is how they leave
    ``remaining`` for the later years and the expiry deadline.
    ``unattributed_dollars``: exercised income no grant could be matched to. It
    is base-year option income (the household's base ordinary income excludes
    it), so it is committed in the base year before any room is filled.
    """
    schedule = ExerciseSchedule()
    over_ceiling_years: list[int] = []
    if not grants:
        return schedule, over_ceiling_years

    # audit-0721 C12: aggregate FIRST so colliding grants (same key(), empty
    # grant_id) are one summed lot -- a plain dict comprehension keyed by
    # grant.key() would keep only the LAST colliding grant's shares.
    grants = aggregate_by_key(grants)
    remaining = {g.key(): g.shares for g in grants}
    committed: dict[int, float] = {}
    last_year = max(g.expiry_year for g in grants)

    for year in range(base_year, last_year + 1):
        committed.setdefault(year, 0.0)
        if year == base_year:
            committed[year] += max(unattributed_dollars, 0.0)
        for grant in sorted(grants, key=lambda g: g.expiry_year):
            rem = remaining[grant.key()]
            if rem <= 0 or year < base_year or year > grant.expiry_year:
                continue
            price = price_for_year(year)
            per_share = grant.per_share_spread(price)

            if year == grant.expiry_year:
                # Hold-to-expiration deadline: force ALL remaining shares now.
                schedule.set_shares(grant.key(), year, rem)
                schedule.set_price(year, price)
                committed[year] += per_share * rem
                remaining[grant.key()] = 0
                ceiling_room = max(
                    ceiling_income_by_year.get(year, 0.0) - base_ex_option_by_year.get(year, 0.0),
                    0.0,
                )
                if (
                    per_share > 0
                    and committed[year] > ceiling_room
                    and year not in over_ceiling_years
                ):
                    over_ceiling_years.append(year)
                continue

            if per_share <= 0:
                # Underwater / at-the-money: no bracket benefit to early exercise;
                # defer to the forced expiry lump (0 income).
                continue

            room_dollars = max(
                ceiling_income_by_year.get(year, 0.0)
                - base_ex_option_by_year.get(year, 0.0)
                - committed[year],
                0.0,
            )
            n = min(rem, int(room_dollars // per_share))
            if n > 0:
                schedule.set_shares(grant.key(), year, n)
                schedule.set_price(year, price)
                committed[year] += per_share * n
                remaining[grant.key()] -= n

        # Already-exercised shares leave ``remaining`` even when their dollars
        # are zero (an underwater lot): they are independent of the dollar floor.
        if year == base_year and (option_income_floor > 0.0 or exercised_shares):
            _top_up_to_floor(
                grants,
                year,
                price_for_year(year),
                option_income_floor,
                floor_by_grant or {},
                schedule,
                remaining,
                committed,
                exercised_shares,
                max(unattributed_dollars, 0.0),
            )

    # Carry the actual exercised dollars (and the unattributed ones) so scoring
    # prices the base year at what was really realized, not the projected spread.
    floors = floor_by_grant or {}
    schedule.actual_year = base_year
    schedule.actual_exercised = {
        key: (n, float(floors[key]))
        for key, n in (exercised_shares or {}).items()
        if n > 0 and key in floors
    }
    schedule.unattributed_dollars = max(unattributed_dollars, 0.0)
    return schedule, over_ceiling_years


def _lifetime_total_cost(years: list[YearResult]) -> float:
    """Lifetime TOTAL tax+cost across years -- the objective the exercise
    optimizer ranks candidates on (audit-0721 C9).

    ``yr.all_in_cost`` (conversion_tax + irmaa_cost + aca_loss + niit_cost +
    conversion_ltcg_cost) is deliberately conversion-MARGINAL-only: it excludes
    the base ordinary federal tax on RMDs/SS/option income, by design, so that
    other consumers (views, scenario comparator) can isolate "the cost of
    converting" from the household's underlying tax bill. That's the wrong
    signal for CHOOSING AN EXERCISE SCHEDULE: exercise timing changes WHERE
    option income lands, which changes ``federal_tax_amt`` directly -- even in
    a year where the auto-filled conversion is zero (e.g. an RMD-phase year).
    Using all_in_cost alone would make a candidate that concentrates a large
    option-income spread into a high-bracket, zero-conversion RMD year look
    artificially cheap.

    ``yr.federal_tax_amt`` already contains the full ordinary tax on taxable
    income INCLUDING any conversion (conversion_tax is only the marginal delta
    of that same tax, already embedded in federal_tax_amt) -- so this is
    equivalent to ``all_in_cost + (federal_tax_amt - conversion_tax)`` without
    double-counting conversion_tax.

    audit-1101 F-02: the ACA term is ``yr.aca_premium_cost`` -- the premium the
    household actually pays -- not ``yr.aca_loss``. aca_loss is the
    conversion-marginal subsidy loss, so option income (present with and
    without the conversion) never moved it, and a schedule that pushed MAGI
    over the ACA cliff looked free. aca_premium_cost is net of any excess-APTC
    repayment, which is already in federal_tax_amt, so nothing is counted twice.

    audit-1008 F-07: the 10% early-withdrawal penalty the waterfall charges when
    a plan forces pre-59½ IRA/Roth draws is a real cost of that plan too.
    """
    return sum(_year_cost(yr) for yr in years)


def _year_cost(yr: YearResult) -> float:
    """One year's tax + cost (see ``_lifetime_total_cost``)."""
    return (
        yr.federal_tax_amt
        + yr.irmaa_cost
        + yr.aca_premium_cost
        + yr.niit_cost
        + yr.conversion_ltcg_cost
        + yr.forced_early_withdrawal_penalty
    )


def _terminal_deferred_tax(years: list[YearResult], heir_tax_rate: float) -> float:
    """Tax still owed on the pre-tax balances left at the end of the projection
    (audit-1008 F-07): traditional plus inherited IRA closing balances of the
    final year, at ``heir_tax_rate``. Roth balances are tax-free and brokerage
    balances get a stepped-up basis at death, so neither carries heir tax."""
    if not years:
        return 0.0
    final = years[-1]
    pre_tax = (
        final.your_ira_end
        + final.spouse_ira_end
        + final.your_inherited_balance_end
        + final.spouse_inherited_balance_end
    )
    return max(pre_tax, 0.0) * heir_tax_rate


def _ranking_score(
    years: list[YearResult],
    base_year: int,
    discount_rate: float,
    terminal_tax: float,
) -> float:
    """The optimizer's objective (audit-1008 F-07, user decision D2).

    Each year's cost (``_year_cost``) plus the terminal deferred tax, discounted
    to the base year: a cost in year Y is divided by (1 + r)^(Y - base_year),
    and the terminal tax -- paid after the last projected year -- by
    (1 + r)^(last_year + 1 - base_year). With r = 0 this is just
    ``_lifetime_total_cost(years) + terminal_tax``.
    """
    if not years:
        return terminal_tax
    growth = 1.0 + discount_rate
    total = sum(_year_cost(yr) / growth ** (yr.year - base_year) for yr in years)
    return total + terminal_tax / growth ** (years[-1].year + 1 - base_year)


def _score_candidate(
    hh: Household,
    schedule: ExerciseSchedule,
    ceiling_label: str,
    autofill_fn: Callable[[Household, YTDSnapshot | None, float], ConversionPlan],
    over_ceiling_years: list[int],
    ytd: YTDSnapshot | None,
    end_age: int,
    *,
    magi_ceiling_fn: Callable[[int, str], float] | None = None,
    magi_of: Callable[[YearResult], float] | None = None,
    discount_rate: float = 0.0,
    heir_tax_rate: float = DEFAULT_TERMINAL_IRA_TAX_RATE,
    qcds: Mapping[int, float] | None = None,
    spouse_qcds: Mapping[int, float] | None = None,
    net_inv_income: float = 0.0,
) -> OptimizedPlan:
    """Score a candidate schedule on a DEEPCOPY of hh (caller's hh untouched):
    set the schedule, auto-fill conversions around it, run the scenario, and
    compute its lifetime cost, terminal deferred tax and ranking score.

    When ``magi_ceiling_fn`` is provided, ``over_ceiling_years`` is recomputed
    from the SCORED result's true per-year MAGI (rather than trusting the
    caller-supplied list), so MAGI-strategy candidates report over-ceiling
    years that reflect the actual auto-filled/scenario-run MAGI. ``magi_of``
    picks which MAGI a year is tested on (default ``yr.magi``; the aca-safe
    strategy passes ACA MAGI -- audit-1101 F-05).

    audit-1008 F-60: ``qcds`` / ``spouse_qcds`` are the current plan's QCDs.
    QCDs are a giving decision, not a conversion strategy, and Apply keeps the
    plan's QCDs -- so every candidate is scored with them, like the baseline.

    Issue #591: ``net_inv_income`` (the manual NII estimate) prices each
    candidate's NIIT the same way the planning pages' scenarios do.
    """
    hh_copy = copy.deepcopy(hh)
    hh_copy.exercise_schedule = schedule
    plan = autofill_fn(hh_copy, ytd, net_inv_income)
    if qcds or spouse_qcds:
        plan = replace(plan, qcds=dict(qcds or {}), spouse_qcds=dict(spouse_qcds or {}))
    result = run_scenario(hh_copy, plan, end_age=end_age, ytd=ytd, net_inv_income=net_inv_income)
    lifetime = _lifetime_total_cost(result.years)
    if magi_ceiling_fn is not None:
        tested_magi = magi_of or (lambda yr: yr.magi)
        over_ceiling_years = [
            yr.year
            for yr in result.years
            if tested_magi(yr) > magi_ceiling_fn(yr.year, yr.filing_status or hh.filing_status)
        ]
    terminal = _terminal_deferred_tax(result.years, heir_tax_rate)
    return OptimizedPlan(
        ceiling_label,
        schedule,
        plan,
        lifetime,
        over_ceiling_years,
        terminal_deferred_tax=terminal,
        score=_ranking_score(result.years, hh.base_year, discount_rate, terminal),
    )


def _magi_ceiling_for(
    hh: Household, strategy: str, year: int, filing_status: str, cpi: float
) -> float:
    """True-MAGI ceiling for a MAGI strategy (for over-ceiling flagging).

    aca-safe LIFTS (inf: nothing to flag) in years nobody is pre-Medicare,
    mirroring engine.scenario._strategy_magi_ceiling."""
    if strategy == "irmaa-safe":
        return irmaa_tier1_threshold(year, filing_status, cpi)
    if not _anyone_pre_medicare(hh, year):
        return math.inf
    return aca_ceiling_magi(filing_status, year, cpi)  # aca-safe


def _aca_magi(yr: YearResult) -> float:
    """ACA MAGI of a year: what the aca-safe cliff is tested on."""
    return yr.aca_magi


def _anyone_pre_medicare(hh: Household, year: int) -> bool:
    """Age-only ACA gate: any present household member under 65 in ``year``."""
    ya, sa = present_household_ages(hh, year)
    return is_pre_medicare_age(ya) or is_pre_medicare_age(sa)


_AutofillFn = Callable[[Household, YTDSnapshot | None, float], ConversionPlan]

# (label, strategy-key, autofill_fn)
DEFAULT_CEILINGS: list[tuple[str, str, _AutofillFn]] = [
    ("top-of-12", "top-of-12", auto_fill_12),
    ("top-of-22", "top-of-22", auto_fill_22),
    ("top-of-24", "top-of-24", auto_fill_24),
    ("irmaa-safe", "irmaa-safe", auto_fill_irmaa_safe),
    ("aca-safe", "aca-safe", auto_fill_aca),
]


def optimize_exercises(
    hh: Household,
    current_plan: ConversionPlan | None = None,
    ytd: YTDSnapshot | None = None,
    end_age: int = 95,
    ceilings: list[tuple[str, str, _AutofillFn]] | None = None,
    *,
    discount_rate: float = 0.0,
    heir_tax_rate: float = DEFAULT_TERMINAL_IRA_TAX_RATE,
    net_inv_income: float = 0.0,
    exercised: GrantExercises | None = None,
) -> OptimizerResult:
    """Solve for the exercise schedule minimizing the ranking score.

    ``exercised``: options already exercised this tax year per grant (UBS
    import); defaults to what ``ytd`` carries. It applies even when ``ytd`` is
    None (the "Include this year's actuals" toggle off).

    Sweeps each ceiling strategy, scores option-schedule + auto-filled
    conversions with ``run_scenario``, includes the current plan as a
    baseline candidate, and returns the argmin (never worse than status quo,
    since the baseline is itself a candidate). Each year's cost uses
    ``_lifetime_total_cost``'s terms (audit-0721 C9) so the total federal tax
    on option income -- which varies with exercise timing even when the
    auto-filled conversion is zero -- is part of the objective.

    audit-1008 F-07 (user decision D2): the score also counts the tax still
    owed on traditional/inherited IRA money left at the end
    (``heir_tax_rate``), so a plan cannot look cheap just by deferring
    tax past the horizon. ``discount_rate`` (default 0) discounts each year's
    cost to the base year; at 0 the score is the plain nominal sum.

    Issue #591: ``net_inv_income`` is the manual "Additional NII" estimate
    (Setup › Assumptions). Every internal run -- base projection, candidates
    and baseline -- gets it, so NIIT is priced as on the planning pages.
    """
    if discount_rate <= -1.0:
        raise ValueError(f"discount_rate must be greater than -1, got {discount_rate}")
    if ceilings is None:
        ceilings = DEFAULT_CEILINGS
    realized = exercised if exercised is not None else exercises_from_ytd(ytd)
    # Every schedule (candidates and the "current" baseline alike) is read net
    # of what was already exercised this year, so they compare like with like.
    hh = household_with_exercised(hh, realized)
    base = _base_projection_detail(hh, end_age=end_age, ytd=ytd, net_inv_income=net_inv_income)
    cpi = hh.cpi_assumption
    # Redesign PR 4a: option income already realized this year is a floor on
    # the base year's year-total schedule. Per-grant attribution comes from
    # the transient ytd._option_exercises_by_grant (grant_id -> spread $) set by
    # engine/portfolio_sync/exercises.py; it is not a dataclass field.
    # D1: options already exercised this year (UBS import) count in the base
    # year and leave the remaining shares whether or not ``ytd`` is passed;
    # the floor is the larger of the two, so the same dollars are never added
    # twice when both describe them.
    # Dollars of lots no grant matched are added by the schedule itself
    # (ExerciseSchedule.unattributed_dollars), so they come out of the ytd
    # figure here -- toggle on never counts them twice.
    ytd_floor = ytd.nqo_exercise_ytd if ytd is not None else 0.0
    # Clamped: an underwater lot can carry a negative bargain element.
    option_floor = max(ytd_floor - realized.unattributed_dollars, realized.total_dollars, 0.0)
    floor_by_grant: dict[str, float] = {}
    exercised_shares: dict[str, int] = {}
    for g in aggregate_by_key(hh.grants):
        key = g.key()
        if key in realized.dollars_by_grant:
            floor_by_grant[key] = float(realized.dollars_by_grant[key])
        if key in realized.shares_by_grant:
            exercised_shares[key] = min(int(realized.shares_by_grant[key]), g.shares)

    # Issue #543: the user's saved per-year price overrides win over the
    # projection, so candidates are priced like the baseline (effective_schedule).
    overrides = dict(hh.exercise_schedule.price_by_year) if hh.exercise_schedule else {}

    def price_for_year(year: int) -> float:
        return overrides.get(year, hh.projected_stock_price(year))

    candidates: list[OptimizedPlan] = []
    for label, strategy, autofill_fn in ceilings:
        ceiling_by_year = _ceiling_income_by_year(
            hh,
            strategy,
            base.total_deductions,
            base.magi_wedge,
            base.filing_status,
            aca_magi_wedge=base.aca_magi_wedge,
        )
        schedule, over = _build_candidate_schedule(
            hh.grants,
            hh.base_year,
            ceiling_by_year,
            base.base_ordinary,
            price_for_year,
            option_income_floor=option_floor,
            floor_by_grant=floor_by_grant,
            exercised_shares=exercised_shares,
            unattributed_dollars=realized.unattributed_dollars,
        )
        magi_fn = None
        if strategy in _MAGI_STRATEGIES:

            def magi_fn(year: int, fs: str, _s: str = strategy) -> float:
                return _magi_ceiling_for(hh, _s, year, fs, cpi)

        plan = _score_candidate(
            hh,
            schedule,
            label,
            autofill_fn,
            over,
            ytd,
            end_age,
            magi_ceiling_fn=magi_fn,
            magi_of=_aca_magi if strategy == "aca-safe" else None,
            discount_rate=discount_rate,
            heir_tax_rate=heir_tax_rate,
            qcds=current_plan.qcds if current_plan is not None else None,
            spouse_qcds=current_plan.spouse_qcds if current_plan is not None else None,
            net_inv_income=net_inv_income,
        )
        candidates.append(plan)

    # Baseline candidate: the household's CURRENT schedule + current conversions
    # (not auto-filled), so the winner is never worse than status quo.
    baseline_schedule = hh.effective_schedule()
    baseline_conv = current_plan if current_plan is not None else ConversionPlan()
    hh_copy = copy.deepcopy(hh)
    hh_copy.exercise_schedule = baseline_schedule
    baseline_result = run_scenario(
        hh_copy, baseline_conv, end_age=end_age, ytd=ytd, net_inv_income=net_inv_income
    )
    baseline_cost = _lifetime_total_cost(baseline_result.years)
    baseline_terminal = _terminal_deferred_tax(baseline_result.years, heir_tax_rate)
    baseline_score = _ranking_score(
        baseline_result.years, hh.base_year, discount_rate, baseline_terminal
    )
    baseline_plan = OptimizedPlan(
        "current",
        baseline_schedule,
        baseline_conv,
        baseline_cost,
        [],
        terminal_deferred_tax=baseline_terminal,
        score=baseline_score,
    )
    candidates.append(baseline_plan)

    best = min(candidates, key=lambda c: c.score)
    return OptimizerResult(
        best=best,
        candidates=candidates,
        baseline_cost=baseline_cost,
        baseline_score=baseline_score,
    )


@dataclass
class ScenarioComparison:
    """The optimizer run under several named heir-rate scenarios.

    ``results[s]`` is the optimizer's result under scenario ``s``; its winner is
    that scenario's plan. ``scores[plan][scenario]`` scores each scenario's
    plan under every scenario's rate; ``regret[plan][scenario]`` is that score
    minus the best score any plan achieves under the scenario; ``worst_regret``
    is the per-plan maximum of those.
    """

    rates: dict[str, float]
    results: dict[str, OptimizerResult]
    scores: dict[str, dict[str, float]]
    regret: dict[str, dict[str, float]]
    worst_regret: dict[str, float]

    @property
    def min_regret_plan(self) -> str:
        """Scenario name whose plan has the smallest worst-case regret (ties go
        to the first scenario)."""
        return min(self.worst_regret, key=lambda name: self.worst_regret[name])


def regret_table(
    scores: Mapping[str, Mapping[str, float]],
) -> tuple[dict[str, dict[str, float]], dict[str, float]]:
    """Regret of each plan under each scenario, and each plan's worst case.

    ``scores[plan][scenario]`` is a cost (lower is better). The regret of a plan
    under a scenario is its cost minus the lowest cost any plan reaches there.
    """
    scenarios = {s for per_scenario in scores.values() for s in per_scenario}
    best = {s: min(per[s] for per in scores.values()) for s in scenarios}
    regret = {p: {s: per[s] - best[s] for s in per} for p, per in scores.items()}
    worst = {p: max(r.values()) for p, r in regret.items()}
    return regret, worst


def score_plan(
    hh: Household,
    plan: OptimizedPlan,
    *,
    ytd: YTDSnapshot | None = None,
    end_age: int = 95,
    discount_rate: float = 0.0,
    heir_tax_rate: float = DEFAULT_TERMINAL_IRA_TAX_RATE,
    net_inv_income: float = 0.0,
    exercised: GrantExercises | None = None,
) -> float:
    """Ranking score of an already-built plan under the given heir tax rate.

    ``hh`` is the household as passed to ``optimize_exercises`` (the exercised
    adjustment is applied here the same way)."""
    realized = exercised if exercised is not None else exercises_from_ytd(ytd)
    hh_copy = copy.deepcopy(household_with_exercised(hh, realized))
    hh_copy.exercise_schedule = plan.schedule
    result = run_scenario(
        hh_copy, plan.conversions, end_age=end_age, ytd=ytd, net_inv_income=net_inv_income
    )
    terminal = _terminal_deferred_tax(result.years, heir_tax_rate)
    return _ranking_score(result.years, hh.base_year, discount_rate, terminal)


def optimize_under_scenarios(
    hh: Household,
    scenarios: Mapping[str, float],
    current_plan: ConversionPlan | None = None,
    ytd: YTDSnapshot | None = None,
    end_age: int = 95,
    ceilings: list[tuple[str, str, _AutofillFn]] | None = None,
    *,
    discount_rate: float = 0.0,
    net_inv_income: float = 0.0,
    exercised: GrantExercises | None = None,
) -> ScenarioComparison:
    """Run the optimizer once per named heir-tax-rate scenario and cross-score.

    ``scenarios`` maps a scenario name to its heir tax rate (a fraction). Each
    scenario's winning plan is re-scored under every scenario's rate, giving the
    plans x scenarios table and each plan's worst-case regret (groundwork for a
    minimax-regret choice).
    """
    common = {
        "current_plan": current_plan,
        "ytd": ytd,
        "end_age": end_age,
        "ceilings": ceilings,
        "discount_rate": discount_rate,
        "net_inv_income": net_inv_income,
        "exercised": exercised,
    }
    results = {
        name: optimize_exercises(hh, heir_tax_rate=rate, **common)  # type: ignore[arg-type]
        for name, rate in scenarios.items()
    }
    score_kwargs = {
        "ytd": ytd,
        "end_age": end_age,
        "discount_rate": discount_rate,
        "net_inv_income": net_inv_income,
        "exercised": exercised,
    }
    scores = {
        plan_name: {
            scen_name: score_plan(
                hh,
                results[plan_name].best,
                heir_tax_rate=rate,
                **score_kwargs,  # type: ignore[arg-type]
            )
            for scen_name, rate in scenarios.items()
        }
        for plan_name in scenarios
    }
    regret, worst = regret_table(scores)
    return ScenarioComparison(dict(scenarios), results, scores, regret, worst)
