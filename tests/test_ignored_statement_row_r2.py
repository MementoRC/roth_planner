"""Codex r2 on PR #166: ignored rows travel in exports (format 7). Synthetic figures only."""

from __future__ import annotations

import pytest
from streamlit.testing.v1 import AppTest

import engine.bridge_bundle as bridge_bundle_mod
from engine.bridge_bundle import UnsupportedBundleVersionError, classify_bundle, parse_v5
from engine.ledger_ignore import keep_local_ignores
from engine.pdf_ledger import (
    derive_brokerage_totals,
    is_ignored,
    save_ledger,
    write_brokerage_contribution,
)
from engine.portfolio_sync.ytd import load_ytd_snapshot, save_ytd_snapshot
from engine.ubs_exercise_ytd import correct_ubs_option_basis
from models.ytd_income import YTDSnapshot
from tests.test_bridge_mirror_import import _import, _importer_local
from tests.test_ignored_statement_row import _bundle, _ledger, _rec, _record
from tests.test_ubs_exercise_hold_cap import BARGAIN, FEES, _order
from tests.test_ubs_exercise_hold_cap import _record as _ubs_record


def _restore(ledger: dict):
    """Export *ledger* as the owner's backup and restore it into a fresh planner."""
    _, result = _import(_bundle(ledger), _importer_local(), flip=False, selected=("you",))
    return result.ledger


class TestFormatVersion:
    def test_a_bundle_with_an_ignored_row_is_format_7(self) -> None:
        bundle = _bundle(_ledger(you={"k": _rec(ltcg=1.0, ignored=True)}))
        assert bundle["format_version"] == 7
        assert parse_v5(bundle).records.ledger["brokerage"]["you"]["k"]["ignored"] is True

    def test_an_ignored_koinly_report_also_makes_format_7(self) -> None:
        koinly = {"you": {"2026": {"tax_year": 2026, "stcg": 1.0, "ignored": True}}}
        assert _bundle({"koinly": koinly, "brokerage": {}})["format_version"] == 7

    def test_a_bundle_without_ignored_rows_stays_format_6(self) -> None:
        assert _bundle(_ledger(you={"k": _rec(ltcg=1.0)}))["format_version"] == 6
        assert _bundle({})["format_version"] == 6

    def test_a_pre_feature_reader_refuses_format_7(self, monkeypatch) -> None:
        # The reader before this feature: slot envelopes 5 and 6, newest 6.
        monkeypatch.setattr(bridge_bundle_mod, "_SLOT_ENVELOPE_VERSIONS", frozenset({5, 6}))
        monkeypatch.setattr(bridge_bundle_mod, "_NEWEST_VERSION", 6)
        bundle = _bundle(_ledger(you={"k": _rec(ltcg=1.0, ignored=True)}))
        with pytest.raises(UnsupportedBundleVersionError, match="newer version of the app"):
            classify_bundle(bundle)


class TestRestore:
    def test_restore_then_rescan_keeps_the_row_ignored(self) -> None:
        ledger = _ledger(you={"A1000001": _rec(ltcg=10_000.0, ignored=True, ignored_note="n")})
        restored = _restore(ledger)
        assert restored["brokerage"]["you"]["A1000001"]["ignored_note"] == "n"
        rescanned = write_brokerage_contribution(restored, "you", _record(ltcg=10_000.0))
        assert is_ignored(rescanned["brokerage"]["you"]["A1000001"])
        assert derive_brokerage_totals(rescanned, tax_year=2026)["ltcg_ytd"] == 0.0

    def test_an_ignored_ubs_statement_stays_out_of_the_correction_after_a_restore(self) -> None:
        active = {"U2": {**_ubs_record("ubs", 25_000.0), "account_number": "U2"}}
        ignored = {"U1": {**_ubs_record("ubs", BARGAIN - FEES), "ignored": True}}
        restored = _restore({"koinly": {}, "brokerage": {"you": {**ignored, **active}}})
        assert is_ignored(restored["brokerage"]["you"]["U1"])

        def _correct(ledger: dict) -> dict:
            totals = derive_brokerage_totals(ledger, tax_year=2026)
            return correct_ubs_option_basis(totals, ledger, [_order()], tax_year=2026, owner="you")[
                0
            ]

        # Exactly as if the ignored statement had never been imported.
        assert _correct(restored) == _correct({"koinly": {}, "brokerage": {"you": active}})


def test_the_household_merge_applies_the_senders_ignore() -> None:
    local = _importer_local()
    local.ledger = _ledger(household={"H": _rec("H5000005", ltcg=4_000.0)})
    bundle = _bundle(
        _ledger(
            you={"k": _rec(ltcg=1.0)},
            household={"other-key": _rec("H5000005", ltcg=4_000.0, ignored=True)},
        )
    )
    _, result = _import(bundle, local, flip=True)
    (rec,) = result.ledger["brokerage"]["household"].values()
    assert is_ignored(rec)
    assert derive_brokerage_totals(result.ledger, tax_year=2026)["ltcg_ytd"] == 1.0


def test_an_older_koinly_row_without_interest_keeps_its_local_ignore() -> None:
    old = {
        "tax_year": 2026,
        "stcg": 1.0,
        "ltcg": 2.0,
        "income": 3.0,
        "provenance": {"income_by_category": {"Lending interest": 0.5}},
        "ignored": True,
    }
    newer = {k: v for k, v in old.items() if k != "ignored"} | {"interest": 0.5}
    out = keep_local_ignores({"koinly": {"2026": old}}, {"koinly": {"2026": newer}})
    assert is_ignored(out["koinly"]["2026"])
    different = newer | {"interest": 0.7}
    out = keep_local_ignores({"koinly": {"2026": old}}, {"koinly": {"2026": different}})
    assert not is_ignored(out["koinly"]["2026"])


def _render_ignore_list() -> None:
    from engine.pdf_ledger import load_ledger
    from views.ytd_income._partials._statement_ignore import render_statement_ignore_list

    render_statement_ignore_list(load_ledger())


def test_a_toggle_with_the_snapshot_only_on_disk_updates_the_saved_totals() -> None:
    save_ledger(_ledger(you={"B2000002": _rec("B2000002", ltcg=10_000.0)}))
    saved = YTDSnapshot(tax_year=2026)
    saved.set_household("ltcg_ytd", 10_000.0)
    save_ytd_snapshot(saved)
    at = AppTest.from_function(_render_ignore_list, default_timeout=30)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    at.toggle(key="stmt_ignore_brokerage_you_B2000002").set_value(True).run()
    assert not at.exception, [e.value for e in at.exception]
    snap = load_ytd_snapshot()
    assert snap is not None
    assert snap.household_value("ltcg_ytd") == 0.0
