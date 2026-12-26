"""This tax year's UBS-imported option exercises, per grant, for the views.

The per-grant data is transient (not saved with the YTD snapshot), so it is
rebuilt from the stored UBS orders whenever a view needs it -- which covers
every way the snapshot reaches session state (reload, sync, upload, edit).
"""

from __future__ import annotations

import streamlit as st

from engine.option_exercise_attribution import (
    GrantExercises,
    apply_ubs_grant_exercises,
    ubs_grant_exercises,
)
from engine.ubs_activity_store import UbsActivityStoreError, load_ubs_orders
from models.household import Household
from models.ytd_income import YTDSnapshot


def exercised_this_year(hh: Household) -> GrantExercises:
    """Per-grant exercises in the YTD snapshot's tax year (``hh.base_year``
    without a snapshot), independent of the "Include this year's actuals"
    toggle (owner decision D1). Unreadable stored orders give no data plus a
    warning -- never a crash."""
    ytd = st.session_state.get("ytd_snapshot")
    tax_year = ytd.tax_year if ytd is not None else hh.base_year
    try:
        orders = load_ubs_orders()
    except UbsActivityStoreError as exc:
        return GrantExercises(warnings=(str(exc),))
    return ubs_grant_exercises(orders, hh.grants, tax_year)


def ytd_with_exercised(ytd: YTDSnapshot | None, hh: Household) -> YTDSnapshot | None:
    """A copy of *ytd* carrying this year's UBS per-grant data (replacing any
    FinExtract per-grant data); *ytd* itself is untouched."""
    if ytd is None:
        return None
    try:
        orders = load_ubs_orders()
    except UbsActivityStoreError:
        return ytd
    out = ytd.overlay()
    apply_ubs_grant_exercises(out, orders, hh.grants)
    return out
