"""Ignore one imported statement row so no total counts it (design "C"). Synthetic figures only."""

from __future__ import annotations

import copy
from datetime import date

import pytest
from streamlit.testing.v1 import AppTest

from engine.bridge_bundle import build_bundle_v5, mirror_bundle
from engine.brokerage_statement_pdf import BrokerageStatementRecord
from engine.koinly_report_pdf import KoinlyReport
from engine.ledger_ignore import active_duplicate, keep_local_ignores, ledger_rows, set_ignored
from engine.ledger_overlap import possible_double_counts
from engine.pdf_ledger import (
    IGNORE_CLEARED_NOTICE,
    active_records,
    derive_brokerage_totals,
    derive_koinly_interest,
    derive_koinly_totals,
    drop_duplicate_koinly,
    ignore_cleared,
    is_ignored,
    koinly_ignore_cleared,
    load_ledger,
    rederive_ordinary_dividends,
    save_ledger,
    statement_amounts_by_owner,
    statement_is_ignored,
    write_brokerage_contribution,
    write_koinly_contribution,
)
from engine.portfolio_sync.shapes import AccountSummary, PortfolioSnapshot
from engine.portfolio_sync.ytd import apply_brokerage_totals
from engine.ubs_exercise_ytd import correct_ubs_option_basis
from models.ytd_income import YTDSnapshot
from tests.test_bridge_mirror_import import OWNER_ID, _import, _importer_local
from tests.test_ubs_exercise_ytd import _ledger_with_ubs_record, _make_order

NOW = "2026-12-01T10:00:00"


def _rec(
    number: str = "A1000001",
    *,
    ltcg: float = 0.0,
    dividends: float = 0.0,
    end: str = "2026-06-30",
    broker: str = "schwab",
    **extra: object,
) -> dict:
    return {
        "account_number": number,
        "broker": broker,
        "account_type": "taxable",
        "statement_period_end": end,
        "interest_taxable_ytd": 0.0,
        "interest_tax_exempt_ytd": 0.0,
        "dividends_taxable_ytd": dividends,
        "dividends_tax_exempt_ytd": 0.0,
        "stcg_net_ytd": 0.0,
        "ltcg_net_ytd": ltcg,
        "captured_at": "2026-07-01T00:00:00",
        "source": "pdf",
        "parser_version": "1.0.0",
        "provenance": {},
        "owner_key": None,
        "missing_fields": [],
        **extra,
    }


def _record(number: str = "A1000001", *, ltcg: float = 0.0, end: str = "2026-06-30"):
    return BrokerageStatementRecord.from_dict(_rec(number, ltcg=ltcg, end=end))


def _ledger(**by_owner: dict) -> dict:
    return {"koinly": {}, "brokerage": by_owner}


def _with_stray_ltcg() -> dict:
    """One real row (1,000 LTCG) and one stray row (10,000 LTCG) that is ignored."""
    return _ledger(
        you={
            "A1000001": _rec("A1000001", ltcg=1_000.0),
            "B2000002": _rec("B2000002", ltcg=10_000.0, ignored=True),
        }
    )


def _landed(ledger: dict) -> YTDSnapshot:
    snap = YTDSnapshot(tax_year=2026)
    apply_brokerage_totals(snap, derive_brokerage_totals(ledger, tax_year=2026))
    return snap


# --- totals, MAGI, the "From statements" line ---------------------------------


