"""The UBS option-basis correction never takes more STCG than UBS reported.

An exercise-and-hold (or an exercise whose sale the UBS statement does not
report) has no phantom gain to remove. Subtracting its bargain element from
the household STCG turned other brokers' gains, or nothing at all, into a
large short-term loss. All figures are synthetic.
"""

from __future__ import annotations

import random
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import views._shared as shared_mod
import views.setup.data_bridge as data_bridge_mod
import views.ytd_income._partials._sync_scan as sync_scan_mod
from engine.pdf_ledger import derive_brokerage_totals
from engine.ubs_activity_store import save_ubs_orders
from engine.ubs_exercise_ytd import correct_ubs_option_basis
from models.ytd_income import YTDSnapshot
from tests.test_ubs_exercise_ytd import _make_order

BARGAIN = 20_000.0
FEES = 40.0
HOLD_WARNING = "treated as exercise-and-hold"


def _record(broker: str, stcg: float, period_end: str = "2026-06-30") -> dict:
    return {
        "broker": broker,
        "account_type": "taxable",
        "statement_period_end": period_end,
        "stcg_net_ytd": stcg,
    }


def _ledger(ubs_stcg: float, *, schwab_stcg: float = 0.0, spouse_stcg: float = 0.0) -> dict:
    you = {"U1": _record("ubs", ubs_stcg)}
    if schwab_stcg:
        you["S1"] = _record("schwab", schwab_stcg)
    brokerage: dict = {"you": you}
    if spouse_stcg:
        brokerage["spouse"] = {"V1": _record("vanguard", spouse_stcg)}
    return {"koinly": {}, "brokerage": brokerage}


def _order():
    return _make_order("REF1", date(2026, 3, 10), bargain_element=BARGAIN, fees=FEES)


def _correct(ledger: dict) -> tuple[float, list[str]]:
    totals = derive_brokerage_totals(ledger, tax_year=2026)
    corrected, warnings = correct_ubs_option_basis(totals, ledger, [_order()], tax_year=2026)
    return corrected["stcg_ytd"], warnings


class TestCap:
    def test_zero_ubs_stcg_with_an_exercise_stays_zero(self) -> None:
        stcg, warnings = _correct(_ledger(0.0))
        assert stcg == 0.0
        assert any(HOLD_WARNING in w for w in warnings)

    def test_ubs_stcg_below_the_bargain_floors_the_ubs_part_at_zero(self) -> None:
        stcg, warnings = _correct(_ledger(5_000.0))
        assert stcg == 0.0
        assert any(HOLD_WARNING in w for w in warnings)

    def test_same_day_sale_leaves_minus_fees(self) -> None:
        stcg, warnings = _correct(_ledger(BARGAIN - FEES))
        assert stcg == pytest.approx(-FEES)
        assert warnings == []

    def test_other_broker_and_other_owner_are_untouched(self) -> None:
        stcg, _ = _correct(_ledger(0.0, schwab_stcg=3_000.0, spouse_stcg=1_500.0))
        assert stcg == pytest.approx(4_500.0)

    def test_negative_ubs_stcg_is_not_reduced_further(self) -> None:
        stcg, _ = _correct(_ledger(-200.0, schwab_stcg=3_000.0))
        assert stcg == pytest.approx(2_800.0)

    def test_gains_from_a_statement_before_the_exercise_do_not_count(self) -> None:
        # Account U2's latest statement (February) predates the March exercise.
        ledger = _ledger(0.0)  # U1, June, $0
        ledger["brokerage"]["you"]["U2"] = _record("ubs", BARGAIN, period_end="2026-02-28")
        stcg, warnings = _correct(ledger)
        assert stcg == pytest.approx(BARGAIN)
        assert any(HOLD_WARNING in w for w in warnings)

    def test_only_the_latest_statement_of_one_account_counts(self) -> None:
        # One account, two statements: February with gains, June with $0 YTD.
        ledger = _ledger(0.0)
        feb = _record("ubs", BARGAIN, period_end="2026-02-28")
        ledger["brokerage"]["you"]["U1"]["account_number"] = "U1"
        ledger["brokerage"]["you"]["ubs:U1"] = {**feb, "account_number": "U1"}
        totals = {"stcg_ytd": 0.0}
        corrected, warnings = correct_ubs_option_basis(totals, ledger, [_order()], tax_year=2026)
        assert corrected["stcg_ytd"] == 0.0
        assert any(HOLD_WARNING in w for w in warnings)

    def test_fees_above_the_bargain_never_cut_zero_stcg(self) -> None:
        ledger = _ledger(0.0)
        order = _make_order("REF2", date(2026, 3, 10), bargain_element=100.0, fees=102.0)
        totals = derive_brokerage_totals(ledger, tax_year=2026)
        corrected, warnings = correct_ubs_option_basis(totals, ledger, [order], tax_year=2026)
        assert corrected["stcg_ytd"] == 0.0
        assert any(HOLD_WARNING in w for w in warnings)

    def test_one_cent_below_the_threshold_takes_the_capped_path(self) -> None:
        stcg, warnings = _correct(_ledger(BARGAIN - FEES - 0.01))
        assert stcg == 0.0
        assert any(HOLD_WARNING in w for w in warnings)

    def test_at_the_threshold_takes_the_full_cut(self) -> None:
        stcg, warnings = _correct(_ledger(BARGAIN - FEES))
        assert stcg == pytest.approx(-FEES)
        assert warnings == []

    def test_one_cent_above_the_threshold_takes_the_full_cut(self) -> None:
        stcg, warnings = _correct(_ledger(BARGAIN - FEES + 0.01))
        assert stcg == pytest.approx(-FEES + 0.01)
        assert warnings == []


