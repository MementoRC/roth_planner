"""UBS option-grant imports and the grants table.

* the HOLDINGS CSV uploader (the source of the household's option grants),
* the activity HISTORY CSV uploader (a cross-check only),
* the grants table with a one-time manual strike for grants no lot priced.

The save helpers (``import_holdings_text`` and friends) take plain text and
return a message, so they work without a Streamlit script run.
"""

from __future__ import annotations

from datetime import date

import pandas as pd
import streamlit as st

from engine.store import CorruptDocumentError
from engine.ubs_activity_csv import KIND_HISTORY, KIND_HOLDINGS
from engine.ubs_grants import EXPIRY_LABEL, STRIKE_UNKNOWN, VESTED_CAPTION, UbsGrantBuild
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
    return True, (
        f"Imported {len(parsed.grants)} option grant(s) from {name}, as of "
        f"{parsed.as_of.isoformat() if parsed.as_of else 'unknown'}{dated}."
    )


def import_history_text(name: str, text: str) -> tuple[bool, str]:
    """Parse and save a history export for the cross-check."""
    parsed = parse_ubs_history_text(text)
    if parsed.warnings and not parsed.exercises:
        return False, f"{name}: " + " ".join(parsed.warnings)
    save_ubs_history(parsed)
    count = len(parsed.exercises)
    return True, f"Stored {count} option-exercise entries from {name} for the cross-check."


def route_other_export(name: str, text: str, kind: str, today: date) -> tuple[bool, str]:
    """Import a holdings or history export found among per-order files."""
    if kind == KIND_HOLDINGS:
        return import_holdings_text(name, text, today)
    if kind == KIND_HISTORY:
        return import_history_text(name, text)
    return False, f"{name}: not a holdings or history export."


def render_ubs_holdings_import(key: str) -> None:
    """Uploader for the UBS HOLDINGS CSV and the activity HISTORY CSV."""
    st.markdown("##### Import UBS holdings CSV")
    st.caption(
        "Your option grants come from the UBS HOLDINGS export (file name "
        "UBS_Holdings_MM_DD_YYYY.csv); a new import replaces the previous one. "
        "The activity history CSV is only a cross-check of your per-order exercise files."
    )
    holdings = st.file_uploader("UBS holdings CSV", type=["csv"], key=f"{key}_holdings")
    if st.button("Import UBS holdings CSV", key=f"{key}_holdings_btn") and holdings:
        try:
            ok, message = import_holdings_text(
                holdings.name, holdings.getvalue().decode("utf-8-sig"), date.today()
            )
        except (UnicodeDecodeError, CorruptDocumentError) as exc:
            ok, message = False, f"{holdings.name}: could not be imported ({exc})"
        (st.success if ok else st.error)(message)
        if ok:
            st.rerun()
    history = st.file_uploader(
        "UBS activity history CSV (cross-check)", type=["csv"], key=f"{key}_history"
    )
    if st.button("Import UBS history CSV", key=f"{key}_history_btn") and history:
        try:
            ok, message = import_history_text(history.name, history.getvalue().decode("utf-8-sig"))
        except (UnicodeDecodeError, CorruptDocumentError) as exc:
            ok, message = False, f"{history.name}: could not be imported ({exc})"
        (st.success if ok else st.error)(message)
        if ok:
            st.rerun()


def render_ubs_grants_table(container, base_year: int) -> bool:
    """The UBS grants table with the strike editor. False when no holdings are imported."""
    build: UbsGrantBuild | None = st.session_state.get(BUILD_KEY)
    if build is None:
        return False
    if not build.rows:
        container.info("The imported UBS holdings hold no option grants with shares.")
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
    for row in (r for r in build.rows if r.strike_source == STRIKE_UNKNOWN):
        _render_strike_editor(container, row.grant_id)
    for warning in build.warnings:
        container.warning(warning)
    return True


def _render_strike_editor(container, grant_id: str) -> None:
    strike = container.number_input(
        f"Strike for grant {grant_id}",
        min_value=0.0,
        value=0.0,
        step=1.0,
        format="%.2f",
        key=f"ubs_strike_{grant_id}",
    )
    clicked = container.button(f"Save strike for {grant_id}", key=f"ubs_strike_btn_{grant_id}")
    if clicked and strike > 0:
        try:
            save_strike_override(grant_id, strike)
        except CorruptDocumentError as exc:
            container.error(f"Strike not saved: {exc}")
        else:
            st.rerun()
