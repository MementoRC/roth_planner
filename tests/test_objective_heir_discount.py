"""Step 3a: the optimizer objective takes a discount rate and an heir tax rate
and can run under named heir-rate scenarios with a regret cross-evaluation.

All households here are synthetic.
"""

from __future__ import annotations

import pytest

from engine.exercise_optimizer import (
    DEFAULT_TERMINAL_IRA_TAX_RATE,
    HEIR_TAX_RATE_HIGH,
    HEIR_TAX_RATE_LOW,
    _ranking_score,
    _terminal_deferred_tax,
    optimize_exercises,
    optimize_under_scenarios,
    regret_table,
)
from engine.scenario_autofill import auto_fill_22
from engine.scenario_types import ConversionPlan, YearResult
from models.household import Household
from views.optimizer_panel import regret_caption


def _no_conversions(hh: Household, ytd: object, net_inv_income: float = 0.0) -> ConversionPlan:
    return ConversionPlan()


_CEILINGS = [
    ("never-convert", "top-of-12", _no_conversions),
    ("fill-22", "top-of-22", auto_fill_22),
]


def _household() -> Household:
    return Household(
        your_age=62,
        spouse_age=60,
        your_ira=1_200_000,
        spouse_ira=1_200_000,
        brokerage_start=1_500_000,
        living_expenses=60_000,
        grants=[],
    )


def _year(year: int, tax: float = 0.0, **kw: float) -> YearResult:
    return YearResult(
        year=year, your_age=60, spouse_age=60, phase="clean", federal_tax_amt=tax, **kw
    )


def test_constants_and_default_rate() -> None:
    assert HEIR_TAX_RATE_LOW == 0.12
    assert HEIR_TAX_RATE_HIGH == 0.32
    assert DEFAULT_TERMINAL_IRA_TAX_RATE == 0.24


def test_zero_discount_and_24pct_reproduce_the_old_objective() -> None:
    hh = _household()
    default = optimize_exercises(hh, end_age=80, ceilings=_CEILINGS)
    explicit = optimize_exercises(
        hh, end_age=80, ceilings=_CEILINGS, discount_rate=0.0, heir_tax_rate=0.24
    )
    for a, b in zip(default.candidates, explicit.candidates, strict=True):
        assert a.score == pytest.approx(b.score)
        assert a.score == pytest.approx(a.lifetime_all_in + a.terminal_deferred_tax)


def test_higher_heir_rate_raises_terminal_term_and_never_prefers_more_pretax() -> None:
    hh = _household()
    low = optimize_exercises(hh, end_age=72, ceilings=_CEILINGS, heir_tax_rate=0.12)
    high = optimize_exercises(hh, end_age=72, ceilings=_CEILINGS, heir_tax_rate=0.32)
    for lo, hi in zip(low.candidates, high.candidates, strict=True):
        assert hi.terminal_deferred_tax == pytest.approx(lo.terminal_deferred_tax * 32 / 12)
        assert hi.score >= lo.score

    def left_behind(result) -> float:
        return (
            result.best.terminal_deferred_tax / 0.32
            if result is high
            else (result.best.terminal_deferred_tax / 0.12)
        )

    assert left_behind(high) <= left_behind(low) + 1e-6


def test_discounting_reduces_the_weight_of_late_costs() -> None:
    years = [_year(2030, tax=100.0), _year(2040, tax=100.0)]
    flat = _ranking_score(years, 2030, 0.0, 0.0)
    disc = _ranking_score(years, 2030, 0.05, 0.0)
    assert flat == pytest.approx(200.0)
    assert disc == pytest.approx(100.0 + 100.0 / 1.05**10)
    # the same cost counts for less the later it falls
    early = _ranking_score([_year(2030, tax=100.0)], 2030, 0.05, 0.0)
    late = _ranking_score([_year(2040, tax=100.0)], 2030, 0.05, 0.0)
    assert late < early


def test_terminal_term_is_discounted_from_the_year_after_the_horizon() -> None:
    years = [_year(2030), _year(2031)]
    assert _ranking_score(years, 2030, 0.10, 500.0) == pytest.approx(500.0 / 1.1**2)


def test_roth_only_end_balance_has_zero_terminal_tax() -> None:
    years = [_year(2050, your_roth_end=900_000.0, spouse_roth_end=400_000.0)]
    assert _terminal_deferred_tax(years, 0.32) == 0.0
    pre_tax = [_year(2050, your_ira_end=100.0, spouse_inherited_balance_end=50.0)]
    assert _terminal_deferred_tax(pre_tax, 0.32) == pytest.approx(48.0)