class TestIgnoredBrokerageRow:
    def test_ignored_ltcg_row_drops_out_of_totals_magi_and_from_statements(self) -> None:
        ledger = _with_stray_ltcg()
        assert derive_brokerage_totals(ledger, tax_year=2026)["ltcg_ytd"] == 1_000.0
        snap = _landed(ledger)
        assert snap.ltcg_ytd == 1_000.0
        unignored = set_ignored(ledger, "brokerage", "you", "B2000002", ignored=False)
        assert _landed(unignored).magi_ytd - snap.magi_ytd == pytest.approx(10_000.0)
        assert statement_amounts_by_owner(ledger, snap)["ltcg_ytd"] == {"you": 1_000.0}

    def test_unignore_restores_the_row(self) -> None:
        ledger = set_ignored(_with_stray_ltcg(), "brokerage", "you", "B2000002", ignored=False)
        assert derive_brokerage_totals(ledger, tax_year=2026)["ltcg_ytd"] == 11_000.0
        rec = ledger["brokerage"]["you"]["B2000002"]
        assert not is_ignored(rec)
        assert "ignored_note" not in rec
        assert "ignored_at" not in rec

    def test_ignore_records_the_note_and_date_and_is_pure(self) -> None:
        ledger = _ledger(you={"A1000001": _rec(ltcg=500.0)})
        before = copy.deepcopy(ledger)
        out = set_ignored(
            ledger, "brokerage", "you", "A1000001", ignored=True, note="stray", today="2026-12-01"
        )
        assert ledger == before
        rec = out["brokerage"]["you"]["A1000001"]
        assert (rec["ignored"], rec["ignored_note"], rec["ignored_at"]) == (
            True,
            "stray",
            "2026-12-01",
        )
        assert derive_brokerage_totals(out, tax_year=2026)["ltcg_ytd"] == 0.0

    def test_unknown_row_raises(self) -> None:
        with pytest.raises(KeyError):
            set_ignored(_ledger(), "brokerage", "you", "nope", ignored=True)

    def test_a_missing_or_non_true_flag_is_active(self) -> None:
        assert not is_ignored(_rec())
        assert not is_ignored(_rec(ignored="yes"))
        assert not is_ignored(None)
        assert is_ignored(_rec(ignored=True))

    def test_active_records_keeps_the_rest(self) -> None:
        active = active_records(_with_stray_ltcg())
        assert list(active["brokerage"]["you"]) == ["A1000001"]

    def test_an_ignored_row_is_not_a_possible_double_count(self) -> None:
        same = _rec("Z12345678", broker="Fidelity")
        ledger = _ledger(you={"k": same}, spouse={"k": {**same, "ignored": True}})
        assert possible_double_counts(ledger) == ()
        assert len(possible_double_counts(_ledger(you={"k": same}, spouse={"k": same}))) == 1

    def test_the_dividend_resplit_excludes_ignored_rows(self) -> None:
        ledger = _ledger(
            you={
                "A1000001": _rec("A1000001", dividends=300.0),
                "B2000002": _rec("B2000002", dividends=5_000.0, ignored=True),
            }
        )
        snap = YTDSnapshot(tax_year=2026, by_owner={"you": {"qualified_dividends_ytd": 100.0}})
        rederive_ordinary_dividends(snap, ledger)
        assert snap.household_value("ordinary_dividends_ytd") == 200.0

    def test_the_counted_list_knows_an_ignored_statement(self) -> None:
        ledger = _with_stray_ltcg()
        assert statement_is_ignored(ledger, _record("B2000002", ltcg=10_000.0))
        assert not statement_is_ignored(ledger, _record("A1000001"))
        # A newer statement for the ignored account is a new row: not ignored.
        assert not statement_is_ignored(ledger, _record("B2000002", end="2026-09-30"))


# --- re-import ------------------------------------------------------------------


