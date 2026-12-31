"""Codex r10 on PR #166. Synthetic figures only."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import views.setup.data_bridge as data_bridge_mod
from engine.pdf_ledger import derive_brokerage_totals
from engine.ubs_exercise_ytd import correct_ubs_option_basis
from models.ytd_income import YTDSnapshot
from tests.test_ignored_statement_row import _ledger, _rec
from tests.test_ubs_exercise_hold_cap import BARGAIN, FEES, _order
from tests.test_ubs_exercise_hold_cap import _record as _ubs_record


def _settle(result, ready, snap: YTDSnapshot):
    mock_st = MagicMock()
    mock_st.session_state = {"ytd_snapshot": snap}
    with (
        patch.object(data_bridge_mod, "st", mock_st),
        patch.object(data_bridge_mod, "save_ytd_snapshot"),
    ):
        return data_bridge_mod._settle_ytd(result, ready)  # type: ignore[arg-type]


def test_a_legacy_prior_year_import_leaves_current_year_income_unchanged() -> None:
    local = _ledger()
    imported = _ledger(you={"OLD": _rec("P2025001", ltcg=5_000.0, end="2025-12-31")})
    snap = YTDSnapshot(tax_year=2026)
    snap.set_household("ltcg_ytd", 777.0)
    result = SimpleNamespace(ytd=None, ledger=imported)
    ready = SimpleNamespace(
        version="v4",
        data={"sections": {"ledger": {"brokerage": imported["brokerage"]["you"]}}},
        local=SimpleNamespace(ledger=local),
    )
    assert _settle(result, ready, snap) is None
    assert snap.household_value("ltcg_ytd") == 777.0


def test_a_legacy_current_year_import_still_rederives() -> None:
    imported = _ledger(you={"NEW": _rec("C2026001", ltcg=2_000.0, end="2026-06-30")})
    snap = YTDSnapshot(tax_year=2026)
    snap.set_household("ltcg_ytd", 777.0)
    result = SimpleNamespace(ytd=None, ledger=imported)
    ready = SimpleNamespace(
        version="v4",
        data={"sections": {"ledger": {"brokerage": imported["brokerage"]["you"]}}},
        local=SimpleNamespace(ledger=_ledger()),
    )
    _settle(result, ready, snap)
    assert snap.household_value("ltcg_ytd") == 2_000.0


def test_a_prior_year_flag_bundle_leaves_a_corrected_snapshot_untouched(monkeypatch) -> None:
    from engine.ubs_activity_store import save_ubs_orders
    from tests.test_ubs_exercise_hold_cap import BARGAIN, FEES, _order
    from tests.test_ubs_exercise_hold_cap import _record as _ubs_record

    monkeypatch.setattr(data_bridge_mod, "operator_slot", lambda: "you")
    save_ubs_orders([_order()])
    ubs = _ubs_record("ubs", BARGAIN - FEES)
    old = _rec("P2025001", ltcg=5_000.0, end="2025-12-31")
    local = {"koinly": {}, "brokerage": {"you": {"U1": ubs, "OLD": old}}}
    imported = {"koinly": {}, "brokerage": {"you": {"U1": ubs, "OLD": {**old, "ignored": True}}}}
    snap = YTDSnapshot(tax_year=2026, snapshot_date="2026-12-01")
    snap.set_household("stcg_ytd", -FEES)  # already corrected
    result = SimpleNamespace(ytd=snap, ledger=imported)
    ready = SimpleNamespace(version="v5", bundle=None, local=SimpleNamespace(ledger=local))
    mock_st = MagicMock()
    mock_st.session_state = {}
    with (
        patch.object(data_bridge_mod, "st", mock_st),
        patch.object(data_bridge_mod, "save_ytd_snapshot") as saved,
    ):
        notes = data_bridge_mod._settle_ytd(result, ready)  # type: ignore[arg-type]
    assert notes is None
    saved.assert_not_called()
    assert snap.household_value("stcg_ytd") == -FEES
    assert snap.snapshot_date == "2026-12-01"


def test_an_undated_ubs_loss_still_lowers_the_cap() -> None:
    good = {**_ubs_record("ubs", BARGAIN), "account_number": "U1"}
    bad = {**_ubs_record("ubs", -30_000.0, period_end="not-a-date"), "account_number": "U9"}
    missing = {**_ubs_record("ubs", -1.0), "account_number": "U8", "statement_period_end": None}
    for loss in (bad, missing):
        ledger = {"koinly": {}, "brokerage": {"you": {"U1": good, "U9": loss}}}
        totals = derive_brokerage_totals(ledger, tax_year=2026)
        corrected, _ = correct_ubs_option_basis(
            totals, ledger, [_order()], tax_year=2026, owner="you"
        )
        cut = totals["stcg_ytd"] - corrected["stcg_ytd"]
        assert cut <= max(0.0, BARGAIN + loss["stcg_net_ytd"]) + FEES + 1e-6
