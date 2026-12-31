"""Income Control — read-only: room left under each tax/cost line, per year, after
the active plan (issue #123), plus an advisory 0% LTCG harvest per year (slice 3).
Changes nothing in the plan or the projection.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from engine.income_control import (
    IncomeControlResult,
    IncomeControlYear,
    StackLine,
    build_income_control,
)
from engine.room_lines import LINE_KEYS, HarvestSizing
from engine.roth_contribution import PersonRothContribution, RothContributionYear
from models.household import Household
from views._exercised import exercised_this_year, show_exercise_warnings
from views._format import DOLLAR_TICKFORMAT, DOLLAR_TICKFORMATSTOPS, fmt_dollars, md_dollars
from views._style import render_page_header
from views.plan_source import active_plan

if TYPE_CHECKING:
    # Runtime import would pull in jinja2 at module load; table.style imports it lazily.
    from pandas.io.formats.style import Styler

PICKER_KEY = "income_control_year"

LINE_LABELS: dict[str, str] = {
    "top_12": "Top of 12% bracket",
    "top_22": "Top of 22% bracket",
    "top_24": "Top of 24% bracket",
    "ltcg_zero": "0% LTCG limit",
    "irmaa_t1": "IRMAA tier 1",
    "aca_cliff": "ACA cliff",
    "niit": "NIIT threshold",
}
LINE_COLORS: dict[str, str] = {
    "top_12": "#22c55e",
    "top_22": "#eab308",
    "top_24": "#f97316",
    "ltcg_zero": "#14b8a6",
    "irmaa_t1": "#ef4444",
    "aca_cliff": "#a855f7",
    "niit": "#64748b",
}
_FIXED = ("Fixed income", "#94a3b8")
_FORCED = ("Forced exercise", "#7c3aed")
_DISC = ("Discretionary exercise", "#a78bfa")
_CONV = ("Planned conversion", "#34d399")


# ---------------------------------------------------------------------------
# Pure helpers -- testable without Streamlit
# ---------------------------------------------------------------------------


def default_year(result: IncomeControlResult) -> int:
    """First year with any crossed line, else the base year."""
    for row in result.years:
        if row.crossed_lines:
            return row.year
    return result.window_start


def tightest_first(row: IncomeControlYear) -> list[tuple[str, float]]:
    """Applicable lines as (key, room), smallest room first (crossed lines lead)."""
    rooms = [(key, room) for key, room in row.rooms.items() if room is not None]
    return sorted(rooms, key=lambda kr: (kr[1], LINE_KEYS.index(kr[0])))


def chart_layers(result: IncomeControlResult) -> list[tuple[str, list[float], str]]:
    """Stacked-bar layers at FULL-YEAR values (done + remaining); the forced layer is
    dropped when no year has forced exercise."""
    rows = result.years
    forced = [r.full_year_of("forced_exercise", r.forced_exercise) for r in rows]
    disc = [r.full_year_of("discretionary_exercise", r.discretionary_exercise) for r in rows]
    conv = [r.full_year_of("conversion", r.planned_conversion) for r in rows]
    layers: list[tuple[str, list[float], str]] = [
        (_FIXED[0], [r.stack_fixed_income for r in rows], _FIXED[1]),
    ]
    if any(forced):
        layers.append((_FORCED[0], forced, _FORCED[1]))
    layers.append((_DISC[0], disc, _DISC[1]))
    layers.append((_CONV[0], conv, _CONV[1]))
    return layers


def line_heights(result: IncomeControlResult, key: str) -> list[float | None]:
    """Height each year's bar would have to reach to touch ``key``: total + room."""
    heights: list[float | None] = []
    for row in result.years:
        room = row.rooms.get(key)
        heights.append(None if room is None else row.total_income + room)
    return heights


def _binding_name(row: IncomeControlYear) -> str:
    """Display name of the binding line, or a dash."""
    return LINE_LABELS[row.binding_line] if row.binding_line else "-"


def _ages_text(row: IncomeControlYear) -> str:
    """Known ages joined by " / " (a deceased person's slot is skipped)."""
    return " / ".join(str(age) for age in row.ages if age is not None)