def _run(ledger: dict, orders: list, **kwargs) -> tuple[float, list[str]]:
    totals = derive_brokerage_totals(ledger, tax_year=2026)
    corrected, warnings = correct_ubs_option_basis(totals, ledger, orders, tax_year=2026, **kwargs)
    return corrected["stcg_ytd"], warnings


class TestPerOrderFunding:
    def test_a_may_statement_does_not_fund_a_july_exercise(self) -> None:
        may = _make_order("MAY", date(2026, 5, 10), bargain_element=BARGAIN, fees=FEES)
        july = _make_order("JULY", date(2026, 7, 10), bargain_element=5_000.0, fees=10.0)
        ledger = {
            "koinly": {},
            "brokerage": {
                "you": {
                    "U1": _record("ubs", BARGAIN - FEES, period_end="2026-05-31"),
                    "U2": _record("ubs", 0.0, period_end="2026-07-31"),
                }
            },
        }
        stcg, warnings = _run(ledger, [may, july])
        assert stcg == pytest.approx(-FEES)
        assert any(HOLD_WARNING in w and "JULY" in w and "MAY" not in w for w in warnings)

    def test_spouse_ubs_gains_do_not_fund_your_exercise(self) -> None:
        ledger = _ledger(0.0)
        ledger["brokerage"]["spouse"] = {"V1": _record("ubs", BARGAIN)}
        stcg, warnings = _run(ledger, [_order()], owner="you")
        assert stcg == pytest.approx(BARGAIN)
        assert any(HOLD_WARNING in w for w in warnings)

    def test_two_ubs_holders_without_an_owner_warn_attribution_is_uncertain(self) -> None:
        ledger = _ledger(0.0)
        ledger["brokerage"]["spouse"] = {"V1": _record("ubs", BARGAIN - FEES)}
        _, warnings = _run(ledger, [_order()])
        assert any("attribution" in w for w in warnings)

    def test_two_orders_never_share_the_same_dollars(self) -> None:
        first = _make_order("FIRST", date(2026, 5, 10), bargain_element=BARGAIN, fees=FEES)
        second = _make_order("SECOND", date(2026, 6, 10), bargain_element=BARGAIN, fees=FEES)
        ledger = _ledger(BARGAIN - FEES)  # one sale reported, June statement
        stcg, warnings = _run(ledger, [first, second])
        assert stcg == pytest.approx(-FEES)
        assert any(HOLD_WARNING in w and "FIRST" in w and "SECOND" not in w for w in warnings)