def test_regret_math_on_hand_computed_numbers() -> None:
    # plan A is best under low (100 vs 130), plan B best under high (160 vs 190)
    scores = {
        "A": {"low": 100.0, "high": 190.0},
        "B": {"low": 130.0, "high": 160.0},
    }
    regret, worst = regret_table(scores)
    assert regret["A"] == {"low": 0.0, "high": 30.0}
    assert regret["B"] == {"low": 30.0, "high": 0.0}
    assert worst == {"A": 30.0, "B": 30.0}
    # a cross-dominated plan: C beats B under low, A under high
    regret, worst = regret_table({**scores, "C": {"low": 90.0, "high": 170.0}})
    assert regret["A"]["low"] == pytest.approx(10.0)
    assert worst["C"] == pytest.approx(10.0)
    assert worst["B"] == pytest.approx(40.0)


def test_optimize_under_scenarios_cross_evaluates_consistently() -> None:
    hh = _household()
    scen = {"low": 0.12, "high": 0.32}
    cmp = optimize_under_scenarios(hh, scen, end_age=72, ceilings=_CEILINGS)
    assert set(cmp.results) == {"low", "high"}
    for name, rate in scen.items():
        own = cmp.results[name]
        assert cmp.scores[name][name] == pytest.approx(own.best.score)
        solo = optimize_exercises(hh, end_age=72, ceilings=_CEILINGS, heir_tax_rate=rate)
        assert own.best.score == pytest.approx(solo.best.score)
    # each plan is optimal under its own rate, so regret there is non-negative
    # and the best plan for a scenario has zero regret on it
    for s in scen:
        assert min(cmp.regret[p][s] for p in scen) == pytest.approx(0.0)
    assert cmp.min_regret_plan in scen
    assert cmp.worst_regret[cmp.min_regret_plan] == min(cmp.worst_regret.values())


def test_regret_caption_says_both_plans_tie_within_a_dollar() -> None:
    caption = regret_caption({"low": 500.0, "high": 500.5}, "low")
    assert caption.startswith("Both plans have the same worst-case regret")
    assert "smaller" not in caption


def test_regret_caption_agrees_with_displayed_dollars() -> None:
    # $500.60 and $501.40 are within $1 yet display as $501 / $501: tie.
    tie = regret_caption({"low": 500.6, "high": 501.4}, "low")
    assert tie.startswith("Both plans have the same worst-case regret")
    # $500.40 vs $500.60 display as $500 / $501: not a tie, though < $1 apart.
    split = regret_caption({"low": 500.4, "high": 500.6}, "low")
    assert split.startswith("The low plan has the smaller worst-case regret")


def test_invalidate_comparison_drops_only_the_comparison_key() -> None:
    import streamlit as st

    from views.optimizer_panel import RESULT_KEY, SCENARIO_KEY, invalidate_comparison

    st.session_state[SCENARIO_KEY] = "stale"
    st.session_state[RESULT_KEY] = "keep"
    try:
        invalidate_comparison()
        assert SCENARIO_KEY not in st.session_state
        assert st.session_state[RESULT_KEY] == "keep"
        invalidate_comparison()  # idempotent
    finally:
        st.session_state.pop(RESULT_KEY, None)


@pytest.mark.parametrize(
    ("rate", "label"),
    [
        (0.24, "24%"),
        (0.0, "0%"),
        (0.245, "24.5%"),
        (0.2449, "24.5%"),
        (0.2399, "24%"),
        (0.5, "50%"),
    ],
)
def test_rate_label_one_decimal_trailing_zero_dropped(rate: float, label: str) -> None:
    from views.optimizer_panel import rate_label

    assert rate_label(rate) == label


def test_rate_label_keeps_distinct_half_point_rates_distinct() -> None:
    from views.optimizer_panel import rate_label

    assert rate_label(0.24) != rate_label(0.245)


def test_room_apply_split_invalidates_the_comparison() -> None:
    import inspect

    from views import room_this_year

    assert "optimizer_panel.invalidate_comparison()" in inspect.getsource(room_this_year)


def test_regret_caption_names_the_smaller_regret_plan() -> None:
    caption = regret_caption({"low": 500.0, "high": 900.0}, "low")
    assert caption.startswith("The low plan has the smaller worst-case regret")