_HALF_CENT = 0.005  # amounts below this display as $0
HARVEST_COLUMN = "0% LTCG harvest"
HARVEST_USED_BY_CONVERSION = "This year's planned conversion already uses the 0% LTCG room."
HARVEST_ENTER_BASIS = (
    "Enter your brokerage cost basis in Profile to cap this at your embedded gain."
)
HARVEST_NOT_ADDITIVE = "Years are sized on their own; don't add harvests across years."
_ROOM_USED_UP = 1.0  # $1 matches the engine's search tolerance for "no room left"
HARVEST_PHRASES = {
    "0% LTCG": "the top of the 0% LTCG bracket",
    "Social Security tax": "the point where more Social Security becomes taxable",
    "Senior deduction phase-out": "the point where the senior deduction starts phasing out",
    "capital loss offset": "the point where gains start using up this year's capital-loss deduction",
    "ACA cliff": "the ACA subsidy cliff",
    "IRMAA tier 1": "IRMAA tier 1 (Medicare surcharge)",
    "NIIT": "the 3.8% NIIT threshold",
    "embedded gain": "your unrealized gain in the brokerage account",
}


def harvest_dollars(amount: float) -> str:
    """A harvest amount floored to whole dollars, so the display never exceeds the engine's."""
    return fmt_dollars(math.floor(amount))


def harvest_text(harvest: HarvestSizing) -> str:
    """Detail line: amount and the plain-language constraint that limited it."""
    phrase = HARVEST_PHRASES.get(harvest.binding, harvest.binding)
    return f"0% LTCG harvest: up to {harvest_dollars(harvest.amount)} — stops at {phrase}"


def _room_used_by_conversion(row: IncomeControlYear, harvest: HarvestSizing) -> bool:
    """True iff the planned conversion itself consumed positive 0% LTCG room.

    Reads the engine's room with the conversion removed and the year re-priced
    (``row.ltcg_room_without_conversion``): if that room is positive, the
    conversion used up room that existed; if not, fixed income had already
    filled the bracket and the conversion is not the cause.
    """
    room = row.rooms.get("ltcg_zero")
    before = row.ltcg_room_without_conversion
    return (
        harvest.amount < _HALF_CENT
        and room is not None
        and room <= _ROOM_USED_UP
        and before is not None
        and before > _ROOM_USED_UP
    )


def harvest_notes(row: IncomeControlYear) -> list[str]:
    """Captions under the harvest line, only those that apply; none without a harvest."""
    harvest = row.harvest
    if harvest is None:
        return []
    notes: list[str] = []
    if _room_used_by_conversion(row, harvest):
        notes.append(HARVEST_USED_BY_CONVERSION)
    if not harvest.basis_known:
        notes.append(HARVEST_ENTER_BASIS)
    return notes


ROTH_COLUMN = "Roth contribution"
ROTH_CAPTION = (
    "Roth conversions have no income limit. A backdoor Roth is affected by the pro-rata "
    "rule when pre-tax IRA balances exist; see Roth Eligibility."
)
# Neither Roth nor nondeductible traditional IRA contributions are recorded, so
# the room can overstate what is left; say so next to the Roth figures.
ROTH_UNRECORDED_CAPTION = (
    "Assumes no Roth or nondeductible traditional IRA contributions this year "
    "beyond the deductible IRA amount recorded; subtract any you've made."
)
SE_WAGE_BASE_CAPTION = (
    "Self-employment compensation uses an estimated Social Security wage base for this year."
)
_PERSON_NAMES = {"you": "You", "spouse": "Spouse"}


def roth_person_text(person: PersonRothContribution) -> str:
    """One person's direct Roth allowance, with the reason when it is $0."""
    name = _PERSON_NAMES[person.person]
    if person.allowed > 0 and person.spousal:
        # MFJ spousal IRA: the amount comes from the couple's remaining compensation.
        return f"{name} {fmt_dollars(person.allowed)} (spousal IRA, joint compensation)"
    if person.allowed > 0:
        return f"{name} {fmt_dollars(person.allowed)}"
    return f"{name} $0 ({person.reason})"