class TestNetFunding:
    def test_a_losing_ubs_account_nets_against_a_gaining_one(self) -> None:
        ledger = _ledger(10_000.0)
        ledger["brokerage"]["you"]["U2"] = _record("ubs", -9_000.0)
        stcg, warnings = _run(ledger, [_order()])
        assert stcg == pytest.approx(0.0)
        assert any(HOLD_WARNING in w for w in warnings)

    def test_covered_sales_draw_only_bargain_minus_fees(self) -> None:
        first = _make_order("FIRST", date(2026, 5, 10), bargain_element=BARGAIN, fees=FEES)
        second = _make_order("SECOND", date(2026, 6, 10), bargain_element=BARGAIN, fees=FEES)
        stcg, warnings = _run(_ledger(2 * (BARGAIN - FEES)), [first, second])
        assert stcg == pytest.approx(-2 * FEES)
        assert warnings == []

    def test_one_covered_and_one_capped(self) -> None:
        early = _make_order("EARLY", date(2026, 5, 10), bargain_element=BARGAIN, fees=FEES)
        late = _make_order("LATE", date(2026, 6, 10), bargain_element=BARGAIN, fees=FEES)
        stcg, warnings = _run(_ledger(25_000.0), [early, late])
        assert stcg == pytest.approx(-FEES)
        assert any(HOLD_WARNING in w and "EARLY" in w and "LATE" not in w for w in warnings)


class TestGlobalClamp:
    def test_an_ineligible_ubs_loss_still_bounds_the_total_cut(self) -> None:
        june = _make_order("JUNE", date(2026, 6, 10), bargain_element=BARGAIN, fees=FEES)
        ledger = _ledger(10_000.0)  # U1, June 30
        ledger["brokerage"]["you"]["U2"] = _record("ubs", -9_000.0, period_end="2026-05-31")
        stcg, warnings = _run(ledger, [june])
        assert stcg == pytest.approx(0.0)
        assert any(HOLD_WARNING in w and "JUNE" in w for w in warnings)


def _random_case(rng: random.Random) -> tuple[dict, list]:
    owners = ["you", "spouse"]
    brokerage: dict = {}
    for n in range(rng.randint(0, 5)):
        owner = rng.choice(owners)
        broker = rng.choice(["ubs", "ubs", "schwab", "UBS"])
        month = rng.randint(1, 12)
        year = rng.choice([2026, 2026, 2026, 2025])
        record = _record(
            broker,
            round(rng.uniform(-30_000, 60_000), 2),
            period_end=f"{year}-{month:02d}-28",
        )
        record["account_type"] = rng.choice(["taxable", "taxable", "taxable", "unknown"])
        brokerage.setdefault(owner, {})[f"A{n}"] = record
    orders = [
        _make_order(
            f"R{n}",
            date(rng.choice([2026, 2026, 2025]), rng.randint(1, 12), rng.randint(1, 28)),
            bargain_element=round(rng.uniform(0, 40_000), 2),
            fees=round(rng.uniform(0, 200), 2),
        )
        for n in range(rng.randint(0, 4))
    ]
    return {"koinly": {}, "brokerage": brokerage}, orders


def _in_year_records(ledger: dict) -> list[tuple[str, dict]]:
    """(owner, record) for 2026 records; every generated record is its own account."""
    return [
        (owner, rec)
        for owner, accounts in ledger["brokerage"].items()
        for rec in accounts.values()
        if rec["statement_period_end"].startswith("2026")
    ]


def _is_ubs_taxable(rec: dict) -> bool:
    return rec["broker"].lower() == "ubs" and rec["account_type"] == "taxable"


