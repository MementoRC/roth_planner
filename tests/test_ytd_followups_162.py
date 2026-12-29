"""Issue #162 follow-ups to the per-person YTD work. Synthetic figures only."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock, patch

from engine.bridge_bundle import build_bundle_v5, mirror_bundle, parse_v5
from engine.bridge_import import LocalState, apply_import, plan_import
from engine.pdf_ledger import (
    derive_brokerage_totals,
    derive_koinly_interest,
    derive_koinly_totals,
    latest_brokerage_period_end,
    latest_koinly_capture,
    off_year_contributions,
)
from engine.portfolio_sync.shapes import PortfolioSnapshot
from engine.portfolio_sync.ytd import apply_brokerage_totals, ytd_from_dict
from models.ytd_income import YTDSnapshot, manual_key
from views.ytd_drafts import DRAFT_KEY, household_entry_warnings, put_draft
from views.ytd_income._partials import _manual_entry as entry_mod

NOW = "2026-12-28T10:00:00"


def _koinly_slot(stcg: float, ltcg: float = 0.0, captured_at: str = "2026-12-01") -> dict:
    return {
        "tax_year": 2026,
        "stcg": stcg,
        "ltcg": ltcg,
        "income": 0.0,
        "interest": 0.0,
        "captured_at": captured_at,
        "source": "koinly-pdf",
        "parser_version": "1",
        "provenance": {"pages": 3},
        "owner_key": None,
    }


def _brokerage_rec(taxable_dividends: float) -> dict:
    return {
        "broker": "schwab",
        "account_number": "12345678",
        "statement_period_end": "2026-06-30",
        "dividends_taxable_ytd": taxable_dividends,
    }


# --- 1. qualified dividends saved after a statement ---------------------------


def _statement_snapshot(taxable: float) -> YTDSnapshot:
    ytd = YTDSnapshot(tax_year=2026).attribute_unowned("you")
    apply_brokerage_totals(
        ytd,
        {
            "interest_ytd": 0.0,
            "tax_exempt_interest_ytd": 0.0,
            "ordinary_dividends_ytd": taxable,
            "stcg_ytd": 0.0,
            "ltcg_ytd": 0.0,
        },
    )
    return ytd


def test_saving_qualified_dividends_after_a_statement_does_not_double_count() -> None:
    ledger = {"koinly": {}, "brokerage": {"you": {"a": _brokerage_rec(1_000.0)}}}
    ytd = _statement_snapshot(1_000.0)
    assert ytd.ordinary_dividends_ytd == 1_000.0
    mock_st = MagicMock()
    mock_st.session_state = {
        "ytd_snapshot": ytd,
        DRAFT_KEY: put_draft(None, "you.qualified_dividends_ytd", 400.0, ytd),
    }
    with (
        patch.object(entry_mod, "st", mock_st),
        patch.object(entry_mod, "load_ledger", return_value=ledger),
    ):
        entry_mod._save("you", "you")
    saved = mock_st.session_state["ytd_snapshot"]
    assert saved.qualified_dividends_ytd == 400.0
    # The statement's 1000 taxable dividends = 400 qualified + 600 ordinary.
    assert saved.ordinary_dividends_ytd == 600.0
    assert saved.dividends_ytd == 1_000.0


# --- 2. identical Koinly report under both owners after a spouse import --------


def _spouse_planner_bundle(slot: dict) -> dict:
    """The spouse's own planner ("Me" = you slot) exporting her Koinly report."""
    return build_bundle_v5(
        setup_scalars={"your_age": 55},
        snapshot=None,
        ledger={"koinly": {"you": {"2026": slot}}, "brokerage": {}},
        ytd=None,
        grants=None,
        exporter="you",
        slot_captured_at=None,
        now=NOW,
    )


def _import_ledger(bundle: dict, local_ledger: dict):
    local = LocalState(
        persisted_scalars={"filing_status": "MFJ"},
        snapshot=PortfolioSnapshot(),
        ledger=local_ledger,
    )
    parsed = parse_v5(mirror_bundle(json.loads(json.dumps(bundle))))
    plan = plan_import(parsed, local, operator="you")
    return apply_import(parsed, plan, local, selected=frozenset({"spouse"}), operator="you")