def roth_room_text(roth: RothContributionYear) -> tuple[str, bool]:
    """(room line, crossed): MAGI left before the phase-out starts, or how far inside it.
    Years whose phase-out range is a CPI estimate say "(estimated)"."""
    room = roth.room_to_phaseout
    label = "Roth phase-out (estimated)" if roth.estimated else "Roth phase-out"
    if room < 0:
        return f"{label}: MAGI over the start by {fmt_dollars(-room)}", True
    return f"{label}: {fmt_dollars(room)} left before it starts", False


def roth_cell(roth: RothContributionYear | None) -> str:
    """All-years table cell: each person's allowance, or a dash on hand-built rows."""
    if roth is None:
        return "-"
    cell = " / ".join(roth_person_text(p) for p in roth.persons)
    if roth.estimated:
        cell += " (estimated)"
    if roth.se_wage_base_estimated:
        cell += " (SE wage base estimated)"
    return cell


def table_rows(result: IncomeControlResult) -> list[dict[str, object]]:
    """One display row per year for the all-years table."""
    out: list[dict[str, object]] = []
    for row in result.years:
        # Fixed income: see IncomeControlYear.display_fixed_income.
        entry: dict[str, object] = {
            "Year": row.year,
            "Ages": _ages_text(row),
            "Fixed income": fmt_dollars(row.display_fixed_income),
            "Forced exercise": fmt_dollars(
                row.full_year_of("forced_exercise", row.forced_exercise)
            ),
            "Discretionary exercise": fmt_dollars(
                row.full_year_of("discretionary_exercise", row.discretionary_exercise)
            ),
            "Planned conversion": fmt_dollars(
                row.full_year_of("conversion", row.planned_conversion)
            ),
            "Total income": fmt_dollars(row.total_income),
        }
        for key in LINE_KEYS:
            room = row.rooms[key]
            entry[LINE_LABELS[key]] = "n/a" if room is None else fmt_dollars(room)
        entry[HARVEST_COLUMN] = "-" if row.harvest is None else harvest_dollars(row.harvest.amount)
        entry["Binding line"] = _binding_name(row)
        entry[ROTH_COLUMN] = roth_cell(row.roth_contribution)
        out.append(entry)
    return out


def _hover_text(row: IncomeControlYear) -> str:
    """Hover text naming the binding and crossed lines."""
    crossed = ", ".join(LINE_LABELS[k] for k in row.crossed_lines) or "none"
    return f"Binding: {_binding_name(row)}<br>Crossed: {crossed}"


def build_figure(result: IncomeControlResult) -> go.Figure:
    """Stacked income bars per year with a dashed step line per applicable limit."""
    years = [r.year for r in result.years]
    hover = [_hover_text(r) for r in result.years]
    fig = go.Figure()
    for name, values, color in chart_layers(result):
        fig.add_trace(
            go.Bar(
                x=years,
                y=values,
                name=name,
                marker_color=color,
                hovertext=hover,
                hovertemplate=f"{name}: $%{{y:,.0f}}<br>%{{hovertext}}<extra></extra>",
            )
        )
    for key in LINE_KEYS:
        heights = line_heights(result, key)
        if all(h is None for h in heights):
            continue
        fig.add_trace(
            go.Scatter(
                x=years,
                y=heights,
                name=LINE_LABELS[key],
                mode="lines",
                line={"color": LINE_COLORS[key], "dash": "dash", "shape": "hv", "width": 2},
                hovertemplate=f"{LINE_LABELS[key]}: $%{{y:,.0f}}<extra></extra>",
            )
        )
    fig.update_layout(
        barmode="stack",
        xaxis_title="Year",
        yaxis_title="Income vs. line height ($)",
        yaxis_tickformat=DOLLAR_TICKFORMAT,
        yaxis_tickformatstops=DOLLAR_TICKFORMATSTOPS,
        height=450,
        legend={"orientation": "h", "yanchor": "bottom", "y": 1.02},
    )
    fig.update_xaxes(type="category")
    return fig


