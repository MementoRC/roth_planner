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

IGNORED_NOTE = "is ignored"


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


class TestIgnoredUbsStatementCoversNothing:
    def test_another_own_ubs_account_does_not_fund_the_ignored_statements_exercise(self) -> None:
        cut, warnings = _cut(
            {
                "you": {
                    "U1": _ignored(_record("ubs", BARGAIN - FEES)),
                    "U2": {**_record("ubs", 25_000.0), "account_number": "U2"},
                }
            }
        )
        assert cut == 0.0
        assert any(IGNORED_NOTE in w for w in warnings)

    @pytest.mark.parametrize("owner", ["you", None])
    def test_the_other_persons_ubs_account_does_not_fund_it_either(self, owner) -> None:
        cut, warnings = _cut(
            {
                "you": {"U1": _ignored(_record("ubs", BARGAIN - FEES))},
                "spouse": {"V1": {**_record("ubs", 25_000.0), "account_number": "V1"}},
            },
            owner=owner,
        )
        assert cut == 0.0
        assert any(IGNORED_NOTE in w for w in warnings)

    def test_an_ignored_statement_before_the_exercise_does_not_block(self) -> None:
        early = _ignored(_record("ubs", 1.0, period_end="2026-02-28"))
        cut, _ = _cut(
            {"you": {"U1": early, "U2": {**_record("ubs", BARGAIN), "account_number": "U2"}}}
        )
        assert cut == BARGAIN

    def test_an_ignored_duplicate_of_an_active_statement_does_not_block(self) -> None:
        rec = {**_record("ubs", BARGAIN), "account_number": "U1"}
        cut, warnings = _cut({"you": {"U1": rec}, "spouse": {"U1": _ignored(rec)}})
        assert cut == BARGAIN
        assert not any(IGNORED_NOTE in w for w in warnings)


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
