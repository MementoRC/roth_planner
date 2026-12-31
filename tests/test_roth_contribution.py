"""Direct Roth IRA contribution per projected year (Income Control). Synthetic data only."""

from __future__ import annotations

import pytest

from engine import roth_contribution as rc
from engine.income_control import _row
from engine.scenario_types import YearResult
from models.household import Household, SurvivorScenario
from models.ytd_income import YTDSnapshot
from views import roth_eligibility as re_view

REASON_PHASEOUT = "income above phase-out"
REASON_NO_EARNED = "no earned income"


def _hh(filing: str = "MFJ", **kw: object) -> Household:
    return Household(
        base_year=2026,
        your_age=60,
        spouse_age=58,
        filing_status=filing,
        cpi_assumption=0.0,
        **kw,  # type: ignore[arg-type]
    )


def _yr(
    *, magi: float, status: str = "MFJ", your_age: int = 60, spouse_age: int = 58, **kw: float
) -> YearResult:
    return YearResult(
        year=2026,
        your_age=your_age,
        spouse_age=spouse_age,
        phase="clean",
        filing_status=status,
        magi=magi,
        **kw,
    )


def _wages(you: float = 0.0, spouse: float = 0.0, **extra: float) -> YTDSnapshot:
    return YTDSnapshot(
        by_owner={"you": {"wages_ytd": you, **extra}, "spouse": {"wages_ytd": spouse}}
    )


def _by_person(result: rc.RothContributionYear) -> dict[str, rc.PersonRothContribution]:
    return {p.person: p for p in result.persons}


class TestPhaseoutEdges:
    def test_mfj_below_start_gets_full_limit_with_catchup(self) -> None:
        res = rc.roth_contribution_for_year(_hh(), _yr(magi=200_000), _wages(100_000, 100_000))
        p = _by_person(res)
        assert p["you"].allowed == 8_600.0
        assert p["spouse"].allowed == 8_600.0
        assert p["you"].reason is None
        assert res.phaseout_start == 242_000.0
        assert res.room_to_phaseout == 42_000.0

    def test_mfj_mid_range_is_reduced(self) -> None:
        res = rc.roth_contribution_for_year(_hh(), _yr(magi=247_000), _wages(100_000, 100_000))
        assert _by_person(res)["you"].allowed == 4_300.0
        assert res.room_to_phaseout == -5_000.0

    def test_mfj_above_end_is_zero_with_phaseout_reason(self) -> None:
        res = rc.roth_contribution_for_year(_hh(), _yr(magi=260_000), _wages(100_000, 100_000))
        p = _by_person(res)
        assert p["you"].allowed == 0.0
        assert p["you"].reason == REASON_PHASEOUT
        assert p["spouse"].reason == REASON_PHASEOUT

    def test_mfj_exactly_at_start_is_full(self) -> None:
        res = rc.roth_contribution_for_year(_hh(), _yr(magi=242_000), _wages(100_000, 100_000))
        assert _by_person(res)["you"].allowed == 8_600.0

    def test_single_edges(self) -> None:
        hh = _hh("Single")
        wages = _wages(you=100_000)

        def run(magi: float) -> rc.RothContributionYear:
            return rc.roth_contribution_for_year(
                hh, _yr(status="Single", your_age=40, magi=magi), wages
            )

        below, mid, above = run(100_000), run(160_500), run(170_000)
        assert [p.person for p in below.persons] == ["you"]
        assert below.persons[0].allowed == 7_500.0
        assert mid.persons[0].allowed == 3_750.0
        assert above.persons[0].allowed == 0.0
        assert above.persons[0].reason == REASON_PHASEOUT