# ---------------------------------------------------------------------------
# Render
# ---------------------------------------------------------------------------


_COLUMNS_FULL = ["Line", "So far", "Remaining", "Full year", "Note"]
_COLUMNS_PLAIN = ["Line", "Full year"]  # forecast-only rows: no Note column
_ALWAYS_SHOWN = frozenset({"social_security", "rmd", "discretionary_exercise", "conversion"})
MAGI_ONLY_COLOR = "#94a3b8"
ABOVE_PLAN_COLOR = "#f59e0b"
_NOTE_MAGI_ONLY = "MAGI-only"
_NOTE_ABOVE_PLAN = "above plan"  # follows the dollar amount: "$10,000 above plan"
SOCIAL_SECURITY_NOTE = "Social Security: gross benefit; only part is taxable."
TOGGLE_CAPTION = "Turn on Include this year's actuals in the sidebar to see what's done so far."


NO_ACTUALS_CAPTION = (
    "No actuals recorded for this year yet. "
    "Add them on This Year's Income to see what's done so far."
)


def _hidden(line: StackLine) -> bool:
    """Hidden iff done == 0 and full_year == 0 and key not in _ALWAYS_SHOWN."""
    return (
        abs(line.done) < _HALF_CENT
        and abs(line.full_year) < _HALF_CENT
        and line.key not in _ALWAYS_SHOWN
    )


def _note(line: StackLine) -> str:
    if line.magi_only:
        return _NOTE_MAGI_ONLY
    if line.above_plan > 0:
        return f"{fmt_dollars(line.above_plan)} {_NOTE_ABOVE_PLAN}"
    return ""


def stack_table(row: IncomeControlYear, *, with_actuals: bool) -> pd.DataFrame:
    """Display rows for the detail panel's stack; formatting only."""
    records: list[dict[str, str]] = []
    for line in row.stack_lines:
        if _hidden(line):
            continue
        record = {"Line": line.label}
        if with_actuals:
            record["So far"] = fmt_dollars(line.done)
            record["Remaining"] = fmt_dollars(line.remaining)
        record["Full year"] = fmt_dollars(line.full_year)
        if with_actuals:
            record["Note"] = _note(line)
        records.append(record)
    return pd.DataFrame(records, columns=_COLUMNS_FULL if with_actuals else _COLUMNS_PLAIN)


def _note_css(column: pd.Series) -> list[str]:
    # Keyed on the note-text constants that _note produces.
    return [
        f"color: {MAGI_ONLY_COLOR}"
        if note == _NOTE_MAGI_ONLY
        else f"color: {ABOVE_PLAN_COLOR}"
        if note.endswith(_NOTE_ABOVE_PLAN)
        else ""
        for note in column
    ]


def styled_stack(table: pd.DataFrame) -> Styler | pd.DataFrame:
    """Grey the MAGI-only notes and amber the above-plan notes. Tables without a Note
    column, or an environment where Styler cannot import jinja2, get the plain table."""
    if "Note" not in table.columns:
        return table
    try:
        return table.style.apply(_note_css, subset=["Note"])
    except (ImportError, AttributeError):
        # pandas raises AttributeError("The '.style' accessor requires jinja2") when absent.
        return table


def _stack_caption(
    row: IncomeControlYear, *, is_base: bool, snapshot_date: str, toggle_on: bool
) -> str | None:
    if row.has_actuals:
        return (
            f"So far = actuals as of {snapshot_date}."
            if snapshot_date
            else "So far = actuals to date."
        )
    if not is_base:
        return None
    return NO_ACTUALS_CAPTION if toggle_on else TOGGLE_CAPTION


def _binding_note(row: IncomeControlYear) -> str:
    """One-line caption naming the tightest line, or why there is none."""
    if row.binding_line:
        return f"Tightest line: {LINE_LABELS[row.binding_line]}."
    if row.crossed_lines:
        return "Every applicable line is already crossed."
    return "No line applies this year."