class TestReimport:
    def _ignored(self) -> dict:
        return set_ignored(
            write_brokerage_contribution({}, "you", _record(ltcg=10_000.0)),
            "brokerage",
            "you",
            "A1000001",
            ignored=True,
            note="stray",
            today="2026-12-01",
        )

    def test_reimporting_the_same_statement_keeps_the_flag(self) -> None:
        out = write_brokerage_contribution(self._ignored(), "you", _record(ltcg=10_000.0))
        rec = out["brokerage"]["you"]["A1000001"]
        assert rec["ignored"] is True
        assert rec["ignored_note"] == "stray"

    def test_the_same_statement_under_another_owner_keeps_the_flag(self) -> None:
        out = write_brokerage_contribution(self._ignored(), "spouse", _record(ltcg=10_000.0))
        assert not out["brokerage"]["you"]
        assert is_ignored(next(iter(out["brokerage"]["spouse"].values())))

    def _mixed(self) -> dict:
        """The same statement held twice: ignored under "you", ACTIVE under "spouse"."""
        ledger = self._ignored()
        ledger["brokerage"]["spouse"] = {"S": _rec(ltcg=10_000.0)}
        return ledger

    @pytest.mark.parametrize("owner", ["you", "spouse"])
    def test_an_active_copy_wins_over_an_ignored_one(self, owner) -> None:
        ledger = self._mixed()
        assert ignore_cleared(ledger, _record(ltcg=10_000.0))
        out = write_brokerage_contribution(ledger, owner, _record(ltcg=10_000.0))
        (rec,) = (r for accounts in out["brokerage"].values() for r in accounts.values())
        assert not is_ignored(rec)
        assert rec["ignored_note"] == "stray"  # kept, so the decision is recoverable
        assert derive_brokerage_totals(out, tax_year=2026)["ltcg_ytd"] == 10_000.0
        assert not statement_is_ignored(ledger, _record(ltcg=10_000.0))

    def test_no_clear_notice_when_every_copy_is_ignored(self) -> None:
        assert not ignore_cleared(self._ignored(), _record(ltcg=10_000.0))
        assert IGNORE_CLEARED_NOTICE.startswith("Ignore flag cleared")

    def test_unignoring_beside_an_active_copy_counts_it_once(self) -> None:
        ledger = self._mixed()
        assert active_duplicate(ledger, "brokerage", "you", "A1000001") == ("spouse", "S")
        out = set_ignored(ledger, "brokerage", "you", "A1000001", ignored=False)
        assert derive_brokerage_totals(out, tax_year=2026)["ltcg_ytd"] == 10_000.0
        assert not out["brokerage"]["you"]

    def test_a_newer_statement_replacing_an_ignored_one_is_active(self) -> None:
        newer = _record(ltcg=12_000.0, end="2026-09-30")
        out = write_brokerage_contribution(self._ignored(), "you", newer)
        rec = out["brokerage"]["you"]["A1000001"]
        assert not is_ignored(rec)
        assert "ignored_note" not in rec
        assert derive_brokerage_totals(out, tax_year=2026)["ltcg_ytd"] == 12_000.0


# --- export / import / mirror -----------------------------------------------------


def _bundle(ledger: dict) -> dict:
    return build_bundle_v5(
        setup_scalars={"your_age": 61},
        snapshot=PortfolioSnapshot(accounts=[AccountSummary("brokerage", "you", "Joint X")]),
        ledger=ledger,
        ytd=None,
        grants=None,
        exporter="you",
        slot_captured_at=None,
        now=NOW,
        instance_id=OWNER_ID,
    )


def _flagged_file(rec: dict) -> dict:
    """An older file that carried an ignored row (exports no longer do)."""
    bundle = _bundle(_ledger(you={"other": _rec("C3000003", ltcg=1.0)}))
    bundle["records"]["ledger"]["brokerage"]["you"]["k"] = rec
    return bundle


