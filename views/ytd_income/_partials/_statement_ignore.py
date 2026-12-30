"""Import Statements: ignore one saved statement row so no total counts it.

Each saved ledger row (brokerage statement or Koinly report) gets an "Ignore
this statement in totals" switch and an optional note. The flag is stored on
the row (engine.ledger_ignore), so it travels with it in export/import; turning
the switch off counts the row again. The YTD snapshot is re-derived from the
ledger at once, so Manual Entry's "From statements" lines and every total
follow.
"""

from __future__ import annotations

import streamlit as st

from engine.ledger_ignore import LedgerRow, active_duplicate, ledger_rows, set_ignored
from engine.ledger_overlap import possible_double_counts
from engine.pdf_ledger import PdfLedger, save_ledger
from engine.portfolio_sync.ytd import load_ytd_snapshot
from views._format import fmt_dollars, md_dollars
from views._store_transaction import store_transaction
from views.setup.data_bridge import _rederive_ytd_from_ledger

_FLASH_KEY = "_stmt_ignore_flash"


def _widget_key(prefix: str, row: LedgerRow) -> str:
    return f"{prefix}_{row.section}_{row.owner}_{row.key}"


def _rederive(ledger: PdfLedger, section: str, year: int | None) -> list[str]:
    """Re-land the toggled section's totals on the YTD snapshot and persist it; return warnings.

    The session snapshot, else the saved one (so a snapshot held only on disk
    does not keep stale totals). No-op when there is neither.

    The same re-derive a bundle import runs (#165): brokerage totals with the
    UBS option-basis correction, or the Koinly totals. Toggling a statement
    changes no exercise order, so UBS withholding and the option fields are
    left exactly as they are (re-running the exercise apply would zero an
    imported withholding when the local store holds only prior-year orders).
    """
    snap = st.session_state.get("ytd_snapshot")
    if snap is None:
        snap = load_ytd_snapshot()
        if snap is None:
            return []
    if year is not None and year != snap.tax_year:
        # A row of another tax year is not in this snapshot's totals: leave the
        # current-year figures untouched (a re-derive would replace them with
        # this year's ledger rows, possibly none).
        return []
    st.session_state["ytd_snapshot"] = snap
    return _rederive_ytd_from_ledger(ledger, sections=(section,)) or []


def _apply(ledger: PdfLedger, row: LedgerRow, ignored: bool, note: str) -> None:
    duplicate = None if ignored else active_duplicate(ledger, row.section, row.owner, row.key)
    updated = set_ignored(ledger, row.section, row.owner, row.key, ignored=ignored, note=note)
    # One transaction (spec §2): the ledger and the YTD snapshot together or not at all.
    with store_transaction(st.session_state, "ytd_snapshot"):
        save_ledger(updated)
        warnings = _rederive(updated, row.section, row.year)
    if ignored:
        done = "now ignored in totals"
    elif duplicate is not None:
        done = (
            f"an active copy is already counted (under {duplicate[0]}), "
            "so this copy was removed and the statement is counted once"
        )
    else:
        done = "counted in totals again"
    # The same double-count check an import runs: counting a statement again
    # can leave two copies of one account-year under two owners.
    overlaps = [s.message() for s in possible_double_counts(updated)]
    st.session_state[_FLASH_KEY] = [
        ("success", f"{row.label}: {done}."),
        *(("warning", w) for w in [*warnings, *overlaps]),
    ]
    st.rerun()


def _render_row(ledger: PdfLedger, row: LedgerRow) -> None:
    figures = ", ".join(f"{name} {fmt_dollars(value)}" for name, value in row.figures)
    text = md_dollars(f"**{row.label}**: {figures}")
    if row.ignored:
        note = f" ({md_dollars(row.note)})" if row.note else ""
        text = f"~~{text}~~ · **Ignored**{note}"
    st.markdown(text)
    note_col, toggle_col = st.columns([2, 1])
    with note_col:
        note = st.text_input(
            "Note (optional, saved when you ignore the statement)",
            value=row.note,
            key=_widget_key("stmt_ignore_note", row),
        )
    with toggle_col:
        choice = st.toggle(
            "Ignore this statement in totals",
            value=row.ignored,
            key=_widget_key("stmt_ignore", row),
        )
    if choice != row.ignored:
        _apply(ledger, row, choice, note)


def render_statement_ignore_list(ledger: PdfLedger) -> None:
    """The saved statements, each with its ignore switch. Nothing when the ledger is empty."""
    for kind, message in st.session_state.pop(_FLASH_KEY, None) or []:
        (st.success if kind == "success" else st.warning)(message)
    rows = ledger_rows(ledger)
    if not rows:
        return
    ignored = sum(r.ignored for r in rows)
    title = f"Saved statements ({len(rows)}" + (f", {ignored} ignored)" if ignored else ")")
    with st.expander(title, expanded=bool(ignored)):
        st.caption(
            "An ignored statement stays saved but is left out of every total. "
            "Turn the switch off to count it again."
        )
        for row in rows:
            _render_row(ledger, row)