class TestCatchupAndCompensation:
    def test_under_50_has_no_catchup(self) -> None:
        res = rc.roth_contribution_for_year(
            _hh(), _yr(magi=100_000, your_age=49, spouse_age=50), _wages(100_000, 100_000)
        )
        p = _by_person(res)
        assert p["you"].allowed == 7_500.0
        assert p["spouse"].allowed == 8_600.0

    def test_zero_compensation_gives_zero_no_earned_income(self) -> None:
        res = rc.roth_contribution_for_year(_hh("Single"), _yr(status="Single", magi=50_000), None)
        person = res.persons[0]
        assert person.allowed == 0.0
        assert person.reason == REASON_NO_EARNED

    def test_single_contribution_capped_by_own_compensation(self) -> None:
        res = rc.roth_contribution_for_year(
            _hh("Single"), _yr(status="Single", magi=50_000), _wages(you=3_000)
        )
        assert res.persons[0].allowed == 3_000.0

    def test_mfj_spousal_rule_lets_non_working_spouse_contribute(self) -> None:
        res = rc.roth_contribution_for_year(_hh(), _yr(magi=100_000), _wages(you=50_000))
        p = _by_person(res)
        assert p["you"].allowed == 8_600.0
        assert p["spouse"].allowed == 8_600.0
        assert p["spouse"].reason is None

    def test_mfj_combined_compensation_caps_the_couple(self) -> None:
        res = rc.roth_contribution_for_year(_hh(), _yr(magi=100_000), _wages(you=5_000))
        p = _by_person(res)
        assert p["you"].allowed == 5_000.0
        assert p["spouse"].allowed == 0.0
        assert p["spouse"].reason == rc.REASON_JOINT_USED  # the earner used it all
        assert sum(x.allowed for x in res.persons) == 5_000.0

    def test_self_employment_income_counts(self) -> None:
        snap = YTDSnapshot(nec_income_ytd=4_000.0)
        res = rc.roth_contribution_for_year(_hh("Single"), _yr(status="Single", magi=50_000), snap)
        # Net of the deductible half of SE tax: 4,000 x 92.35% x 15.3% / 2 = 282.591.
        assert res.persons[0].allowed == pytest.approx(4_000.0 - 282.591)

    def test_option_exercise_is_compensation_and_raises_magi(self) -> None:
        hh = _hh("Single")
        # The scenario puts the exercise in yr.magi; no wages at all.
        yr = _yr(status="Single", your_age=40, magi=140_000, option_income=140_000)
        res = rc.roth_contribution_for_year(hh, yr, None)
        assert res.persons[0].allowed == 7_500.0
        assert res.roth_magi == 140_000.0
        high = _yr(status="Single", your_age=40, magi=160_500, option_income=160_500)
        assert rc.roth_contribution_for_year(hh, high, None).persons[0].allowed == 3_750.0

    def test_realized_exercise_counts_even_above_schedule(self) -> None:
        snap = _wages(nqo_exercise_ytd=20_000.0)
        res = rc.roth_contribution_for_year(
            _hh("Single"),
            _yr(status="Single", your_age=40, magi=20_000, option_income=5_000.0),
            snap,
        )
        assert res.persons[0].allowed == 7_500.0


class TestRoundUpIsFloatSafe:
    def test_float_noise_above_a_multiple_of_ten_does_not_add_ten(self) -> None:
        noisy = (0.1 + 0.2) * 10_000
        assert noisy > 3_000.0  # the float-noise case the old ceil got wrong
        assert rc.round_up_to_10(noisy) == 3_000.0

    @pytest.mark.parametrize(
        ("amount", "expected"),
        [(4_300.0, 4_300.0), (4_300.01, 4_310.0), (4_309.99, 4_310.0), (10.0, 10.0)],
    )
    def test_rounds_up_to_the_next_ten(self, amount: float, expected: float) -> None:
        assert rc.round_up_to_10(amount) == expected

    @pytest.mark.parametrize(
        ("magi", "expected"),
        [(245_000, 6_020.0), (247_000, 4_300.0), (250_000, 1_720.0), (251_990, 200.0)],
    )
    def test_exact_multiples_of_ten_stay_exact(self, magi: float, expected: float) -> None:
        assert rc.phase_out(magi, 242_000.0, 252_000.0, 8_600.0) == expected


