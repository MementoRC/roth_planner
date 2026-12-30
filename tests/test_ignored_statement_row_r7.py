"""Codex r7 on PR #166. Synthetic figures only."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from streamlit.testing.v1 import AppTest

import views.setup.data_bridge as data_bridge_mod
from engine.pdf_ledger import save_ledger
from models.ytd_income import YTDSnapshot
from tests.test_ignored_statement_row import _ledger, _rec


def test_imported_qualified_dividends_resplit_ordinary_without_a_brokerage_change() -> None:
    ledger = _ledger(you={"A": _rec("A1000001", dividends=1_000.0)})
    local_ytd = YTDSnapshot(tax_year=2026, by_owner={"you": {"qualified_dividends_ytd": 0.0}})
    local_ytd.set_household("ordinary_dividends_ytd", 1_000.0)
    imported = YTDSnapshot(tax_year=2026, by_owner={"you": {"qualified_dividends_ytd": 400.0}})
    imported.set_household("ordinary_dividends_ytd", 1_000.0)
    result = SimpleNamespace(ytd=imported, ledger=ledger)
    ready = SimpleNamespace(
        version="v5", bundle=None, local=SimpleNamespace(ledger=ledger, ytd=local_ytd)
    )
    mock_st = MagicMock()
    mock_st.session_state = {}
    with (
        patch.object(data_bridge_mod, "st", mock_st),
        patch.object(data_bridge_mod, "save_ytd_snapshot"),
    ):
        data_bridge_mod._settle_ytd(result, ready)  # type: ignore[arg-type]
    snap = mock_st.session_state["ytd_snapshot"]
    assert snap.household_value("ordinary_dividends_ytd") == 600.0


def _render_ignore_list() -> None:
    from engine.pdf_ledger import load_ledger
    from views.ytd_income._partials._statement_ignore import render_statement_ignore_list

    render_statement_ignore_list(load_ledger())


def test_unignoring_an_overlapping_statement_shows_the_double_count_warning() -> None:
    june = _rec("Z9000009", ltcg=1_000.0, end="2026-06-30")
    sept = _rec("Z9000009", ltcg=3_000.0, end="2026-09-30", ignored=True)
    save_ledger(_ledger(you={"J": june}, spouse={"K": sept}))
    at = AppTest.from_function(_render_ignore_list, default_timeout=30)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    assert not any("Possible double count" in w.value for w in at.warning)
    at.toggle(key="stmt_ignore_brokerage_spouse_K").set_value(False).run()
    assert not at.exception, [e.value for e in at.exception]
    assert any("Possible double count" in w.value for w in at.warning)