def _scope(ubs: list[tuple[str, dict]], owner: str | None) -> list[tuple[str, dict]]:
    """The funding scope, re-derived from the documented rule."""
    if owner is not None and any(o == owner for o, _ in ubs):
        return [(o, r) for o, r in ubs if o == owner]
    return ubs


def test_property_the_cut_is_bounded_and_deterministic() -> None:
    rng = random.Random(165)
    for _ in range(500):
        ledger, orders = _random_case(rng)
        owner = rng.choice(["you", "spouse", None])
        totals = derive_brokerage_totals(ledger, tax_year=2026)
        first, _ = correct_ubs_option_basis(totals, ledger, orders, tax_year=2026, owner=owner)
        again, _ = correct_ubs_option_basis(totals, ledger, orders, tax_year=2026, owner=owner)
        assert first == again

        records = _in_year_records(ledger)
        ubs = [(o, r) for o, r in records if _is_ubs_taxable(r)]
        scope = _scope(ubs, owner)
        non_ubs = sum(r["stcg_net_ytd"] for _, r in records if not _is_ubs_taxable(r))
        ubs_net = sum(r["stcg_net_ytd"] for _, r in ubs)
        scope_net = sum(r["stcg_net_ytd"] for _, r in scope)
        assert totals["stcg_ytd"] == pytest.approx(non_ubs + ubs_net)

        covered = [
            o
            for o in orders
            if o.execution_date.year == 2026
            and any(r["statement_period_end"] >= o.execution_date.isoformat() for _, r in scope)
        ]
        covered_fees = sum(lot.total_fees for o in covered for lot in o.lots)
        cut = totals["stcg_ytd"] - first["stcg_ytd"]
        # A fully reported same-day sale's true STCG is -fees, so covered
        # orders' fees are the only amount a cut may exceed reported UBS STCG by.
        bound = max(0.0, min(ubs_net, scope_net)) + covered_fees
        assert cut >= -1e-6
        assert cut <= sum(o.bargain_element for o in covered) + 1e-6
        assert cut <= bound + 1e-6
        # Only stcg_ytd moves, and the non-UBS part of it is never cut into.
        assert {k: v for k, v in first.items() if k != "stcg_ytd"} == {
            k: v for k, v in totals.items() if k != "stcg_ytd"
        }
        assert first["stcg_ytd"] >= non_ubs + min(0.0, ubs_net) - covered_fees - 1e-6


@pytest.fixture
def stored_order(monkeypatch):
    monkeypatch.setattr(sync_scan_mod, "operator_slot", lambda: "you")
    save_ubs_orders([_order()])


class TestSyncScanApply:
    def test_exercise_income_is_still_recorded_without_wages(self, stored_order) -> None:
        ledger = _ledger(0.0)
        snap = YTDSnapshot(tax_year=2026)
        sync_scan_mod._apply_ubs_correction(
            derive_brokerage_totals(ledger, tax_year=2026), ledger, snap
        )
        assert snap.wages_ytd == 0.0
        assert snap.nqo_exercise_ytd == pytest.approx(BARGAIN)
        assert snap.stcg_ytd == 0.0

    def test_apply_after_import_runs_the_correction(self, stored_order) -> None:
        snap = YTDSnapshot(tax_year=2026)
        empty: dict = {"koinly": {}, "brokerage": {}}
        # CSV import before any UBS statement: nothing to correct yet.
        warnings = sync_scan_mod._apply_ubs_correction(
            derive_brokerage_totals(empty, tax_year=2026), empty, snap
        )
        assert any("no applied UBS taxable statement for 2026" in w for w in warnings)
        # The statement is applied later: the stored order is corrected then.
        ledger = _ledger(BARGAIN - FEES)
        sync_scan_mod._apply_ubs_correction(
            derive_brokerage_totals(ledger, tax_year=2026), ledger, snap
        )
        assert snap.stcg_ytd == pytest.approx(-FEES)

    def test_applying_twice_does_not_subtract_twice(self, stored_order) -> None:
        ledger = _ledger(BARGAIN - FEES, schwab_stcg=1_000.0)
        snap = YTDSnapshot(tax_year=2026)
        for _ in range(2):
            sync_scan_mod._apply_ubs_correction(
                derive_brokerage_totals(ledger, tax_year=2026), ledger, snap
            )
        assert snap.stcg_ytd == pytest.approx(1_000.0 - FEES)