class TestBundle:
    def test_an_export_carries_ignored_rows_with_their_flag(self) -> None:
        ledger = _ledger(you={"k": _rec(ltcg=10_000.0, ignored=True), "a": _rec("A2", ltcg=5.0)})
        koinly = {"you": {"2026": {"tax_year": 2026, "stcg": 9.0, "ignored": True}}}
        bundle = _bundle({**ledger, "koinly": koinly})
        assert sorted(bundle["records"]["ledger"]["brokerage"]["you"]) == ["a", "k"]
        assert is_ignored(bundle["records"]["ledger"]["brokerage"]["you"]["k"])
        assert is_ignored(bundle["records"]["ledger"]["koinly"]["you"]["2026"])

    def test_importing_an_export_applies_the_senders_ignore(self) -> None:
        local = _importer_local()
        local.ledger = _ledger(spouse={"k": _rec(ltcg=10_000.0)})
        _, result = _import(
            _bundle(_ledger(you={"k": _rec(ltcg=10_000.0, ignored=True)})), local, flip=True
        )
        assert is_ignored(result.ledger["brokerage"]["spouse"]["k"])
        assert derive_brokerage_totals(result.ledger, tax_year=2026)["ltcg_ytd"] == 0.0

    def test_an_older_files_flag_survives_mirror_and_import(self) -> None:
        bundle = _flagged_file(_rec(ltcg=10_000.0, ignored=True, ignored_note="n"))
        mirrored = mirror_bundle(bundle)
        assert is_ignored(mirrored["records"]["ledger"]["brokerage"]["spouse"]["k"])
        _, result = _import(bundle, _importer_local(), flip=True)
        rec = result.ledger["brokerage"]["spouse"]["k"]
        assert rec["ignored"] is True
        assert rec["ignored_note"] == "n"
        assert derive_brokerage_totals(result.ledger, tax_year=2026)["ltcg_ytd"] == 1.0

    def test_an_older_files_flag_survives_an_own_restore(self) -> None:
        bundle = _flagged_file(_rec(ltcg=10_000.0, ignored=True))
        _, result = _import(bundle, _importer_local(), flip=False, selected=("you",))
        assert is_ignored(result.ledger["brokerage"]["you"]["k"])

    def test_a_separate_scan_of_the_same_pdf_stays_ignored(self) -> None:
        local = _importer_local()
        local.ledger = _ledger(
            spouse={"mine": _rec(ltcg=10_000.0, ignored=True, captured_at="2026-08-01T09:00:00")}
        )
        rescanned = _rec(ltcg=10_000.0, captured_at="2026-11-30T18:00:00", parser_version="9.9")
        _, result = _import(_bundle(_ledger(you={"k": rescanned})), local, flip=True)
        (rec,) = result.ledger["brokerage"]["spouse"].values()
        assert is_ignored(rec)

    def test_an_old_bundle_without_the_flag_imports_active(self) -> None:
        _, result = _import(
            _bundle(_ledger(you={"k": _rec(ltcg=700.0)})), _importer_local(), flip=True
        )
        assert not is_ignored(result.ledger["brokerage"]["spouse"]["k"])
        assert derive_brokerage_totals(result.ledger, tax_year=2026)["ltcg_ytd"] == 700.0

    def test_a_locally_ignored_identical_row_stays_ignored(self) -> None:
        local = _importer_local()
        local.ledger = _ledger(spouse={"mine": _rec(ltcg=10_000.0, ignored=True)})
        _, result = _import(_bundle(_ledger(you={"k": _rec(ltcg=10_000.0)})), local, flip=True)
        (rec,) = result.ledger["brokerage"]["spouse"].values()
        assert is_ignored(rec)

    def test_a_changed_incoming_row_wins_over_a_local_ignore(self) -> None:
        local = _importer_local()
        local.ledger = _ledger(spouse={"mine": _rec(ltcg=10_000.0, ignored=True)})
        _, result = _import(_bundle(_ledger(you={"k": _rec(ltcg=2_000.0)})), local, flip=True)
        (rec,) = result.ledger["brokerage"]["spouse"].values()
        assert not is_ignored(rec)

    def test_keep_local_ignores_for_koinly_and_household_merge(self) -> None:
        slot = {"tax_year": 2026, "stcg": 1.0, "ltcg": 2.0, "income": 0.0}
        local = {"koinly": {"2026": {**slot, "ignored": True}}, "brokerage": {}}
        out = keep_local_ignores(local, {"koinly": {"2026": dict(slot)}, "brokerage": {}})
        assert is_ignored(out["koinly"]["2026"])
        changed = keep_local_ignores(local, {"koinly": {"2026": {**slot, "ltcg": 3.0}}})
        assert not is_ignored(changed["koinly"]["2026"])


# --- UBS correction -----------------------------------------------------------------


