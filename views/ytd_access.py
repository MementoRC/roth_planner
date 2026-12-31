"""The one place views read the YTD snapshot from session state (#129).

``session_ytd`` and ``projection_ytd`` return the snapshot only when it is for
the household's base year, so no projection page can price a prior year's
actuals into the base year. Pages that edit YTD use ``raw_session_ytd`` so the
user can still see and fix a mismatched snapshot.
"""

import streamlit as st

from engine.ytd_year import applicable_ytd, ytd_year_mismatch
from models.household import Household
from models.ytd_income import YTDSnapshot

YTD_KEY = "ytd_snapshot"


def raw_session_ytd() -> YTDSnapshot | None:
    """The snapshot as saved, whatever its tax year (editing pages only)."""
    return st.session_state.get(YTD_KEY)


def session_ytd(hh: Household) -> YTDSnapshot | None:
    """The snapshot if it is for ``hh.base_year``, else None."""
    return applicable_ytd(hh, raw_session_ytd())


def projection_ytd(hh: Household) -> YTDSnapshot | None:
    """``session_ytd`` when the sidebar's "include this year's actuals" toggle is on."""
    if not st.session_state.get("apply_ytd_to_projection", False):
        return None
    return session_ytd(hh)


def session_ytd_year_mismatch(hh: Household) -> int | None:
    """The saved snapshot's tax year when it is not ``hh.base_year``, else None."""
    return ytd_year_mismatch(hh, raw_session_ytd())


def ytd_mismatch_message(year: int, base_year: int) -> str:
    return (
        f"The saved year-to-date figures are for {year}, not {base_year}, so they are "
        f"left out of this page. Open This Year's Income to start a {base_year} snapshot."
    )


def render_ytd_mismatch_warning(hh: Household) -> None:
    """Warn once, above a projection page, that the saved snapshot is being left out."""
    year = session_ytd_year_mismatch(hh)
    if year is not None:
        st.warning(ytd_mismatch_message(year, hh.base_year))
