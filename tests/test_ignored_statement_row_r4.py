"""Codex r4/r5 on PR #166: an ignored-only slot imports flags only. Synthetic figures only."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from streamlit.testing.v1 import AppTest

import views.setup.data_bridge as data_bridge_mod
from engine.bridge_import import LocalState
from engine.ledger_ignore import active_duplicate, set_ignored
from engine.pdf_ledger import (
    derive_brokerage_totals,
    is_ignored,
    save_ledger,
    statement_amounts_by_owner,
    superseded_statements,
)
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


def _restore(local: LocalState | None = None):
    return _import(
        _ignored_only_backup(), local or _recipient(), flip=False, selected=("you", "spouse")
    )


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


def test_flags_only_marks_identical_rows_and_never_adds_one() -> None:
    _, result = _restore()
    rows = result.ledger["brokerage"]["spouse"]
    assert sorted(rows) == ["A", "S"]
    assert is_ignored(rows["S"])
    assert rows["S"]["ignored_note"] == "stray"
    assert not any(r["account_number"] == "N3000003" for r in rows.values())
    assert derive_brokerage_totals(result.ledger, tax_year=2026)["ltcg_ytd"] == 1_000.0


def test_a_differing_local_statement_is_not_touched() -> None:
    local = _recipient()
    local.ledger = _ledger(spouse={"S": _rec("S2000002", ltcg=9_000.0)})
    plan, result = _restore(local)
    assert result.ledger["brokerage"]["spouse"] == local.ledger["brokerage"]["spouse"]
    assert (plan.slots["spouse"].flags_applied, plan.slots["spouse"].flags_unmatched) == (0, 2)


def test_the_preview_counts_equal_what_apply_does() -> None:
    plan, result = _restore()
    spouse = plan.slots["spouse"]
    assert spouse.flags_only
    assert (spouse.accounts_replaced, spouse.accounts_removed, spouse.ytd_writes) == (0, 0, {})
    flagged = sum(
        is_ignored(r) and not is_ignored(_recipient().ledger["brokerage"]["spouse"].get(k))
        for k, r in result.ledger["brokerage"]["spouse"].items()
    )
    assert (spouse.flags_applied, spouse.flags_unmatched) == (flagged, 1) == (1, 1)
    text = slot_details_markdown(spouse)
    assert "Only ignore decisions for" in text
    assert "accounts and figures are kept" in text
    assert "1 ignore decisions not applied: no matching statement here" in text
    assert not plan.slots["you"].flags_only


def test_a_slot_with_real_data_still_replaces() -> None:
    bundle = _bundle(_ledger(spouse={"s": _rec("S2000002", ltcg=10_000.0, ignored=True)}))
    bundle["records"]["ledger"]["brokerage"]["spouse"]["x"] = _rec("X4000004", ltcg=2.0)
    plan, result = _import(bundle, _recipient(), flip=False, selected=("you", "spouse"))
    assert not plan.slots["spouse"].flags_only
    assert "A" not in result.ledger["brokerage"]["spouse"]


def _settle(local_ledger: dict, imported_ledger: dict, snap: YTDSnapshot):
    result = SimpleNamespace(ytd=None, ledger=imported_ledger)
    ready = SimpleNamespace(version="v5", bundle=None, local=SimpleNamespace(ledger=local_ledger))
    mock_st = MagicMock()
    mock_st.session_state = {"ytd_snapshot": snap}
    with (
        patch.object(data_bridge_mod, "st", mock_st),
        patch.object(data_bridge_mod, "save_ytd_snapshot"),
    ):
        return data_bridge_mod._settle_ytd(result, ready)  # type: ignore[arg-type]


def test_flags_only_with_no_active_change_never_touches_ytd() -> None:
    held = _ledger(spouse={"S": _rec("S2000002", ltcg=10_000.0, ignored=True, ignored_note="a")})
    imported = _ledger(
        spouse={"S": _rec("S2000002", ltcg=10_000.0, ignored=True, ignored_note="b")}
    )
    snap = YTDSnapshot(tax_year=2026)
    snap.set_household("ltcg_ytd", 777.0)
    assert _settle(held, imported, snap) is None
    assert snap.household_value("ltcg_ytd") == 777.0


def test_an_unmatched_flags_only_import_never_touches_ytd() -> None:
    local = _recipient()
    local.ledger = _ledger(spouse={"S": _rec("S2000002", ltcg=9_000.0)})
    _, result = _restore(local)
    snap = YTDSnapshot(tax_year=2026)
    snap.set_household("ltcg_ytd", 777.0)
    assert _settle(local.ledger, result.ledger, snap) is None
    assert snap.household_value("ltcg_ytd") == 777.0


class TestUnignoreAcrossOwnersAndPeriods:
    """Two owners hold two periods of one account-year; YTD columns are cumulative."""

    def _ledger(self, *, newer_ignored: bool) -> dict:
        june = _rec("Z9000009", ltcg=1_000.0, end="2026-06-30")
        sept = _rec("Z9000009", ltcg=3_000.0, end="2026-09-30")
        if newer_ignored:
            return _ledger(you={"J": june}, spouse={"P": {**sept, "ignored": True}})
        return _ledger(you={"P": sept}, spouse={"J": {**june, "ignored": True}})

    @pytest.mark.parametrize(
        ("newer_ignored", "owner", "key"), [(True, "spouse", "P"), (False, "spouse", "J")]
    )
    def test_unignore_keeps_every_row_and_only_the_newest_counts(
        self, newer_ignored, owner, key
    ) -> None:
        ledger = self._ledger(newer_ignored=newer_ignored)
        assert active_duplicate(ledger, "brokerage", owner, key) is None
        out = set_ignored(ledger, "brokerage", owner, key, ignored=False)
        assert sorted((o, k) for o, rows in out["brokerage"].items() for k in rows) == sorted(
            (o, k) for o, rows in ledger["brokerage"].items() for k in rows
        )
        assert not any(is_ignored(r) for rows in out["brokerage"].values() for r in rows.values())
        assert derive_brokerage_totals(out, tax_year=2026)["ltcg_ytd"] == 3_000.0
        snap = YTDSnapshot(tax_year=2026)
        parts = statement_amounts_by_owner(out, snap)["ltcg_ytd"]
        assert sum(parts.values()) == 3_000.0
        (older,) = superseded_statements(out)
        assert older[2:] == ("Z9000009", 2026)

    def test_import_statements_shows_the_superseded_notice(self) -> None:
        save_ledger(
            set_ignored(self._ledger(newer_ignored=True), "brokerage", "spouse", "P", ignored=False)
        )
        at = AppTest.from_function(_render_ignore_list, default_timeout=30)
        at.run()
        assert not at.exception, [e.value for e in at.exception]
        assert any(
            "Older statement for Z9000009 2026 is superseded by a newer one and not counted."
            in i.value
            for i in at.info
        )


def _render_ignore_list() -> None:
    from engine.pdf_ledger import load_ledger
    from views.ytd_income._partials._statement_ignore import render_statement_ignore_list

    render_statement_ignore_list(load_ledger())