def test_an_ignored_ubs_record_neither_funds_nor_covers() -> None:
    ledger = _ledger_with_ubs_record("2026-09-30", 20_000.0)
    order = _make_order("FA1", date(2026, 3, 15), bargain_element=5_000.0, fees=0.0)
    totals = {"stcg_ytd": 20_000.0}
    active, _ = correct_ubs_option_basis(totals, ledger, [order], tax_year=2026)
    assert active["stcg_ytd"] == 15_000.0
    ignored = set_ignored(ledger, "brokerage", "you", "ACCT123", ignored=True)
    corrected, warnings = correct_ubs_option_basis(totals, ignored, [order], tax_year=2026)
    assert corrected["stcg_ytd"] == 20_000.0
    assert any("no applied UBS taxable statement" in w for w in warnings)


# --- Koinly ---------------------------------------------------------------------------


def _report(stcg: float = 100.0, ltcg: float = 200.0) -> KoinlyReport:
    return KoinlyReport(
        tax_year=2026,
        crypto_stcg=stcg,
        crypto_ltcg=ltcg,
        crypto_income=50.0,
        captured_at="2026-07-13T00:00:00+00:00",
        provenance={"income_by_category": {"Lending interest": 20.0}},
    )


class TestKoinly:
    def _ignored(self) -> dict:
        ledger = write_koinly_contribution({}, "you", _report())
        return set_ignored(ledger, "koinly", "you", "2026", ignored=True)

    def test_an_ignored_report_is_excluded(self) -> None:
        ledger = self._ignored()
        assert derive_koinly_totals(ledger, tax_year=2026) == {
            "stcg": 0.0,
            "ltcg": 0.0,
            "income": 0.0,
        }
        assert derive_koinly_interest(ledger, tax_year=2026) == 0.0

    def test_a_flat_legacy_slot_can_be_ignored(self) -> None:
        flat = {"koinly": {"you": {"tax_year": 2026, "stcg": 5.0, "ltcg": 0.0, "income": 0.0}}}
        out = set_ignored(flat, "koinly", "you", "2026", ignored=True)
        assert derive_koinly_totals(out)["stcg"] == 0.0

    def test_rescanning_the_same_report_keeps_the_flag(self) -> None:
        out = write_koinly_contribution(self._ignored(), "you", _report())
        assert is_ignored(out["koinly"]["you"]["2026"])
        moved = write_koinly_contribution(self._ignored(), "spouse", _report())
        assert is_ignored(moved["koinly"]["spouse"]["2026"])

    def _mixed(self) -> dict:
        ledger = self._ignored()
        ledger["koinly"]["spouse"] = copy.deepcopy(ledger["koinly"]["you"])
        del ledger["koinly"]["spouse"]["2026"]["ignored"]
        return ledger

    @pytest.mark.parametrize("owner", ["you", "spouse"])
    def test_a_rescan_beside_an_active_copy_is_active(self, owner) -> None:
        ledger = self._mixed()
        assert koinly_ignore_cleared(ledger, _report())
        out = write_koinly_contribution(ledger, owner, _report())
        assert not is_ignored(out["koinly"][owner]["2026"])
        assert derive_koinly_totals(out, tax_year=2026)["stcg"] == 100.0

    def test_unignoring_beside_an_active_copy_counts_it_once(self) -> None:
        ledger = self._mixed()
        assert active_duplicate(ledger, "koinly", "you", "2026") == ("spouse", "2026")
        out = set_ignored(ledger, "koinly", "you", "2026", ignored=False)
        assert derive_koinly_totals(out, tax_year=2026)["stcg"] == 100.0
        assert active_duplicate(self._ignored(), "koinly", "you", "2026") is None

    def test_a_different_report_for_the_year_is_active(self) -> None:
        out = write_koinly_contribution(self._ignored(), "you", _report(stcg=300.0))
        assert not is_ignored(out["koinly"]["you"]["2026"])

    def test_duplicate_drop_considers_only_active_reports(self) -> None:
        slot = write_koinly_contribution({}, "you", _report())["koinly"]["you"]["2026"]
        # The original is ignored: the imported copy is the only counted one, so it stays.
        ledger = {"koinly": {"you": {"2026": {**slot, "ignored": True}}, "spouse": {"2026": slot}}}
        out, notes = drop_duplicate_koinly(ledger, frozenset({"spouse"}), frozenset({"you"}))
        assert "spouse" in out["koinly"]
        assert not notes
        assert derive_koinly_totals(out)["stcg"] == 100.0
        # An active original still drops an identical active import.
        plain = {"koinly": {"you": {"2026": slot}, "spouse": {"2026": dict(slot)}}}
        out, notes = drop_duplicate_koinly(plain, frozenset({"spouse"}), frozenset({"you"}))
        assert "spouse" not in out["koinly"]
        assert notes


