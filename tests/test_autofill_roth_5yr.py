"""Issue #118: auto-fill and the Sweet Spot draw curve size the waterfall draw
with the Roth 5-year ledgers, as run_scenario does, so a draw from a conversion
under five years old before 59.5 carries the 10% additional tax.

Synthetic households only.
"""

from __future__ import annotations

from typing import Any

import pytest

import engine.scenario as scenario_mod
import engine.scenario_autofill as autofill_mod
from engine.roth_five_year import RothConversionLedger
from engine.scenario import run_scenario, waterfall_accounts
from engine.scenario_autofill import auto_fill_12
from engine.sweet_spot_compute import (
    base_income_for_year,
    forced_draw_fills,
    zero_conversion_ira_draws,
    zero_conversion_years,
)
from engine.sweet_spot_draw_curve import _NO_EXTRA, _draw_solver
from models.household import Household

BASE_YEAR = 2026


def _young_hh(**kwargs: float) -> Household:
    """Both owners under 59.5: a Roth draw of a recent conversion is penalised."""
    fields: dict[str, object] = {
        "brokerage_start": 0.0,
        "living_expenses": 60_000.0,
        "your_ira": 400_000.0,
        "spouse_ira": 0.0,
        "your_ss_fra": 0.0,
        "spouse_ss_fra": 0.0,
    }
    fields.update(kwargs)
    return Household(
        your_age=50,
        spouse_age=48,
        base_year=BASE_YEAR,
        cpi_assumption=0.0,
        grants=[],
        **fields,  # type: ignore[arg-type]
    )


def _spy(monkeypatch: pytest.MonkeyPatch, module: Any) -> dict[int, Any]:
    """Record the Accounts ``module.waterfall_accounts`` builds, by year."""
    seen: dict[int, Any] = {}
    real = waterfall_accounts

    def _wrapped(yr: Any, *args: Any) -> Any:
        accounts = real(yr, *args)
        seen[yr.year] = accounts
        return accounts

    monkeypatch.setattr(module, "waterfall_accounts", _wrapped)
    return seen


def test_autofill_accounts_carry_the_roth_ledgers_like_run_scenario(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hh = _young_hh()
    fill_seen = _spy(monkeypatch, autofill_mod)
    plan = auto_fill_12(hh, None)
    assert plan.your_conversions.get(BASE_YEAR, 0.0) > 0.0

    run_seen = _spy(monkeypatch, scenario_mod)
    run_scenario(hh, plan, "t", end_age=55)

    year = BASE_YEAR + 1
    assert run_seen[year].your_roth_exposure.exposed > 0.0
    assert fill_seen[year].your_roth_exposure == run_seen[year].your_roth_exposure
    assert fill_seen[year].spouse_roth_exposure == run_seen[year].spouse_roth_exposure


def test_sweet_spot_draw_curve_prices_the_roth_additional_tax(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hh = _young_hh(your_ira=30_000.0, your_roth=200_000.0)
    years = zero_conversion_years(hh)
    draws = zero_conversion_ira_draws(hh)
    fills = forced_draw_fills(hh, ytd=None, net_inv_income=0.0, ira_draws=draws)
    base = base_income_for_year(hh, BASE_YEAR, ira_draw=draws[BASE_YEAR])
    recent = RothConversionLedger()
    recent.record_conversion(BASE_YEAR - 1, 200_000.0)

    def _extra_penalty(ledgers: Any) -> float:
        solve = _draw_solver(hh, base, 0.0, 0.0, years[BASE_YEAR], fills, roth_ledgers=ledgers)
        assert solve is not None
        return solve(50_000.0, _NO_EXTRA)[1].penalty

    blind = _extra_penalty(None)
    aware = _extra_penalty((recent, RothConversionLedger()))
    assert aware > blind