def test_identical_koinly_report_after_spouse_import_counts_once_with_a_warning() -> None:
    mine = _koinly_slot(500.0)
    result = _import_ledger(
        _spouse_planner_bundle(_koinly_slot(500.0, captured_at="2026-12-20")),
        {"koinly": {"you": {"2026": mine}}, "brokerage": {}},
    )
    assert derive_koinly_totals(result.ledger, tax_year=2026)["stcg"] == 500.0
    assert "you" in result.ledger["koinly"]  # stays with the owner it already had
    assert "spouse" not in result.ledger["koinly"]
    assert any("duplicate" in n.lower() and "koinly" in n.lower() for n in result.notices)


def test_different_koinly_reports_under_two_owners_both_count() -> None:
    result = _import_ledger(
        _spouse_planner_bundle(_koinly_slot(300.0)),
        {"koinly": {"you": {"2026": _koinly_slot(500.0)}}, "brokerage": {}},
    )
    assert derive_koinly_totals(result.ledger, tax_year=2026)["stcg"] == 800.0
    assert not any("duplicate" in n.lower() for n in result.notices)


# --- 3. malformed household bucket --------------------------------------------


def test_present_but_malformed_household_bucket_counts_as_empty_not_legacy() -> None:
    data: dict[str, Any] = {
        "interest_ytd": 100.0,  # the already-aggregated total
        "by_owner": {"you": {"interest_ytd": 30.0}},
        "household_bucket": "oops",
    }
    ytd = ytd_from_dict(data)
    assert ytd.household_value("interest_ytd") == 0.0
    assert ytd.interest_ytd == 30.0


def test_absent_household_bucket_still_takes_the_legacy_path() -> None:
    ytd = ytd_from_dict({"interest_ytd": 100.0, "by_owner": {"you": {"wages_ytd": 5.0}}})
    assert ytd.household_value("interest_ytd") == 100.0
    assert ytd.interest_ytd == 100.0


# --- 4. totals helpers skip non-object shapes -----------------------------------


def test_totals_helpers_skip_non_object_sections_and_owner_maps() -> None:
    for bad in (
        {"koinly": [], "brokerage": "x"},
        {"koinly": {"you": 7}, "brokerage": {"you": [1]}},
        {"koinly": None, "brokerage": None},
    ):
        assert derive_koinly_totals(bad, 2026) == {"stcg": 0.0, "ltcg": 0.0, "income": 0.0}  # type: ignore[arg-type]
        assert derive_koinly_interest(bad, 2026) == 0.0  # type: ignore[arg-type]
        assert latest_koinly_capture(bad, 2026) is None  # type: ignore[arg-type]
        assert latest_brokerage_period_end(bad, 2026) is None  # type: ignore[arg-type]
        assert derive_brokerage_totals(bad, 2026)["interest_ytd"] == 0.0  # type: ignore[arg-type]
        assert off_year_contributions(bad, 2026) == []  # type: ignore[arg-type]


# --- 5. stale manual mark ----------------------------------------------------------


def test_stale_household_mark_replaced_by_a_statement_gives_no_warning() -> None:
    ytd = YTDSnapshot(tax_year=2026).attribute_unowned("you")
    ytd = ytd.with_manual_values(
        owner="you", owned={}, household={"interest_ytd": 100.0}, as_of="2026-03-01"
    )
    ytd.set_household("interest_ytd", 700.0)  # a later statement replaced the amount
    assert manual_key("interest_ytd") in ytd.manual_marks
    saved = ytd.with_manual_values(
        owner="you", owned={"interest_ytd": 50.0}, household={}, as_of="2026-06-01"
    )
    drafts = {"you.interest_ytd": {"value": 50.0, "base": 0.0}}
    assert household_entry_warnings(saved, drafts) == []


def test_live_household_mark_still_warns() -> None:
    ytd = YTDSnapshot(tax_year=2026).attribute_unowned("you")
    ytd = ytd.with_manual_values(
        owner="you", owned={}, household={"interest_ytd": 100.0}, as_of="2026-03-01"
    )
    saved = ytd.with_manual_values(
        owner="you", owned={"interest_ytd": 50.0}, household={}, as_of="2026-06-01"
    )
    drafts = {"you.interest_ytd": {"value": 50.0, "base": 0.0}}
    assert len(household_entry_warnings(saved, drafts)) == 1