# --- listing --------------------------------------------------------------------------


def test_ledger_rows_list_every_row_with_its_flag() -> None:
    ledger = write_koinly_contribution(_with_stray_ltcg(), "spouse", _report())
    rows = ledger_rows(ledger)
    assert [(r.section, r.owner, r.key, r.ignored) for r in rows] == [
        ("brokerage", "you", "A1000001", False),
        ("brokerage", "you", "B2000002", True),
        ("koinly", "spouse", "2026", False),
    ]
    assert "B2000002" in rows[1].label


# --- Import Statements toggle (AppTest) ------------------------------------------------


def _render_ignore_list() -> None:
    import streamlit as st

    from engine.pdf_ledger import load_ledger
    from views.ytd_income._partials._statement_ignore import render_statement_ignore_list

    st.session_state.setdefault("instance_owner", "you")
    render_statement_ignore_list(load_ledger())


def _render_breakdown() -> None:
    from engine.pdf_ledger import load_ledger
    from views.ytd_income._partials._sync_scan import _render_koinly_summary

    _render_koinly_summary(load_ledger())


def test_the_per_owner_breakdown_leaves_ignored_rows_out() -> None:
    save_ledger(_with_stray_ltcg())
    at = AppTest.from_function(_render_breakdown, default_timeout=30)
    at.session_state["ytd_snapshot"] = YTDSnapshot(tax_year=2026)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    (line,) = [c.value for c in at.caption if c.value.startswith("You")]
    assert "1 account(s), 1 ignored" in line
    assert "LTCG \\$1,000" in line


def test_manual_entry_says_ignored_statements_are_excluded(monkeypatch) -> None:
    import views.ytd_income as ytd_income_mod
    from tests.test_ytd_manual_whose import _render_ytd

    monkeypatch.setattr(ytd_income_mod, "save_ytd_snapshot", lambda ytd: None)
    save_ledger(_with_stray_ltcg())
    at = AppTest.from_function(_render_ytd, default_timeout=30)
    at.session_state["ytd_snapshot"] = YTDSnapshot(
        tax_year=2026, by_owner={"you": {"wages_ytd": 1_000.0}}
    )
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    captions = [c.value for c in at.caption]
    assert "Ignored statements are excluded; manage on Import Statements." in captions
    assert any("From statements" in c and "1,000" in c for c in captions)
    assert not any("From statements" in c and "11,000" in c for c in captions)


def test_the_import_statements_toggle_ignores_and_restores_a_row() -> None:
    save_ledger(_ledger(you={"B2000002": _rec("B2000002", ltcg=10_000.0)}))
    at = AppTest.from_function(_render_ignore_list, default_timeout=30)
    at.session_state["ytd_snapshot"] = YTDSnapshot(tax_year=2026)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    key = "stmt_ignore_brokerage_you_B2000002"
    assert at.toggle(key=key).value is False

    at.text_input(key="stmt_ignore_note_brokerage_you_B2000002").input("stray")
    at.toggle(key=key).set_value(True).run()
    assert not at.exception, [e.value for e in at.exception]
    rec = load_ledger()["brokerage"]["you"]["B2000002"]
    assert rec["ignored"] is True
    assert rec["ignored_note"] == "stray"
    assert at.session_state["ytd_snapshot"].ltcg_ytd == 0.0
    assert any("Ignored" in m.value for m in at.markdown)

    at.toggle(key=key).set_value(False).run()
    assert not at.exception, [e.value for e in at.exception]
    assert not is_ignored(load_ledger()["brokerage"]["you"]["B2000002"])
    assert at.session_state["ytd_snapshot"].ltcg_ytd == 10_000.0
