"""UBS option-grant imports and the grants table.

* the HOLDINGS CSV uploader (the source of the household's option grants),
* the activity HISTORY CSV uploader (a cross-check only),
* the grants table with a one-time manual strike for grants no lot priced.

The save helpers (``import_holdings_text`` and friends) take plain text and
return a message, so they work without a Streamlit script run.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, MutableMapping
from datetime import date
from typing import Any

import pandas as pd
import streamlit as st

from engine.store import CorruptDocumentError, StoreError, get_store
from engine.ubs_activity_csv import (
    KIND_HISTORY,
    KIND_HOLDINGS,
    KIND_ORDER,
    UbsActivityOrder,
    UbsActivityParseError,
    classify_ubs_csv_text,
    latest_settled_withholding_rate,
    parse_ubs_activity_text,
)
from engine.ubs_activity_store import (
    UbsActivityStoreError,
    ignored_provisional_orders,
    load_ubs_orders,
    merge_ubs_orders,
    save_ubs_orders,
)
from engine.ubs_grants import EXPIRY_LABEL, STRIKE_LOTS, VESTED_CAPTION, UbsGrantBuild
from engine.ubs_history_csv import parse_ubs_history_text
from engine.ubs_holdings_csv import as_of_from_filename, parse_ubs_holdings_text
from engine.ubs_holdings_store import (
    save_strike_override,
    save_ubs_history,
    save_ubs_holdings,
)

BUILD_KEY = "_ubs_grant_build"


def import_holdings_text(name: str, text: str, today: date) -> tuple[bool, str]:
    """Parse and save a holdings export (replacing the previous snapshot).

    The as-of date comes from the file name, else *today* (the upload date).
    Returns ``(saved, message)``; a file with no option grants is not saved.
    """
    as_of = as_of_from_filename(name)
    parsed = parse_ubs_holdings_text(text, as_of or today)
    if not parsed.grants:
        return False, f"{name}: " + " ".join(parsed.warnings)
    save_ubs_holdings(parsed)
    dated = "" if as_of else " (as-of date taken from the upload date)"
    message = (
        f"Imported {len(parsed.grants)} option grant(s) from {name}, as of "
        f"{parsed.as_of.isoformat() if parsed.as_of else 'unknown'}{dated}."
    )
    # A successful import still reports what it could not read (it is shown through
    # the persistent notices, which outlive the rerun the import triggers).
    return True, " ".join([message, *parsed.warnings])


def import_history_text(name: str, text: str) -> tuple[bool, str]:
    """Parse and save a history export for the cross-check."""
    parsed = parse_ubs_history_text(text)
    if parsed.warnings and not parsed.exercises:
        return False, f"{name}: " + " ".join(parsed.warnings)
    save_ubs_history(parsed)
    count = len(parsed.exercises)
    return True, f"Stored {count} option-exercise entries from {name} for the cross-check."


_KIND_LABELS = {KIND_HOLDINGS: "grants/holdings", KIND_HISTORY: "exercise history"}

NOTICES_KEY = "_ubs_import_notices"
"""Session-state key for (kind, text) messages that must outlive a ``st.rerun()``;
``kind`` is the name of an ``st`` display call (success, info, warning, error, caption)."""


def stash_notices(state: MutableMapping[str, Any], notices: Iterable[tuple[str, str]]) -> None:
    """Queue *notices* in *state* so the next script run shows them."""
    pending = state.get(NOTICES_KEY)
    state[NOTICES_KEY] = [*(pending if isinstance(pending, list) else []), *notices]


def pop_notices(state: MutableMapping[str, Any]) -> list[tuple[str, str]]:
    """Take (and clear) the notices queued by :func:`stash_notices`."""
    pending = state.get(NOTICES_KEY)
    if not isinstance(pending, list) or not pending:
        return []
    state[NOTICES_KEY] = []
    return pending


def show_pending_notices() -> None:
    """Render the notices queued before the last rerun."""
    for kind, text in pop_notices(st.session_state):
        getattr(st, kind)(text)


def route_other_export(name: str, text: str, kind: str, today: date) -> tuple[bool, str]:
    """Import a holdings or history export found among per-order files."""
    if kind == KIND_HOLDINGS:
        return import_holdings_text(name, text, today)
    if kind == KIND_HISTORY:
        return import_history_text(name, text)
    return False, f"{name}: not a holdings or history export."


Notice = tuple[str, str]
OrderImporter = Callable[[list[UbsActivityOrder]], list[Notice]]

_CSV_HELP = (
    "Drop your exported CSVs here (grants/holdings, exercise orders, exercise history); "
    "each file is detected automatically."
)


def _notice_failed(notices: Iterable[Notice]) -> bool:
    return any(kind == "error" for kind, _ in notices)


def _same_exercise_shape(a: UbsActivityOrder, b: UbsActivityOrder) -> bool:
    """Same strikes (to the cent) and total share count: a kept worksheet rate only
    applies to an order that still has the shape the worksheet was matched on."""
    strikes = {round(lot.grant_price * 100) for lot in a.lots}
    if strikes != {round(lot.grant_price * 100) for lot in b.lots}:
        return False
    shares_a = sum(lot.execution_quantity for lot in a.lots)
    shares_b = sum(lot.execution_quantity for lot in b.lots)
    return abs(shares_a - shares_b) <= 0.01


def _parse_order(text: str, name: str, notices: list[Notice]) -> UbsActivityOrder:
    """Parse one activity file. Only a provisional (taxes N/A) order looks up the
    stored rate, in this order: the worksheet rate kept on the same stored
    still-provisional order, else the rate of the latest settled order of that
    order's own execution year, else the default. A store failure falls back to
    the default rate with a warning."""
    order = parse_ubs_activity_text(text)
    if not order.taxes_provisional:
        return order
    try:
        stored = load_ubs_orders()
        kept = next(
            (
                o
                for o in stored
                if o.reference_number == order.reference_number
                and o.taxes_provisional
                and o.provisional_rate is not None
                and o.provisional_rate_source
                and _same_exercise_shape(o, order)
            ),
            None,
        )
        if kept is not None:
            return parse_ubs_activity_text(
                text,
                withholding_rate=kept.provisional_rate,
                rate_source=kept.provisional_rate_source,
            )
        rate = latest_settled_withholding_rate(stored, order.execution_date.year)
    except StoreError:
        notices.append(
            (
                "warning",
                f"{name}: stored orders could not be read, so the default rate was used "
                "for the provisional taxes.",
            )
        )
        return order
    return parse_ubs_activity_text(text, withholding_rate=rate) if rate is not None else order


def import_option_exercise_files(
    files: Iterable[tuple[str, bytes]], import_orders: OrderImporter, today: date
) -> tuple[list[Notice], bool]:
    """Detect each file with ``classify_ubs_csv_text`` and import it as what it is.

    Returns the per-file notices (each names the kind detected, or "not
    recognised") plus whether anything was saved. One bad file never blocks
    the others. Exercise orders are collected and handed to *import_orders*
    together, since they are merged and saved in one step.
    """
    notices: list[Notice] = []
    orders: list[UbsActivityOrder] = []
    saved = False
    for name, raw in files:
        try:
            text = raw.decode("utf-8-sig")
            kind = classify_ubs_csv_text(text)
            if kind == KIND_ORDER:
                order = _parse_order(text, name, notices)
                orders.append(order)
                tag = " Taxes (provisional)." if order.taxes_provisional else ""
                notices.append(("info", f"{name}: detected as exercise order.{tag}"))
                notices.extend(("warning", f"{name}: {warning}") for warning in order.warnings)
                continue
            ok, message = route_other_export(name, text, kind, today)
        except (UnicodeDecodeError, UbsActivityParseError, CorruptDocumentError) as exc:
            notices.append(("error", f"{name}: not recognised ({exc})."))
            continue
        label = _KIND_LABELS[kind]
        if ok:
            notices.append(("success", f"{name}: detected as {label}. {message}"))
        else:
            notices.append(("error", f"{name}: detected as {label}, not imported. {message}"))
        saved = saved or ok
    if orders:
        order_notices = import_orders(orders)
        notices.extend(order_notices)
        saved = saved or not _notice_failed(order_notices)
    return notices, saved


def save_orders_only(orders: list[UbsActivityOrder]) -> list[Notice]:
    """Merge *orders* into the stored ones without touching the YTD snapshot."""
    try:
        # Load, merge and save in ONE transaction so a concurrent worksheet apply
        # cannot commit in between and be overwritten.
        with get_store().transaction():
            existing = load_ubs_orders()
            merged = merge_ubs_orders(existing, orders)
            save_ubs_orders(merged)
    except UbsActivityStoreError as exc:
        return [("error", f"Exercise orders not imported: the stored data is unreadable ({exc}).")]
    notices: list[Notice] = [
        (
            "warning",
            f"Order {o.reference_number} ignored: a settled version is already stored and "
            "this upload has provisional taxes.",
        )
        for o in ignored_provisional_orders(existing, orders)
    ]
    notices.append(
        (
            "success",
            f"Now storing {len(merged)} exercise order(s); the YTD import applies them "
            "to this year's income.",
        )
    )
    return notices


def render_option_exercise_import(
    key: str,
    import_orders: OrderImporter,
    *,
    caption: str | None = None,
    button_key: str | None = None,
    blocked_reason: str | None = None,
) -> None:
    """The one upload box for grants/holdings, exercise-order and exercise-history CSVs.

    Messages are queued in session state before the rerun a successful import
    triggers, then shown on the next run (the rerun would otherwise wipe them).
    """
    show_pending_notices()
    st.markdown("##### Import option exercise CSVs")
    if caption:
        st.caption(caption)
    uploaded = st.file_uploader(
        "Option Exercise CSVs",
        type=["csv"],
        accept_multiple_files=True,
        key=key,
        help=_CSV_HELP,
    )
    if blocked_reason:
        st.caption(blocked_reason)
    clicked = st.button(
        "Import CSV(s)", key=button_key or f"{key}_btn", disabled=bool(blocked_reason)
    )
    if not (clicked and uploaded):
        return
    notices, saved = import_option_exercise_files(
        [(f.name, f.getvalue()) for f in uploaded], import_orders, date.today()
    )
    if not saved:
        for kind, text in notices:
            getattr(st, kind)(text)
        return
    stash_notices(st.session_state, notices)
    st.rerun()


def render_ubs_grants_table(container, base_year: int) -> bool:
    """The UBS grants table with the strike editor. False when no holdings are imported."""
    build: UbsGrantBuild | None = st.session_state.get(BUILD_KEY)
    if build is None:
        return False
    if not build.rows:
        container.info("The imported holdings hold no option grants with shares.")
        for warning in build.warnings:
            container.warning(warning)
        return True
    rows = [
        {
            "Grant ID": r.grant_id,
            "Issue date": r.issue_date.isoformat(),
            "Granted": r.granted,
            "Outstanding": r.outstanding,
            f"Start of {base_year}": r.start_shares,
            "Strike": r.strike,
            "Strike from": r.strike_source,
            "Expiry": f"{r.expiry_year} - {EXPIRY_LABEL}",
        }
        for r in build.rows
    ]
    container.dataframe(
        pd.DataFrame(rows),
        hide_index=True,
        width="stretch",
        column_config={"Strike": st.column_config.NumberColumn("Strike", format="$%,.2f")},
    )
    as_of = build.as_of.isoformat() if build.as_of else "unknown"
    container.caption(
        f"Holdings as of {as_of}. Start of {base_year} = Outstanding + shares exercised in "
        f"{base_year} (from your per-order CSVs). Grants are held for the household. "
        f"{VESTED_CAPTION}"
    )
    for row in (r for r in build.rows if r.strike_source != STRIKE_LOTS):
        _render_strike_editor(container, row.grant_id, row.strike, row.strike_source)
    for warning in build.warnings:
        container.warning(warning)
    return True


def strike_to_save(entered: float, current: float | None, edited: bool = False) -> float | None:
    """The strike to save as the user's entry, or None when nothing was changed.

    The editor is prefilled with the current strike (possibly derived from the
    holdings value); saving it untouched must not turn that into "your entry".
    A deliberate edit counts even when it rounds to the same cent: the widget is
    *edited*, or the value differs from the prefill at full precision.
    """
    if entered <= 0:
        return None
    if edited or current is None or entered != current:
        return entered
    return None


def _mark_edited(flag_key: str) -> None:
    st.session_state[flag_key] = True


def _render_strike_editor(
    container, grant_id: str, current: float | None, source: str = ""
) -> None:
    # Keyed on the current strike and its source, so a reimport resets the prefill.
    suffix = f"{grant_id}_{source}_{current}"
    edited_key = f"ubs_strike_edited_{suffix}"
    strike = container.number_input(
        f"Strike for grant {grant_id}",
        min_value=0.0,
        value=current or 0.0,
        step=1.0,
        format="%.2f",
        key=f"ubs_strike_{suffix}",
        on_change=_mark_edited,
        args=(edited_key,),
    )
    clicked = container.button(f"Save strike for {grant_id}", key=f"ubs_strike_btn_{suffix}")
    to_save = strike_to_save(strike, current, bool(st.session_state.get(edited_key)))
    if clicked and to_save is not None:
        try:
            save_strike_override(grant_id, to_save)
        except CorruptDocumentError as exc:
            container.error(f"Strike not saved: {exc}")
        else:
            st.rerun()