class TestCatchupAgeIsYearEnd:
    def test_catchup_starts_in_the_year_the_person_turns_50(self) -> None:
        from engine.scenario import run_scenario
        from engine.scenario_types import ConversionPlan

        hh = Household(base_year=2026, your_age=49, spouse_age=49, cpi_assumption=0.0, grants=[])
        years = run_scenario(hh, ConversionPlan(), end_age=51).years
        assert [y.your_age for y in years[:2]] == [49, 50]
        assert hh.base_year - hh.your_age == 1977  # birth year: age is the age at Dec 31
        limits = [
            _by_person(rc.roth_contribution_for_year(hh, y, _wages(100_000, 100_000)))["you"].limit
            for y in years[:2]
        ]
        assert limits == [7_500.0, 7_500.0 + rc.catchup_50_for_year(2027)]


class TestWorksheet22:
    """IRS Pub 590-A Worksheet 2-2 (reduced Roth limit) and Worksheet 2-1 (MAGI)."""

    def test_traditional_contribution_shares_the_limit(self) -> None:
        snap = YTDSnapshot(
            by_owner={
                "you": {"wages_ytd": 100_000.0, "deductible_ira_contribution_ytd": 5_000.0},
                "spouse": {"wages_ytd": 100_000.0},
            }
        )
        res = rc.roth_contribution_for_year(_hh(), _yr(magi=100_000), snap)
        p = _by_person(res)
        assert p["you"].allowed == 8_600.0 - 5_000.0  # line 10 = line 6 - line 9
        assert p["you"].traditional == 5_000.0
        assert p["spouse"].allowed == 8_600.0

    def test_traditional_contribution_of_the_full_limit_gives_zero_with_reason(self) -> None:
        snap = YTDSnapshot(
            by_owner={
                "you": {"wages_ytd": 100_000.0, "deductible_ira_contribution_ytd": 8_600.0},
                "spouse": {"wages_ytd": 100_000.0},
            }
        )
        p = _by_person(rc.roth_contribution_for_year(_hh(), _yr(magi=100_000), snap))
        assert p["you"].allowed == 0.0
        assert p["you"].reason == rc.REASON_TRADITIONAL

    def test_roth_magi_adds_back_the_traditional_ira_deduction(self) -> None:
        snap = YTDSnapshot(deductible_ira_contribution_ytd=4_000.0)
        assert rc.roth_magi_for_year(_yr(magi=150_000), snap) == 154_000.0  # 2-1 line 4

    def test_phaseout_applies_to_the_lesser_of_limit_and_compensation(self) -> None:
        res = rc.roth_contribution_for_year(
            _hh("Single"), _yr(status="Single", your_age=40, magi=160_500), _wages(you=4_000)
        )
        assert res.persons[0].allowed == 2_000.0  # line 6 = $4,000, halfway -> $2,000

    def test_tiny_positive_reduction_still_gets_the_200_floor(self) -> None:
        # (upper - magi) is a few cents of a $10,000 range: positive but rounds to $0.00.
        assert rc.phase_out(251_999.9999, 242_000.0, 252_000.0, 7_500.0) == 200.0


class TestSelfEmploymentCompensation:
    def test_nec_is_reduced_by_the_deductible_half_of_se_tax(self) -> None:
        # 10,000 x 92.35% = 9,235 net SE earnings; SE tax 15.3% = 1,412.955; half 706.4775.
        assert rc.se_tax_deduction(10_000.0, 0.0, 2026) == pytest.approx(706.4775)
        snap = YTDSnapshot(nec_income_ytd=10_000.0)
        res = rc.roth_contribution_for_year(_hh("Single"), _yr(status="Single", magi=50_000), snap)
        assert res.persons[0].compensation == pytest.approx(10_000.0 - 706.4775)

    def test_social_security_part_stops_at_the_wage_base(self) -> None:
        # Wages already at the 2026 base: only the 2.9% Medicare part remains.
        assert rc.se_tax_deduction(10_000.0, 184_500.0, 2026) == pytest.approx(9_235 * 0.029 / 2)

    def test_under_400_net_earnings_owes_no_se_tax(self) -> None:
        assert rc.se_tax_deduction(400.0, 0.0, 2026) == 0.0


