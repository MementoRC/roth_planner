"""Scenario engine — full multi-year Roth conversion projection.

Produces a year-by-year DataFrame with all income sources, taxes, costs,
IRA balances, brokerage tracking, and net benefit analysis.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from dataclasses import dataclass, field

from engine.aca import aca_ceiling_magi, is_pre_medicare_age, present_household_ages
from engine.earnings import projected_wages
from engine.ira import inherited_ira_drain, inherited_ira_years_remaining
from engine.irmaa import irmaa_for_year, irmaa_next_threshold, irmaa_part_b_for_year
from engine.niit import niit
from engine.roth_five_year import RothConversionLedger, RothExposure
from engine.scenario_compute import (
    compute_aca,
    compute_bracket_room,
    compute_brokerage_dividends,
    compute_conversions,
    compute_federal_tax,
    compute_magi,
    compute_phase,
    compute_rmds,
    compute_social_security,
)
from engine.scenario_types import ConversionPlan, ScenarioResult, YearResult
from engine.tax import (
    LTCG_RATES_MFJ,
    LTCG_RATES_SINGLE,
    LTCG_THRESHOLDS_MFJ,
    LTCG_THRESHOLDS_SINGLE,
    SENIOR_EXTRA_SINGLE,
    STD_DEDUCTION_SINGLE,
    deductions,
    senior_bonus_deduction,
)
from engine.tax_indexing import index_tuple as _index_tuple
from engine.tax_indexing import qcd_limit_for_year
from engine.withdrawal_waterfall import (
    Accounts,
    WaterfallDraw,
    allocate_ira_draw,
    solve_waterfall,
)
from engine.ytd_year import applicable_ytd
from models.household import Household, SurvivorScenario
from models.ytd_income import (
    YTDSnapshot,
    adjusted_taxable_income,
    capital_loss_carryover,
    net_year_capital,
)

# audit-1008 F-20: bounds for re-sizing a waterfall draw whose brokerage gain
# moves the year's own outflows. A dollar matches solve_waterfall's tolerance.
_RESIZE_MAX_PASSES = 8
_RESIZE_TOLERANCE = 1.0


@dataclass
class _YearOutcome:
    """Single-year projection output plus the loop-carried state for the next iteration."""

    yr: YearResult
    your_ira: float
    spouse_ira: float
    your_roth: float
    spouse_roth: float
    brokerage: float
    brokerage_basis: float
    prev_your_ira_begin: float
    prev_spouse_ira_begin: float
    rollover_done: bool
    ya: float
    sa: float
    # IRC §1212(b): net capital loss carried into the NEXT year (long-term).
    capital_loss_carryover: float = 0.0


def _pref_stack_tax(
    ordinary_taxable: float,
    unused_deduction: float,
    prior_pref: float,
    pref: float,
    thresholds: tuple[float, float],
    rates: tuple[float, float, float],
) -> float:
    """0%/15%/20% tax on `pref` preferential income stacked ABOVE `prior_pref`.

    IRC §1(h) worksheet shape: preferential income first absorbs any deduction
    left unused by ordinary income (`unused_deduction`, nonzero only when
    `ordinary_taxable` is 0) and then occupies the band between ordinary
    taxable income and total taxable income. `prior_pref` is preferential
    income already placed in that band (e.g. YTD LTCG in the base year), so the
    two stacks together cost exactly what one combined stack would
    (audit-1008 F-17/F-18).
    """
    ordinary_taxable = max(0.0, ordinary_taxable)
    unused_deduction = max(0.0, unused_deduction)
    prior_pref = max(0.0, prior_pref)
    start = ordinary_taxable + max(0.0, prior_pref - unused_deduction)
    end = ordinary_taxable + max(0.0, prior_pref + max(0.0, pref) - unused_deduction)
    at_15 = max(0.0, min(end, thresholds[1]) - max(start, thresholds[0]))
    at_20 = max(0.0, end - max(start, thresholds[1]))
    return at_15 * rates[1] + at_20 * rates[2]


def _project_year(
    yr_idx: int,
    hh: Household,
    plan: ConversionPlan,
    cpi: float,
    ytd: YTDSnapshot | None,
    net_inv_income: float,
    surv: SurvivorScenario | None,
    your_ira: float,
    spouse_ira: float,
    your_roth: float,
    spouse_roth: float,
    prev_your_ira_begin: float,
    prev_spouse_ira_begin: float,
    brokerage: float,
    rollover_done: bool,
    magi_history: dict[int, float],
    inherited_balances: list[float],
    brokerage_basis: float = 0.0,
    forced_brokerage_draw: float = 0.0,
    forced_your_ira_draw: float = 0.0,
    forced_spouse_ira_draw: float = 0.0,
    forced_your_roth_draw: float = 0.0,
    forced_spouse_roth_draw: float = 0.0,
    forced_early_withdrawal_penalty: float = 0.0,
    conversion_cap: float | None = None,
    waterfall_baseline_tax: float | None = None,
    waterfall_baseline_magi: float | None = None,
    waterfall_baseline_aca_magi: float | None = None,
    waterfall_baseline_taxable: float | None = None,
    irmaa_fallback_magi: float | None = None,
    roth_ledgers: tuple[RothConversionLedger, RothConversionLedger] | None = None,
    capital_loss_carryin: float = 0.0,
) -> _YearOutcome:
    """Compute a single projection year — verbatim extraction of the run_scenario loop body.

    `capital_loss_carryin` (IRC §1212(b)): net capital loss carried in from prior
    years; it nets against this year's realized gains (net_forecast_capital) and
    the unused remainder leaves as `_YearOutcome.capital_loss_carryover`.

    `roth_ledgers` (your, spouse): the owners' Roth principal at the start of the
    year. With the forced Roth draws they give the earnings part of the draw;
    non-qualified earnings are gross income (Pub 590-B). None reports no earnings.

    `irmaa_fallback_magi` (issue #54): the MAGI IRMAA reads when the year has no
    lookback MAGI -- the year's zero-conversion MAGI, see
    :func:`_irmaa_fallback_magi`. None falls back to this year's own MAGI.

    `magi_history` and `inherited_balances` are mutated in place, exactly as
    they were when this code lived inline in the run_scenario loop.

    The `forced_*`/`conversion_cap` params are IRA-withdrawal-waterfall hooks
    (see engine/withdrawal_waterfall.py). All default to inert no-op values;
    `run_scenario` sizes them from `solve_waterfall()` whenever a year's
    baseline `income_needed > 0` (stage 3b activation), calling this function
    a second time with the solved draws.

    `waterfall_baseline_tax` / `waterfall_baseline_magi` / `waterfall_baseline_aca_magi` /
    `waterfall_baseline_taxable` (audit-0805 C8 follow-up): when a forced IRA
    draw coincides with a conversion, `_solve_waterfall_year` SOLVES a genuine
    zero-conversion waterfall for this same year (same prior-year balances)
    and passes its federal_tax_amt/magi/aca_magi/taxable_income through here
    so `conversion_tax`/`aca_loss`/the OBBBA senior-bonus baseline/the LTCG
    bracket-stacking baseline (C2's conversion_ltcg_cost -- the SAME "cost of
    this year's conversion" counterfactual) measure the conversion's OWN
    marginal cost -- not also the tax of a forced draw whose size the
    conversion itself inflated. All default to None, which preserves the
    prior subtraction-based baseline (`combined_gross - conversions`) for
    every year that does NOT go through the waterfall solver.
    """
    _rollover_done = rollover_done

    year = hh.base_year + yr_idx
    ya = hh.your_age + yr_idx
    sa = hh.spouse_age + yr_idx

    # === Survivor scenario: determine filing status and effective ages ===
    survivor_active = surv is not None and year >= surv.death_year + 1
    current_filing_status = "Single" if survivor_active else hh.filing_status

    # IRA rollover: at the first year survivor_active, roll deceased into survivor
    if survivor_active and not _rollover_done:
        assert surv is not None  # narrowing: survivor_active implies surv is not None
        if surv.who_dies == "you":
            spouse_ira += your_ira
            your_ira = 0.0
        else:
            your_ira += spouse_ira
            spouse_ira = 0.0
        _rollover_done = True

    yr = YearResult(year=year, your_age=ya, spouse_age=sa, phase="")
    yr.filing_status = current_filing_status

    # === Waterfall hooks: record the (default no-op) inputs for visibility ===
    # See engine/withdrawal_waterfall.py. yr.forced_brokerage_draw is set
    # later, alongside the balance/basis effect it triggers.
    yr.forced_your_ira_draw = forced_your_ira_draw
    yr.forced_spouse_ira_draw = forced_spouse_ira_draw
    yr.forced_your_roth_draw = forced_your_roth_draw
    yr.forced_spouse_roth_draw = forced_spouse_roth_draw
    yr.forced_early_withdrawal_penalty = forced_early_withdrawal_penalty

    # === Phase classification ===
    yr.phase = compute_phase(ya, sa, year, hh)

    # === IRA balances ===
    yr.your_ira_begin = your_ira
    yr.spouse_ira_begin = spouse_ira
    yr.your_roth_begin = your_roth
    yr.spouse_roth_begin = spouse_roth

    # === Option income ===
    yr.option_income = hh.option_income(year)

    # === Brokerage dividend forecast ===
    # Skip in base year if YTD actuals are provided (they already carry real dividends).
    # yield_rate defaults to 0.0 on GrowthProfile, so this is zero-cost when not configured.
    qual_div_this_year, ord_div_this_year = compute_brokerage_dividends(
        year, hh.base_year, brokerage, hh.brokerage_growth, ytd
    )
    yr.brokerage_qual_div = qual_div_this_year
    yr.brokerage_ord_div = ord_div_this_year

    # === YTD injection (base year only) ===
    # Resolve to a concrete YTDSnapshot for the base year, or None.
    # This avoids repeated `ytd is not None` narrowing for mypy.
    ytd_year: YTDSnapshot | None = ytd if year == hh.base_year else None
    if ytd_year is not None:
        yr.ytd_wages = ytd_year.wages_ytd
        yr.ytd_ltcg = ytd_year.ltcg_ytd
        yr.ytd_stcg = ytd_year.stcg_ytd
        yr.ytd_qualified_dividends = ytd_year.qualified_dividends_ytd
        yr.ytd_ordinary_dividends = ytd_year.ordinary_dividends_ytd
        yr.ytd_dividends = ytd_year.dividends_ytd  # aggregate; backward compat
        yr.ytd_interest = ytd_year.interest_ytd
        yr.ytd_conversions_done = ytd_year.ira_conversions_ytd

    # === Projected part-time wages (W-2, ordinary income) ===
    # Base year: only the part above each person's YTD wages (engine/earnings.py),
    # since wages_ytd is added to gross/MAGI/cash below. The deceased earns nothing.
    _dead = surv.who_dies if survivor_active and surv is not None else None
    yr.your_wages, yr.spouse_wages = projected_wages(
        hh, year, ytd_year, (_dead != "you", _dead != "spouse")
    )
    _projected_wages = yr.your_wages + yr.spouse_wages

    # === Conversions ===
    # NOT MODELED: IRA non-deductible basis (Form 8606)
    # Per IRC §408(d)(2), conversions from a Traditional IRA with non-deductible
    # basis are pro-rated: only (pretax_balance / total_balance) of the converted
    # amount is taxable. This tool assumes basis = $0 (i.e., all Trad IRA dollars
    # are pretax). If you have non-deductible contributions tracked on Form 8606,
    # the actual taxable income from a conversion will be lower than what this
    # tool reports.
    yr.your_conversion, yr.spouse_conversion = compute_conversions(
        year,
        ya,
        sa,
        plan.your_conversions.get(year, 0.0),
        plan.spouse_conversions.get(year, 0.0),
        ytd_year,
        hh.your_rmd_start_age,
        hh.spouse_rmd_start_age,
    )

    # === RMD ===
    # When survivor_active, deceased's IRA was rolled to survivor at death_year+1.
    # The deceased's IRA variable is now 0, so calc_rmd returns 0 naturally.
    # QCD: after death the deceased's QCD limit is unavailable; survivor keeps
    # their own limit (qcd_limit is per-person, so no change needed for survivor).
    (
        yr.your_rmd,
        yr.qcd,
        yr.taxable_rmd,
        yr.spouse_rmd,
        yr.spouse_qcd,
        yr.spouse_taxable_rmd,
    ) = compute_rmds(
        your_ira,
        spouse_ira,
        ya,
        sa,
        hh.your_rmd_start_age,
        hh.spouse_rmd_start_age,
        plan.qcds.get(year, 0.0),
        plan.spouse_qcds.get(year, 0.0),
        # QCD cap is inflation-indexed forward (SECURE 2.0 §307)
        qcd_limit_for_year(hh.qcd_limit, year, cpi),
        your_defer_first_rmd=hh.your_defer_first_rmd,
        spouse_defer_first_rmd=hh.spouse_defer_first_rmd,
        your_prior_year_balance=prev_your_ira_begin,
        spouse_prior_year_balance=prev_spouse_ira_begin,
        # M3 (audit-0720): the beneficiary is the OTHER spouse, only passed
        # when the household elects the sole-beneficiary toggle AND that
        # spouse is still alive (a deceased spouse can't be a beneficiary).
        your_beneficiary_age=(
            sa if hh.spouse_is_sole_beneficiary and not survivor_active else None
        ),
        spouse_beneficiary_age=(
            ya if hh.spouse_is_sole_beneficiary and not survivor_active else None
        ),
    )

    # === C2/scenario-1: base-year RMD net-of-YTD reconciliation ===
    # ytd_year.ira_distributions_ytd ("non-conversion IRA withdrawals") already
    # includes any RMD taken so far this year, and is re-added downstream to
    # combined_gross, MAGI (via magi_ytd), and SS provisional income. The forecast
    # taxable_rmd from compute_rmds() has no YTD awareness, so without this clamp the
    # already-taken portion of the RMD is double-counted in the base year. Mirror the
    # conversion net-of-YTD clamp: reduce the forecast taxable RMD (yours first, then
    # spouse) by the pooled YTD distributions so each income aggregate nets to
    # max(required RMD, actual distributions taken). The reduction is restored below
    # for the brokerage/excess-RMD cash-flow calc (full RMD cash is available
    # regardless of when in the year it was taken), and the gross RMD (your_rmd/
    # spouse_rmd) is never touched, so IRA balances are unaffected.
    _rmd_ytd_reduction = 0.0
    _spouse_rmd_ytd_reduction = 0.0
    if ytd_year is not None and ytd_year.ira_distributions_ytd > 0:
        _dist_remaining = ytd_year.ira_distributions_ytd
        _rmd_ytd_reduction = min(yr.taxable_rmd, _dist_remaining)
        yr.taxable_rmd -= _rmd_ytd_reduction
        _dist_remaining -= _rmd_ytd_reduction
        _spouse_rmd_ytd_reduction = min(yr.spouse_taxable_rmd, _dist_remaining)
        yr.spouse_taxable_rmd -= _spouse_rmd_ytd_reduction

    # === Extra voluntary withdrawals (bracket fill post-RMD) ===
    # C8 (audit-0721): clamp to the IRA balance remaining after RMD/QCD, mirroring
    # the scenario-core-5 conversion clamp below. Without this, a plan
    # extra_withdrawal larger than what the IRA holds records phantom taxable
    # income even though yr.your_ira_end floors at 0.
    yr.extra_withdrawal = min(
        plan.extra_withdrawals.get(year, 0.0),
        max(your_ira - max(yr.your_rmd, yr.qcd), 0.0),
    )
    yr.spouse_extra_withdrawal = min(
        plan.spouse_extra_withdrawals.get(year, 0.0),
        max(spouse_ira - max(yr.spouse_rmd, yr.spouse_qcd), 0.0),
    )

    # === Survivor income gate ===
    # Per IRC §408A(d)(3), a decedent cannot be the distributee of a conversion;
    # the deceased's IRA was rolled to the survivor at death_year+1 (above), so
    # their RMDs already self-zero via the 0 IRA balance.  Conversions and extra
    # withdrawals, however, are read directly from the plan dict and must be
    # explicitly cleared here — before they reach combined_gross / MAGI / tax /
    # and the Roth carry-forward lines (~:572-573).
    if survivor_active and surv is not None:
        if surv.who_dies == "spouse":
            yr.spouse_conversion = 0.0
            yr.spouse_extra_withdrawal = 0.0
        else:  # who_dies == "you"
            yr.your_conversion = 0.0
            yr.extra_withdrawal = 0.0

    # === Waterfall hook: clamp forced IRA draws to the available balance ===
    # Mirrors the extra_withdrawal clamp (:251-258) and the scenario-core-5
    # conversion clamp below. Without this, a forced draw larger than the IRA
    # holds records PHANTOM TAXABLE INCOME in combined_gross (:452-453) even
    # though yr.your_ira_end floors at 0 (:963) — the floor HIDES the over-draw
    # instead of preventing it, and the phantom tax then inflates the very
    # shortfall the draw exists to cover, driving a larger draw next iteration.
    # Mandatory withdrawals (RMD/QCD/extra_withdrawal) have priority.
    forced_your_ira_draw = min(
        forced_your_ira_draw,
        max(your_ira - max(yr.your_rmd, yr.qcd) - yr.extra_withdrawal, 0.0),
    )
    forced_spouse_ira_draw = min(
        forced_spouse_ira_draw,
        max(spouse_ira - max(yr.spouse_rmd, yr.spouse_qcd) - yr.spouse_extra_withdrawal, 0.0),
    )
    # Record the POST-clamp draws, so YearResult reports what was actually
    # withdrawn rather than what the solver asked for.
    yr.forced_your_ira_draw = forced_your_ira_draw
    yr.forced_spouse_ira_draw = forced_spouse_ira_draw
    yr.forced_brokerage_draw = forced_brokerage_draw
    yr.forced_your_roth_draw = forced_your_roth_draw
    yr.forced_spouse_roth_draw = forced_spouse_roth_draw
    yr.forced_early_withdrawal_penalty = forced_early_withdrawal_penalty
    # Earnings in the Roth draws; the non-qualified part is ordinary income below.
    (
        yr.forced_your_roth_earnings_draw,
        yr.forced_spouse_roth_earnings_draw,
        roth_earnings_income,
    ) = _roth_earnings_draws(
        year, ya, sa, roth_ledgers, forced_your_roth_draw, forced_spouse_roth_draw
    )
    yr.roth_earnings_income = roth_earnings_income

    # === scenario-core-5: clamp conversions to available IRA balance ===
    # A planned conversion can exceed the IRA balance when the IRA has been
    # largely depleted by prior-year growth/withdrawals.  Without this clamp,
    # yr.your_conversion records the full planned amount even though
    # yr.your_ira_end is floored at 0 by max(., 0) — inflating combined_gross,
    # taxable income, and the Roth carry-forward by the excess phantom dollars.
    # Mandatory withdrawals (RMD/QCD/extra_withdrawal) have priority; the
    # conversion receives only what remains.
    # The forced waterfall draw is also subtracted: it funds living expenses,
    # so it outranks a discretionary conversion for the same dollars (and per
    # the approved design the draw is sized FIRST, the conversion second).
    _your_avail_for_conv = max(
        your_ira - max(yr.your_rmd, yr.qcd) - yr.extra_withdrawal - forced_your_ira_draw, 0.0
    )
    yr.your_conversion = min(yr.your_conversion, _your_avail_for_conv)
    _spouse_avail_for_conv = max(
        spouse_ira
        - max(yr.spouse_rmd, yr.spouse_qcd)
        - yr.spouse_extra_withdrawal
        - forced_spouse_ira_draw,
        0.0,
    )
    yr.spouse_conversion = min(yr.spouse_conversion, _spouse_avail_for_conv)

    # === Waterfall hook: conversion_cap ===
    # Sized by run_scenario (from the planned pre-cap conversion minus this
    # year's total forced IRA draw) so a forced IRA draw is not immediately
    # re-converted. Applied AFTER the scenario-core-5 balance clamp above.
    # None (default) is a no-op.
    if conversion_cap is not None:
        _total_conv = yr.your_conversion + yr.spouse_conversion
        if _total_conv > conversion_cap:
            _cap_scale = conversion_cap / _total_conv if _total_conv > 0 else 0.0
            yr.your_conversion *= _cap_scale
            yr.spouse_conversion *= _cap_scale

    # === Inherited IRA drains (SECURE Act 10-year rule) ===
    your_inherited_distribution = 0.0
    spouse_inherited_distribution = 0.0
    for idx, iira in enumerate(hh.inherited_iras):
        if year < iira.inherited_year:
            continue  # not yet inherited
        years_remaining = inherited_ira_years_remaining(iira.inherited_year, year)
        if years_remaining <= 0:
            continue  # fully drained
        drain = inherited_ira_drain(inherited_balances[idx], years_remaining)
        if iira.owner == "you":
            your_inherited_distribution += drain
        else:
            spouse_inherited_distribution += drain
        # Apply drain + growth to balance for next year
        inherited_balances[idx] = max(inherited_balances[idx] - drain, 0.0) * (1 + iira.growth_rate)
    yr.your_inherited_distribution = your_inherited_distribution
    yr.spouse_inherited_distribution = spouse_inherited_distribution

    # === Brokerage appreciation rate + realized gains (hoisted for SS provisional income) ===
    # F4: realized_gains is an AGI item required in SS provisional income (IRC §86(b)(2)).
    # It depends only on the begin-of-year brokerage balance and appreciation rate — both
    # known here — so hoisting is safe and does not change any downstream value.
    # Also needed for MAGI ordering (OBBBA senior-bonus phase-out and IRMAA fallback).
    brok_rate = hh.brokerage_rate(year)
    if hh.brokerage_growth is not None:
        brok_appreciation_rate = hh.brokerage_growth.appreciation_for(year)
    else:
        brok_appreciation_rate = brok_rate
    # B1/B2: in the base year, YTD actuals (ytd_year.ltcg_ytd) are the source of
    # truth for realized capital gains and are already wired into the LTCG stack
    # (ytd_ltcg_tax), NIIT (ytd_year.total_investment_income), MAGI (magi_ytd), and
    # SS provisional income. Suppress the forecast estimate in the base year to avoid
    # double-counting the same gains — mirroring the forecast-dividend suppression in
    # compute_brokerage_dividends. ytd_year is non-None only in the base year.
    realized_gains = (
        0.0 if ytd_year is not None else brokerage * brok_appreciation_rate * hh.brok_turnover
    )
    # audit-1008 F-19: turnover sells and reinvests, so the gain it realizes (and
    # is taxed on) steps up cost basis. Captured before the forced-draw gain is
    # folded in below -- that gain leaves the account and must not add basis.
    _turnover_gains = realized_gains

    # === Waterfall hook: forced brokerage draw ===
    # Sized by run_scenario via solve_waterfall(); at the default 0.0 this
    # is a no-op. Draw realizes gain proportional to the current basis
    # fraction, folded into the SAME realized_gains the LTCG stack-walk below
    # consumes, and reduces both brokerage and its basis before this year's
    # appreciation/dividends are applied.
    # `_brokerage_opening_balance` is captured BEFORE that reduction so
    # yr.brokerage_balance (set later, from the reduced `brokerage`) can be
    # overridden back to the TRUE begin-of-year amount -- its documented
    # contract (scenario_types.YearResult.brokerage_balance) is "before...
    # the living-expense debit is applied", and the forced draw IS that
    # debit, just applied earlier in this function than the legacy one.
    _brokerage_opening_balance = brokerage
    yr.forced_brokerage_draw = forced_brokerage_draw
    if forced_brokerage_draw > 0.0:
        _fbd_basis_fraction = (brokerage_basis / brokerage) if brokerage > 0.0 else 0.0
        realized_gains += forced_brokerage_draw * (1 - _fbd_basis_fraction)
        brokerage_basis = max(0.0, brokerage_basis - forced_brokerage_draw * _fbd_basis_fraction)
        brokerage = max(0.0, brokerage - forced_brokerage_draw)
    # Exposure only (#123 slice 3): the FINAL realized gains, turnover + forced draw.
    yr.realized_gains = realized_gains
    yr.capital_loss_carryin = capital_loss_carryin
    # C8: the ONE forecast netting -- IRC §1212(b) carryover against this year's
    # gains, then the §1211(b) cap. `capital_in_agi` is what reaches AGI/MAGI/NII
    # (a net gain, or minus the allowed part of a net loss); `capital_net_loss`
    # feeds the carryover computed once taxable income is known.
    # C8g: in the base year the YTD actuals and the forecast remainder (the forced
    # sale's gain) are ONE year's capital items, so they net together here --
    # YTD short/long + realized_gains - carry-in, one §1211(b) limit, one carryover.
    # The YTD aggregates the helpers below read (magi_ytd, total_investment_income,
    # the SS provisional base, combined_gross) already hold the YTD-ALONE netted
    # figure, so only the DIFFERENCE reaches them: `_cap_ord_extra` (ordinary
    # character) and `_cap_pref_extra` (preferential) are the netted year minus that
    # YTD-alone figure, and `capital_in_agi` is their sum. Outside the base year the
    # YTD-alone figure is zero and they are the whole forecast net.
    _ytd_st = ytd_year.net_short_term_capital_ytd if ytd_year is not None else 0.0
    _ytd_lt = ytd_year.net_long_term_capital_ytd if ytd_year is not None else 0.0
    _ytd_cap_ord = ytd_year.ordinary_capital_gain_ytd if ytd_year is not None else 0.0
    _ytd_cap_pref = ytd_year.preferential_capital_gain_ytd if ytd_year is not None else 0.0
    _net_ord, _net_pref, capital_net_loss = net_year_capital(
        _ytd_st, _ytd_lt + realized_gains, capital_loss_carryin, current_filing_status
    )
    _cap_ord_extra = _net_ord - _ytd_cap_ord
    _cap_pref_extra = _net_pref - _ytd_cap_pref
    capital_in_agi = _cap_ord_extra + _cap_pref_extra

    # === Social Security + taxable SS ===
    # SS survivor step-up: survivor keeps max(your_ss, spouse_ss); implemented in compute_social_security.
    # D-1: MAGI uses taxable SS, not full SS (computed here, before MAGI block).
    # F3/F4: qual_div_this_year and realized_gains are now passed in for provisional income.
    # audit-0805 C12/N1: yr.option_income is the SCHEDULED (forecast) option income
    # for the full year. When realized YTD NQO exercises exceed that schedule (a plan
    # can under-forecast, or the household exercised more than planned), the raw
    # scheduled value understates gross income, SS provisional income, AND MAGI's
    # option-income term. Bound it to the realized amount (mirroring headroom.py's
    # max(0.0, opt - realized) treatment, which nets ON TOP of the unreduced
    # ytd.magi_ytd) so realized income is never lost. For realized <= scheduled this
    # is a no-op (max(opt, nqo_ytd) == opt).
    _nqo_ytd = ytd_year.nqo_exercise_ytd if ytd_year is not None else 0.0
    option_income_bounded = max(yr.option_income, _nqo_ytd)
    # W-2 income the forecast adds this year: option exercises + projected wages.
    w2_income = option_income_bounded + _projected_wages
    (
        yr.your_ss,
        yr.spouse_ss,
        yr.combined_ss,
        yr.taxable_ss_amt,
        yr.ss_provisional_base,
    ) = compute_social_security(
        hh,
        ya,
        sa,
        survivor_active,
        surv.who_dies if surv is not None else None,
        current_filing_status,
        yr.your_conversion,
        yr.spouse_conversion,
        yr.taxable_rmd,
        yr.spouse_taxable_rmd,
        yr.extra_withdrawal,
        yr.spouse_extra_withdrawal,
        w2_income,
        yr.your_inherited_distribution,
        yr.spouse_inherited_distribution,
        ord_div_this_year,
        ytd_year,
        qual_div_this_year,
        capital_in_agi,
        death_year=surv.death_year if surv is not None else None,
        # Waterfall: the forced IRA draws are ordinary distributions (IRC §408(d)(1)) and
        # belong in the §86(b)(2) provisional-income base exactly like the sibling
        # extra_withdrawal quantities passed above. Omitting them understated the taxable
        # portion of SS wherever a draw and a benefit coincide (10 years on the default
        # household, 26 on a large one). Invisible to the combined_gross-vs-magi gap check
        # that caught the parallel MAGI omission, since taxable_ss_amt feeds both.
        forced_your_ira_draw=forced_your_ira_draw,
        forced_spouse_ira_draw=forced_spouse_ira_draw,
        roth_earnings=roth_earnings_income,
    )

    # === MAGI (for IRMAA/ACA — uses full amounts, not taxable) ===
    # D-1: use taxable_ss_amt (up to 85% of SS) not full combined_ss — per §1395r(i)(4)
    # C-7/audit-0805 C12: subtract nqo_exercise_ytd from the BOUNDED option-income
    # contribution when ytd is present. Deriving this from option_income_bounded
    # (rather than raw yr.option_income) gives max(0.0, opt - nqo_ytd) — a floor at
    # zero — instead of the unfloored (and potentially negative) opt - nqo_ytd that
    # silently erased realized income exceeding the schedule.
    # QCD IS excluded from MAGI, so use taxable_rmd / spouse_taxable_rmd.
    # NOTE: realized_gains excluded here; folded into yr.magi in the MAGI ordering block below.
    # Waterfall: the forced IRA draws are ordinary distributions (IRC §408(d)(1)) and belong
    # in MAGI exactly like the sibling extra_withdrawal quantities two lines above. They were
    # added to combined_gross below when the waterfall was wired in but not here, leaving
    # magi short by the whole draw in 23 of 41 projected years — which silently zeroed
    # IRMAA (via magi_history's 2-year lookback), NIIT and ACA for any household whose
    # draw would have carried it across a threshold. The Roth leg (tax-free), the brokerage
    # leg (its realized gain already reaches MAGI via realized_gains) and the §72(t) penalty
    # (a tax, not income) are all correctly excluded.
    w2_income_for_magi = option_income_bounded - _nqo_ytd + _projected_wages
    yr.magi = compute_magi(
        w2_income_for_magi,
        yr.your_conversion,
        yr.spouse_conversion,
        yr.taxable_rmd,
        yr.spouse_taxable_rmd,
        yr.extra_withdrawal,
        yr.spouse_extra_withdrawal,
        yr.taxable_ss_amt,
        yr.your_inherited_distribution,
        yr.spouse_inherited_distribution,
        qual_div_this_year,
        ord_div_this_year,
        ytd_year,
        forced_your_ira_draw=forced_your_ira_draw,
        forced_spouse_ira_draw=forced_spouse_ira_draw,
        roth_earnings=roth_earnings_income,
    )

    # === Brokerage realized gains added to MAGI ===
    # brok_rate, brok_appreciation_rate, and realized_gains were computed above (hoisted
    # for SS provisional income). Add realized_gains to MAGI here for the ordering block.
    yr.magi += capital_in_agi
    magi_history[year] = yr.magi

    # === Combined gross (for tax) ===
    # Includes ordinary income only — LTCG taxed separately at preferential rate
    # audit-0805 N1: use the bounded option-income value (see above) so realized
    # YTD NQO exercises in excess of the schedule are not lost from gross income.
    yr.combined_gross = (
        w2_income
        + yr.your_conversion
        + yr.spouse_conversion
        + yr.taxable_rmd
        + yr.spouse_taxable_rmd
        + yr.extra_withdrawal
        + yr.spouse_extra_withdrawal
        + yr.taxable_ss_amt
        + yr.your_inherited_distribution
        + yr.spouse_inherited_distribution
        + forced_your_ira_draw
        + forced_spouse_ira_draw
        + roth_earnings_income
        # IRC §1211(b): the allowed part of a net capital loss reduces ordinary income
        # (netted with the base year's YTD actuals -- see C8g above).
        + _cap_ord_extra
    )
    # YTD: add all ordinary income components to gross.
    # LTCG and qualified dividends are excluded (taxed at preferential rate).
    # nec_income_ytd and ira_distributions_ytd are ordinary income; include them.
    # ira_conversions_ytd: yr.your_conversion was already reduced by this amount
    # (scenario_compute.py clamp), so adding it back here makes the full planned
    # conversion stack into combined_gross correctly.
    # spouse_ira_conversions_ytd: same symmetric logic — yr.spouse_conversion was
    # reduced by this amount; re-add it so the full spouse conversion appears in gross.
    # audit-0720 F: above_the_line_adjustments_ytd (HSA/deductible-IRA) is subtracted
    # here to match yr.magi's existing treatment (via magi_ytd) — both are AGI-basis
    # aggregates and above-the-line adjustments reduce AGI, hence both the ordinary
    # bracket base and MAGI.
    # audit-0809 Class A (site 1): ordinary_capital_gain_ytd is the IRC §1222-netted,
    # §1211(b)-capped short-term-character leg (stcg_ytd + crypto_stcg_ytd already
    # folded in -- see models/ytd_income.py::_net_capital_gain_split). Using the raw
    # stcg_ytd + crypto_stcg_ytd sum instead let a short-term GAIN stack into ordinary
    # brackets undiminished even when a same-size (or larger) long-term LOSS existed to
    # offset it, and let a net capital loss exceed the $3,000/year statutory cap.
    if ytd_year is not None:
        yr.combined_gross += (
            ytd_year.wages_ytd
            + ytd_year.nec_income_ytd
            + ytd_year.ordinary_capital_gain_ytd
            + ytd_year.ordinary_dividends_ytd
            + ytd_year.interest_ytd
            + ytd_year.ira_conversions_ytd
            + ytd_year.spouse_ira_conversions_ytd
            + ytd_year.ira_distributions_ytd
            + ytd_year.crypto_income_ytd
            - ytd_year.above_the_line_adjustments_ytd
        )
    # Forecast ordinary dividends are ordinary income; qualified dividends are MAGI-only (like LTCG)
    yr.combined_gross += ord_div_this_year

    # === Deductions ===
    # OBBBA phaseout is measured on AGI (muni-excluded), matching estimate_ytd_federal_tax
    # which passes niit_magi_ytd. yr.magi is IRMAA MAGI (includes muni), so strip muni here.
    _phaseout_muni = ytd_year.tax_exempt_interest_ytd if ytd_year is not None else 0.0
    if survivor_active:
        assert surv is not None  # narrowing: survivor_active implies surv is not None
        # Use single-filer std deduction + senior extra; zero deceased age so
        # only the survivor counts toward the senior-extra and OBBBA bonus.
        ya_eff = 0 if surv.who_dies == "you" else ya
        sa_eff = 0 if surv.who_dies == "spouse" else sa
        yr.total_deductions = deductions(
            ya_eff,
            sa_eff,
            STD_DEDUCTION_SINGLE,
            SENIOR_EXTRA_SINGLE,
            filing_status="Single",
            year=year,
            cpi=cpi,
        )
        # MAGI-invariant part, kept for callers that must re-price the
        # MAGI-sensitive senior bonus at a different income (audit-0823 AF-2).
        yr.deductions_before_senior_bonus = yr.total_deductions
        yr.senior_bonus_ya_eff, yr.senior_bonus_sa_eff = ya_eff, sa_eff
        yr.magi_phaseout_basis = yr.magi - _phaseout_muni
        yr.total_deductions += senior_bonus_deduction(
            ya_eff, sa_eff, yr.magi - _phaseout_muni, year=year, cpi=cpi, filing_status="Single"
        )
    else:
        # Non-survivor path. A single-from-the-start household (filing_status
        # "Single", spouse inputs zeroed by the Setup gate) uses the single
        # standard deduction + senior extra; an MFJ couple keeps hh values.
        _std_ded: float
        _senior_extra: float
        if current_filing_status == "Single":
            _std_ded, _senior_extra = STD_DEDUCTION_SINGLE, SENIOR_EXTRA_SINGLE
        else:
            _std_ded, _senior_extra = hh.std_deduction, hh.senior_extra
        yr.total_deductions = deductions(
            ya, sa, _std_ded, _senior_extra, filing_status=current_filing_status, year=year, cpi=cpi
        )
        # MAGI-invariant part — see the survivor branch above (audit-0823 AF-2).
        yr.deductions_before_senior_bonus = yr.total_deductions
        yr.senior_bonus_ya_eff, yr.senior_bonus_sa_eff = ya, sa
        yr.magi_phaseout_basis = yr.magi - _phaseout_muni
        yr.total_deductions += senior_bonus_deduction(
            ya,
            sa,
            yr.magi - _phaseout_muni,
            year=year,
            cpi=cpi,
            filing_status=current_filing_status,
        )

    # === Federal tax + conversion tax (incremental) ===
    # SS "tax torpedo" (audit C6 / scenario-2): recompute taxable SS with the
    # planned conversions removed so conversion_tax below captures the extra SS
    # the conversion pushed into taxability — not just the ordinary bracket
    # delta on the conversion dollars. Only the conversion args change to 0.0.
    # F12: this must be computed BEFORE base_magi so the OBBBA senior-deduction
    # baseline also strips the conversion-induced taxable-SS delta, not just the
    # raw conversion dollars.
    _, _, _, _taxable_ss_no_conv, _ = compute_social_security(
        hh,
        ya,
        sa,
        survivor_active,
        surv.who_dies if surv is not None else None,
        current_filing_status,
        0.0,
        0.0,
        yr.taxable_rmd,
        yr.spouse_taxable_rmd,
        yr.extra_withdrawal,
        yr.spouse_extra_withdrawal,
        w2_income,
        yr.your_inherited_distribution,
        yr.spouse_inherited_distribution,
        ord_div_this_year,
        ytd_year,
        qual_div_this_year,
        capital_in_agi,
        death_year=surv.death_year if surv is not None else None,
        # Waterfall: this baseline call must pass the same forced IRA draws as the
        # actual call above (which computed yr.taxable_ss_amt). Omitting them made
        # conversion_ss_delta capture the forced draw's effect on SS taxability
        # instead of the conversion's, producing a nonzero conversion_tax under
        # plans with ZERO conversions (up to $3,889/yr in 7 of 41 years on the
        # default household). See TestZeroConversionTaxInvariant.
        forced_your_ira_draw=forced_your_ira_draw,
        forced_spouse_ira_draw=forced_spouse_ira_draw,
        roth_earnings=roth_earnings_income,
    )
    conversion_ss_delta = yr.taxable_ss_amt - _taxable_ss_no_conv

    # Baseline (no-conversion) deductions for the incremental conversion tax:
    # recompute the OBBBA bonus at the no-conversion MAGI so a conversion cannot
    # phase out its own baseline deduction (scenario-math-3).
    # F12: also subtract conversion_ss_delta so the baseline MAGI reflects the
    # taxable-SS amount WITHOUT the conversion, capturing the full SS tax torpedo
    # in conversion_tax.
    # audit-0805 C8 follow-up: when the caller (a forced-draw year) has already
    # SOLVED a zero-conversion waterfall for this year, its MAGI is a strictly
    # better baseline than the subtraction below -- the subtraction assumes the
    # draw is conversion-invariant, which is false whenever a draw exists.
    base_magi = (
        waterfall_baseline_magi
        if waterfall_baseline_magi is not None
        else yr.magi - yr.your_conversion - yr.spouse_conversion - conversion_ss_delta
    )
    if survivor_active:
        base_total_deductions = deductions(
            ya_eff,
            sa_eff,
            STD_DEDUCTION_SINGLE,
            SENIOR_EXTRA_SINGLE,
            filing_status="Single",
            year=year,
            cpi=cpi,
        ) + senior_bonus_deduction(
            ya_eff, sa_eff, base_magi - _phaseout_muni, year=year, cpi=cpi, filing_status="Single"
        )
    else:
        _b_std_ded: float
        _b_senior_extra: float
        if current_filing_status == "Single":
            _b_std_ded, _b_senior_extra = STD_DEDUCTION_SINGLE, SENIOR_EXTRA_SINGLE
        else:
            _b_std_ded, _b_senior_extra = hh.std_deduction, hh.senior_extra
        base_total_deductions = deductions(
            ya,
            sa,
            _b_std_ded,
            _b_senior_extra,
            filing_status=current_filing_status,
            year=year,
            cpi=cpi,
        ) + senior_bonus_deduction(
            ya,
            sa,
            base_magi - _phaseout_muni,
            year=year,
            cpi=cpi,
            filing_status=current_filing_status,
        )

    # === Taxable income ===
    yr.taxable_income = max(yr.combined_gross - yr.total_deductions, 0)
    # IRC §1212(b)(2): ATI = taxable income (negative when deductions exceed gross
    # income) + the §1211(b) amount allowed + the §151 deduction. The owner decided
    # the §151 term is $0 (no personal-exemption deduction is modeled).
    # `capital_net_loss` is already the base year's ONE netted loss (YTD + forecast,
    # C8g); the allowed part is in combined_gross. Preferential income (qualified
    # dividends, net gain) is part of the real, unfloored taxable income.
    _preferential = qual_div_this_year + _net_pref
    if ytd_year is not None:
        _preferential += ytd_year.qualified_dividends_ytd
    capital_loss_out = capital_loss_carryover(
        capital_net_loss,
        adjusted_taxable_income(
            yr.combined_gross + _preferential - yr.total_deductions,
            capital_net_loss,
            current_filing_status,
        ),
        current_filing_status,
    )

    yr.federal_tax_amt, yr.marginal_bracket, yr.conversion_tax, base_taxable = compute_federal_tax(
        yr.taxable_income,
        yr.combined_gross,
        yr.your_conversion,
        yr.spouse_conversion,
        base_total_deductions,
        current_filing_status,
        year,
        cpi,
        conversion_ss_delta,
        waterfall_baseline_tax,
        waterfall_baseline_taxable,
    )

    # Waterfall hook: forced early-withdrawal penalty (IRC §72(t)) adds to
    # federal_tax_amt. Default 0.0 is a no-op.
    yr.federal_tax_amt += forced_early_withdrawal_penalty

    # === IRMAA (2-year lookback) ===
    # IRMAA paid in year Y is based on filed MAGI of year Y-2.
    # Resolution priority: prior_year_magi anchor > magi_history > same-year fallback.
    income_year = year - 2
    if income_year in hh.prior_year_magi:
        # User has provided actual filed MAGI for the lookback year
        magi_for_irmaa = hh.prior_year_magi[income_year]
    elif income_year in magi_history:
        # We've already projected the lookback year in this loop
        magi_for_irmaa = magi_history[income_year]
    else:
        # Fallback: lookback year predates the projection window and no anchor provided.
        # Use this year's projected MAGI as a same-year approximation
        # (only reached for yr_idx < 2 when prior_year_magi is empty).
        # Issue #54: in a conversion year it is the ZERO-conversion MAGI, so a
        # conversion's IRMAA lands only at Y+2 (via magi_history), not in Y too.
        magi_for_irmaa = irmaa_fallback_magi if irmaa_fallback_magi is not None else yr.magi
    # irmaa_for_year() adds +2 internally for the 2-year MAGI lookback;
    # pass income-year ages (ya - 2, sa - 2) so Medicare-year ages come out correctly.
    # H1 fix: in survivor years, map the survivor's age into the primary slot that
    # irmaa_for_year reads. For non-MFJ filing status irmaa_for_year only examines
    # your_age_income_year (the "ya" slot); the spouse slot is ignored. So when the
    # surviving party is the spouse (who_dies=="you"), her age must be placed in ya_irmaa
    # so the Medicare-age check fires correctly. Zero the deceased's slot in both cases.
    if survivor_active and surv is not None:
        if surv.who_dies == "you":
            ya_irmaa = sa  # spouse survives → promote to primary slot
            sa_irmaa = 0
        else:  # who_dies == "spouse" → you survive
            ya_irmaa = ya
            sa_irmaa = 0
    else:
        ya_irmaa = ya
        sa_irmaa = sa
    # audit-1008 F-14: SSA applies the filing status of the LOOKBACK return (20 CFR
    # 418.1115; POMS HI 01101.020), not this year's. The returns for the death year
    # and earlier are joint, so payment years death+1 and death+2 use MFJ thresholds
    # (one beneficiary: the decedent's slot is zeroed above). The survivor can ask SSA
    # to use current income instead with Form SSA-44 (death of spouse is a
    # life-changing event); the projection does not assume that appeal is filed.
    if survivor_active and surv is not None and income_year <= surv.death_year:
        irmaa_filing_status = hh.filing_status
    else:
        irmaa_filing_status = current_filing_status
    irmaa_cost, _ = irmaa_for_year(
        magi_for_irmaa,
        ya_irmaa - 2,
        sa_irmaa - 2,
        base_part_b=hh.medicare_part_b_base_monthly * 12,
        filing_status=irmaa_filing_status,
        year=year,  # CMS indexes IRMAA thresholds to the payment year (income_year + 2)
        cpi=cpi,
    )
    yr.irmaa_cost = irmaa_cost
    yr.irmaa_lookback_magi = magi_for_irmaa
    yr.irmaa_part_b = irmaa_part_b_for_year(
        magi_for_irmaa,
        ya_irmaa - 2,
        sa_irmaa - 2,
        base_part_b=hh.medicare_part_b_base_monthly * 12,
        filing_status=irmaa_filing_status,
        year=year,
        cpi=cpi,
    )
    yr.irmaa_part_d = irmaa_cost - yr.irmaa_part_b
    yr.irmaa_room = irmaa_next_threshold(
        yr.magi, filing_status=current_filing_status, year=year + 2, cpi=cpi
    )  # +2: this year's MAGI is judged against payment-year (income_year + 2) thresholds

    # === ACA subsidy loss + clawback ===
    # ACA applies if anyone in household is enrolled and pre-Medicare.
    # Audit B-4: scale the couple benchmark when only one spouse is on ACA.
    # R2-D: a deceased spouse must not count as an ACA enrollee. In survivor
    # years drop the decedent's enrollment so the benchmark scales to the
    # survivor alone (single-from-the-start households already zero the spouse
    # ACA flag via the Setup gate).
    _your_aca_enrolled = hh.your_aca_enrolled and not (
        survivor_active and surv is not None and surv.who_dies == "you"
    )
    _spouse_aca_enrolled = hh.spouse_aca_enrolled and not (
        survivor_active and surv is not None and surv.who_dies == "spouse"
    )
    # audit-1008 F-02: survivor years file Single, and the Single benchmark path
    # reads only the "you" slot. When "you" died the survivor sits in the spouse
    # slot, so promote them into the "you" slot (same routing as
    # aca_irmaa_compute's audit-0823 T1 fix); otherwise the premium came out $0.
    _aca_ya, _aca_sa = ya, sa
    if survivor_active and surv is not None and surv.who_dies == "you":
        _aca_ya, _aca_sa = sa, ya
        _your_aca_enrolled, _spouse_aca_enrolled = _spouse_aca_enrolled, False
    yr.aca_magi, yr.aca_loss, yr.aca_clawback, yr.aca_premium_cost = compute_aca(
        yr.magi,
        yr.combined_ss,
        yr.taxable_ss_amt,
        yr.your_conversion,
        yr.spouse_conversion,
        _aca_ya,
        _aca_sa,
        _your_aca_enrolled,
        _spouse_aca_enrolled,
        hh.aca_benchmark_premium_annual,
        hh.aca_enhanced_subsidies_active,
        hh.advance_aptc_annual,
        current_filing_status,
        year,
        cpi,
        waterfall_baseline_aca_magi,
        # audit-1008 F-39: hh.aca_benchmark_premium_annual is the COUPLE's rate.
        # Rate the survivor's share of it on the MFJ blend path (deceased in the
        # spouse slot, not enrolled) instead of charging them the full couple rate.
        benchmark_filing_status=(
            hh.filing_status if survivor_active and surv is not None else None
        ),
    )
    # Positive clawback = additional tax; negative = additional refund.
    # DO NOT subtract from aca_loss — they model different things.
    if yr.aca_clawback != 0.0:
        yr.federal_tax_amt += yr.aca_clawback

    # === LTCG tax (computed separately at preferential rate) ===
    # Stack-walk 0%/15%/20% brackets: ordinary taxable income sets the
    # starting point; YTD LTCG walks up through the bands.
    # F5: guard widened to include qualified_dividends_ytd (IRC §1(h)(11) — both taxed
    # at preferential rates). If only qual-divs exist and ltcg_ytd==0 the old guard
    # skipped the entire block, applying $0 LTCG-rate tax to qual dividends.
    # audit-0720 F3: crypto_ltcg_ytd is taxed at the same preferential 0/15/20%
    # rates (IRC §1(h)) as ltcg_ytd/qualified_dividends_ytd and must be included
    # in the stack-walk base — it already reaches MAGI/NIIT but was silently
    # skipping the LTCG-rate tax computation itself.
    # audit-0809 Class A (site 2): preferential_capital_gain_ytd is the IRC
    # §1222-netted long-term-character leg (ltcg_ytd + crypto_ltcg_ytd already
    # folded in, net of any offsetting short-term loss -- see
    # models/ytd_income.py::_net_capital_gain_split). qualified_dividends_ytd is
    # NOT part of that netting (dividends are never capital gain/loss) and MUST
    # stay a separate addend here.
    # C8g: the YTD-placed preferential income is the NETTED figure -- a carry-in loss
    # that eats into the YTD gain lowers it (`min(_cap_pref_extra, 0)`); a forecast
    # gain on top is stacked later as ltcg_eligible.
    _ytd_ltcg_total = (
        (
            ytd_year.preferential_capital_gain_ytd
            + min(_cap_pref_extra, 0.0)
            + ytd_year.qualified_dividends_ytd
        )
        if ytd_year is not None
        else 0.0
    )
    # P3-2 (audit-0723): base-year ltcg_eligible below (realized_gains + qual_div_this_year)
    # is force-suppressed to 0.0 whenever ytd_year is not None (see the B1/B2 comment
    # above), so the C2 conversion_ltcg_cost block later in this function — which reuses
    # that same ltcg_eligible — silently drops the conversion-induced bracket-stacking
    # cost on YTD-*actual* realized gains. Compute the without-conversion counterfactual
    # for _ytd_ltcg_total here (mirroring the with-conversion stack immediately below) so
    # the difference can be folded into conversion_ltcg_cost alongside the forecast case.
    _ytd_ltcg_marginal_cost = 0.0
    if ytd_year is not None and _ytd_ltcg_total > 0:
        # Thresholds depend on filing status: Single for survivor years, MFJ otherwise.
        _base_ytd_ltcg_thresholds = (
            LTCG_THRESHOLDS_SINGLE if current_filing_status == "Single" else LTCG_THRESHOLDS_MFJ
        )
        _ytd_ltcg_thresholds = _index_tuple(_base_ytd_ltcg_thresholds, year, cpi, round50=True)
        _ytd_ltcg_start = max(0.0, yr.taxable_income)
        # audit-0823 cluster 1: the end must be capped at TOTAL taxable income
        # (ordinary + LTCG minus all deductions, floored at 0) -- mirroring the
        # audit-0805 C1 fix in engine/tax.py::estimate_ytd_federal_tax (see
        # tax.py:539-548). combined_gross is ordinary-only (preferential gains
        # are excluded -- see the comment at combined_gross's assignment above),
        # so adding _ytd_ltcg_total here does not double-count.
        _ytd_ltcg_end = max(0.0, yr.combined_gross + _ytd_ltcg_total - yr.total_deductions)
        _ytd_ltcg_at_15 = max(
            0.0,
            min(_ytd_ltcg_end, _ytd_ltcg_thresholds[1])
            - max(_ytd_ltcg_start, _ytd_ltcg_thresholds[0]),
        )
        _ytd_ltcg_at_20 = max(0.0, _ytd_ltcg_end - max(_ytd_ltcg_start, _ytd_ltcg_thresholds[1]))
        _ltcg_rates = LTCG_RATES_SINGLE if current_filing_status == "Single" else LTCG_RATES_MFJ
        yr.ytd_ltcg_tax = _ytd_ltcg_at_15 * _ltcg_rates[1] + _ytd_ltcg_at_20 * _ltcg_rates[2]
        # P3-2: without-conversion counterfactual for the SAME _ytd_ltcg_total,
        # stacked from base_taxable (the no-conversion ordinary taxable income)
        # instead of yr.taxable_income (which includes this year's conversion).
        _ytd_ltcg_start_base = max(0.0, base_taxable)
        # audit-0823 cluster 1 (site A, differential follow-up): the end must be
        # capped at the WITHOUT-conversion TOTAL taxable income (base ordinary
        # gross + LTCG minus base deductions, floored at 0) -- mirroring the
        # with-conversion cap immediately above (line ~812) and the audit-0805
        # C1 fix in engine/tax.py::estimate_ytd_federal_tax. This leg is
        # DIFFERENCED against the with-conversion leg to produce
        # _ytd_ltcg_marginal_cost/conversion_ltcg_cost, so BOTH legs must use
        # the same capped shape or the subtraction is statutorily meaningless:
        # leaving this leg uncapped overstated base LTCG tax whenever ordinary
        # income sat below the deduction, understating (or fully zeroing, via
        # the max(0.0, ...) floor below) a real marginal cost.
        # base_gross mirrors compute_federal_tax's own base_gross derivation
        # (combined_gross with this year's conversions and SS delta backed out)
        # so the without-conversion ordinary base is consistent with base_taxable.
        _ytd_base_gross = (
            yr.combined_gross - yr.your_conversion - yr.spouse_conversion - conversion_ss_delta
        )
        _ytd_ltcg_end_base = max(0.0, _ytd_base_gross + _ytd_ltcg_total - base_total_deductions)
        _ytd_ltcg_at_15_base = max(
            0.0,
            min(_ytd_ltcg_end_base, _ytd_ltcg_thresholds[1])
            - max(_ytd_ltcg_start_base, _ytd_ltcg_thresholds[0]),
        )
        _ytd_ltcg_at_20_base = max(
            0.0, _ytd_ltcg_end_base - max(_ytd_ltcg_start_base, _ytd_ltcg_thresholds[1])
        )
        _ytd_ltcg_tax_base = (
            _ytd_ltcg_at_15_base * _ltcg_rates[1] + _ytd_ltcg_at_20_base * _ltcg_rates[2]
        )
        _ytd_ltcg_marginal_cost = max(0.0, yr.ytd_ltcg_tax - _ytd_ltcg_tax_base)
        # grid-05: YTD realized LTCG tax is a real federal tax for the base year
        # but was previously orphaned (computed, never counted in any total). Fold
        # it into federal_tax_amt so lifetime tax / all-in cost reflect it.
        yr.federal_tax_amt += yr.ytd_ltcg_tax

    # === NIIT (3.8% surtax on investment income when MAGI > $250K) ===
    # Net investment income = realized appreciation gains + all dividends (qual + ord)
    # Computed on beginning brokerage balance (carry-forward from prior year)
    # Reuse `realized_gains` (identical operands) so the base-year suppression above
    # also zeroes the forecast NII term; ytd_year.total_investment_income below is then
    # the sole base-year source. Non-base years are unchanged (realized_gains is the
    # same brokerage * brok_appreciation_rate * hh.brok_turnover product).
    net_investment_income = capital_in_agi + qual_div_this_year + ord_div_this_year
    # YTD: add realized gains, dividends, interest to investment income
    if ytd_year is not None:
        net_investment_income += ytd_year.total_investment_income
    # Manual additional NII not otherwise modeled (e.g. interest, off-portfolio
    # gains). Applied uniformly to every projected year, matching the "$/yr"
    # Additional-NII input already consumed by Sweet Spot Finder
    # (all_in_at_conversion) and the ACA+IRMAA Explorer (compute_cost_curves);
    # the Conversion Planner previously had no channel for it, silently
    # omitting NIIT on this income (audit-0802 F1).
    net_investment_income += net_inv_income
    # IRC §1411: realized capital gains belong in NIIT MAGI with no exclusion.
    # yr.magi already includes realized_gains (folded in the MAGI ordering block),
    # so niit_magi only needs to strip tax-exempt muni interest -- excluded not
    # by a §1411(d) carve-out but because IRC §103 keeps it out of gross income
    # (hence out of AGI and §1411(d)'s MAGI) entirely.
    # audit-0805 C10: net_inv_income was already folded into net_investment_income
    # above (the NII side of niit()) but was missing from the MAGI side, so a
    # user-declared manual NII understated the excess-over-threshold and therefore
    # the tax. It is real declared income, so it belongs in MAGI too.
    yr.niit_magi = (
        yr.magi + net_inv_income - (ytd_year.tax_exempt_interest_ytd if ytd_year else 0.0)
    )
    yr.niit_cost = niit(yr.niit_magi, net_investment_income, filing_status=current_filing_status)

    # === All-in cost of conversions ===
    yr.all_in_cost = yr.conversion_tax + yr.irmaa_cost + yr.aca_loss + yr.niit_cost

    # === Bracket room ===
    yr.room_12, yr.room_22, yr.room_24 = compute_bracket_room(
        yr.combined_gross, yr.total_deductions, current_filing_status, year, cpi
    )

    # === Living expenses & brokerage ===
    years_from_base = yr_idx
    yr.living_expenses = hh.living_expenses * (1 + hh.expense_inflation) ** years_from_base

    # Restore the base-year YTD reduction: the full required RMD cash is available for
    # living expenses / excess-RMD reinvestment regardless of when in the year it was
    # taken (see C2/scenario-1 reconciliation above). _*_reduction are 0.0 outside the
    # base year, so forecast years are unchanged.
    after_tax_rmd = (yr.taxable_rmd + _rmd_ytd_reduction) + (
        yr.spouse_taxable_rmd + _spouse_rmd_ytd_reduction
    )  # taxable RMDs (net of QCDs), full pre-YTD-clamp amount
    # The conversion's own tax is paid from cash outside the accounts when the
    # household says so: it stays in federal_tax_amt/all_in_cost but is not a
    # draw on the modelled accounts.
    _conversion_tax_paid_outside = (
        yr.conversion_tax if hh.income_tax_paid_from_outside_cash else 0.0
    )
    available_income = (
        after_tax_rmd
        + yr.extra_withdrawal
        + yr.spouse_extra_withdrawal
        + yr.combined_ss
        # audit-0823 SC-1: credit the BOUNDED option income, not the raw scheduled
        # figure. yr.option_income is the scheduled forecast; option_income_bounded
        # (line ~436) floors it at realized nqo_exercise_ytd and is what feeds
        # gross income / MAGI / yr.federal_tax_amt, which this sum subtracts below.
        # Crediting the raw value while subtracting tax computed on the bounded one
        # charged the household tax on realized NQO income it was never credited as
        # cash. nqo_exercise_ytd is absent from the YTD add-back block below, so
        # nothing else restored it. Projected wages are spendable cash likewise.
        + w2_income
        # Inherited-IRA distributions are spendable, taxable cash (already in
        # combined_gross/MAGI, so already in federal_tax_amt). Omitting them here
        # subtracted their tax with no offsetting inflow, overstating income_needed
        # (audit: unmasked when the hold-to-expiry default removed early option income).
        + yr.your_inherited_distribution
        + yr.spouse_inherited_distribution
        - (yr.federal_tax_amt - _conversion_tax_paid_outside)
        # audit-1008 F-15 (decision D1): NIIT is a federal tax paid in cash with
        # the return, so it is paid like ordinary income tax. Kept OUT of
        # federal_tax_amt because every lifetime total (cum_niit, all_in_cost,
        # scenario_compare's lifetime_niit) already adds niit_cost separately.
        - yr.niit_cost
    )
    # audit-0720 F4: YTD wages/NEC/interest are spendable cash already
    # received this year (already taxed via combined_gross/federal_tax_amt
    # above, which IS subtracted) but were never added back as an inflow —
    # producing a phantom shortfall (understated available_income) for
    # households with substantial YTD ordinary cash income.
    # audit-1008 F-16: realized capital gains (short- or long-term) are NOT
    # added back. The sale proceeds stay inside the brokerage balance, so the
    # gain is not new outside cash; only its tax (in federal_tax_amt) is a
    # cash outflow. This matches how ltcg_ytd and forecast realized_gains are
    # treated.
    # audit-0721 C7: ira_distributions_ytd is also spendable cash already
    # received (taxed via combined_gross/federal_tax_amt) but only the
    # portion absorbed by the forecast RMD is restored via after_tax_rmd
    # (_rmd_ytd_reduction/_spouse_rmd_ytd_reduction above). Any distributions
    # taken BEYOND the forecast RMD (voluntary withdrawals, or distributions
    # taken before RMD age) were never added back anywhere -- add only that
    # excess here to avoid double-counting the RMD-absorbed portion.
    if ytd_year is not None:
        _ytd_dist_excess = max(
            0.0,
            ytd_year.ira_distributions_ytd - _rmd_ytd_reduction - _spouse_rmd_ytd_reduction,
        )
        available_income += (
            ytd_year.wages_ytd + ytd_year.nec_income_ytd + ytd_year.interest_ytd + _ytd_dist_excess
        )
    # audit-0809 follow-up: healthcare is a real non-discretionary cash
    # outflow; previously `irmaa_cost` and `aca_loss` fed ONLY the display
    # metric `all_in_cost` (see the `all_in_cost` line earlier in this
    # function), so the entire healthcare side of the model could not move
    # terminal net worth. Same defect class as the unfunded living expenses
    # fixed in PR #429.
    # `irmaa_cost` is the surcharge ABOVE the base Part B/D premium
    # (engine/irmaa.py subtracts `base_part_b`), so adding it is purely
    # additive and cannot double-count a standard premium already budgeted
    # inside `living_expenses`.
    # `aca_premium_cost` is already net of any advance APTC reconciled
    # through `aca_clawback` -> `federal_tax_amt`, which `available_income`
    # subtracts above -- so it is counted exactly once.
    # IRMAA needs no within-year feedback: `irmaa_for_year` reads MAGI from
    # two years earlier, so this year's draw cannot move this year's
    # surcharge. ACA does, and that is handled in `_solve_waterfall_year`'s
    # `tax_of`.
    _total_cash_need = yr.living_expenses + yr.irmaa_cost + yr.aca_premium_cost
    yr.income_needed = max(_total_cash_need - available_income, 0)
    yr.excess_rmd = max(available_income - _total_cash_need, 0)

    # Brokerage: accumulates excess, grows (appreciation), dividends reinvest, pays cap gains
    # yr.brokerage_balance is the TRUE begin-of-year amount (see the capture
    # above); growth/gain-tax/div/debit below all still key off the
    # (possibly forced-draw-reduced) `brokerage` local, unaffected.
    yr.brokerage_balance = _brokerage_opening_balance
    yr.brokerage_growth = brokerage * brok_appreciation_rate
    # realized_gains, the yr.magi fold, and magi_history[year] were computed earlier
    # (MAGI ordering block) so the phase-out and IRMAA fallback see the full MAGI.
    # Stack-walk LTCG brackets: ordinary taxable income sets the starting
    # point; realized gains + qualified dividends (IRC §1(h)(11)) walk up
    # through 0% / 15% / 20% bands.
    # yr.taxable_income is already ordinary-only; do NOT subtract realized_gains.
    # Thresholds depend on filing status: Single for survivor years, MFJ otherwise.
    _base_ltcg_thresholds = (
        LTCG_THRESHOLDS_SINGLE if current_filing_status == "Single" else LTCG_THRESHOLDS_MFJ
    )
    ltcg_thresholds = _index_tuple(_base_ltcg_thresholds, year, cpi, round50=True)
    ltcg_eligible = max(_cap_pref_extra, 0.0) + qual_div_this_year
    _ltcg_rates = LTCG_RATES_SINGLE if current_filing_status == "Single" else LTCG_RATES_MFJ
    # audit-1008 F-18: the stack ends at TOTAL taxable income, so deduction left
    # unused by ordinary income absorbs preferential income first (the
    # audit-0805 C1 / audit-0823 cluster 1 cap, previously applied only to the
    # YTD block above). audit-1008 F-17: in the base year this year's forecast
    # gain (the forced draw's) stacks ON TOP of the YTD preferential income
    # already placed by that block, not from ordinary income again.
    _ytd_pref_placed = max(0.0, _ytd_ltcg_total)
    yr.brokerage_gain_tax = _pref_stack_tax(
        yr.taxable_income,
        max(0.0, yr.total_deductions - yr.combined_gross),
        _ytd_pref_placed,
        ltcg_eligible,
        ltcg_thresholds,
        _ltcg_rates,
    )

    # C2: the conversion-induced LTCG bracket-stacking bump is a real marginal
    # cost of converting this year. It is already captured in brokerage_gain_tax
    # (and thus lifetime tax), but was missing from the per-year all_in_cost
    # optimization signal. Re-stack the SAME ltcg_eligible at the without-conversion
    # ordinary start and attribute the difference. Kept SEPARATE from conversion_tax
    # so cum_conv_tax / lifetime totals are not double-counted against cum_brok_tax.
    # audit-1008 F-18: the base leg needs the same total-taxable-income cap, or
    # its overstated tax is subtracted from the with-conversion leg and hides a
    # real marginal cost. Unused deduction exists only when base_taxable is 0;
    # a solved waterfall baseline (base_taxable override) with positive taxable
    # income has none.
    _base_ordinary_gross = (
        yr.combined_gross - yr.your_conversion - yr.spouse_conversion - conversion_ss_delta
    )
    _base_unused_deduction = (
        max(0.0, base_total_deductions - _base_ordinary_gross) if base_taxable <= 0 else 0.0
    )
    _brokerage_gain_tax_base = _pref_stack_tax(
        base_taxable,
        _base_unused_deduction,
        _ytd_pref_placed,
        ltcg_eligible,
        ltcg_thresholds,
        _ltcg_rates,
    )
    # P3-2: ltcg_eligible (and thus the two lines above) is 0.0 in the base year
    # (see B1/B2 suppression), so add the YTD-actual marginal cost computed
    # earlier alongside the forecast-sourced one — the two are mutually
    # exclusive per year (ytd_year is only non-None in the base year).
    yr.conversion_ltcg_cost = (
        max(0.0, yr.brokerage_gain_tax - _brokerage_gain_tax_base) + _ytd_ltcg_marginal_cost
    )
    yr.all_in_cost += yr.conversion_ltcg_cost

    total_div = qual_div_this_year + ord_div_this_year

    # audit-0805 C8: yr.income_needed and yr.excess_rmd are two halves of the
    # SAME quantity (living-expense shortfall vs. surplus vs. available_income)
    # split at :769-770, but only the surplus half (excess_rmd) was ever applied
    # here -- a deficit year silently cost nothing. available_income already
    # subtracts yr.federal_tax_amt, so a Roth conversion raises income_needed;
    # without this debit the conversion's real cash cost never depleted any
    # balance, making conversions appear costless in the headline comparison.
    # Debit the shortfall from the same running balance that credits the
    # surplus, floored at 0 (a taxable brokerage account cannot go negative).
    _brokerage_before_expense_debit = (
        brokerage
        + yr.brokerage_growth
        - yr.brokerage_gain_tax
        + total_div  # dividends reinvested (taxable event already captured in income stacks)
        + yr.excess_rmd
    )
    # Basis bookkeeping (IRA-withdrawal-waterfall, stage 3): total_div
    # (reinvested dividends) and yr.excess_rmd are CONTRIBUTIONS and add to basis;
    # yr.brokerage_growth is APPRECIATION and adds nothing, except the part that
    # turnover already realized and taxed (audit-1008 F-19), which is reinvested
    # at market and so raises basis. brokerage_gain_tax does not reduce basis here.
    _brokerage_basis_before_debit = brokerage_basis + total_div + yr.excess_rmd + _turnover_gains
    # Stage 3b activation: when run_scenario has already solved the waterfall
    # for this year (signalled by ANY forced draw being non-default), the
    # shortfall has already been funded via forced_brokerage_draw (subtracted
    # from the OPENING balance above, before this year's growth) plus the
    # forced IRA/Roth draws (which never touch brokerage at all). Debiting
    # yr.income_needed AGAIN here would fund the same shortfall twice -- once
    # from brokerage pre-growth, once from this post-growth balance. Skip the
    # second debit in that case; run_scenario overwrites yr.unfunded_need with
    # the solver's own residual (WaterfallDraw.unfunded) immediately after the
    # call returns.
    _waterfall_active = (
        forced_brokerage_draw > 0.0
        or forced_your_ira_draw > 0.0
        or forced_spouse_ira_draw > 0.0
        or forced_your_roth_draw > 0.0
        or forced_spouse_roth_draw > 0.0
    )
    _expense_debit_amount = 0.0 if _waterfall_active else yr.income_needed
    yr.unfunded_need = max(_expense_debit_amount - _brokerage_before_expense_debit, 0.0)
    brokerage = max(_brokerage_before_expense_debit - _expense_debit_amount, 0.0)
    # The expense debit reduces basis PROPORTIONALLY: on a reduction of D from
    # balance B, basis -= D * (basis / B); guard B <= 0 -> basis 0.
    if _brokerage_before_expense_debit <= 0:
        brokerage_basis = 0.0
    else:
        _expense_debit = _brokerage_before_expense_debit - brokerage
        brokerage_basis = _brokerage_basis_before_debit - _expense_debit * (
            _brokerage_basis_before_debit / _brokerage_before_expense_debit
        )
    brokerage_basis = max(0.0, min(brokerage_basis, brokerage))
    yr.brokerage_basis = brokerage_basis
    # brokerage here is already the post-growth/post-dividend/post-excess_rmd/
    # post-expense-debit CLOSING balance -- expose it so basis (also closing)
    # can be compared like-for-like instead of against the opening
    # yr.brokerage_balance set at the top of this block.
    yr.brokerage_balance_end = brokerage

    # === IRA end of year ===
    # QCD distributions leave the IRA: a QCD exceeding the RMD pulls an extra
    # income-excluded distribution (max(rmd, qcd)), shrinking future RMDs. The
    # excess goes to charity, so it is NOT reinvested (excess_rmd uses taxable_rmd).
    # forced_your_ira_draw/forced_spouse_ira_draw: IRA-withdrawal-waterfall
    # hooks, sized by run_scenario via solve_waterfall(); default 0.0 is a no-op.
    your_withdrawal = (
        yr.your_conversion + max(yr.your_rmd, yr.qcd) + yr.extra_withdrawal + forced_your_ira_draw
    )
    spouse_withdrawal = (
        yr.spouse_conversion
        + max(yr.spouse_rmd, yr.spouse_qcd)
        + yr.spouse_extra_withdrawal
        + forced_spouse_ira_draw
    )

    yr.your_ira_end = max(your_ira - your_withdrawal, 0) * (1 + hh.your_ira_rate(year))
    yr.spouse_ira_end = max(spouse_ira - spouse_withdrawal, 0) * (1 + hh.spouse_ira_rate(year))

    # === Roth end of year ===
    # Credit conversions (only) to Roth; grow tax-free.
    # rmd and extra_withdrawal are NOT Roth-eligible (they go to taxable accounts).
    # forced_your_roth_draw/forced_spouse_roth_draw: IRA-withdrawal-waterfall
    # hooks (tax-free, no income effect); default 0.0 is a no-op.
    yr.your_roth_end = max(
        0.0,
        (your_roth + yr.your_conversion) * (1 + hh.your_roth_rate(year)) - forced_your_roth_draw,
    )
    yr.spouse_roth_end = max(
        0.0,
        (spouse_roth + yr.spouse_conversion) * (1 + hh.spouse_roth_rate(year))
        - forced_spouse_roth_draw,
    )

    # Inherited IRA end-of-year balances (sum by owner, after drain+growth applied above)
    yr.your_inherited_balance_end = sum(
        inherited_balances[i] for i, iira in enumerate(hh.inherited_iras) if iira.owner == "you"
    )
    yr.spouse_inherited_balance_end = sum(
        inherited_balances[i] for i, iira in enumerate(hh.inherited_iras) if iira.owner == "spouse"
    )

    # Carry forward
    your_ira = yr.your_ira_end
    spouse_ira = yr.spouse_ira_end
    your_roth = yr.your_roth_end
    spouse_roth = yr.spouse_roth_end
    prev_your_ira_begin = yr.your_ira_begin
    prev_spouse_ira_begin = yr.spouse_ira_begin

    return _YearOutcome(
        yr=yr,
        your_ira=your_ira,
        spouse_ira=spouse_ira,
        your_roth=your_roth,
        spouse_roth=spouse_roth,
        brokerage=brokerage,
        brokerage_basis=brokerage_basis,
        prev_your_ira_begin=prev_your_ira_begin,
        prev_spouse_ira_begin=prev_spouse_ira_begin,
        rollover_done=_rollover_done,
        ya=ya,
        sa=sa,
        capital_loss_carryover=capital_loss_out,
    )


# Tolerance (dollars) for every MAGI-vs-ceiling comparison in
# _solve_waterfall_year. Shared by the shrink-and-resolve loop and the
# zero-planned-conversion check below so the two cannot drift on what counts
# as a breach (audit-0809 #20).
_MAGI_CEILING_TOL = 1.0


def _strategy_magi_ceiling(
    strategy: str,
    filing_status: str,
    year: int,
    cpi: float,
    your_age: int,
    spouse_age: int,
) -> float | None:
    """MAGI ceiling for a `ConversionPlan.magi_strategy`-governed plan, or
    None when the ceiling has LIFTED ENTIRELY (aca_safe only -- see below).

    Mirrors the SAME ceiling each auto_fill_* room_fn in
    engine/scenario_autofill.py targets, so the waterfall-activation
    conversion_cap enforces exactly what the plan claims:
    - "irmaa_safe": the tier-1 IRMAA threshold, indexed to the PAYMENT year
      (income year + 2 -- the 2-year lookback), matching auto_fill_irmaa_safe.
    - "aca_safe": the 400%-FPL cliff, same-year (no lookback), matching
      auto_fill_aca -- but ONLY while at least one spouse is still under
      Medicare age (engine.aca.is_pre_medicare_age: age < 65). This is an
      AGE-ONLY gate, deliberately independent of ACA marketplace enrollment
      (engine.aca.aca_applies also requires `enrolled`): gating on
      enrollment silently unbounds the ceiling for any household whose
      enrollment flag defaults to False (Household.your_aca_enrolled /
      spouse_aca_enrolled both default False), defeating the "aca_safe"
      strategy the user explicitly selected. Once both spouses are 65+ they
      are on Medicare and there is no ACA subsidy left to protect, so the
      ceiling LIFTS rather than falling back to some other threshold --
      falling back to IRMAA would silently redefine aca_safe as irmaa_safe,
      which a caller can already select directly (audit fix/aca-safe-
      medicare-age-gate).

    `irmaa_next_threshold(0.0, ...)` returns "room from $0 MAGI to the first
    un-crossed tier" -- since the tier-1 threshold is always > 0, that IS the
    tier-1 threshold itself, without reaching into IRMAA_TIERS_MFJ/SINGLE (or
    its leading-underscore _index_irmaa_tiers helper) a second time.

    CALLERS MUST BRANCH ON None, never feed it math.inf: this return value
    feeds a `ceiling - baseline_magi` conversion_cap computation, and
    inf/NaN there can propagate into an actual conversion dollar amount and
    poison the whole projection (the None case must SKIP that arithmetic
    entirely, not participate in it).
    """
    if strategy == "irmaa_safe":
        return irmaa_next_threshold(0.0, filing_status, year=year + 2, cpi=cpi)
    if strategy == "aca_safe":
        anyone_pre_medicare = is_pre_medicare_age(your_age) or is_pre_medicare_age(spouse_age)
        if not anyone_pre_medicare:
            return None
        return aca_ceiling_magi(filing_status, year, cpi)
    raise ValueError(f"unknown ConversionPlan.magi_strategy: {strategy!r}")


def _magi_for_strategy(strategy: str, outcome: _YearOutcome) -> float:
    """The MAGI figure `strategy`'s ceiling is measured against.

    irmaa_safe uses yr.magi (IRMAA-basis MAGI); aca_safe uses yr.aca_magi
    (adds back the non-taxable SS portion per IRC §36B(d)(2)(B)(iii) --
    yr.magi alone would understate it, same identity auto_fill_aca's
    _aca_room relies on).
    """
    return outcome.yr.magi if strategy == "irmaa_safe" else outcome.yr.aca_magi


def _roth_earnings_draws(
    year: int,
    ya: float,
    sa: float,
    ledgers: tuple[RothConversionLedger, RothConversionLedger] | None,
    your_draw: float,
    spouse_draw: float,
) -> tuple[float, float, float]:
    """(your, spouse) earnings in this year's Roth draws, and the part of them
    that is gross income (earnings in a draw that is not qualified)."""
    if ledgers is None:
        return 0.0, 0.0, 0.0
    earned: list[float] = []
    income = 0.0
    for ledger, age, draw in zip(ledgers, (ya, sa), (your_draw, spouse_draw), strict=True):
        earnings = ledger.exposure(year).earnings_part(draw)
        earned.append(earnings)
        if not ledger.earnings_qualified(year, age):
            income += earnings
    return earned[0], earned[1], income


def roth_draw_earnings_income(
    year: int,
    ya: float,
    sa: float,
    ledgers: tuple[RothConversionLedger, RothConversionLedger] | None,
    roth_draw: float,
    your_roth_begin: float,
) -> float:
    """Gross income in a combined Roth draw of ``roth_draw``: the earnings that
    are not qualified, with the draw split between the owners as run_scenario
    splits it (yours first, up to your begin-of-year Roth balance)."""
    your_draw = min(roth_draw, your_roth_begin)
    return _roth_earnings_draws(year, ya, sa, ledgers, your_draw, roth_draw - your_draw)[2]


def waterfall_accounts(
    nd_yr: YearResult,
    brokerage_basis: float,
    your_roth_ledger: RothConversionLedger | None = None,
    spouse_roth_ledger: RothConversionLedger | None = None,
) -> Accounts:
    """The balances this year's waterfall may draw on, read from ``nd_yr`` --
    the year's projection with NO forced draw (none of these depend on the
    conversion).

    Net the IRA ceilings for this year's MANDATORY claims on the same balance
    (RMD/QCD and extra_withdrawal). Offering the gross begin-of-year balance
    would hand the solver dollars that are already spoken for, so it allocates
    them twice and the draw is then silently truncated downstream -- leaving
    the need under-funded while the phantom income is still taxed. Conversions
    are deliberately NOT subtracted: per the approved design the draw is sized
    first and the conversion is capped against the leftover headroom
    afterwards.

    The optional Roth ledgers carry each owner's converted principal so the
    solver can apply the 5-year additional tax (engine.roth_five_year); without
    them no Roth draw is exposed.
    """
    brok_begin = nd_yr.brokerage_balance
    your_exposure = (
        your_roth_ledger.exposure(nd_yr.year) if your_roth_ledger is not None else RothExposure()
    )
    spouse_exposure = (
        spouse_roth_ledger.exposure(nd_yr.year)
        if spouse_roth_ledger is not None
        else RothExposure()
    )
    your_mandatory = max(nd_yr.your_rmd, nd_yr.qcd) + nd_yr.extra_withdrawal
    spouse_mandatory = max(nd_yr.spouse_rmd, nd_yr.spouse_qcd) + nd_yr.spouse_extra_withdrawal
    return Accounts(
        brokerage=brok_begin,
        brokerage_basis_fraction=brokerage_basis / brok_begin if brok_begin > 0 else 0.0,
        your_ira=max(nd_yr.your_ira_begin - your_mandatory, 0.0),
        spouse_ira=max(nd_yr.spouse_ira_begin - spouse_mandatory, 0.0),
        your_roth=nd_yr.your_roth_begin,
        spouse_roth=nd_yr.spouse_roth_begin,
        your_roth_exposure=your_exposure,
        spouse_roth_exposure=spouse_exposure,
    )


def _resize_to_need(
    draw: WaterfallDraw,
    need: float,
    solve: Callable[[float], WaterfallDraw],
    residual: Callable[[WaterfallDraw], float],
) -> WaterfallDraw:
    """audit-1008 F-20: re-size a draw whose brokerage gain moves its own need.

    Selling realizes a gain that moves MAGI, so the year's ACA premium, NIIT and
    ordinary tax (SS provisional income, OBBBA phase-out) can change -- and with
    them the need itself. ``residual(d)`` projects the year with ``d`` and
    returns what is still unfunded (negative: over-drawn); ``solve(n)`` sizes a
    draw for need ``n``. Re-solve against the corrected need until the cash
    raised matches the outcome's own income_needed. An ACA-cliff oscillation is
    bounded and resolved on the conservative (larger-need) side.
    """
    max_need = need
    for _ in range(_RESIZE_MAX_PASSES):
        gap = residual(draw)
        if abs(gap) < _RESIZE_TOLERANCE:
            return draw
        need = max(0.0, need + gap)
        max_need = max(max_need, need)
        draw = solve(need)
    if abs(residual(draw)) < _RESIZE_TOLERANCE:
        return draw
    return dataclasses.replace(solve(max_need), converged=False)


def _solve_waterfall_year(
    yr_idx: int,
    hh: Household,
    plan: ConversionPlan,
    cpi: float,
    ytd: YTDSnapshot | None,
    net_inv_income: float,
    surv: SurvivorScenario | None,
    your_ira: float,
    spouse_ira: float,
    your_roth: float,
    spouse_roth: float,
    prev_your_ira_begin: float,
    prev_spouse_ira_begin: float,
    brokerage: float,
    brokerage_basis: float,
    rollover_done: bool,
    magi_history: dict[int, float],
    inherited_balances: list[float],
    baseline: _YearOutcome,
    irmaa_fallback_magi: float | None = None,
    roth_ledgers: tuple[RothConversionLedger, RothConversionLedger] | None = None,
    capital_loss_carryin: float = 0.0,
) -> _YearOutcome:
    """Solve the IRA-withdrawal waterfall for a shortfall year and re-run
    `_project_year` once more with the solved draws (stage 3b activation).

    `baseline` is the no-op-hooks outcome the caller already computed this
    year (`baseline.yr.income_needed > 0`) -- reused here for its federal
    tax, planned conversion, and begin-of-year account balances so there is
    only ONE tax stack (`_project_year`), never a second one assembled from
    the standalone compute_* helpers.

    `inherited_balances` mutates cumulatively on every `_project_year` call
    (SECURE Act 10-year drain), so every speculative call here (the `tax_of`
    probes, run repeatedly by `solve_waterfall`) gets its own throwaway copy;
    only the FINAL re-run's drain is committed back into the caller's list.
    """
    planned_conversion = baseline.yr.your_conversion + baseline.yr.spouse_conversion
    year = hh.base_year + yr_idx

    def _no_draw_outcome(conversion_cap: float | None) -> _YearOutcome:
        """This year's projection with NO waterfall draw, at a given conversion cap.

        `baseline` already IS that projection whenever the cap does not bind, so
        it is reused rather than paying for an identical `_project_year` call.
        """
        if conversion_cap is None or conversion_cap >= planned_conversion:
            return baseline
        return _project_year(
            yr_idx,
            hh,
            plan,
            cpi,
            ytd,
            net_inv_income,
            surv,
            your_ira,
            spouse_ira,
            your_roth,
            spouse_roth,
            prev_your_ira_begin,
            prev_spouse_ira_begin,
            brokerage,
            rollover_done,
            # Isolation (audit-0805 C8 follow-up prerequisite): this is a
            # SPECULATIVE probe -- unlike `inherited_balances` (already
            # defensively copied below), `magi_history[year]` was previously
            # passed bare and mutated unconditionally inside `_project_year`,
            # so a probe whose conversion_cap != the real plan's could leak a
            # wrong MAGI into the shared history for a later year's IRMAA
            # 2-year lookback to read. Copy-then-discard: only the ONE real
            # final `_project_year` call for this year (below) writes into
            # the caller's actual `magi_history`.
            dict(magi_history),
            list(inherited_balances),
            brokerage_basis=brokerage_basis,
            conversion_cap=conversion_cap,
            irmaa_fallback_magi=irmaa_fallback_magi,
            capital_loss_carryin=capital_loss_carryin,
        )

    def _solve_draw(nd: _YearOutcome, conversion_cap: float | None) -> WaterfallDraw:
        """Size the waterfall draw against `nd`'s shortfall and conversion."""
        need = nd.yr.income_needed
        nd_tax = nd.yr.federal_tax_amt
        nd_aca_premium = nd.yr.aca_premium_cost
        nd_niit = nd.yr.niit_cost
        accounts = waterfall_accounts(nd.yr, brokerage_basis, *(roth_ledgers or (None, None)))

        def tax_of(extra_ordinary: float) -> float:
            # Returns the marginal NON-DISCRETIONARY OUTFLOW of the draw --
            # federal tax PLUS the ACA premium the draw itself triggers --
            # because a draw that pushes ACA MAGI across the 400%-FPL cliff
            # makes the premium jump by the entire subsidy, and the solver
            # must gross the draw up to cover that jump exactly as it already
            # does for marginal tax. The cliff is a discontinuity
            # `solve_waterfall` is already designed to handle conservatively.
            # The early-withdrawal penalty is added by solve_waterfall itself,
            # outside this closure.
            #
            # The probe must SPLIT the speculative draw exactly the way the solver
            # will really take it. Attributing the whole amount to "your" IRA
            # under-reported the tax whenever that balance was the smaller one
            # (the forced-draw clamp truncated the probe), and because swapping the
            # two households swaps which IRA is smaller, the error was asymmetric
            # and broke the me/spouse parity invariants. allocate_ira_draw is the
            # solver's own ordering rule, reused rather than reimplemented.
            #
            # The probe also carries the SAME conversion_cap as `nd`, so the
            # measured delta is the marginal tax of the DRAW alone and not a
            # blend of the draw and a conversion that differs between the two
            # projections being differenced.
            your_probe, spouse_probe = allocate_ira_draw(
                extra_ordinary,
                accounts.your_ira,
                accounts.spouse_ira,
                nd.ya,
                nd.sa,
            )
            speculative = _project_year(
                yr_idx,
                hh,
                plan,
                cpi,
                ytd,
                net_inv_income,
                surv,
                your_ira,
                spouse_ira,
                your_roth,
                spouse_roth,
                prev_your_ira_begin,
                prev_spouse_ira_begin,
                brokerage,
                rollover_done,
                dict(magi_history),  # isolation: speculative tax_of probe, see above
                list(inherited_balances),
                brokerage_basis=brokerage_basis,
                forced_your_ira_draw=your_probe,
                forced_spouse_ira_draw=spouse_probe,
                conversion_cap=conversion_cap,
                irmaa_fallback_magi=irmaa_fallback_magi,
                capital_loss_carryin=capital_loss_carryin,
            )
            # audit-1008 F-15: NIIT is now a cash outflow too, so a draw that
            # raises MAGI past the §1411 threshold is grossed up for it.
            return (
                speculative.yr.federal_tax_amt
                + speculative.yr.aca_premium_cost
                + speculative.yr.niit_cost
            ) - (nd_tax + nd_aca_premium + nd_niit)

        def roth_tax_of(roth_draw: float, ira_draw: float) -> float:
            # Marginal outflow (federal tax, ACA premium, NIIT) of the
            # NON-QUALIFIED earnings in a Roth draw, on top of the IRA draw
            # already taken. Roth earnings are gross income and MAGI but not
            # net investment income (IRC §1411(c)(5)); the projection's NII
            # never includes them, so only the MAGI-driven NIIT moves.
            if roth_ledgers is None:
                return 0.0
            your_roth_draw = min(roth_draw, nd.yr.your_roth_begin)
            spouse_roth_draw = roth_draw - your_roth_draw
            taxable = _roth_earnings_draws(
                year, nd.ya, nd.sa, roth_ledgers, your_roth_draw, spouse_roth_draw
            )[2]
            if taxable <= 0.0:
                return 0.0
            your_probe, spouse_probe = allocate_ira_draw(
                ira_draw, accounts.your_ira, accounts.spouse_ira, nd.ya, nd.sa
            )

            def outflow(your_r: float, spouse_r: float) -> float:
                probe = _project_year(
                    yr_idx,
                    hh,
                    plan,
                    cpi,
                    ytd,
                    net_inv_income,
                    surv,
                    your_ira,
                    spouse_ira,
                    your_roth,
                    spouse_roth,
                    prev_your_ira_begin,
                    prev_spouse_ira_begin,
                    brokerage,
                    rollover_done,
                    dict(magi_history),  # isolation: speculative probe, see above
                    list(inherited_balances),
                    brokerage_basis=brokerage_basis,
                    forced_your_ira_draw=your_probe,
                    forced_spouse_ira_draw=spouse_probe,
                    forced_your_roth_draw=your_r,
                    forced_spouse_roth_draw=spouse_r,
                    conversion_cap=conversion_cap,
                    irmaa_fallback_magi=irmaa_fallback_magi,
                    roth_ledgers=roth_ledgers,
                    capital_loss_carryin=capital_loss_carryin,
                ).yr
                return probe.federal_tax_amt + probe.aca_premium_cost + probe.niit_cost

            return outflow(your_roth_draw, spouse_roth_draw) - outflow(0.0, 0.0)

        draw = solve_waterfall(need, accounts, tax_of, nd.ya, nd.sa, roth_tax_of=roth_tax_of)
        if draw.brokerage_draw <= 0.0:
            return draw

        # audit-1008 F-20: the brokerage leg is sized as exactly `need`, but its
        # gain moves the need itself -- see _resize_to_need.
        def _residual(d: WaterfallDraw) -> float:
            your_roth_draw = min(d.roth_draw, nd.yr.your_roth_begin)
            check = _project_year(
                yr_idx,
                hh,
                plan,
                cpi,
                ytd,
                net_inv_income,
                surv,
                your_ira,
                spouse_ira,
                your_roth,
                spouse_roth,
                prev_your_ira_begin,
                prev_spouse_ira_begin,
                brokerage,
                rollover_done,
                dict(magi_history),  # isolation: speculative probe, see above
                list(inherited_balances),
                brokerage_basis=brokerage_basis,
                forced_brokerage_draw=d.brokerage_draw,
                forced_your_ira_draw=d.your_ira_draw,
                forced_spouse_ira_draw=d.spouse_ira_draw,
                forced_your_roth_draw=your_roth_draw,
                forced_spouse_roth_draw=d.roth_draw - your_roth_draw,
                forced_early_withdrawal_penalty=d.early_withdrawal_penalty,
                conversion_cap=conversion_cap,
                irmaa_fallback_magi=irmaa_fallback_magi,
                roth_ledgers=roth_ledgers,
                capital_loss_carryin=capital_loss_carryin,
            )
            raised = d.brokerage_draw + d.your_ira_draw + d.spouse_ira_draw + d.roth_draw
            return check.yr.income_needed - raised - d.unfunded

        def _solve(n: float) -> WaterfallDraw:
            return solve_waterfall(n, accounts, tax_of, nd.ya, nd.sa, roth_tax_of=roth_tax_of)

        return _resize_to_need(draw, need, _solve, _residual)

    def _base_headroom(zero_conv_nd: _YearOutcome) -> float:
        """Ordinary-income room for a conversion, measured against BASE income only.

        Reuses the engine's own `compute_bracket_room` output (`yr.room_12` /
        `yr.room_22`, already computed inside `_project_year`) rather than
        re-deriving bracket edges here -- a second copy of the bracket math is
        the dual-writer trap this feature was designed to avoid.

        CEILING USED: the top of the 22% bracket (`room_22`) by DEFAULT,
        raised to the top of the 24% bracket (`room_24`) only when the plan
        DECLARES that target via `plan.bracket_target == 3`. Any other value,
        INCLUDING None, keeps the 22% default unchanged.

        Selecting `room_12` while the marginal rate is still 12% was tried and
        is WRONG: it makes a deliberate 22%-bracket-fill plan self-limiting,
        because capping every conversion at the 12% ceiling keeps the marginal
        rate at 12% forever. It inverts the tool's own invariant -- filling 22%
        then leaves MORE IRA at 75 than filling 12%
        (test_scenario_core.py::test_22pct_fill_reduces_ira_more). That
        rejected experiment chose the ceiling from the ACHIEVED MARGINAL RATE
        of the zero-conversion outcome; this reads the plan's DECLARED target
        instead, which is why it does not revive that failure -- 12% has no
        declared-target channel and deliberately does not opt in.

        THE DRAW IS DELIBERATELY EXCLUDED. Measuring the room as
        `ceiling - (base + draw)` was tried and is ALSO wrong: it makes the
        conversion self-throttling, because a larger planned conversion raises
        this year's tax, which inflates the living-expense shortfall, which
        drives a larger IRA draw, which eats the very headroom the conversion
        is then capped against. The net effect is that a LARGER plan converts
        LESS in absolute terms -- a 22k/yr plan left $7,546.86 of IRA at 75
        while a 90k/yr plan left $510,465.89. Sizing against base income alone
        breaks that feedback loop: the cap no longer sees the draw, so the plan
        the user wrote is honoured.

        CONSEQUENCE, deliberate and approved: the bracket ceiling is now a
        TARGET FOR THE CONVERSION, not a hard cap on total ordinary income.
        In a heavy-draw year, base + conversion + draw may EXCEED the 22% top,
        and the engine does NOT suppress that -- suppressing it is precisely the
        self-throttling excluded above. Any overshoot carries IRMAA (2-year
        lookback) and ACA (same-year, cliff) exposure that the UI should
        surface -- UNLESS `plan.magi_strategy` is set (irmaa_safe/aca_safe),
        in which case the MAGI-ceiling block below applies a SECOND, separate
        cap that DOES enforce the relevant threshold (that plan explicitly
        claims the guarantee; a bare bracket-fill plan never did). Measured
        on the default household it never actually binds
        (0 of 41 years for both a 22k/yr and a 90k/yr plan, peak taxable
        $157,364 against a $211,400 ceiling), because the IRA is exhausted by
        the draws before the ceiling is reached -- but a household with larger
        balances or more outside income can overshoot.

        `_no_draw_outcome(0.0)` is already exactly the projection required --
        no forced draws, conversion suppressed -- so the caller passes it in
        (`zero_conv_nd`) rather than this function paying for a second
        identical `_project_year` call; the caller also reuses that same
        outcome as the seed for the marginal-baseline waterfall solve below.
        """
        if plan.bracket_target == 3:
            return zero_conv_nd.yr.room_24
        return zero_conv_nd.yr.room_22

    def _probe_magi(conversion_cap: float, strategy: str) -> float:
        """Achieved MAGI (per `strategy`) from a FULL solve at a candidate
        conversion cap -- draw included, not just the conversion.

        Used only by the MAGI-ceiling shrink-and-resolve loop below to verify
        a candidate cap actually lands under the ceiling once the draw its
        own conversion tax provokes is accounted for. Isolated (dict/list
        copies), like every other speculative probe in this function -- only
        the FINAL draw/outcome computed after the loop is committed to the
        caller's shared magi_history/inherited_balances.
        """
        _nd = _no_draw_outcome(conversion_cap)
        _pdraw = _solve_draw(_nd, conversion_cap)
        _pr_your_roth = min(_pdraw.roth_draw, _nd.yr.your_roth_begin)
        _pr_spouse_roth = _pdraw.roth_draw - _pr_your_roth
        _probe = _project_year(
            yr_idx,
            hh,
            plan,
            cpi,
            ytd,
            net_inv_income,
            surv,
            your_ira,
            spouse_ira,
            your_roth,
            spouse_roth,
            prev_your_ira_begin,
            prev_spouse_ira_begin,
            brokerage,
            rollover_done,
            dict(magi_history),
            list(inherited_balances),
            brokerage_basis=brokerage_basis,
            forced_brokerage_draw=_pdraw.brokerage_draw,
            forced_your_ira_draw=_pdraw.your_ira_draw,
            forced_spouse_ira_draw=_pdraw.spouse_ira_draw,
            forced_your_roth_draw=_pr_your_roth,
            forced_spouse_roth_draw=_pr_spouse_roth,
            forced_early_withdrawal_penalty=_pdraw.early_withdrawal_penalty,
            conversion_cap=conversion_cap,
            irmaa_fallback_magi=irmaa_fallback_magi,
            roth_ledgers=roth_ledgers,
            capital_loss_carryin=capital_loss_carryin,
        )
        return _magi_for_strategy(strategy, _probe)

    # === Draw/conversion solve ===
    # The dependency is ONE-WAY, so a SINGLE solve is exact. A conversion's tax
    # raises the living-expense shortfall the draw must itself fund, so the draw
    # depends on the conversion -- but the cap is measured against BASE income
    # only (see _base_headroom), so the draw does NOT feed back into it. Sizing
    # the conversion first and the draw second therefore lands on the fixed
    # point in one pass; there is nothing left to iterate.
    #
    # This previously ran a max-3-pass loop. That loop was dead: `conv_estimate`
    # was computed once and never updated, so every pass called _solve_draw with
    # identical arguments, reproduced pass 1 exactly, and always broke on the
    # tolerance test -- leaving the "did not stabilise" branch unreachable.
    # Removing it halves the solver calls in a conversion year and moves no
    # projected figure.
    magi_ceiling_converged = True
    if planned_conversion <= 0.0:
        # Nothing to convert, so the two do not interact at all.
        conversion_cap: float | None = None
        draw = _solve_draw(baseline, None)
        waterfall_baseline_tax: float | None = None
        waterfall_baseline_magi: float | None = None
        waterfall_baseline_aca_magi: float | None = None
        waterfall_baseline_taxable: float | None = None
    else:
        # audit-0805 C8 follow-up: also SOLVE a zero-conversion waterfall for
        # THIS SAME year (same prior-year balances -- this is the marginal
        # baseline, NOT run_no_conversion) so conversion_tax/aca_loss/the
        # OBBBA senior-bonus baseline in the final _project_year call below
        # measure only the conversion's own cost. A naive
        # `combined_gross - conversions` subtraction silently attributed the
        # forced draw's own tax to the conversion whenever a draw and a
        # conversion coincide, because the draw's SIZE depends on the
        # conversion (draw -> tax -> larger draw). `zero_conv_nd` (zero
        # conversion, no draw) is reused for both the headroom check AND as
        # the seed for this baseline solve -- one `_project_year` call, two
        # uses, same reuse discipline as the rest of this function.
        #
        # Computed BEFORE conversion_cap (moved up from its original position
        # after the draw solve): neither zero_conv_draw nor zero_conv_outcome
        # depends on conversion_cap (both are solved/projected at a HARD 0.0
        # cap), so this reorder changes no value -- it only lets the MAGI-
        # ceiling block below reuse zero_conv_outcome as its baseline MAGI
        # instead of paying for a third, otherwise-identical _project_year
        # call (waterfall-activation follow-up, see conversion_cap below).
        zero_conv_nd = _no_draw_outcome(0.0)
        zero_conv_draw = _solve_draw(zero_conv_nd, 0.0)
        _zc_your_roth_draw = min(zero_conv_draw.roth_draw, zero_conv_nd.yr.your_roth_begin)
        _zc_spouse_roth_draw = zero_conv_draw.roth_draw - _zc_your_roth_draw
        # Isolation: this is the SOLVED BASELINE, not the real outcome for
        # this year -- it must not leak into the caller's shared
        # magi_history/inherited_balances (see the isolation note on the
        # speculative probes above). dict()/list() copies discard its writes.
        zero_conv_outcome = _project_year(
            yr_idx,
            hh,
            plan,
            cpi,
            ytd,
            net_inv_income,
            surv,
            your_ira,
            spouse_ira,
            your_roth,
            spouse_roth,
            prev_your_ira_begin,
            prev_spouse_ira_begin,
            brokerage,
            rollover_done,
            dict(magi_history),
            list(inherited_balances),
            brokerage_basis=brokerage_basis,
            forced_brokerage_draw=zero_conv_draw.brokerage_draw,
            forced_your_ira_draw=zero_conv_draw.your_ira_draw,
            forced_spouse_ira_draw=zero_conv_draw.spouse_ira_draw,
            forced_your_roth_draw=_zc_your_roth_draw,
            forced_spouse_roth_draw=_zc_spouse_roth_draw,
            forced_early_withdrawal_penalty=zero_conv_draw.early_withdrawal_penalty,
            conversion_cap=0.0,
            irmaa_fallback_magi=irmaa_fallback_magi,
            roth_ledgers=roth_ledgers,
            capital_loss_carryin=capital_loss_carryin,
        )
        waterfall_baseline_tax = zero_conv_outcome.yr.federal_tax_amt
        waterfall_baseline_magi = zero_conv_outcome.yr.magi
        waterfall_baseline_aca_magi = zero_conv_outcome.yr.aca_magi
        waterfall_baseline_taxable = zero_conv_outcome.yr.taxable_income

        # Issue #56: plan.bracket_cap=False (oracle use) projects the plan in full.
        conversion_cap = (
            min(planned_conversion, max(0.0, _base_headroom(zero_conv_nd)))
            if plan.bracket_cap
            else planned_conversion
        )

        # === MAGI-ceiling enforcement (irmaa_safe / aca_safe plans ONLY) ===
        # `plan.magi_strategy` (set by auto_fill_irmaa_safe/auto_fill_aca) is
        # the strategy-identity channel: applying this to a 12/22/24-bracket
        # plan (magi_strategy is None) would be a behaviour regression --
        # those strategies never claimed an IRMAA/ACA guarantee and are
        # correctly bounded by _base_headroom (the bracket ceiling) alone.
        #
        # THE DEFECT THIS CLOSES: conversion_cap above enforces only the
        # bracket ceiling, never the IRMAA/ACA MAGI ceiling -- the guarantee
        # was previously carried SOLELY by auto_fill_irmaa_safe/auto_fill_aca
        # sizing the plan against a draw-blind base_magi, so once the
        # waterfall activated a real, materially larger draw, the achieved
        # yr.magi (base + conversion + draw) could sail past the ceiling the
        # plan claimed to respect.
        #
        # AVOIDING CIRCULARITY: capping conversion against `ceiling -
        # yr.magi` from the year's OWN outcome is circular (that MAGI already
        # includes the conversion's own draw). Cap instead against the
        # zero-conversion baseline (`zero_conv_outcome`, already solved
        # above) -- its MAGI includes the draw needed to fund living expenses
        # at ZERO conversion, which is NOT itself a function of the
        # conversion being sized.
        #
        # A nonzero conversion still raises this year's tax and therefore the
        # draw beyond the zero-conversion baseline, so the first-pass cap can
        # undershoot the truth. Verify the ACHIEVED MAGI against a full solve
        # at the candidate cap and shrink-and-resolve if it still breaches,
        # bounded at 3 extra passes; the loop's `else` (no `break` reached)
        # marks non-convergence EXPLICITLY via `magi_ceiling_converged`
        # rather than silently leaving the household over the ceiling.
        if plan.magi_strategy is not None:
            _ceiling = _strategy_magi_ceiling(
                plan.magi_strategy,
                zero_conv_nd.yr.filing_status,
                year,
                cpi,
                *present_household_ages(hh, year),
            )
            # _ceiling is None -- the ceiling LIFTED ENTIRELY (aca_safe, once
            # both spouses are 65+: Medicare in effect, no ACA subsidy left
            # to protect). Skip the cap/shrink loop entirely
            # rather than feeding it math.inf -- conversion_cap is computed
            # below as (ceiling - baseline_magi), and inf arithmetic there
            # can propagate inf/NaN into an actual conversion dollar amount.
            if _ceiling is not None:
                _baseline_magi = _magi_for_strategy(plan.magi_strategy, zero_conv_outcome)
                conversion_cap = min(conversion_cap, max(0.0, _ceiling - _baseline_magi))
                for _ in range(3):
                    _achieved = (
                        _baseline_magi
                        if conversion_cap <= 0.0
                        else _probe_magi(conversion_cap, plan.magi_strategy)
                    )
                    if _achieved <= _ceiling + _MAGI_CEILING_TOL:
                        break
                    if conversion_cap <= 0.0:
                        # Already at the floor and still over the ceiling: even a
                        # ZERO conversion cannot fund this year's living expenses
                        # without crossing it. Nothing left to shrink -- accepted
                        # per the approved design, but must be surfaced.
                        magi_ceiling_converged = False
                        break
                    conversion_cap = max(0.0, conversion_cap - (_achieved - _ceiling))
                else:
                    magi_ceiling_converged = False

        draw = _solve_draw(_no_draw_outcome(conversion_cap), conversion_cap)

    # solve_waterfall returns a single combined roth_draw; split it against
    # the two Roth balances (your first, spouse absorbs the remainder) since
    # _project_year needs the per-owner amounts to reduce each balance.
    your_roth_draw = min(draw.roth_draw, baseline.yr.your_roth_begin)
    spouse_roth_draw = draw.roth_draw - your_roth_draw

    final_inherited = list(inherited_balances)
    outcome = _project_year(
        yr_idx,
        hh,
        plan,
        cpi,
        ytd,
        net_inv_income,
        surv,
        your_ira,
        spouse_ira,
        your_roth,
        spouse_roth,
        prev_your_ira_begin,
        prev_spouse_ira_begin,
        brokerage,
        rollover_done,
        magi_history,
        final_inherited,
        brokerage_basis=brokerage_basis,
        forced_brokerage_draw=draw.brokerage_draw,
        forced_your_ira_draw=draw.your_ira_draw,
        forced_spouse_ira_draw=draw.spouse_ira_draw,
        forced_your_roth_draw=your_roth_draw,
        forced_spouse_roth_draw=spouse_roth_draw,
        forced_early_withdrawal_penalty=draw.early_withdrawal_penalty,
        conversion_cap=conversion_cap,
        waterfall_baseline_tax=waterfall_baseline_tax,
        waterfall_baseline_magi=waterfall_baseline_magi,
        waterfall_baseline_aca_magi=waterfall_baseline_aca_magi,
        waterfall_baseline_taxable=waterfall_baseline_taxable,
        irmaa_fallback_magi=irmaa_fallback_magi,
        roth_ledgers=roth_ledgers,
        capital_loss_carryin=capital_loss_carryin,
    )
    # The solver's own residual/convergence flag is authoritative -- it
    # accounts for the brokerage + IRA + Roth allocation as a whole, which
    # _project_year (funding one account at a time) cannot re-derive.
    outcome.yr.unfunded_need = draw.unfunded
    outcome.yr.waterfall_converged = draw.converged
    outcome.yr.waterfall_ira_leg_saturated = draw.ira_leg_saturated
    if planned_conversion > 0.0:
        outcome.yr.conversion_funding_gain = max(
            outcome.yr.realized_gains - zero_conv_outcome.yr.realized_gains, 0.0
        )
    # audit-0809 #20 (HIGH): the MAGI-ceiling block above lives entirely in
    # the `else` of `planned_conversion <= 0.0`, so a zero-planned year
    # verified nothing and reported the guarantee honoured by default. The
    # living-expense draw is sized whether or not a conversion is planned, so
    # it can carry MAGI over the ceiling on its own -- the SAME household
    # state the `conversion_cap <= 0.0` branch already surfaces as False when
    # a NONZERO plan shrinks to the floor, and exactly the condition
    # ScenarioYear.magi_ceiling_converged documents ("even a zero conversion
    # could not fund living expenses without crossing the ceiling").
    # Reporting True here made the answer turn on whether the plan dict
    # happened to hold 0.0 rather than an amount the cap then shrank to 0.0.
    #
    # Measured against the ACHIEVED outcome rather than a probe: it costs no
    # extra solve and it is the exact MAGI this year projected.
    #
    # _solve_waterfall_year runs ONLY in shortfall years, so a breach in a
    # year with no shortfall (a large RMD already covering living expenses)
    # is NOT caught here. That gap is closed on the shared per-year path in
    # run_scenario, right after this function's call site -- see the check
    # there guarded on `outcome.yr.magi_ceiling_converged` still being True.
    if planned_conversion <= 0.0 and plan.magi_strategy is not None:
        _zero_ceiling = _strategy_magi_ceiling(
            plan.magi_strategy,
            baseline.yr.filing_status,
            year,
            cpi,
            *present_household_ages(hh, year),
        )
        # None -- ceiling lifted (Medicare, aca_safe only); nothing to check.
        if _zero_ceiling is not None:
            _zero_achieved = _magi_for_strategy(plan.magi_strategy, outcome)
            if _zero_achieved > _zero_ceiling + _MAGI_CEILING_TOL:
                magi_ceiling_converged = False
    outcome.yr.magi_ceiling_converged = magi_ceiling_converged
    inherited_balances[:] = final_inherited
    return outcome


def in_rmd_era(hh: Household, your_age: float, spouse_age: float) -> bool:
    """True once either person is at or past their own RMD start age.

    The one RMD-era rule shared by the engine accumulator and the RMD Squeeze
    page (audit-1026 F-17). A spouse only counts on a joint (MFJ) return.

    In survivor years (from death_year + 1) only the survivor's age counts:
    the deceased's IRA has rolled into the survivor's, whose own RMD age then
    governs every RMD (audit-1101 F-07). The year is read off your age, which
    keeps ticking on the projection's your-age axis after either death.
    """
    surv = hh.survivor
    if surv is not None and hh.base_year + int(your_age - hh.your_age) > surv.death_year:
        if surv.who_dies == "you":
            return spouse_age >= hh.spouse_rmd_start_age
        return your_age >= hh.your_rmd_start_age
    if your_age >= hh.your_rmd_start_age:
        return True
    return hh.filing_status == "MFJ" and spouse_age >= hh.spouse_rmd_start_age


def rmd_era_years(hh: Household, years: list[YearResult]) -> list[YearResult]:
    """The projection years that fall in the household's RMD era."""
    return [yr for yr in years if in_rmd_era(hh, yr.your_age, yr.spouse_age)]


def first_rmd_era_age(hh: Household, years: list[YearResult]) -> int:
    """Your age in the first RMD-era year (your-age axis); your own RMD age if none."""
    era = rmd_era_years(hh, years)
    return int(era[0].your_age) if era else hh.your_rmd_start_age


def run_scenario(
    hh: Household,
    plan: ConversionPlan,
    name: str = "Scenario",
    end_age: int = 95,
    ytd: YTDSnapshot | None = None,
    net_inv_income: float = 0.0,
) -> ScenarioResult:
    """
    Run a full projection from base_year through end_age.

    Phase 1 (your_age < hh.your_rmd_start_age): Conversion years — you and/or spouse convert
    Phase 2 (your_age >= hh.your_rmd_start_age): RMD years — forced distributions, spouse may still convert
    """
    results = []
    ytd = applicable_ytd(hh, ytd)
    state = ProjectionState.initial(hh)
    cum_conv_tax = 0.0
    cum_irmaa = 0.0
    cum_aca = 0.0
    cum_aca_premium = 0.0
    cum_niit = 0.0
    cum_rmd_tax = 0.0
    cum_brok_tax = 0.0

    total_years = end_age - hh.your_age + 1

    for yr_idx in range(total_years):
        outcome = project_year_step(yr_idx, hh, plan, ytd, net_inv_income, state)
        state.advance(outcome)
        yr = outcome.yr
        ya = outcome.ya
        sa = outcome.sa

        # Accumulate totals
        cum_conv_tax += yr.conversion_tax
        cum_irmaa += yr.irmaa_cost
        cum_aca += yr.aca_loss
        cum_aca_premium += yr.aca_premium_cost
        cum_niit += yr.niit_cost
        if in_rmd_era(hh, ya, sa) or yr.extra_withdrawal > 0 or yr.spouse_extra_withdrawal > 0:
            # Exclude conversion_tax from the RMD-phase accumulator so total_rmd_tax
            # reflects only the pure RMD burden.  In overlap years (RMD fires while
            # a spouse is still converting), federal_tax_amt already absorbs
            # conversion_tax; cum_conv_tax also accumulates it — subtracting here
            # ensures each year's conversion tax is counted exactly once across
            # total_rmd_tax + total_conv_tax (audit 0705 #views-financial-5).
            # scenario-core-4: federal_tax_amt includes extra_withdrawal_tax (elective
            # bracket-fill withdrawals); this is intentional grouping — the total
            # lifetime tax is unaffected.  extra_withdrawal_tax is NOT separately
            # tracked, so it lands in cum_rmd_tax rather than cum_conv_tax.
            # audit-2026-07-13 defect A: extra_withdrawal has no age gate in the
            # engine (it can fire pre-RMD), but this accumulator originally only
            # fired on the RMD-age gate — a PRE-RMD extra_withdrawal's tax impact
            # (correctly present in yr.federal_tax_amt) was silently dropped from
            # the lifetime total. The OR-clauses above ensure any year with a
            # non-zero extra_withdrawal is also swept in, without double-adding
            # RMD-phase years (single `if`/single addition per year either way).
            cum_rmd_tax += yr.federal_tax_amt - yr.conversion_tax
        cum_brok_tax += yr.brokerage_gain_tax

        results.append(yr)

    return ScenarioResult(
        name=name,
        years=results,
        household=hh,
        plan=plan,
        total_your_conv=sum(yr.your_conversion for yr in results),
        total_spouse_conv=sum(yr.spouse_conversion for yr in results),
        total_conv_tax=cum_conv_tax,
        total_irmaa=cum_irmaa,
        total_aca_loss=cum_aca,
        total_aca_premium=cum_aca_premium,
        total_niit=cum_niit,
        total_rmd_tax=cum_rmd_tax,
        total_brok_tax=cum_brok_tax,
    )


@dataclass
class ProjectionState:
    """The loop-carried state of a projection, between two calendar years.

    Factored out of run_scenario (issue #598) so a caller that sizes a year's
    conversion -- engine/scenario_autofill.py -- can project the SAME years
    (see project_year_with_draw) instead of approximating them. ``copy()``
    gives a throwaway state for a speculative probe.
    """

    your_ira: float
    spouse_ira: float
    your_roth: float
    spouse_roth: float
    prev_your_ira_begin: float
    prev_spouse_ira_begin: float
    brokerage: float
    brokerage_basis: float
    rollover_done: bool
    # Accumulates projected MAGI per calendar year for IRMAA 2-year lookback
    magi_history: dict[int, float]
    # Mutable copies of inherited IRA balances (one per InheritedIRA), keyed by index
    inherited_balances: list[float]
    # Converted Roth principal by conversion year, for the 5-year additional tax.
    your_roth_ledger: RothConversionLedger = field(default_factory=RothConversionLedger)
    spouse_roth_ledger: RothConversionLedger = field(default_factory=RothConversionLedger)
    # IRC §1212(b): net capital loss carried into the next year (long-term).
    capital_loss_carryover: float = 0.0

    @classmethod
    def initial(cls, hh: Household) -> ProjectionState:
        """Begin-of-base-year state for ``hh``."""
        return cls(
            your_ira=hh.your_ira,
            spouse_ira=hh.spouse_ira,
            your_roth=hh.your_roth,
            spouse_roth=hh.spouse_roth,
            # ira-rmd-1: seed prior-year balance with hh.your_ira when defer_first_rmd is
            # elected. Without this, prev_*_ira_begin stays 0.0 when base_year age ==
            # rmd_start_age+1 (the doubled year), and calc_rmd's prior_year_balance > 0
            # guard (ira.py:91) silently suppresses the deferred prior-year RMD term.
            prev_your_ira_begin=hh.your_ira if hh.your_defer_first_rmd else 0.0,
            prev_spouse_ira_begin=hh.spouse_ira if hh.spouse_defer_first_rmd else 0.0,
            brokerage=hh.brokerage_start,
            # Derived cost basis of the brokerage balance (bookkeeping only -- see
            # Household.brokerage_start_basis docstring). None resolves to full basis.
            brokerage_basis=(
                hh.brokerage_start_basis
                if hh.brokerage_start_basis is not None
                else hh.brokerage_start
            ),
            rollover_done=False,
            magi_history={},
            inherited_balances=[iira.balance for iira in hh.inherited_iras],
            your_roth_ledger=RothConversionLedger(hh.your_roth, hh.your_first_roth_year),
            spouse_roth_ledger=RothConversionLedger(hh.spouse_roth, hh.spouse_first_roth_year),
            capital_loss_carryover=max(0.0, hh.prior_year_lt_loss_carryover),
        )

    def copy(self) -> ProjectionState:
        """An isolated copy (the mutable history/balance containers are copied too)."""
        return dataclasses.replace(
            self,
            magi_history=dict(self.magi_history),
            inherited_balances=list(self.inherited_balances),
            your_roth_ledger=self.your_roth_ledger.copy(),
            spouse_roth_ledger=self.spouse_roth_ledger.copy(),
        )

    def advance(self, outcome: _YearOutcome) -> None:
        """Carry ``outcome``'s end-of-year balances into the next year."""
        # Draws come out of the begin-of-year balance, so they consume the
        # ledger before this year's conversion joins it.
        yr = outcome.yr
        self.your_roth_ledger.record_draw(yr.forced_your_roth_draw)
        self.spouse_roth_ledger.record_draw(yr.forced_spouse_roth_draw)
        self.your_roth_ledger.record_conversion(yr.year, yr.your_conversion)
        self.spouse_roth_ledger.record_conversion(yr.year, yr.spouse_conversion)
        self.your_ira = outcome.your_ira
        self.spouse_ira = outcome.spouse_ira
        self.your_roth = outcome.your_roth
        self.spouse_roth = outcome.spouse_roth
        self.brokerage = outcome.brokerage
        self.brokerage_basis = outcome.brokerage_basis
        self.prev_your_ira_begin = outcome.prev_your_ira_begin
        self.prev_spouse_ira_begin = outcome.prev_spouse_ira_begin
        self.rollover_done = outcome.rollover_done
        self.capital_loss_carryover = outcome.capital_loss_carryover


def project_year_step(
    yr_idx: int,
    hh: Household,
    plan: ConversionPlan,
    ytd: YTDSnapshot | None,
    net_inv_income: float,
    state: ProjectionState,
) -> _YearOutcome:
    """Project ONE year exactly as run_scenario does, waterfall included.

    Mutates ``state.magi_history`` and ``state.inherited_balances`` (as the
    run_scenario loop always did) but NOT the balances -- call
    ``state.advance(outcome)`` to carry them forward. Pass ``state.copy()``
    for a speculative probe.
    """
    ytd = applicable_ytd(hh, ytd)
    cpi = hh.cpi_assumption
    surv: SurvivorScenario | None = hh.survivor
    irmaa_fallback = _irmaa_fallback_magi(yr_idx, hh, plan, ytd, net_inv_income, state)
    inherited_balances = state.inherited_balances
    magi_history = state.magi_history
    # IRA-withdrawal-waterfall (stage 3b): baseline call with every hook
    # at its inert default. inherited_balances mutates cumulatively per
    # call (SECURE Act drain), so the baseline gets its own copy -- it is
    # only committed to the real list if it turns out to BE this year's
    # final outcome (income_needed <= 0, no solver call needed).
    _inherited_baseline = list(inherited_balances)
    outcome = _project_year(
        yr_idx,
        hh,
        plan,
        cpi,
        ytd,
        net_inv_income,
        surv,
        state.your_ira,
        state.spouse_ira,
        state.your_roth,
        state.spouse_roth,
        state.prev_your_ira_begin,
        state.prev_spouse_ira_begin,
        state.brokerage,
        state.rollover_done,
        magi_history,
        _inherited_baseline,
        brokerage_basis=state.brokerage_basis,
        irmaa_fallback_magi=irmaa_fallback,
        capital_loss_carryin=state.capital_loss_carryover,
    )
    if outcome.yr.income_needed > 0:
        outcome = _solve_waterfall_year(
            yr_idx,
            hh,
            plan,
            cpi,
            ytd,
            net_inv_income,
            surv,
            state.your_ira,
            state.spouse_ira,
            state.your_roth,
            state.spouse_roth,
            state.prev_your_ira_begin,
            state.prev_spouse_ira_begin,
            state.brokerage,
            state.brokerage_basis,
            state.rollover_done,
            magi_history,
            inherited_balances,
            outcome,
            irmaa_fallback,
            roth_ledgers=(state.your_roth_ledger, state.spouse_roth_ledger),
            capital_loss_carryin=state.capital_loss_carryover,
        )
    else:
        inherited_balances[:] = _inherited_baseline
    # audit-0809 #20 no-shortfall follow-up (the LIMIT PR #437 documented
    # at _solve_waterfall_year's zero-planned-conversion check, above):
    # that check -- and the whole rest of the MAGI-ceiling machinery --
    # lives inside _solve_waterfall_year, which only runs when
    # outcome.yr.income_needed > 0. A year with NO shortfall (a large
    # forced RMD alone covers living expenses) never calls it, so a
    # breach carried by that forced RMD went unchecked and the flag's
    # True default stood unchallenged. This sits on the shared
    # per-year path BOTH branches above rejoin, so it reaches every
    # year regardless of which branch ran.
    #
    # Guarded on the flag still being True: _solve_waterfall_year (when
    # it DID run) knows why it gave up -- floored conversion_cap at
    # zero, or an achieved MAGI still over ceiling after the
    # shrink-and-resolve loop -- and this check has no access to that
    # reasoning, only the achieved MAGI. It must only ever CLEAR the
    # flag, never set it back to True, or an in-tolerance achieved
    # figure here could silently overwrite a real solver-reported
    # breach.
    if plan.magi_strategy is not None and outcome.yr.magi_ceiling_converged:
        _ceiling = _strategy_magi_ceiling(
            plan.magi_strategy,
            outcome.yr.filing_status,
            outcome.yr.year,
            cpi,
            *present_household_ages(hh, outcome.yr.year),
        )
        # None -- ceiling lifted (Medicare, aca_safe only); nothing to check.
        if (
            _ceiling is not None
            and _magi_for_strategy(plan.magi_strategy, outcome) > _ceiling + _MAGI_CEILING_TOL
        ):
            outcome.yr.magi_ceiling_converged = False
    return outcome


def project_year_with_draw(
    yr_idx: int,
    hh: Household,
    plan: ConversionPlan,
    ytd: YTDSnapshot | None,
    net_inv_income: float,
    state: ProjectionState,
    draw: WaterfallDraw | None,
) -> _YearOutcome:
    """Project ONE year with a GIVEN waterfall draw applied (None = no draw),
    without solving for it.

    The same single tax stack project_year_step's waterfall solve finishes
    with (draws split exactly as its final call splits them), at a fraction of
    the cost: engine/scenario_autofill.py (issue #598) solves the draw jointly
    with the conversion it sizes and needs only these single evaluations.
    Mutates ``state.magi_history`` / ``state.inherited_balances`` like
    project_year_step -- pass ``state.copy()`` for a speculative probe.

    With no draw, a shortfall is funded from the brokerage account as a SALE
    (#123 C2): the gain it realizes, draw x (1 - basis / balance), is priced
    into the same year's tax, NIIT and MAGI exactly as a forced brokerage draw
    is, sized by _resize_to_need against the need its own gain moves. The
    legacy expense debit realized no gain and ran after tax was computed.
    Only the brokerage is sold; a need it cannot cover stays unfunded.
    """
    ytd = applicable_ytd(hh, ytd)
    irmaa_fallback = _irmaa_fallback_magi(yr_idx, hh, plan, ytd, net_inv_income, state)
    if draw is not None:
        return _project_given_draw(
            yr_idx, hh, plan, ytd, net_inv_income, state, draw, irmaa_fallback
        )
    sale = _expense_sale(yr_idx, hh, plan, ytd, net_inv_income, state, irmaa_fallback)
    outcome = _project_given_draw(
        yr_idx, hh, plan, ytd, net_inv_income, state, sale, irmaa_fallback
    )
    if sale.brokerage_draw > 0.0:
        outcome.yr.unfunded_need = sale.unfunded
        outcome.yr.waterfall_converged = sale.converged
    return outcome


_NO_DRAW = WaterfallDraw(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0, True)


def _no_marginal_tax(_draw: float) -> float:
    """A brokerage-only sale has no IRA leg, so solve_waterfall never prices one."""
    return 0.0


def _expense_sale(
    yr_idx: int,
    hh: Household,
    plan: ConversionPlan,
    ytd: YTDSnapshot | None,
    net_inv_income: float,
    state: ProjectionState,
    irmaa_fallback: float | None,
) -> WaterfallDraw:
    """The brokerage sale that funds this year's shortfall when no draw is given.

    Zero when there is no shortfall or no opening brokerage balance. Probes run
    on isolated copies of ``state``.
    """
    nd = _project_given_draw(
        yr_idx, hh, plan, ytd, net_inv_income, state.copy(), _NO_DRAW, irmaa_fallback
    )
    need = nd.yr.income_needed
    if need <= 0.0 or nd.yr.brokerage_balance <= 0.0:
        return _NO_DRAW
    accounts = dataclasses.replace(
        waterfall_accounts(nd.yr, state.brokerage_basis),
        your_ira=0.0,
        spouse_ira=0.0,
        your_roth=0.0,
        spouse_roth=0.0,
    )

    def _solve(n: float) -> WaterfallDraw:
        return solve_waterfall(n, accounts, _no_marginal_tax, nd.ya, nd.sa)

    def _residual(d: WaterfallDraw) -> float:
        check = _project_given_draw(
            yr_idx, hh, plan, ytd, net_inv_income, state.copy(), d, irmaa_fallback
        )
        return check.yr.income_needed - d.brokerage_draw - d.unfunded

    return _resize_to_need(_solve(need), need, _solve, _residual)


def _project_given_draw(
    yr_idx: int,
    hh: Household,
    plan: ConversionPlan,
    ytd: YTDSnapshot | None,
    net_inv_income: float,
    state: ProjectionState,
    draw: WaterfallDraw,
    irmaa_fallback: float | None,
) -> _YearOutcome:
    """One _project_year call with ``draw`` split as project_year_step's final call splits it."""
    your_roth_draw = min(draw.roth_draw, state.your_roth)
    return _project_year(
        yr_idx,
        hh,
        plan,
        hh.cpi_assumption,
        ytd,
        net_inv_income,
        hh.survivor,
        state.your_ira,
        state.spouse_ira,
        state.your_roth,
        state.spouse_roth,
        state.prev_your_ira_begin,
        state.prev_spouse_ira_begin,
        state.brokerage,
        state.rollover_done,
        state.magi_history,
        state.inherited_balances,
        brokerage_basis=state.brokerage_basis,
        forced_brokerage_draw=draw.brokerage_draw,
        forced_your_ira_draw=draw.your_ira_draw,
        forced_spouse_ira_draw=draw.spouse_ira_draw,
        forced_your_roth_draw=your_roth_draw,
        forced_spouse_roth_draw=draw.roth_draw - your_roth_draw,
        forced_early_withdrawal_penalty=draw.early_withdrawal_penalty,
        irmaa_fallback_magi=irmaa_fallback,
        roth_ledgers=(state.your_roth_ledger, state.spouse_roth_ledger),
        capital_loss_carryin=state.capital_loss_carryover,
    )


def _irmaa_fallback_magi(
    yr_idx: int,
    hh: Household,
    plan: ConversionPlan,
    ytd: YTDSnapshot | None,
    net_inv_income: float,
    state: ProjectionState,
) -> float | None:
    """Issue #54: the MAGI a year with no lookback MAGI prices its IRMAA on.

    None when real lookback MAGI exists (prior_year_magi or magi_history for
    Y-2) or the plan converts nothing this year; the year's own MAGI is then
    the estimate, as before. Otherwise the year's ZERO-conversion MAGI --
    excluding the conversion and the draw/sale it forces -- from the same
    per-year solve on an isolated copy of ``state``, so a conversion's IRMAA
    lands only at Y+2 (through magi_history), never in Y as well.
    """
    year = hh.base_year + yr_idx
    income_year = year - 2
    if income_year in hh.prior_year_magi or income_year in state.magi_history:
        return None
    if plan.your_conversions.get(year, 0.0) + plan.spouse_conversions.get(year, 0.0) <= 0.0:
        return None
    zero_plan = dataclasses.replace(
        plan,
        your_conversions={**plan.your_conversions, year: 0.0},
        spouse_conversions={**plan.spouse_conversions, year: 0.0},
    )
    zero = project_year_step(yr_idx, hh, zero_plan, ytd, net_inv_income, state.copy())
    return zero.yr.magi


def run_no_conversion(
    hh: Household,
    end_age: int = 95,
    ytd: YTDSnapshot | None = None,
    net_inv_income: float = 0.0,
) -> ScenarioResult:
    """Baseline scenario: no conversions at all.

    ``net_inv_income`` is the user's additional net investment income (the
    Assumptions NIIT estimate), passed straight to run_scenario (audit-1008 F-78).
    """
    return run_scenario(
        hh, ConversionPlan(), "No Conversion", end_age, ytd=ytd, net_inv_income=net_inv_income
    )
