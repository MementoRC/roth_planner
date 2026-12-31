"""Projected part-time W-2 wages per person (Setup > Household). Synthetic data only."""

from __future__ import annotations

import pytest

from engine import roth_contribution as rc
from engine.earnings import projected_wages
from engine.scenario import run_scenario
from engine.scenario_types import ConversionPlan, YearResult
from engine.upload_merge import SCALAR_KEYS, build_user_defaults_session_updates
from models.household import Household
from models.ytd_income import YTDSnapshot
from views.setup.parameters import apply_single_filer


def _hh(**kw: object) -> Household:
    base: dict[str, object] = {
        "base_year": 2026,
        "your_age": 60,
        "spouse_age": 58,
        "filing_status": "MFJ",
        "cpi_assumption": 0.0,
        "grants": [],
        "living_expenses": 0.0,
        "your_ss_start_age": 70,
        "spouse_ss_start_age": 70,
    }
    base.update(kw)
    return Household(**base)  # type: ignore[arg-type]


class TestSchedule:
    def test_wages_until_the_end_age_then_zero(self) -> None:
        hh = _hh(your_part_time_wages=20_000.0, your_part_time_wages_end_age=62)
        assert hh.part_time_wages("you", 2026) == 20_000.0  # age 60
        assert hh.part_time_wages("you", 2028) == 20_000.0  # age 62, the end age
        assert hh.part_time_wages("you", 2029) == 0.0  # age 63
        assert hh.part_time_wages("spouse", 2027) == 0.0

    def test_defaults_are_zero(self) -> None:
        hh = Household()
        assert hh.part_time_wages("you", hh.base_year) == 0.0
        assert hh.part_time_wages("spouse", hh.base_year) == 0.0

    def test_single_household_has_no_spouse_wages(self) -> None:
        hh = _hh(
            filing_status="Single",
            spouse_part_time_wages=10_000.0,
            spouse_part_time_wages_end_age=90,
        )
        assert hh.part_time_wages("spouse", 2027) == 0.0
        assert apply_single_filer(hh).spouse_part_time_wages == 0.0

    def test_dead_person_earns_nothing(self) -> None:
        hh = _hh(your_part_time_wages=20_000.0, your_part_time_wages_end_age=90)
        assert projected_wages(hh, 2027, None, (False, True)) == (0.0, 0.0)


class TestBaseYearNoDoubleCount:
    def test_base_year_counts_only_the_excess_over_ytd_wages(self) -> None:
        hh = _hh(
            your_part_time_wages=20_000.0,
            your_part_time_wages_end_age=90,
            spouse_part_time_wages=10_000.0,
            spouse_part_time_wages_end_age=90,
        )
        ytd = YTDSnapshot(
            by_owner={"you": {"wages_ytd": 5_000.0}, "spouse": {"wages_ytd": 30_000.0}}
        )
        # YTD + the remainder == max(projected, YTD): 20k for you, 30k for spouse.
        assert projected_wages(hh, 2026, ytd) == (15_000.0, 0.0)
        assert projected_wages(hh, 2027, None) == (20_000.0, 10_000.0)

    def test_unattributed_ytd_wages_belong_to_you(self) -> None:
        hh = _hh(your_part_time_wages=20_000.0, your_part_time_wages_end_age=90)
        assert projected_wages(hh, 2026, YTDSnapshot(wages_ytd=8_000.0)) == (12_000.0, 0.0)

    def test_base_year_magi_is_max_of_projection_and_ytd(self) -> None:
        plan = ConversionPlan()
        ytd = YTDSnapshot(by_owner={"you": {"wages_ytd": 5_000.0}, "spouse": {}})
        bare = run_scenario(_hh(), plan, end_age=62, ytd=ytd).years[0]
        hh = _hh(your_part_time_wages=20_000.0, your_part_time_wages_end_age=90)
        with_wages = run_scenario(hh, plan, end_age=62, ytd=ytd).years[0]
        assert with_wages.magi - bare.magi == pytest.approx(15_000.0)
        assert with_wages.combined_gross - bare.combined_gross == pytest.approx(15_000.0)


class TestProjection:
    def test_magi_and_gross_include_projected_wages(self) -> None:
        plan = ConversionPlan()
        # No turnover: the wages' cash surplus reinvested in the brokerage then
        # realizes no gains, so the MAGI difference is the wages alone.
        bare = run_scenario(_hh(brok_turnover=0.0), plan, end_age=64).years
        hh = _hh(brok_turnover=0.0, your_part_time_wages=20_000.0, your_part_time_wages_end_age=62)
        years = run_scenario(hh, plan, end_age=64).years
        pairs = list(zip(years, bare, strict=True))
        diffs = [round(w.magi - b.magi, 2) for w, b in pairs]
        assert diffs == [20_000.0, 20_000.0, 20_000.0, 0.0, 0.0]
        assert [round(w.combined_gross - b.combined_gross, 2) for w, b in pairs] == diffs
        assert [y.your_wages for y in years] == [20_000.0] * 3 + [0.0] * 2


class TestRothCompensation:
    def _yr(self, **kw: float) -> YearResult:
        return YearResult(
            year=2027, your_age=61, spouse_age=59, phase="clean", filing_status="MFJ", **kw
        )

    def test_projected_wages_are_compensation(self) -> None:
        yr = self._yr(magi=100_000.0, your_wages=3_000.0, spouse_wages=50_000.0)
        assert rc.compensation_for_year(yr, None) == (3_000.0, 50_000.0)

    def test_spousal_rule_with_one_earner(self) -> None:
        yr = self._yr(magi=100_000.0, spouse_wages=50_000.0)
        res = rc.roth_contribution_for_year(_hh(), yr, None)
        persons = {p.person: p for p in res.persons}
        assert persons["you"].allowed == 8_600.0
        assert persons["spouse"].allowed == 8_600.0
        assert persons["you"].reason is None

    def test_no_wages_at_all_gives_no_earned_income(self) -> None:
        res = rc.roth_contribution_for_year(_hh(), self._yr(magi=100_000.0), None)
        assert {p.reason for p in res.persons} == {rc.REASON_NO_EARNED_INCOME}

    def test_projection_feeds_roth_compensation(self) -> None:
        hh = _hh(spouse_part_time_wages=4_000.0, spouse_part_time_wages_end_age=60)
        yr = run_scenario(hh, ConversionPlan(), end_age=62).years[1]  # 2027, spouse 59
        res = rc.roth_contribution_for_year(hh, yr, None)
        persons = {p.person: p for p in res.persons}
        assert persons["spouse"].compensation == 4_000.0
        assert persons["spouse"].allowed + persons["you"].allowed == 4_000.0


class TestPersistence:
    def test_fields_are_persisted_scalars(self) -> None:
        for key in (
            "your_part_time_wages",
            "your_part_time_wages_end_age",
            "spouse_part_time_wages",
            "spouse_part_time_wages_end_age",
        ):
            assert key in SCALAR_KEYS

    def test_spouse_import_cross_maps_the_senders_wages(self) -> None:
        updates = build_user_defaults_session_updates(
            {"your_part_time_wages": 12_000.0, "your_part_time_wages_end_age": 66},
            as_spouse=True,
        )
        assert updates["spouse_part_time_wages"] == 12_000.0
        assert updates["spouse_part_time_wages_end_age"] == 66
        assert "your_part_time_wages" not in updates