def _rederive(ledger: dict, snap: YTDSnapshot) -> list[str] | None:
    mock_st = MagicMock()
    mock_st.session_state = {"ytd_snapshot": snap}
    with (
        patch.object(data_bridge_mod, "st", mock_st),
        patch.object(shared_mod, "st", mock_st),
        patch.object(data_bridge_mod, "save_ytd_snapshot"),
    ):
        return data_bridge_mod._rederive_ytd_from_ledger(ledger)


class TestBundleImport:
    def test_bundle_import_applies_the_correction(self, stored_order) -> None:
        snap = YTDSnapshot(tax_year=2026)
        _rederive(_ledger(BARGAIN - FEES, schwab_stcg=1_000.0), snap)
        assert snap.stcg_ytd == pytest.approx(1_000.0 - FEES)

    def test_bundle_import_twice_does_not_subtract_twice(self, stored_order) -> None:
        snap = YTDSnapshot(tax_year=2026)
        ledger = _ledger(BARGAIN - FEES)
        _rederive(ledger, snap)
        _rederive(ledger, snap)
        assert snap.stcg_ytd == pytest.approx(-FEES)

    def test_import_with_an_unchanged_ledger_still_corrects(
        self, stored_order, monkeypatch
    ) -> None:
        ledger = _ledger(BARGAIN - FEES)
        incoming = YTDSnapshot(tax_year=2026)
        incoming.set_household("stcg_ytd", BARGAIN - FEES)  # an uncorrected snapshot
        result = SimpleNamespace(
            snapshot=None,
            ledger=ledger,
            ytd=incoming,
            scalar_updates={},
            joint_conflicts=(),
            account_type_overrides={},
            magi_candidates={},
            slot_captured_at={},
        )
        ready = SimpleNamespace(
            bundle=None,
            plan=None,
            local=SimpleNamespace(account_type_overrides={}, slot_captured_at={}, ledger=ledger),
            selected=frozenset(),
            operator=None,
            data={"sections": {"setup_scalars": {}}},
            version="v5",
            source=None,
            file_instance_id=None,
        )
        session: dict = {}
        monkeypatch.setattr(data_bridge_mod.st, "session_state", session)
        for name in ("warning", "success", "caption", "info"):
            monkeypatch.setattr(data_bridge_mod.st, name, lambda *a, **k: None)
        monkeypatch.setattr(data_bridge_mod.st, "rerun", lambda: None)
        monkeypatch.setattr(data_bridge_mod, "apply_import", lambda *a, **k: result)
        monkeypatch.setattr(data_bridge_mod, "commit_import", lambda *a, **k: None)
        monkeypatch.setattr(data_bridge_mod, "slots_with_replaced_accounts", lambda *a: [])
        monkeypatch.setattr(data_bridge_mod, "_persist_slot_captured_at", lambda *a: None)

        data_bridge_mod._apply_ready_import(ready, "synthetic.enc")  # type: ignore[arg-type]

        assert session["ytd_snapshot"].stcg_ytd == pytest.approx(-FEES)

    def test_prior_year_orders_alone_do_not_force_a_refresh(self, monkeypatch) -> None:
        monkeypatch.setattr(sync_scan_mod, "operator_slot", lambda: "you")
        save_ubs_orders([_make_order("OLD", date(2025, 3, 10), bargain_element=BARGAIN, fees=FEES)])
        snap = YTDSnapshot(tax_year=2026)
        snap.set_household("interest_ytd", 500.0)
        ledger = _ledger(0.0)
        result = SimpleNamespace(ytd=None, ledger=ledger)
        ready = SimpleNamespace(version="v5", bundle=None, local=SimpleNamespace(ledger=ledger))
        mock_st = MagicMock()
        mock_st.session_state = {"ytd_snapshot": snap}
        with (
            patch.object(data_bridge_mod, "st", mock_st),
            patch.object(data_bridge_mod, "save_ytd_snapshot"),
        ):
            assert data_bridge_mod._settle_ytd(result, ready) is None  # type: ignore[arg-type]
        assert snap.household_value("interest_ytd") == 500.0

    def test_unchanged_ledger_without_a_ubs_statement_keeps_imported_stcg(
        self, stored_order
    ) -> None:
        snap = YTDSnapshot(tax_year=2026)
        snap.set_household("stcg_ytd", 777.0)
        ledger = {"koinly": {}, "brokerage": {"you": {"S1": _record("schwab", 100.0)}}}
        result = SimpleNamespace(ytd=None, ledger=ledger)
        ready = SimpleNamespace(version="v5", bundle=None, local=SimpleNamespace(ledger=ledger))
        mock_st = MagicMock()
        mock_st.session_state = {"ytd_snapshot": snap}
        with (
            patch.object(data_bridge_mod, "st", mock_st),
            patch.object(data_bridge_mod, "save_ytd_snapshot"),
        ):
            assert data_bridge_mod._settle_ytd(result, ready) is None  # type: ignore[arg-type]
        assert snap.household_value("stcg_ytd") == 777.0

    def test_unchanged_ledger_with_only_pre_exercise_statements_keeps_imported_stcg(
        self, stored_order
    ) -> None:
        snap = YTDSnapshot(tax_year=2026)
        snap.set_household("stcg_ytd", 777.0)
        # The stored order executed 2026-03-10; the only UBS statement ends in February.
        ledger = {
            "koinly": {},
            "brokerage": {"you": {"U1": _record("ubs", 100.0, period_end="2026-02-28")}},
        }
        result = SimpleNamespace(ytd=None, ledger=ledger)
        ready = SimpleNamespace(version="v5", bundle=None, local=SimpleNamespace(ledger=ledger))
        mock_st = MagicMock()
        mock_st.session_state = {"ytd_snapshot": snap}
        with (
            patch.object(data_bridge_mod, "st", mock_st),
            patch.object(data_bridge_mod, "save_ytd_snapshot"),
        ):
            assert data_bridge_mod._settle_ytd(result, ready) is None  # type: ignore[arg-type]
        assert snap.household_value("stcg_ytd") == 777.0

    @pytest.mark.parametrize(
        "brokerage",
        [
            # A spouse's later UBS statement cannot fund your order.
            {
                "you": {"U1": _record("ubs", 100.0, period_end="2026-02-28")},
                "spouse": {"V1": _record("ubs", 30_000.0, period_end="2026-06-30")},
            },
            # An eligible statement with no gains: the cut is zero.
            {"you": {"U1": _record("ubs", 0.0, period_end="2026-06-30")}},
        ],
    )
    def test_unchanged_ledger_with_a_zero_cut_keeps_imported_stcg(
        self, stored_order, monkeypatch, brokerage
    ) -> None:
        monkeypatch.setattr(data_bridge_mod, "operator_slot", lambda: "you")
        snap = YTDSnapshot(tax_year=2026)
        snap.set_household("stcg_ytd", 777.0)
        ledger = {"koinly": {}, "brokerage": brokerage}
        result = SimpleNamespace(ytd=None, ledger=ledger)
        ready = SimpleNamespace(version="v5", bundle=None, local=SimpleNamespace(ledger=ledger))
        mock_st = MagicMock()
        mock_st.session_state = {"ytd_snapshot": snap}
        with (
            patch.object(data_bridge_mod, "st", mock_st),
            patch.object(data_bridge_mod, "save_ytd_snapshot"),
        ):
            assert data_bridge_mod._settle_ytd(result, ready) is None  # type: ignore[arg-type]
        assert snap.household_value("stcg_ytd") == 777.0

    def test_unchanged_ledger_correction_writes_only_stcg(self, stored_order, monkeypatch) -> None:
        monkeypatch.setattr(data_bridge_mod, "operator_slot", lambda: "you")
        snap = YTDSnapshot(tax_year=2026)
        imported = {
            "interest_ytd": 111.0,
            "ordinary_dividends_ytd": 222.0,
            "ltcg_ytd": 333.0,
            "stcg_ytd": BARGAIN - FEES,
        }
        for field, value in imported.items():
            snap.set_household(field, value)
        record = _record("ubs", BARGAIN - FEES)
        record.update(interest_taxable_ytd=9_000.0, dividends_taxable_ytd=8_000.0)
        record["ltcg_net_ytd"] = 7_000.0
        ledger = {"koinly": {}, "brokerage": {"you": {"U1": record}}}
        result = SimpleNamespace(ytd=None, ledger=ledger)
        ready = SimpleNamespace(version="v5", bundle=None, local=SimpleNamespace(ledger=ledger))
        mock_st = MagicMock()
        mock_st.session_state = {"ytd_snapshot": snap}
        with (
            patch.object(data_bridge_mod, "st", mock_st),
            patch.object(data_bridge_mod, "save_ytd_snapshot"),
        ):
            data_bridge_mod._settle_ytd(result, ready)  # type: ignore[arg-type]
        assert snap.household_value("interest_ytd") == 111.0
        assert snap.household_value("ordinary_dividends_ytd") == 222.0
        assert snap.household_value("ltcg_ytd") == 333.0
        assert snap.household_value("stcg_ytd") == pytest.approx(-FEES)

    @pytest.mark.parametrize(("mark_as_of", "kept"), [("2026-12-01", True), ("2026-01-01", False)])
    def test_stcg_only_write_settles_the_stcg_manual_mark(
        self, stored_order, monkeypatch, mark_as_of, kept
    ) -> None:
        from models.ytd_income import ManualMark

        monkeypatch.setattr(data_bridge_mod, "operator_slot", lambda: "you")
        snap = YTDSnapshot(tax_year=2026)
        snap.set_household("stcg_ytd", 555.0)
        snap.set_household("interest_ytd", 111.0)
        snap.manual_marks = {
            "household.stcg_ytd": ManualMark(555.0, mark_as_of, "typed"),
            # Not written by the STCG-only path, so never reconciled by it.
            "household.interest_ytd": ManualMark(42.0, "2026-01-01", "typed"),
        }
        ledger = {"koinly": {}, "brokerage": {"you": {"U1": _record("ubs", BARGAIN - FEES)}}}
        result = SimpleNamespace(ytd=None, ledger=ledger)
        ready = SimpleNamespace(version="v5", bundle=None, local=SimpleNamespace(ledger=ledger))
        mock_st = MagicMock()
        mock_st.session_state = {"ytd_snapshot": snap}
        with (
            patch.object(data_bridge_mod, "st", mock_st),
            patch.object(data_bridge_mod, "save_ytd_snapshot"),
        ):
            notes = data_bridge_mod._settle_ytd(result, ready)  # type: ignore[arg-type]
        assert notes is not None
        assert snap.household_value("interest_ytd") == 111.0
        assert "household.interest_ytd" in snap.manual_marks
        if kept:
            assert snap.household_value("stcg_ytd") == 555.0
            assert "household.stcg_ytd" in snap.manual_marks
            assert any("2026-12-01" in n for n in notes)
        else:
            assert snap.household_value("stcg_ytd") == pytest.approx(-FEES)
            assert "household.stcg_ytd" not in snap.manual_marks

    def test_bundle_import_with_a_hold_warns_and_keeps_zero(self, stored_order) -> None:
        snap = YTDSnapshot(tax_year=2026)
        warnings = _rederive(_ledger(0.0), snap)
        assert snap.stcg_ytd == 0.0
        assert warnings is not None
        assert any(HOLD_WARNING in w for w in warnings)
