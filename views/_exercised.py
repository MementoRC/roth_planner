"""This tax year's UBS-imported option exercises, per grant, for the views.

The per-grant data is transient (not saved with the YTD snapshot), so it is
rebuilt from the stored UBS orders whenever a view needs it -- which covers
every way the snapshot reaches session state (reload, sync, upload, edit).

The tax year is always ``hh.base_year``: that is the year the engine applies
the result to, so a snapshot of another year is never consulted for it.
"""

from __future__ import annotations

import streamlit as st

from engine.option_exercise_attribution import (
    GrantExercises,
    apply_ubs_grant_exercises,
    household_with_exercised,
    ubs_grant_exercises,
)
from engine.store import CorruptDocumentError, CorruptStoreError
from engine.ubs_activity_store import (
    UbsActivityStoreError,
    load_ubs_orders,
    ubs_orders_fingerprint,
)
from engine.ubs_grants import NO_HOLDINGS_WARNING
from engine.ubs_history_csv import cross_check_history
from engine.ubs_holdings_store import load_ubs_history
from models.household import Household
from models.ytd_income import YTDSnapshot

_CACHE_KEY = "_exercised_this_year_cache"


def exercised_this_year(hh: Household) -> GrantExercises:
    """Per-grant exercises in ``hh.base_year``, independent of the "Include
    this year's actuals" toggle (owner decision D1). Unreadable stored orders
    give no data plus a warning -- never a crash.

    Memoized in session state, keyed on the stored orders' raw payload, the
    base year and the grants, so the several views of one rerun neither parse
    the orders nor match the lots more than once.
    """
    try:
        fingerprint = ubs_orders_fingerprint()
        key = (hh.base_year, repr(hh.grants), hh.grants_from_ubs_holdings, fingerprint)
        cached = st.session_state.get(_CACHE_KEY)
        if cached is not None and cached[0] == key:
            return cached[1]
        orders = load_ubs_orders()
    except (UbsActivityStoreError, CorruptStoreError) as exc:
        return GrantExercises(warnings=(str(exc),))
    if hh.grants_from_ubs_holdings:
        result = ubs_grant_exercises(orders, hh.grants, hh.base_year)
    else:
        # Grants not from the holdings import are net of past exercises
        # already: netting them again would double-subtract.
        result = GrantExercises()
    st.session_state[_CACHE_KEY] = (key, result)
    return result


def holdings_missing_notice(hh: Household) -> str | None:
    """The "import your holdings" warning when this year's UBS exercises exist
    but the grants did not come from a holdings import (so nothing is netted),
    or the unreadable-orders message when the saved orders cannot be read."""
    try:
        orders = load_ubs_orders()
    except (UbsActivityStoreError, CorruptStoreError) as exc:
        # Unreadable saved orders: say so, never pass as "no exercises".
        return str(exc)
    if hh.grants_from_ubs_holdings:
        return None
    if any(o.execution_date.year == hh.base_year for o in orders):
        return NO_HOLDINGS_WARNING
    return None


def history_warnings(hh: Household) -> list[str]:
    """Warnings from the history-file cross-check against the per-order files
    (none when no history file was imported). Never raises."""
    try:
        history = load_ubs_history()
        if history is None:
            return []
        return cross_check_history(history, load_ubs_orders(), hh.base_year)
    except CorruptDocumentError as exc:
        return [str(exc)]


def show_exercise_warnings(hh: Household) -> None:
    """Show the UBS lot-matching warnings (unmatched, ambiguous, over-exercised),
    the grant-building warnings (unknown strike) and the history cross-check."""
    build = st.session_state.get("_ubs_grant_build")
    warnings = list(exercised_this_year(hh).warnings)
    warnings += list(build.warnings) if build is not None else []
    for warning in dict.fromkeys(warnings + history_warnings(hh)):
        st.warning(warning)


def effective_household(hh: Household) -> Household:
    """THE household every page projects with: its option schedule (default or
    saved) is net of the options already exercised this year (owner decision
    D1), whatever the "Include this year's actuals" toggle says."""
    return household_with_exercised(hh, exercised_this_year(hh))


def ytd_with_exercised(ytd: YTDSnapshot | None, hh: Household) -> YTDSnapshot | None:
    """A copy of *ytd* carrying this year's UBS per-grant data (replacing any
    FinExtract per-grant data); *ytd* itself is untouched. A snapshot of
    another tax year than ``hh.base_year`` is returned as it is."""
    if ytd is None or ytd.tax_year != hh.base_year or not hh.grants_from_ubs_holdings:
        return ytd
    try:
        orders = load_ubs_orders()
    except UbsActivityStoreError:
        return ytd
    out = ytd.overlay()
    apply_ubs_grant_exercises(out, orders, hh.grants)
    return out
