"""Data-only types for the scenario engine.

Pure dataclasses with no dependency on engine.scenario — extracted so
scenario_autofill.py can import them without a circular import.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from models.household import Household


@dataclass
class YearResult:
    """All computed values for a single year."""

    year: int
    your_age: int
    spouse_age: int
    phase: str  # "options", "clean", "ss_conv", "squeeze", "rmd"
    filing_status: str = (
        ""  # per-year filing status ("MFJ"/"Single"); "Single" after a survivor transition (U2)
    )

    # IRA balances (beginning of year)
    your_ira_begin: float = 0.0
    spouse_ira_begin: float = 0.0
    your_roth_begin: float = 0.0
    spouse_roth_begin: float = 0.0

    # Income sources
    option_income: float = 0.0
    # Projected part-time W-2 wages beyond the base year's YTD wages (engine/earnings.py).
    your_wages: float = 0.0
    spouse_wages: float = 0.0
    your_conversion: float = 0.0
    spouse_conversion: float = 0.0
    your_rmd: float = 0.0
    qcd: float = 0.0
    taxable_rmd: float = 0.0
    spouse_rmd: float = 0.0
    spouse_qcd: float = 0.0
    spouse_taxable_rmd: float = 0.0
    your_ss: float = 0.0
    spouse_ss: float = 0.0
    combined_ss: float = 0.0
    taxable_ss_amt: float = 0.0
    # The non-SS income that fed the IRC §86(b)(2) provisional-income formula
    # for this year, i.e. the base taxable_ss_amt was priced from:
    #     taxable_ss(combined_ss, ss_provisional_base) == taxable_ss_amt
    # Surfaced for audit-0823 AF-2 so a caller sizing an ADDITIONAL ordinary
    # draw can re-price taxable SS at the post-draw base instead of assuming
    # taxable SS is invariant to the draw. See
    # engine.scenario_compute.compute_social_security.
    ss_provisional_base: float = 0.0

    extra_withdrawal: float = (
        0.0  # voluntary excess withdrawal from your IRA (post-RMD bracket fill)
    )
    spouse_extra_withdrawal: float = (
        0.0  # voluntary excess withdrawal from spouse IRA (post-RMD bracket fill)
    )

    # YTD actuals (base year only, when ytd snapshot provided)
    ytd_wages: float = 0.0
    ytd_ltcg: float = 0.0
    ytd_stcg: float = 0.0
    ytd_dividends: float = 0.0  # aggregate (qualified + ordinary); backward compat
    ytd_qualified_dividends: float = 0.0
    ytd_ordinary_dividends: float = 0.0
    ytd_interest: float = 0.0
    ytd_conversions_done: float = 0.0
    ytd_ltcg_tax: float = 0.0  # LTCG tax computed separately

    # Aggregates
    combined_gross: float = 0.0
    total_deductions: float = 0.0
    # total_deductions MINUS the OBBBA senior-bonus deduction, i.e. the part
    # that does NOT move with MAGI. The bonus phases out at $0.06 per $1 of
    # MAGI above the threshold, so a caller sizing an additional draw must
    # re-price it at the post-draw MAGI; keeping the invariant part separate
    # avoids re-deriving the survivor age-zeroing and Single/MFJ table choice
    # made at engine/scenario.py:566-591. audit-0823 AF-2.
    deductions_before_senior_bonus: float = 0.0
    # The remaining inputs senior_bonus_deduction() was called with, so it can
    # be re-evaluated at a different MAGI without re-deriving them. The ages are
    # survivor-EFFECTIVE (the deceased's age is zeroed so only the survivor
    # counts toward the bonus); magi_phaseout_basis is the muni-stripped AGI the
    # phase-out is measured on, since the phase-out is an AGI test while yr.magi
    # is IRMAA-basis and includes muni interest. audit-0823 AF-2.
    senior_bonus_ya_eff: int = 0
    senior_bonus_sa_eff: int = 0
    magi_phaseout_basis: float = 0.0
    taxable_income: float = 0.0
    magi: float = 0.0  # for IRMAA/ACA (uses full RMD, full SS)
    # NIIT MAGI per IRC §1411(d): excludes muni interest, which IRC §103 keeps out of
    # gross income (vs. yr.magi which is IRMAA-compatible)
    niit_magi: float = 0.0
    aca_magi: float = 0.0  # ACA MAGI per IRC §36B(d)(2)(B): yr.magi + non-taxable SS portion

    # Tax & costs
    federal_tax_amt: float = 0.0
    marginal_bracket: float = 0.0
    conversion_tax: float = 0.0
    irmaa_cost: float = 0.0  # annual Part B + Part D surcharge; == irmaa_part_b + irmaa_part_d
    irmaa_part_b: float = 0.0  # annual Part B share of irmaa_cost
    irmaa_part_d: float = 0.0  # annual Part D share of irmaa_cost
    aca_loss: float = 0.0
    aca_clawback: float = 0.0  # Form 8962 excess-APTC repayment (positive = owed, negative = refund); added to federal_tax_amt
    aca_premium_cost: float = 0.0  # out-of-pocket ACA premium actually paid this year (benchmark - PTC), net of any advance APTC already reconciled through aca_clawback; FUNDED via income_needed, unlike the display-only delta aca_loss
    niit_cost: float = 0.0
    conversion_ltcg_cost: float = 0.0  # C2: conversion-induced LTCG bracket-stacking cost; added to all_in_cost only (NOT conversion_tax) to avoid double-counting cum_brok_tax
    all_in_cost: float = 0.0

    # Bracket room
    room_12: float = 0.0
    room_22: float = 0.0
    # Room to the top of the 24% bracket. Exists so the conversion cap can
    # resolve the ceiling for a plan that declares bracket_target == 3
    # (see ConversionPlan.bracket_target); unused by any 12%/22% plan.
    room_24: float = 0.0
    irmaa_room: float = 0.0

    # Brokerage (excess RMD tracking)
    living_expenses: float = 0.0
    income_needed: float = 0.0
    excess_rmd: float = 0.0
    # audit-0805 C8: the portion of income_needed that the brokerage balance
    # could NOT cover this year (shortfall > available brokerage). Falling
    # back to an IRA withdrawal is DELIBERATELY out of scope -- see the debit
    # comment in engine/scenario.py's brokerage-update block.
    unfunded_need: float = 0.0
    # brokerage_balance is the OPENING (begin-of-year) balance -- set before
    # this year's growth, reinvested dividends, excess_rmd contribution, and
    # the living-expense debit are applied (engine/scenario.py:824).
    brokerage_balance: float = 0.0
    # brokerage_balance_end is the CLOSING (end-of-year) balance -- after
    # this year's growth, reinvested dividends, excess_rmd contribution, and
    # the living-expense debit (engine/scenario.py, set alongside
    # brokerage_basis). brokerage_basis is ALSO a closing-of-year quantity,
    # so it must be compared against brokerage_balance_end, never against
    # brokerage_balance -- comparing basis to the opening balance is an
    # apples-to-oranges footgun this field exists to remove.
    brokerage_balance_end: float = 0.0
    brokerage_basis: float = 0.0  # derived cost basis of brokerage_balance_end (bookkeeping only; see Household.brokerage_start_basis)
    brokerage_growth: float = 0.0
    brokerage_gain_tax: float = 0.0
    brokerage_qual_div: float = 0.0  # qualified dividends (MAGI-only / LTCG rate)
    brokerage_ord_div: float = 0.0  # ordinary dividends (ordinary income stack)

    # IRA-withdrawal-waterfall (stage 3a plumbing only -- not yet activated;
    # engine/withdrawal_waterfall.py solves the fixed-point, wiring lands in
    # stage 3b). All default to inert no-op values.
    forced_brokerage_draw: float = 0.0
    forced_your_ira_draw: float = 0.0
    forced_spouse_ira_draw: float = 0.0
    forced_your_roth_draw: float = 0.0
    forced_spouse_roth_draw: float = 0.0
    forced_early_withdrawal_penalty: float = 0.0
    # Earnings part of each owner's Roth draw (Pub 590-B ordering: contributions,
    # then conversions, then earnings). Non-qualified earnings are gross income.
    forced_your_roth_earnings_draw: float = 0.0
    forced_spouse_roth_earnings_draw: float = 0.0
    # The NON-QUALIFIED part of those earnings draws: the ordinary income that
    # enters combined_gross / MAGI (exposure of the run_scenario local).
    roth_earnings_income: float = 0.0
    # FORECAST realized brokerage gains only: turnover gain plus the forced
    # brokerage draw's gain (exposure of the _project_year local). In the base
    # year with YTD actuals loaded, the turnover leg is 0 and EXCLUDES YTD actual
    # gains (ytd_ltcg), which already sit in the YTD stack. For a full-year
    # base-year figure, add ytd_ltcg.
    realized_gains: float = 0.0
    # §1212(b) loss carried into this year, already netted in the scenario's capital figure.
    capital_loss_carryin: float = 0.0
    # The year-2 MAGI this year's IRMAA was priced on.
    irmaa_lookback_magi: float | None = None
    # False ONLY when the tax gross-up iteration failed to settle (it
    # oscillated, or pinned against the IRA ceiling and still left the
    # household short). It is NOT a resource-exhaustion signal: test
    # `unfunded_need > 0` for that.
    waterfall_converged: bool = True
    # The IRA leg hit its ceiling and the waterfall moved on to the Roth.
    # Routine and informational -- true in every year funded partly from the
    # Roth, which for a decumulating household is most late years. Kept
    # separate from `waterfall_converged`, which previously conflated the two
    # and made 17 fully-funded years report solver failure.
    waterfall_ira_leg_saturated: bool = False
    # Realized gain of the brokerage sale this year's conversion forced (the
    # sale's gain minus the same year's gain at zero conversion). 0 when the
    # conversion's tax is paid from outside cash or no conversion is planned.
    conversion_funding_gain: float = 0.0
    # True (default, and always true for non-magi-governed plans) unless a
    # magi_strategy-governed plan (irmaa_safe/aca_safe) breached its MAGI
    # ceiling in THIS year, by either of two independent checks in
    # engine.scenario:
    #   - in a shortfall year, _solve_waterfall_year's shrink-and-resolve
    #     loop exhausted its iteration budget -- i.e. even a zero conversion
    #     could not fund living expenses without crossing the ceiling;
    #   - in ANY year (shortfall or not), run_scenario's shared per-year
    #     check catches a breach the shortfall-only solver never runs for --
    #     e.g. a large forced RMD alone carrying MAGI over the ceiling in a
    #     year with no shortfall at all.
    # Explicit rather than silent per the accepted design: a large forced
    # draw (planned conversion, or a forced RMD) may carry MAGI over the
    # ceiling with nothing left to shrink, but the caller must be able to
    # tell WHEN that happened.
    magi_ceiling_converged: bool = True

    # Inherited IRA distributions (SECURE Act 10-year rule)
    your_inherited_distribution: float = 0.0
    spouse_inherited_distribution: float = 0.0
    your_inherited_balance_end: float = 0.0  # sum of inherited balances for "you" at end of year
    spouse_inherited_balance_end: float = (
        0.0  # sum of inherited balances for "spouse" at end of year
    )

    # IRA end of year
    your_ira_end: float = 0.0
    spouse_ira_end: float = 0.0
    your_roth_end: float = 0.0
    spouse_roth_end: float = 0.0


@dataclass
class ConversionPlan:
    """User-specified conversion amounts per year."""

    your_conversions: dict[int, float] = field(default_factory=dict)  # year -> amount
    spouse_conversions: dict[int, float] = field(default_factory=dict)
    qcds: dict[int, float] = field(default_factory=dict)  # year -> QCD amount
    spouse_qcds: dict[int, float] = field(default_factory=dict)  # year -> spouse QCD amount
    extra_withdrawals: dict[int, float] = field(
        default_factory=dict
    )  # year -> voluntary excess (your IRA)
    spouse_extra_withdrawals: dict[int, float] = field(
        default_factory=dict
    )  # year -> voluntary excess (spouse IRA)
    # Waterfall-activation MAGI-ceiling identity (IRA-withdrawal-waterfall
    # follow-up): set by auto_fill_irmaa_safe/auto_fill_aca ("irmaa_safe" /
    # "aca_safe") so engine.scenario's conversion_cap can enforce the SAME
    # MAGI ceiling the plan targets, INCLUDING the forced IRA draw the
    # waterfall adds -- without this identity, the bracket cap (room_22) is
    # the only enforced ceiling and an IRMAA/ACA-safe plan can breach its own
    # threshold once a draw coincides with the conversion. None (default,
    # every 12%/22%/24%/custom plan) is a no-op: only the bracket cap
    # applies, unchanged.
    magi_strategy: str | None = None
    # Declares which bracket ceiling this plan was sized to, indexed the same
    # way engine.tax.indexed_bracket_ceiling indexes BRACKETS_MFJ/
    # BRACKETS_SINGLE: 1 = top of 12%, 2 = top of 22%, 3 = top of 24%. None
    # (default) means "use the default 22% ceiling" -- the no-op every
    # 12%/22%/custom plan takes. Exists because run_scenario otherwise has no
    # way to know which ceiling a plan was sized to, and clipped every
    # bracket-fill plan to room_22 regardless of its actual target (issue
    # #465).
    bracket_target: int | None = None
    # Issue #56: False projects each planned conversion in full instead of
    # capping it at the bracket room (scenario._base_headroom). Oracle/testing
    # use only -- no UI path sets it, so the default keeps the cap.
    bracket_cap: bool = True


@dataclass
class ScenarioResult:
    """Complete multi-year projection output."""

    name: str
    years: list[YearResult]
    household: Household
    plan: ConversionPlan

    # Summary
    total_your_conv: float = 0.0
    total_spouse_conv: float = 0.0
    total_conv_tax: float = 0.0
    total_irmaa: float = 0.0
    total_aca_loss: float = 0.0
    total_aca_premium: float = 0.0  # cumulative out-of-pocket ACA premiums actually paid
    total_niit: float = 0.0
    total_rmd_tax: float = 0.0  # cumulative tax during RMD years
    total_brok_tax: float = 0.0  # cumulative brokerage capital gains tax
    # Tax year of a YTD snapshot that was passed but NOT applied because it is not
    # the base year (#129); None when no snapshot was passed or it was applied.
    ytd_ignored_tax_year: int | None = None

    def years_as_dicts(self) -> list[dict]:
        """Convert to list of dicts for DataFrame creation."""
        return [yr.__dict__ for yr in self.years]