class TestSpousalCompensation:
    def test_non_worker_uses_joint_compensation_left_after_the_earner(self) -> None:
        res = rc.roth_contribution_for_year(_hh(), _yr(magi=100_000), _wages(you=10_000))
        p = _by_person(res)
        assert p["you"].allowed == 8_600.0
        assert p["spouse"].allowed == 1_400.0  # 10,000 - 8,600 of the earner's
        assert p["spouse"].spousal is True
        assert p["spouse"].reason is None

    def test_view_labels_the_spousal_amount_not_no_earned_income(self) -> None:
        from views import income_control as view

        res = rc.roth_contribution_for_year(_hh(), _yr(magi=100_000), _wages(you=10_000))
        assert view.roth_person_text(_by_person(res)["spouse"]) == (
            "Spouse $1,400 (spousal IRA, joint compensation)"
        )


def _joint(you: dict[str, float], spouse: dict[str, float], **bucket: float) -> YTDSnapshot:
    snap = YTDSnapshot(by_owner={"you": you, "spouse": spouse})
    for name, value in bucket.items():
        snap.set_household(name, value)
    return snap


class TestCodexR2:
    def test_earner_contribution_leaves_at_most_the_rest_of_joint_compensation(self) -> None:
        snap = _joint({"wages_ytd": 5_000.0, "deductible_ira_contribution_ytd": 3_000.0}, {})
        p = _by_person(rc.roth_contribution_for_year(_hh(), _yr(magi=100_000), snap))
        assert p["you"].allowed == 2_000.0
        assert p["spouse"].allowed == 0.0
        assert p["you"].allowed + p["spouse"].allowed + 3_000.0 <= 5_000.0

    def test_non_earner_contribution_shrinks_the_earners_room(self) -> None:
        # Spouse A (no wages) already put $3,000 in a traditional IRA; B earns $5,000.
        snap = _joint({"wages_ytd": 5_000.0}, {"deductible_ira_contribution_ytd": 3_000.0})
        p = _by_person(rc.roth_contribution_for_year(_hh(), _yr(magi=100_000), snap))
        assert p["you"].allowed <= 2_000.0
        assert p["you"].allowed + p["spouse"].allowed + 3_000.0 <= 5_000.0

    def test_household_bucket_traditional_contributions_are_never_dropped(self) -> None:
        snap = _joint(
            {"wages_ytd": 100_000.0},
            {"wages_ytd": 50_000.0},
            deductible_ira_contribution_ytd=2_000.0,
        )
        p = _by_person(rc.roth_contribution_for_year(_hh(), _yr(magi=100_000), snap))
        assert p["you"].allowed == 8_600.0 - 2_000.0  # the higher earner carries it
        assert p["you"].traditional == 2_000.0
        assert p["spouse"].allowed == 8_600.0

    def test_used_up_joint_compensation_is_not_called_no_earned_income(self) -> None:
        p = _by_person(rc.roth_contribution_for_year(_hh(), _yr(magi=100_000), _wages(5_000)))
        assert p["spouse"].allowed == 0.0
        assert p["spouse"].reason == rc.REASON_JOINT_USED

    def test_roth_magi_subtracts_the_deductible_half_of_se_tax(self) -> None:
        # NEC 100,000: 92,350 net SE x 15.3% = 14,129.55; half 7,064.775 comes off AGI.
        snap = YTDSnapshot(nec_income_ytd=100_000.0)
        yr = _yr(status="Single", your_age=40, magi=160_000)
        res = rc.roth_contribution_for_year(_hh("Single"), yr, snap)
        assert res.roth_magi == pytest.approx(160_000.0 - 7_064.775)
        assert res.persons[0].allowed == 7_500.0  # below the $153,000 start

    @pytest.mark.parametrize(
        ("amount", "expected"),
        [((0.1 + 0.2) * 10_000, 3_000.0), (4_300.001, 4_310.0), (4_300.0, 4_300.0)],
    )
    def test_round_up_ignores_only_sub_cent_noise(self, amount: float, expected: float) -> None:
        assert rc.round_up_to_10(amount) == expected

    def test_all_years_table_marks_estimated_years(self) -> None:
        from views import income_control as view

        yr28 = YearResult(
            year=2028, your_age=62, spouse_age=60, phase="clean", filing_status="MFJ", magi=1.0
        )
        cell = view.roth_cell(rc.roth_contribution_for_year(_hh(), yr28, _wages(100_000)))
        assert cell.endswith("(estimated)")
        assert not view.roth_cell(
            rc.roth_contribution_for_year(_hh(), _yr(magi=1.0), _wages(100_000))
        ).endswith("(estimated)")