def _heading(row: IncomeControlYear) -> str:
    """Detail heading: bold year plus ages, or a dash when no age is known."""
    return f"**{row.year}** · {f'age {_ages_text(row)}' if _ages_text(row) else '-'}"


def _render_detail(row: IncomeControlYear, *, is_base: bool, snapshot_date: str) -> None:
    """Two-column detail: income stack on the left, rooms under each line on the right."""
    left, right = st.columns(2)
    with left:
        st.markdown(_heading(row))
        table = stack_table(row, with_actuals=row.has_actuals)
        st.dataframe(styled_stack(table), hide_index=True, width="stretch")
        st.markdown(md_dollars(f"**Total: {fmt_dollars(row.total_income)}**"))
        if row.has_actuals and row.magi_only_total:
            st.caption(md_dollars(f"Of which MAGI-only: {fmt_dollars(row.magi_only_total)}"))
        st.caption(SOCIAL_SECURITY_NOTE)
        caption = _stack_caption(
            row,
            is_base=is_base,
            snapshot_date=snapshot_date,
            toggle_on=bool(st.session_state.get("apply_ytd_to_projection", False)),
        )
        if caption:
            st.caption(caption)
    with right:
        for key, room in tightest_first(row):
            label = LINE_LABELS[key]
            if room < 0:
                st.markdown(md_dollars(f":red[{label}: over by {fmt_dollars(-room)}]"))
            else:
                st.markdown(md_dollars(f"{label}: {fmt_dollars(room)} left"))
        if row.harvest is not None:
            st.markdown(md_dollars(harvest_text(row.harvest)))
        st.caption(_binding_note(row))
        for note in harvest_notes(row):
            st.caption(md_dollars(note))
        _render_roth(row.roth_contribution)


def _render_roth(roth: RothContributionYear | None) -> None:
    """Direct Roth IRA contribution per person, the phase-out room, and the caption."""
    if roth is None:
        return
    st.markdown("**Roth IRA contribution (direct)**")
    for person in roth.persons:
        st.markdown(md_dollars(roth_person_text(person)))
    text, crossed = roth_room_text(roth)
    st.markdown(md_dollars(f":red[{text}]" if crossed else text))
    if roth.se_wage_base_estimated:
        st.caption(SE_WAGE_BASE_CAPTION)
    st.caption(ROTH_UNRECORDED_CAPTION)
    st.caption(ROTH_CAPTION)


def render(hh: Household) -> None:
    render_page_header("control")
    show_exercise_warnings(hh)
    plan, ytd, nii, plan_label = active_plan(hh)
    snapshot_date = ytd.snapshot_date if ytd is not None else ""
    result = build_income_control(
        hh,
        plan,
        plan_label=plan_label,
        ytd=ytd,
        net_inv_income=float(nii),
        exercised=exercised_this_year(hh),
    )
    st.caption(f"Room left under each line after {result.plan_label}")
    if not result.years:
        st.info("No years in the decision window for this household.")
        return
    st.caption(f"Decision window {result.window_start}–{result.window_end}")

    st.plotly_chart(build_figure(result), width="stretch")

    years = [row.year for row in result.years]
    if st.session_state.get(PICKER_KEY) not in years:
        st.session_state[PICKER_KEY] = default_year(result)
    if hasattr(st, "segmented_control"):
        picked = st.segmented_control("Year", years, key=PICKER_KEY, selection_mode="single")
    else:  # older Streamlit (e.g. the stlite bundle) has no segmented_control
        picked = st.radio("Year", years, horizontal=True, key=PICKER_KEY)
    year = picked if picked in years else default_year(result)
    picked_row = next(row for row in result.years if row.year == year)
    _render_detail(
        picked_row, is_base=picked_row.year == result.window_start, snapshot_date=snapshot_date
    )

    with st.expander("All years (table)", expanded=False):
        st.dataframe(pd.DataFrame(table_rows(result)), hide_index=True, width="stretch")
        st.caption(f"{ROTH_COLUMN}: {ROTH_UNRECORDED_CAPTION}")
        if any(row.harvest is not None for row in result.years):
            st.caption(md_dollars(HARVEST_NOT_ADDITIVE))
