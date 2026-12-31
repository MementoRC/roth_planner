"""Codex r11 on PR #166. Synthetic figures only."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import views.setup.data_bridge as data_bridge_mod
from engine.pdf_ledger import derive_brokerage_totals
from engine.portfolio_sync.ytd import load_ytd_snapshot, save_ytd_snapshot
from engine.ubs_activity_store import save_ubs_orders
from engine.ubs_exercise_ytd import correct_ubs_option_basis
from models.ytd_income import ManualMark, YTDSnapshot
from tests.test_ignored_statement_row import _ledger, _rec
from tests.test_ubs_exercise_hold_cap import BARGAIN, FEES, _order
from tests.test_ubs_exercise_hold_cap import _record as _ubs_record


def test_an_empty_legacy_import_rederives_the_disk_only_snapshot() -> None:
    saved = YTDSnapshot(tax_year=2026)
    saved.set_household("ltcg_ytd", 2_000.0)
    save_ytd_snapshot(saved)
    local = _ledger(you={"NEW": _rec("C2026001", ltcg=2_000.0, end="2026-06-30")})
    result = SimpleNamespace(ytd=None, ledger=_ledger())
    ready = SimpleNamespace(
        version="v4", data={"sections": {"ledger": {}}}, local=SimpleNamespace(ledger=local)
    )
    mock_st = MagicMock()
    mock_st.session_state = {}
    with patch.object(data_bridge_mod, "st", mock_st):
        data_bridge_mod._settle_ytd(result, ready)  # type: ignore[arg-type]
    after = load_ytd_snapshot()
    assert after is not None
    assert after.household_value("ltcg_ytd") == 0.0


def test_a_prior_year_iso_timestamp_is_not_undated() -> None:
    good = {**_ubs_record("ubs", BARGAIN), "account_number": "U1"}
    prior = {
        **_ubs_record("ubs", -30_000.0, period_end="2025-12-31T00:00:00"),
        "account_number": "U9",
    }
    ledger = {"koinly": {}, "brokerage": {"you": {"U1": good, "U9": prior}}}
    totals = derive_brokerage_totals(ledger, tax_year=2026)
    corrected, warnings = correct_ubs_option_basis(
        totals, ledger, [_order()], tax_year=2026, owner="you"
    )
    assert totals["stcg_ytd"] - corrected["stcg_ytd"] == BARGAIN
    assert not any("unreadable" in w for w in warnings)


def test_a_surviving_manual_stcg_override_saves_nothing(monkeypatch) -> None:
    monkeypatch.setattr(data_bridge_mod, "operator_slot", lambda: "you")
    save_ubs_orders([_order()])
    snap = YTDSnapshot(tax_year=2026, snapshot_date="2026-12-01")
    snap.set_household("stcg_ytd", 555.0)
    snap.manual_marks = {"household.stcg_ytd": ManualMark(555.0, "2026-12-01", "typed")}
    ledger = {"koinly": {}, "brokerage": {"you": {"U1": _ubs_record("ubs", BARGAIN - FEES)}}}
    mock_st = MagicMock()
    mock_st.session_state = {"ytd_snapshot": snap}
    with (
        patch.object(data_bridge_mod, "st", mock_st),
        patch.object(data_bridge_mod, "save_ytd_snapshot") as saved,
    ):
        data_bridge_mod._land_corrected_stcg(ledger)
    saved.assert_not_called()
    assert snap.household_value("stcg_ytd") == 555.0
    assert snap.snapshot_date == "2026-12-01"
