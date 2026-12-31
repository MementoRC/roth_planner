"""Codex r8 on PR #166: a prior-year toggle never re-derives this year. Synthetic figures only."""

from __future__ import annotations

import pytest
from streamlit.testing.v1 import AppTest

from engine.koinly_report_pdf import KoinlyReport
from engine.pdf_ledger import load_ledger, save_ledger, write_koinly_contribution
from models.ytd_income import YTDSnapshot
from tests.test_ignored_statement_row import _ledger, _rec


def _render_ignore_list() -> None:
    from engine.pdf_ledger import load_ledger
    from views.ytd_income._partials._statement_ignore import render_statement_ignore_list

    render_statement_ignore_list(load_ledger())


def _koinly_2025() -> dict:
    report = KoinlyReport(
        tax_year=2025,
        crypto_stcg=5_000.0,
        crypto_ltcg=0.0,
        crypto_income=0.0,
        captured_at="2026-01-10T00:00:00+00:00",
        provenance={},
    )
    return write_koinly_contribution({"koinly": {}, "brokerage": {}}, "you", report)


@pytest.mark.parametrize(
    ("ledger", "key", "field"),
    [
        (
            _ledger(you={"OLD": _rec("P2025001", ltcg=5_000.0, end="2025-12-31")}),
            "stmt_ignore_brokerage_you_OLD",
            "ltcg_ytd",
        ),
        (None, "stmt_ignore_koinly_you_2025", "crypto_stcg_ytd"),
    ],
)
def test_a_prior_year_toggle_leaves_current_year_income_unchanged(ledger, key, field) -> None:
    save_ledger(ledger if ledger is not None else _koinly_2025())
    snap = YTDSnapshot(tax_year=2026)
    snap.set_household(field, 777.0)
    at = AppTest.from_function(_render_ignore_list, default_timeout=30)
    at.session_state["ytd_snapshot"] = snap
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    at.toggle(key=key).set_value(True).run()
    assert not at.exception, [e.value for e in at.exception]
    assert at.session_state["ytd_snapshot"].household_value(field) == 777.0
    section = "brokerage" if ledger is not None else "koinly"
    held = load_ledger()[section]["you"]
    assert any(r.get("ignored") is True for r in held.values())