class TestCodexR3:
    def _yr27(self, **kw: float) -> YearResult:
        return YearResult(
            year=2026, your_age=60, spouse_age=58, phase="clean", filing_status="MFJ", **kw
        )

    def test_legacy_unowned_contribution_goes_to_the_higher_earner(self) -> None:
        # Spouse-only wages; the legacy (unattributed) snapshot's $3,000 has no owner.
        yr = self._yr27(magi=100_000.0, spouse_wages=10_000.0)
        snap = YTDSnapshot(deductible_ira_contribution_ytd=3_000.0)
        p = _by_person(rc.roth_contribution_for_year(_hh(), yr, snap))
        assert p["spouse"].traditional == 3_000.0
        assert p["you"].traditional == 0.0
        assert p["spouse"].allowed == 8_600.0 - 3_000.0
        total = sum(x.allowed + x.traditional for x in p.values())
        assert total <= 10_000.0

    @pytest.mark.parametrize(("you_wages", "spouse_wages"), [(50_000.0, 0.0), (0.0, 50_000.0)])
    def test_mixed_bucket_counts_each_dollar_once(
        self, you_wages: float, spouse_wages: float
    ) -> None:
        snap = _joint(
            {"wages_ytd": you_wages},
            {"wages_ytd": spouse_wages, "deductible_ira_contribution_ytd": 1_000.0},
            deductible_ira_contribution_ytd=2_000.0,
        )
        p = _by_person(rc.roth_contribution_for_year(_hh(), _yr(magi=100_000), snap))
        assert sum(x.traditional for x in p.values()) == 3_000.0
        top = "you" if you_wages > spouse_wages else "spouse"
        assert p[top].traditional >= 2_000.0

    def test_equal_earners_each_use_only_their_own_compensation(self) -> None:
        # Worked in engine.roth_contribution._persons: $5,000 each, MAGI $247,000.
        res = rc.roth_contribution_for_year(_hh(), _yr(magi=247_000), _wages(5_000.0, 5_000.0))
        p = _by_person(res)
        assert p["you"].allowed == 2_500.0
        assert p["spouse"].allowed == 2_500.0
        assert p["spouse"].spousal is False

    def test_2027_se_deduction_uses_an_estimated_wage_base(self) -> None:
        assert rc.SS_WAGE_BASE_FIRST_ESTIMATED_YEAR == 2027
        assert rc.ss_wage_base_is_estimated(2026) is False
        assert rc.ss_wage_base_is_estimated(2027) is True
        yr = YearResult(
            year=2027, your_age=40, spouse_age=0, phase="clean", filing_status="Single", magi=1.0
        )
        with_nec = rc.roth_contribution_for_year(
            _hh("Single"), yr, YTDSnapshot(tax_year=2027, nec_income_ytd=10_000.0)
        )
        assert with_nec.se_wage_base_estimated is True
        assert rc.roth_contribution_for_year(_hh("Single"), yr, None).se_wage_base_estimated is (
            False
        )


