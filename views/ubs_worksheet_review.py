"""Review panel for UBS transaction worksheets queued by the PDF scan.

A worksheet only supplies a tax RATE for a pending (provisional) UBS exercise
order; see engine/ubs_worksheet_apply.py. The panel shows what the worksheet
would do and applies it on request: one match is applied with a button, no match
shows a notice, several matches let the user choose the order.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, MutableMapping
from typing import Any

import streamlit as st

from engine.store import StoreError
from engine.ubs_activity_store import load_ubs_orders
from engine.ubs_option_worksheet_pdf import UbsWorksheet
from engine.ubs_worksheet_apply import (
    ApplyOutcome,
    apply_worksheet,
    describe_candidate,
    matching_orders,
    undated_candidates,
)

QUEUE_KEY = "ubs_worksheets"
SCANNED_DIGESTS_KEY = "_pdf_scanned_digests"

NO_MATCH_NOTICE = (
    "No pending UBS order has this strike, share count and date (it must have executed "
    "on or after the worksheet date, within 10 days) with taxes still estimated. Import "
    "the order CSV first, then scan the worksheet again. A worksheet prices one strike, so "
    "an order that sold shares at more than one strike can never be matched, and "
    "importing its CSV again will not change that."
)

UNDATED_NO_MATCH_NOTICE = (
    "No pending UBS order has this strike and share count and executed in the last 60 days "
    "with taxes still estimated. Import the order CSV first, then scan the worksheet again. "
    "A worksheet prices one strike, so an order that sold shares at more than one strike can "
    "never be matched, and importing its CSV again will not change that."
)


def no_match_notice(*, undated: bool) -> str:
    """The no-candidate guidance: the 60-day rule for an undated worksheet, else the 10-day one."""
    return UNDATED_NO_MATCH_NOTICE if undated else NO_MATCH_NOTICE


UNDATED_NOTICE = (
    "This worksheet has no readable date, so no order is matched automatically. The pending "
    "orders below (last 60 days, same strike and share count) are listed for you to choose; "
    "check the execution date and quantity before applying."
)


def _digest(sheet: UbsWorksheet) -> str:
    return sheet.file_digest or hashlib.sha256(repr(sheet).encode()).hexdigest()[:12]


def entry_ids(sheets: Iterable[UbsWorksheet]) -> list[str]:
    """One widget-key id per queue entry; unique even when two sheets are equal."""
    return [f"{i}_{_digest(sheet)[:12]}" for i, sheet in enumerate(sheets)]


def queue_worksheets(state: MutableMapping[str, Any], sheets: Iterable[UbsWorksheet]) -> int:
    """Append *sheets* to the review queue in *state*, skipping any whose file (by
    digest; else by content) is already queued. Returns how many were added."""
    queue: list[UbsWorksheet] = list(state.get(QUEUE_KEY) or [])
    seen = {_digest(s) for s in queue}
    added = 0
    for sheet in sheets:
        if _digest(sheet) in seen:
            continue
        seen.add(_digest(sheet))
        queue.append(sheet)
        added += 1
    if added or QUEUE_KEY in state:
        state[QUEUE_KEY] = queue
    return added


def dismiss_worksheet(state: MutableMapping[str, Any], sheet: UbsWorksheet) -> None:
    """Drop *sheet* from the queue and forget its file digest, so the same file can
    be scanned again."""
    state[QUEUE_KEY] = [s for s in state.get(QUEUE_KEY, []) if s is not sheet]
    digests = state.get(SCANNED_DIGESTS_KEY)
    if sheet.file_digest and isinstance(digests, set):
        digests.discard(sheet.file_digest)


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
    for sheet, qid in zip(pending, entry_ids(pending), strict=True):
        st.write(
            f"**UBS worksheet** ({sheet.worksheet_date or 'undated'}): {sheet.shares_exercised:g} "
            f"shares at a {sheet.option_price:,.2f} strike, tax rate {sheet.rate:.1%}"
        )
        undated = sheet.worksheet_date is None
        try:
            stored = load_ubs_orders()
        except StoreError as exc:
            st.error(f"The stored UBS orders could not be read: {exc}")
            continue
        candidates = (
            undated_candidates(stored, sheet) if undated else matching_orders(stored, sheet)
        )
        chosen: str | None = None
        if undated:
            st.info(UNDATED_NOTICE)
        if not candidates:
            st.info(no_match_notice(undated=undated))
        elif len(candidates) == 1 and not undated:
            chosen = candidates[0].reference_number
            st.write(f"Matching order: {describe_candidate(candidates[0])}")
        else:
            ordered = sorted(candidates, key=lambda o: (o.execution_date, o.reference_number))
            labels = {o.reference_number: describe_candidate(o) for o in ordered}
            if not undated:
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
            dismiss_worksheet(st.session_state, sheet)
            st.rerun()
