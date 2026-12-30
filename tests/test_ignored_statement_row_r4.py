"""Codex r4 on PR #166: an ignored-only slot imports flags only. Synthetic figures only."""

from __future__ import annotations

from engine.bridge_import import LocalState
from engine.pdf_ledger import derive_brokerage_totals, is_ignored
from engine.portfolio_sync.shapes import AccountSummary, PortfolioSnapshot
from models.ytd_income import YTDSnapshot
from tests.test_bridge_mirror_import import _import
from tests.test_ignored_statement_row import _bundle, _ledger, _rec
from views.setup._partials._import_preview import slot_details_markdown


def _recipient() -> LocalState:
    return LocalState(
        scalars={"your_age": 58, "spouse_age": 50},
        persisted_scalars={"filing_status": "MFJ"},
        snapshot=PortfolioSnapshot(
            accounts=[AccountSummary("trad_ira", "spouse", "Spouse IRA", total_value=900.0)]
        ),
        ledger=_ledger(
            spouse={
                "A": _rec("A1000001", ltcg=1_000.0),
                "S": _rec("S2000002", ltcg=10_000.0),
            }
        ),
        ytd=YTDSnapshot(tax_year=2026, by_owner={"spouse": {"wages_ytd": 70_000.0}}),
    )


def _ignored_only_backup() -> dict:
    return _bundle(
        _ledger(
            spouse={
                "s": _rec("S2000002", ltcg=10_000.0, ignored=True, ignored_note="stray"),
                "n": _rec("N3000003", ltcg=5_000.0, ignored=True),
            }
        )
    )


def _restore():
    return _import(_ignored_only_backup(), _recipient(), flip=False, selected=("you", "spouse"))


def test_an_ignored_only_slot_keeps_accounts_rows_and_ytd() -> None:
    _, result = _restore()
    assert [a.account_name for a in result.snapshot.accounts if a.owner == "spouse"] == [
        "Spouse IRA"
    ]
    rows = result.ledger["brokerage"]["spouse"]
    assert not is_ignored(rows["A"])
    assert rows["A"]["ltcg_net_ytd"] == 1_000.0
    assert result.ytd is not None
    assert result.ytd.owner_value("spouse", "wages_ytd") == 70_000.0


def test_an_ignored_only_slot_applies_and_adds_only_ignored_rows() -> None:
    _, result = _restore()
    rows = result.ledger["brokerage"]["spouse"]
    assert is_ignored(rows["S"])
    assert rows["S"]["ignored_note"] == "stray"
    added = [r for r in rows.values() if r["account_number"] == "N3000003"]
    assert len(added) == 1
    assert is_ignored(added[0])
    assert derive_brokerage_totals(result.ledger, tax_year=2026)["ltcg_ytd"] == 1_000.0


def test_a_differing_local_statement_is_not_touched() -> None:
    local = _recipient()
    local.ledger = _ledger(spouse={"S": _rec("S2000002", ltcg=9_000.0)})
    _, result = _import(_ignored_only_backup(), local, flip=False, selected=("you", "spouse"))
    (same_account,) = [
        r
        for r in result.ledger["brokerage"]["spouse"].values()
        if r["account_number"] == "S2000002"
    ]
    assert not is_ignored(same_account)
    assert same_account["ltcg_net_ytd"] == 9_000.0


def test_the_preview_says_only_ignore_decisions_are_imported() -> None:
    plan, _ = _restore()
    spouse = plan.slots["spouse"]
    assert spouse.flags_only
    assert (spouse.accounts_replaced, spouse.accounts_removed, spouse.ytd_writes) == (0, 0, {})
    text = slot_details_markdown(spouse)
    assert "Only ignore decisions for" in text
    assert "accounts and figures are kept" in text
    assert not plan.slots["you"].flags_only


def test_a_slot_with_real_data_still_replaces() -> None:
    bundle = _bundle(_ledger(spouse={"s": _rec("S2000002", ltcg=10_000.0, ignored=True)}))
    bundle["records"]["ledger"]["brokerage"]["spouse"]["x"] = _rec("X4000004", ltcg=2.0)
    plan, result = _import(bundle, _recipient(), flip=False, selected=("you", "spouse"))
    assert not plan.slots["spouse"].flags_only
    assert "A" not in result.ledger["brokerage"]["spouse"]