class TestCodexR4:
    def test_combined_cap_applies_after_the_phase_out(self) -> None:
        # Worked in engine.roth_contribution._persons: earner $5,000, the non-earner
        # already put $3,000 in a traditional IRA, Roth MAGI $247,000 (halfway):
        # yr.magi $244,000 + the $3,000 IRA deduction added back (Worksheet 2-1).
        snap = _joint({"wages_ytd": 5_000.0}, {"deductible_ira_contribution_ytd": 3_000.0})
        res = rc.roth_contribution_for_year(_hh(), _yr(magi=244_000), snap)
        assert res.roth_magi == 247_000.0
        p = _by_person(res)
        assert p["you"].allowed == 2_000.0
        assert p["spouse"].allowed == 0.0

    def test_equal_earners_still_get_2500_each(self) -> None:
        res = rc.roth_contribution_for_year(_hh(), _yr(magi=247_000), _wages(5_000.0, 5_000.0))
        assert [x.allowed for x in res.persons] == [2_500.0, 2_500.0]

    def test_tie_goes_to_you_whatever_the_mapping_order(self) -> None:
        assert rc.unowned_contribution_owner({"spouse": 5.0, "you": 5.0}) == "you"
        assert rc.unowned_contribution_owner({"you": 5.0, "spouse": 5.0}) == "you"
        assert rc.unowned_contribution_owner({"spouse": 6.0, "you": 5.0}) == "spouse"

    def _yr2027(self) -> YearResult:
        return YearResult(
            year=2027, your_age=40, spouse_age=0, phase="clean", filing_status="Single", magi=1.0
        )

    def test_nec_under_the_se_threshold_is_not_flagged(self) -> None:
        snap = YTDSnapshot(tax_year=2027, nec_income_ytd=400.0)  # 369.40 net < $400
        res = rc.roth_contribution_for_year(_hh("Single"), self._yr2027(), snap)
        assert res.se_wage_base_estimated is False

    def test_all_years_table_flags_the_estimated_se_wage_base(self) -> None:
        from views import income_control as view

        snap = YTDSnapshot(tax_year=2027, nec_income_ytd=10_000.0)
        res = rc.roth_contribution_for_year(_hh("Single"), self._yr2027(), snap)
        assert res.se_wage_base_estimated is True
        assert view.roth_cell(res).endswith("(SE wage base estimated)")


