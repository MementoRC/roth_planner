"""Codex r3 on PR #166. Synthetic figures only."""

from __future__ import annotations

from datetime import date

from streamlit.testing.v1 import AppTest

from engine.pdf_ledger import derive_brokerage_totals, is_ignored, save_ledger
from engine.ubs_activity_store import save_ubs_orders
from engine.ubs_exercise_ytd import correct_ubs_option_basis
from models.ytd_income import YTDSnapshot
from tests.test_bridge_mirror_import import _import, _importer_local
from tests.test_ignored_statement_row import _bundle, _ledger, _rec
from tests.test_ubs_exercise_hold_cap import BARGAIN, FEES, _order
from tests.test_ubs_exercise_hold_cap import _record as _ubs_record
from tests.test_ubs_exercise_ytd import _make_order


def _restore_both(ledger: dict) -> dict:
    """The owner's backup (exporter "you"), restored with both people selected."""
    _, result = _import(_bundle(ledger), _importer_local(), flip=False, selected=("you", "spouse"))
    return result.ledger


class TestOtherPersonsIgnoredRows:
    def test_an_ignored_only_slot_is_exported_as_a_slot(self) -> None:
        bundle = _bundle(_ledger(spouse={"k": _rec(ltcg=10_000.0, ignored=True)}))
        assert "spouse" in bundle["slots"]

    def test_a_restore_keeps_the_other_persons_ignored_row(self) -> None:
        restored = _restore_both(_ledger(spouse={"k": _rec(ltcg=10_000.0, ignored=True)}))
        assert is_ignored(restored["brokerage"]["spouse"]["k"])
        assert derive_brokerage_totals(restored, tax_year=2026)["ltcg_ytd"] == 0.0

    def test_the_ubs_blocker_survives_the_restore(self) -> None:
        brokerage = {
            "spouse": {"U1": {**_ubs_record("ubs", BARGAIN - FEES), "ignored": True}},
            "household": {"H1": {**_ubs_record("ubs", 25_000.0), "account_number": "H1"}},
        }
        restored = _restore_both({"koinly": {}, "brokerage": brokerage})
        totals = derive_brokerage_totals(restored, tax_year=2026)
        corrected, warnings = correct_ubs_option_basis(
            totals, restored, [_order()], tax_year=2026, owner="spouse"
        )
        assert corrected["stcg_ytd"] == totals["stcg_ytd"]
        assert any("is ignored" in w for w in warnings)


def _render_ignore_list() -> None:
    from engine.pdf_ledger import load_ledger
    from views.ytd_income._partials._statement_ignore import render_statement_ignore_list

    render_statement_ignore_list(load_ledger())


def test_a_toggle_with_prior_year_orders_only_keeps_imported_ubs_withholding() -> None:
    save_ubs_orders([_make_order("OLD", date(2025, 3, 10), bargain_element=BARGAIN, fees=FEES)])
    save_ledger(_ledger(you={"B2000002": _rec("B2000002", ltcg=10_000.0)}))
    snap = YTDSnapshot(tax_year=2026, by_owner={"you": {"nqo_exercise_ytd": 3_000.0}})
    snap.set_ubs_withholding("you", 500.0)
    at = AppTest.from_function(_render_ignore_list, default_timeout=30)
    at.session_state["ytd_snapshot"] = snap
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    at.toggle(key="stmt_ignore_brokerage_you_B2000002").set_value(True).run()
    assert not at.exception, [e.value for e in at.exception]
    after = at.session_state["ytd_snapshot"]
    assert after.ubs_withholding_by_owner["you"] == 500.0
    assert after.owner_value("you", "nqo_exercise_ytd") == 3_000.0
    assert after.ltcg_ytd == 0.0
