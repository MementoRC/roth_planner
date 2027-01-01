"""Review panel for UBS transaction worksheets queued by the PDF scan.

A worksheet only supplies a tax RATE for a pending (provisional) UBS exercise
order; see engine/ubs_worksheet_apply.py. The panel shows what the worksheet
would do and applies it on request: one match is applied with a button, no match
shows a notice, several matches let the user choose the order.
"""

from __future__ import annotations

import hashlib

import streamlit as st

from engine.store import StoreError
from engine.ubs_activity_store import load_ubs_orders
from engine.ubs_option_worksheet_pdf import UbsWorksheet
from engine.ubs_worksheet_apply import (
    ApplyOutcome,
    apply_worksheet,
    describe_candidate,
    matching_orders,
)

QUEUE_KEY = "ubs_worksheets"


def _digest(sheet: UbsWorksheet) -> str:
    return hashlib.sha256(repr(sheet).encode()).hexdigest()[:12]


def _show(outcome: ApplyOutcome) -> None:
    if outcome.status == "applied":
        st.success(outcome.message)
    elif outcome.status == "error":
        st.error(outcome.message)
    else:
        st.info(outcome.message)


def _drop(sheet: UbsWorksheet) -> None:
    st.session_state[QUEUE_KEY] = [s for s in st.session_state.get(QUEUE_KEY, []) if s is not sheet]


def render_ubs_worksheet_review() -> None:
    """Review and apply each queued UBS worksheet."""
    pending: list[UbsWorksheet] = list(st.session_state.get(QUEUE_KEY) or [])
    st.markdown("##### UBS transaction worksheets")
    st.caption(
        "Only the tax rate is used, for a pending UBS order; the worksheet is a "
        "pre-execution quote, so its dollar amounts are ignored."
    )
    for sheet in pending:
        qid = _digest(sheet)
        st.write(
            f"**UBS worksheet** ({sheet.worksheet_date or 'undated'}): {sheet.shares_exercised:g} "
            f"shares at a {sheet.option_price:,.2f} strike, tax rate {sheet.rate:.1%}"
        )
        try:
            candidates = matching_orders(load_ubs_orders(), sheet)
        except StoreError as exc:
            st.error(f"The stored UBS orders could not be read: {exc}")
            continue
        chosen: str | None = None
        if not candidates:
            st.info(
                "No pending UBS order has this strike and share count. Import the order "
                "CSV first, then scan the worksheet again."
            )
        elif len(candidates) > 1:
            ordered = sorted(candidates, key=lambda o: (o.execution_date, o.reference_number))
            labels = {o.reference_number: describe_candidate(o) for o in ordered}
            st.info(f"{len(candidates)} pending orders match. Choose the one this belongs to.")
            chosen = st.selectbox(
                "Order",
                list(labels),
                format_func=labels.__getitem__,
                key=f"ubs_worksheet_order_{qid}",
            )
        if candidates and st.button("Apply rate to order", key=f"ubs_worksheet_apply_{qid}"):
            outcome = apply_worksheet(sheet, reference_number=chosen)
            _show(outcome)
            if outcome.status == "applied":
                _drop(sheet)
        if st.button("Dismiss", key=f"ubs_worksheet_dismiss_{qid}"):
            _drop(sheet)
            st.rerun()