class TestCodexR5:
    def test_mfs_uses_the_statutory_0_to_10000_range(self) -> None:
        assert rc.roth_phaseout_for_year(2026, "MFS") == (0.0, 10_000.0)
        assert rc.roth_phaseout_for_year(2030, "MFS", 0.05) == (0.0, 10_000.0)
        res = rc.roth_contribution_for_year(
            _hh("MFS"), _yr(status="MFS", magi=5_000), _wages(100_000, 100_000)
        )
        p = _by_person(res)
        assert p["you"].allowed == 4_300.0  # halfway through $0-$10,000
        assert p["spouse"].spousal is False  # MFS is not a joint return

    def test_roth_section_shows_the_unrecorded_contributions_caption(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from views import income_control as view

        captions: list[str] = []

        class _St:
            def markdown(self, *_a: object, **_k: object) -> None:
                return None

            def caption(self, text: str, *_a: object, **_k: object) -> None:
                captions.append(text)

        monkeypatch.setattr(view, "st", _St())
        view._render_roth(rc.roth_contribution_for_year(_hh(), _yr(magi=1.0), None))
        assert view.ROTH_UNRECORDED_CAPTION in captions
        assert view.ROTH_UNRECORDED_CAPTION == (
            "Assumes no Roth or nondeductible traditional IRA contributions this year "
            "beyond the deductible IRA amount recorded; subtract any you've made."
        )


class TestPublished2027:
    def test_notice_2026_66_figures(self) -> None:
        assert rc.contrib_limit_for_year(2027, 0.05) == 7_500.0
        assert rc.catchup_50_for_year(2027, 0.05) == 1_100.0
        assert rc.roth_phaseout_for_year(2027, "MFJ", 0.05) == (250_000.0, 260_000.0)
        assert rc.roth_phaseout_for_year(2027, "Single", 0.05) == (158_000.0, 173_000.0)

    def test_later_years_index_from_2027_and_are_marked_estimated(self) -> None:
        assert rc.roth_phaseout_for_year(2028, "MFJ", 0.0) == (250_000.0, 260_000.0)
        yr28 = YearResult(
            year=2028, your_age=62, spouse_age=60, phase="clean", filing_status="MFJ", magi=1.0
        )
        assert rc.roth_contribution_for_year(_hh(), yr28, None).estimated is True
        assert rc.roth_contribution_for_year(_hh(), _yr(magi=1.0), None).estimated is False

    def test_estimated_year_says_so_in_the_room_text(self) -> None:
        from views import income_control as view

        yr28 = YearResult(
            year=2028, your_age=62, spouse_age=60, phase="clean", filing_status="MFJ", magi=1.0
        )
        text, _ = view.roth_room_text(rc.roth_contribution_for_year(_hh(), yr28, None))
        assert text.startswith("Roth phase-out (estimated):")


class TestRothMagi:
    def test_large_conversion_alone_does_not_phase_out(self) -> None:
        yr = _yr(magi=600_000, your_conversion=500_000.0)
        res = rc.roth_contribution_for_year(_hh(), yr, _wages(100_000, 0.0))
        assert res.roth_magi == 100_000.0
        assert _by_person(res)["you"].allowed == 8_600.0

    def test_ytd_conversions_and_muni_interest_are_excluded(self) -> None:
        snap = _wages(100_000, 0.0)
        snap.ira_conversions_ytd = 200_000.0
        snap.spouse_ira_conversions_ytd = 100_000.0
        snap.tax_exempt_interest_ytd = 10_000.0
        yr = _yr(magi=410_000, your_conversion=50_000.0, spouse_conversion=50_000.0)
        res = rc.roth_contribution_for_year(_hh(), yr, snap)
        assert res.roth_magi == 0.0 + 410_000.0 - 400_000.0 - 10_000.0

    def test_non_conversion_distributions_still_count(self) -> None:
        yr = _yr(magi=300_000, your_conversion=0.0)
        res = rc.roth_contribution_for_year(_hh(), yr, _wages(100_000, 100_000))
        assert res.roth_magi == 300_000.0
        assert _by_person(res)["you"].allowed == 0.0

    def test_roth_magi_never_negative(self) -> None:
        yr = _yr(magi=10_000, your_conversion=50_000.0)
        assert rc.roth_magi_for_year(yr, None) == 0.0


class TestSurvivor:
    def test_widowed_year_lists_only_the_survivor_on_single_table(self) -> None:
        hh = _hh(survivor=SurvivorScenario("you", 2026))
        yr = _yr(status="Single", magi=100_000)
        res = rc.roth_contribution_for_year(hh, yr, _wages(0.0, 50_000))
        assert [p.person for p in res.persons] == ["spouse"]
        assert res.filing_status == "Single"
        assert res.phaseout_start == 153_000.0


class TestIncomeControlRow:
    def test_row_carries_the_roth_contribution(self) -> None:
        row = _row(_hh(), _yr(magi=100_000), None, _wages(100_000, 0.0))
        assert row.roth_contribution is not None
        assert row.roth_contribution.persons[0].allowed == 8_600.0


class TestIncomeControlText:
    def test_person_text_and_room_text(self) -> None:
        from views import income_control as view

        over = rc.roth_contribution_for_year(_hh(), _yr(magi=260_000), _wages(100_000, 100_000))
        assert view.roth_person_text(over.persons[0]) == f"You $0 ({REASON_PHASEOUT})"
        text, crossed = view.roth_room_text(over)
        assert crossed
        assert "over the start by $18,000" in text
        under = rc.roth_contribution_for_year(_hh(), _yr(magi=200_000), _wages(100_000, 100_000))
        assert view.roth_cell(under) == "You $8,600 / Spouse $8,600"
        assert view.roth_room_text(under) == (
            "Roth phase-out: $42,000 left before it starts",
            False,
        )
        assert view.roth_cell(None) == "-"


class TestSingleSourceOfTruth:
    def test_view_reexports_the_engine_rules(self) -> None:
        assert re_view.contrib_limit_for_year is rc.contrib_limit_for_year
        assert re_view.catchup_50_for_year is rc.catchup_50_for_year
        assert re_view.roth_phaseout_for_year is rc.roth_phaseout_for_year
        assert re_view.CONTRIB_LIMIT_BY_YEAR is rc.CONTRIB_LIMIT_BY_YEAR
        assert re_view.ROTH_PHASEOUT_BY_YEAR is rc.ROTH_PHASEOUT_BY_YEAR

    @pytest.mark.parametrize(
        ("magi", "expected"),
        [(150_000, 7_000.0), (153_000, 5_600.0), (160_000, 2_340.0), (165_000, 0.0)],
    )
    def test_phase_out_values_are_unchanged(self, magi: float, expected: float) -> None:
        assert re_view._phase_out(magi, 150_000.0, 165_000.0, 7_000.0) == expected
        assert rc.phase_out(magi, 150_000.0, 165_000.0, 7_000.0) == expected
