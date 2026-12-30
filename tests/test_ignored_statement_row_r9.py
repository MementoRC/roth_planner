"""Codex r9 on PR #166. Synthetic figures only."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import views.setup.data_bridge as data_bridge_mod
from engine.pdf_ledger import derive_brokerage_totals, needs_rederive
from engine.ubs_exercise_ytd import correct_ubs_option_basis
from models.ytd_income import YTDSnapshot
from tests.test_ignored_statement_row import _ledger, _rec
from tests.test_ubs_exercise_hold_cap import BARGAIN, _order
from tests.test_ubs_exercise_hold_cap import _record as _ubs_record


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


def _rows(*, prior_ignored: bool, current_ignored: bool = False) -> dict:
    prior = _rec("P2025001", ltcg=5_000.0, end="2025-12-31", ignored=prior_ignored)
    current = _rec("C2026001", ltcg=2_000.0, end="2026-06-30", ignored=current_ignored)
    return _ledger(you={"OLD": prior, "NEW": current})


def test_needs_rederive_only_for_the_snapshot_year() -> None:
    before = _rows(prior_ignored=False)
    assert not needs_rederive(before, _rows(prior_ignored=True), "brokerage", 2026)
    assert needs_rederive(
        before, _rows(prior_ignored=False, current_ignored=True), "brokerage", 2026
    )
    assert needs_rederive(before, _rows(prior_ignored=True), "brokerage", 2025)


def test_a_prior_year_flag_import_leaves_current_year_income_unchanged() -> None:
    local = _ledger(you={"OLD": _rec("P2025001", ltcg=5_000.0, end="2025-12-31")})
    imported = _ledger(you={"OLD": _rec("P2025001", ltcg=5_000.0, end="2025-12-31", ignored=True)})
    snap = YTDSnapshot(tax_year=2026)
    snap.set_household("ltcg_ytd", 777.0)
    _settle(local, imported, snap)
    assert snap.household_value("ltcg_ytd") == 777.0


def test_a_current_year_flag_import_still_rederives() -> None:
    snap = YTDSnapshot(tax_year=2026)
    snap.set_household("ltcg_ytd", 777.0)
    _settle(_rows(prior_ignored=False), _rows(prior_ignored=False, current_ignored=True), snap)
    assert snap.household_value("ltcg_ytd") == 0.0


def test_a_malformed_ubs_period_end_is_skipped_with_a_warning() -> None:
    good = {**_ubs_record("ubs", BARGAIN), "account_number": "U1"}
    bad = {**_ubs_record("ubs", 50_000.0, period_end="2026-13-45"), "account_number": "U9"}
    ledger = {"koinly": {}, "brokerage": {"you": {"U1": good, "U9": bad}}}
    totals = derive_brokerage_totals(ledger, tax_year=2026)
    corrected, warnings = correct_ubs_option_basis(
        totals, ledger, [_order()], tax_year=2026, owner="you"
    )
    assert totals["stcg_ytd"] - corrected["stcg_ytd"] == BARGAIN
    assert any("2026-13-45" in w for w in warnings)
