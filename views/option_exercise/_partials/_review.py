from __future__ import annotations

import pandas as pd
import streamlit as st

from engine.exercise_grid import GridNormalization
from engine.option_exercise_attribution import GrantExercises, scheduled_shares
from models.grants import aggregate_by_key
from models.household import Household
from views._format import fmt_dollars


def render_review_partial(
    hh: Household,
    years: list[int],
    norm: GridNormalization,
    price_by_year: dict[int, float],
    exercised: GrantExercises | None = None,
) -> None:
    """Sections 3+4 of the original page: the live 'Remaining' readout and
    the read-only dollar mirror grid (ordinary income by tax year).

    ``exercised``: shares already exercised this year (UBS import); they count
    as used in the base year whether or not the grid shows them.
    """
    # One row per lot, like the grid: norm.shares_by_key holds per-key totals,
    # so looping raw colliding grants would count a split award twice
    # (audit-1008 F-61).
    lots = aggregate_by_key(hh.grants)
    done_by_key = exercised.shares_by_grant if exercised is not None else {}

    # --- 3. Live "Remaining" readout ---
    st.markdown("### Remaining Unexercised")
    remaining_rows = []
    for g in lots:
        scheduled = scheduled_shares(
            norm.shares_by_key[g.key()], hh.base_year, done_by_key.get(g.key(), 0)
        )
        row = {
            "Grant": f"{g.year} · ${g.strike:g}",
            "Granted": f"{g.shares:,}",
            "Scheduled": f"{scheduled:,}",
            "Remaining": f"{g.shares - scheduled:,}",
        }
        if done_by_key:
            row["Exercised this year"] = f"{done_by_key.get(g.key(), 0):,}"
        remaining_rows.append(row)
    st.dataframe(pd.DataFrame(remaining_rows), hide_index=True, width="stretch")

    # --- 4. Read-only dollar mirror grid ---
    st.markdown("### Ordinary Income Produced (unsaved edits included)")
    dollar_rows = []
    year_totals = dict.fromkeys(years, 0.0)
    for g in lots:
        row = {"Grant": f"{g.year} · ${g.strike:g} · {g.shares:,} sh"}
        for year in years:
            shares = norm.shares_by_key[g.key()].get(year, 0)
            dollars = g.per_share_spread(price_by_year[year]) * shares
            row[str(year)] = fmt_dollars(dollars) if year <= g.expiry_year else "—"
            year_totals[year] += dollars
        dollar_rows.append(row)
    total_row = {"Grant": "Total (ordinary income)"}
    for year in years:
        total_row[str(year)] = fmt_dollars(year_totals[year])
    dollar_rows.append(total_row)
    st.dataframe(pd.DataFrame(dollar_rows), hide_index=True, width="stretch")
