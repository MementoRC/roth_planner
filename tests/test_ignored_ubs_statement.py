"""An ignored UBS statement after the #165 correction cap (Codex r1 items 5 and 6). Synthetic."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import views.setup.data_bridge as data_bridge_mod
import views.ytd_income._partials._sync_scan as sync_scan_mod
from engine.pdf_ledger import derive_brokerage_totals
from engine.ubs_activity_store import save_ubs_orders
from engine.ubs_exercise_ytd import correct_ubs_option_basis
from models.ytd_income import YTDSnapshot
from tests.test_ubs_exercise_hold_cap import BARGAIN, FEES, _order, _record


@pytest.fixture
def stored_order(monkeypatch):
    monkeypatch.setattr(sync_scan_mod, "operator_slot", lambda: "you")
    monkeypatch.setattr(data_bridge_mod, "operator_slot", lambda: "you")
    save_ubs_orders([_order()])


def _ignored(rec: dict) -> dict:
    return {**rec, "ignored": True}


def _cut(brokerage: dict, owner: str | None = "you") -> tuple[float, list[str]]:
    ledger = {"koinly": {}, "brokerage": brokerage}
    totals = derive_brokerage_totals(ledger, tax_year=2026)
    corrected, warnings = correct_ubs_option_basis(
        totals, ledger, [_order()], tax_year=2026, owner=owner
    )
    return totals["stcg_ytd"] - corrected["stcg_ytd"], warnings


class TestIgnoredUbsStatementDoesNotExist:
    """An ignored UBS statement is invisible to the correction (active_records only)."""

    def test_an_ignored_newer_statement_does_not_block_an_earlier_covering_one(self) -> None:
        june = {**_record("ubs", BARGAIN - FEES, period_end="2026-06-30"), "account_number": "U1"}
        sept = {**_record("ubs", 99_000.0, period_end="2026-09-30"), "account_number": "U1"}
        cut, warnings = _cut({"you": {"U1-jun": june, "U1-sep": _ignored(sept)}})
        assert cut == BARGAIN
        assert not any("not covered" in w for w in warnings)

    @pytest.mark.parametrize(
        "others",
        [
            {},
            {"U0": {**_record("ubs", 500.0, period_end="2026-02-28"), "account_number": "U0"}},
            {"V1": {**_record("ubs", 25_000.0), "account_number": "V1"}},
        ],
    )
    def test_an_ignored_covering_statement_is_as_if_never_imported(self, others) -> None:
        covering = _ignored({**_record("ubs", BARGAIN - FEES), "account_number": "U1"})
        with_ignored = _cut({"you": {"U1": covering, **others}})
        never_imported = _cut({"you": dict(others)} if others else {})
        assert with_ignored == never_imported


def _settle(local: dict, imported: dict, snap: YTDSnapshot) -> None:
    result = SimpleNamespace(ytd=None, ledger=imported)
    ready = SimpleNamespace(version="v5", bundle=None, local=SimpleNamespace(ledger=local))
    mock_st = MagicMock()
    mock_st.session_state = {"ytd_snapshot": snap}
    with (
        patch.object(data_bridge_mod, "st", mock_st),
        patch.object(data_bridge_mod, "save_ytd_snapshot"),
    ):
        data_bridge_mod._settle_ytd(result, ready)  # type: ignore[arg-type]


def _brokerage(*, ubs_ignored: bool) -> dict:
    ubs = _record("ubs", BARGAIN - FEES)
    you = {"U1": _ignored(ubs) if ubs_ignored else ubs, "S1": _record("schwab", 1_000.0)}
    return {"koinly": {}, "brokerage": {"you": you}}


class TestImportedFlagChange:
    def test_unignoring_the_ubs_statement_lands_corrected_stcg(
        self, stored_order, monkeypatch
    ) -> None:
        monkeypatch.setattr(data_bridge_mod, "operator_slot", lambda: "you")
        snap = YTDSnapshot(tax_year=2026)
        snap.set_household("stcg_ytd", 1_000.0)
        _settle(_brokerage(ubs_ignored=True), _brokerage(ubs_ignored=False), snap)
        assert snap.household_value("stcg_ytd") == pytest.approx(1_000.0 - FEES)

    def test_ignoring_the_ubs_statement_drops_its_gain_and_the_cut(
        self, stored_order, monkeypatch
    ) -> None:
        monkeypatch.setattr(data_bridge_mod, "operator_slot", lambda: "you")
        snap = YTDSnapshot(tax_year=2026)
        snap.set_household("stcg_ytd", 1_000.0 - FEES)
        _settle(_brokerage(ubs_ignored=False), _brokerage(ubs_ignored=True), snap)
        assert snap.household_value("stcg_ytd") == pytest.approx(1_000.0)
