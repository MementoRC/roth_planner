import copy
import math
from datetime import date

import pandas as pd
import streamlit as st

from engine.data_bridge_browser import is_pyodide
from engine.pdf_ledger import (
    check_statement_takebacks,
    load_ledger,
    owner_statement_amounts,
    rederive_ordinary_dividends,
    settle_statement_overrides,
    statement_amounts_by_owner,
    take_over_statement_fields,
)
from engine.tax import LTCG_RATES_MFJ
from models.household import Household
from models.ytd_income import (
    HOUSEHOLD,
    MANUAL_HOUSEHOLD_FIELDS,
    STATEMENT_OVERRIDE_FIELDS,
    YTD_OWNERS,
    YTDSnapshot,
    manual_key,
    split_manual_key,
    sum_income_events,
)
from views._format import fmt_dollars, fmt_pct, owner_possessive
from views._shared import operator_slot
from views.ytd_drafts import (
    DRAFT_KEY,
    DRAFT_META_KEY,
    FIELD_LABELS,
    FLOAT_FIELDS,
    OWNER_LABELS,
    commit_drafts,
    describe_keys,
    household_entry_warnings,
    prefill_from_statements,
    put_draft,
    reconcile_drafts,
    shown,
)
from views.ytd_income._partials._event_log import render_event_log_partial

OWNER_WIDGET_KEY = "ytd_manual_owner"
# Non-widget mirror of the toggle, so the choice survives leaving the page.
OWNER_CHOICE_KEY = "ytd_manual_owner_choice"
_SAVED_FLASH_KEY = "_ytd_manual_saved"
_STALE_FLASH_KEY = "_ytd_manual_stale"
_MOVED_FLASH_KEY = "_ytd_manual_moved"
_HOUSEHOLD_WARN_KEY = "_ytd_manual_household_warn"
# Set each render for _number: the read-only "From statements" caption per field
# for the selected owner.
_STATEMENT_NOTES_KEY = "_ytd_manual_statement_notes"
# Set each render for _number: the selected owner's overridden fields.
_OVERRIDDEN_KEY = "_ytd_manual_overridden"
# Non-widget: manual keys whose box takes over the statement amount on Save
# ("Update from statements" or the per-field tick). Cleared by Save/Discard.
TAKEOVER_KEY = "ytd_draft_takeover"
_RETAKE_FLASH_KEY = "_ytd_manual_retaken"
# Per-person fields this form edits: every one is saved to the selected person.
# nqo_exercise_ytd is per-person too but is deliberately import-only (it is
# already inside W-2 wages).
_PAYCHECK_FIELDS = ("wages_ytd", "federal_withholding_ytd", "qualified_dividends_ytd")
_FORM_OWNED_FIELDS = (*_PAYCHECK_FIELDS, *MANUAL_HOUSEHOLD_FIELDS)


def _mark_manual_entry_explicit() -> None:
    """``on_change`` callback for the checkbox below -- records that the user
    touched this control directly, so a later successful sync/scan/import
    knows not to override their choice (see
    ``views._shared.auto_deselect_manual_entry``).
    """
    st.session_state["ytd_manual_entry_explicit"] = True


def _widget_key(key: str) -> str:
    return "ytd_w_" + key.replace(".", "_")


def _as_of_key(owner: str) -> str:
    return f"ytd_manual_as_of_{owner}"


def _note_key(owner: str) -> str:
    return f"ytd_manual_note_{owner}"


def _iso_date(value: object) -> str:
    return value.isoformat() if isinstance(value, date) else date.today().isoformat()


def _clean_note(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _owner_choices(hh: Household) -> list[str]:
    # Mirrors the event log's Whose selector (_event_log.py:25).
    # "household" is a read-only view of the household bucket (joint accounts,
    # pre-upgrade household entries); a Single filer has no one to share with.
    return ["you"] if hh.filing_status == "Single" else ["you", "spouse", HOUSEHOLD]


def _save_operator(hh: Household, owner: str) -> str:
    """The slot whose save may move a household entry out.

    With the Whose selector hidden (Single filer) the form writes to *owner*
    whatever the instance operator is, so that save counts as the operator's.
    """
    return owner if len(_owner_choices(hh)) == 1 else operator_slot()


def _default_owner(hh: Household) -> str:
    choices = _owner_choices(hh)
    owner = operator_slot()
    return owner if owner in choices else choices[0]


def _saved_snapshot() -> YTDSnapshot:
    return st.session_state.get("ytd_snapshot") or YTDSnapshot()


# --- callbacks: run BEFORE the script on the next rerun ----------------------


def _on_value_edit(key: str) -> None:
    value = float(st.session_state[_widget_key(key)])
    entry = (st.session_state.get(DRAFT_KEY) or {}).get(key)
    # The widget shows a cent-precise draft (a statement prefill) rounded to its
    # format; an unchanged box keeps the precise draft.
    if (
        isinstance(entry, dict)
        and isinstance(entry.get("value"), (int, float))
        and abs(shown(split_manual_key(key)[1], float(entry["value"])) - value) < 0.005
    ):
        return
    st.session_state[DRAFT_KEY] = put_draft(
        st.session_state.get(DRAFT_KEY), key, value, _saved_snapshot()
    )


def _on_meta_edit(owner: str) -> None:
    meta = {o: dict(m) for o, m in (st.session_state.get(DRAFT_META_KEY) or {}).items()}
    meta[owner] = {
        "as_of": _iso_date(st.session_state.get(_as_of_key(owner))),
        "note": _clean_note(st.session_state.get(_note_key(owner))),
    }
    st.session_state[DRAFT_META_KEY] = meta


def _on_owner_change() -> None:
    st.session_state[OWNER_CHOICE_KEY] = st.session_state[OWNER_WIDGET_KEY]


def _takeover_widget_key(key: str) -> str:
    return "ytd_takeover_" + key.replace(".", "_")


def _revert_key(key: str) -> str:
    return "ytd_revert_" + key.replace(".", "_")


def _takeovers() -> set[str]:
    """Manual keys whose box replaces the statement amount on Save (well-formed only)."""
    raw = st.session_state.get(TAKEOVER_KEY)
    if not isinstance(raw, (list, tuple, set)):
        return set()
    out = set()
    for key in raw:
        try:
            owner, field_name = split_manual_key(key)
        except (TypeError, ValueError, AttributeError):
            continue
        if owner in YTD_OWNERS and field_name in STATEMENT_OVERRIDE_FIELDS:
            out.add(key)
    return out


def _update_from_statements(owner: str) -> None:
    """Pre-fill *owner*'s boxes with the figures their statements give (drafts only)."""
    ytd = _saved_snapshot()
    if not ytd.by_owner:
        return  # the render attributes the snapshot first; nothing to pre-fill yet
    prefill = prefill_from_statements(ytd, _form_amounts(load_ledger(), ytd), owner)
    drafts = st.session_state.get(DRAFT_KEY)
    for key, value in prefill.items():
        drafts = put_draft(drafts, key, value, ytd, precise=True)
    st.session_state[DRAFT_KEY] = drafts or {}
    st.session_state[TAKEOVER_KEY] = sorted(_takeovers() | set(prefill))


def _on_takeover_toggle(key: str) -> None:
    keys = _takeovers()
    if st.session_state.get(_takeover_widget_key(key)):
        keys.add(key)
    else:
        keys.discard(key)
        # A pre-filled box holds the statement amount: kept as a plain edit it
        # would be counted twice, so its unsaved edit is discarded.
        drafts = dict(st.session_state.get(DRAFT_KEY) or {})
        drafts.pop(key, None)
        st.session_state[DRAFT_KEY] = drafts
    st.session_state[TAKEOVER_KEY] = sorted(keys)


def _revert(key: str) -> None:
    """Clear *key*'s statement override and its hand figure: the statement counts again."""
    owner, field_name = split_manual_key(key)
    ytd = copy.deepcopy(_saved_snapshot())
    if f"{owner}.{field_name}" not in ytd.statement_overrides:
        return
    ytd.clear_statement_override(owner, field_name)
    st.session_state["ytd_snapshot"] = ytd.with_snapshot_date()
    drafts = dict(st.session_state.get(DRAFT_KEY) or {})
    drafts.pop(key, None)
    st.session_state[DRAFT_KEY] = drafts
    st.session_state[TAKEOVER_KEY] = sorted(_takeovers() - {key})


def _form_amounts(ledger: dict, ytd: YTDSnapshot) -> dict[str, dict[str, float]]:
    """Each person's statement amount per field (engine.pdf_ledger.statement_amount,
    the one source for display, pre-fill and override) plus the joint rows."""
    amounts = owner_statement_amounts(ledger, ytd)
    for field_name, parts in statement_amounts_by_owner(ledger, ytd).items():
        if parts.get(HOUSEHOLD):
            amounts.setdefault(field_name, {})[HOUSEHOLD] = parts[HOUSEHOLD]
    return amounts


def _rendered_keys(owner: str) -> list[str]:
    return [manual_key(f, owner) for f in _FORM_OWNED_FIELDS]


def _apply_takeovers(
    before: YTDSnapshot, committed: YTDSnapshot, takeover: set[str], ledger: dict
) -> list[str]:
    """Record each taken-over field as an override; returns take-back notices.

    The prior hand figure of each field is read from *before* (the snapshot
    as it was before this Save wrote the typed figures).
    """
    meta = st.session_state.get(DRAFT_META_KEY) or {}
    for owner in YTD_OWNERS:
        fields = sorted(split_manual_key(k)[1] for k in takeover if split_manual_key(k)[0] == owner)
        if fields:
            as_of = (meta.get(owner) or {}).get("as_of") or date.today().isoformat()
            prior = {f: before.owner_value(owner, f) if before.by_owner else 0.0 for f in fields}
            take_over_statement_fields(
                committed, ledger, owner, fields, as_of=as_of, prior_hand=prior
            )
    # No share refresh here: the bucket was not re-derived by this Save.
    return check_statement_takebacks(committed, ledger)


def _save(owner: str, operator: str, single: bool = False) -> None:
    # Sweep the rendered widgets as well: an edit and the Save click can reach
    # the server in the same rerun, and callback order is not guaranteed.
    for key in _rendered_keys(owner):
        if _widget_key(key) in st.session_state:
            _on_value_edit(key)
    if _as_of_key(owner) in st.session_state:
        _on_meta_edit(owner)
    ytd = _saved_snapshot()
    live, stale = reconcile_drafts(st.session_state.get(DRAFT_KEY), ytd)
    # The Household view is read-only: a stray household draft is never committed.
    live = {k: v for k, v in live.items() if split_manual_key(k)[0] != HOUSEHOLD}
    takeover = _takeovers() - set(stale)
    # Editing an overridden field re-dates the override with the entry's as-of,
    # so a statement older than the edit cannot take it back.
    takeover |= {k for k in live if k in ytd.statement_overrides}
    dropped: list[str] = []
    if single:
        # Whose selector hidden (Single filer): only the shown slot is committed.
        # Drafts retained for the other slot (filing status changed mid-entry) are
        # discarded, never saved unseen into a slot the form no longer shows.
        dropped = [k for k in live if split_manual_key(k)[0] != owner]
        live = {k: v for k, v in live.items() if k not in dropped}
        takeover = {k for k in takeover if split_manual_key(k)[0] == owner}
    moved: list[str] = []
    warned: list[str] = []
    retaken: list[str] = []
    if live or takeover:
        committed = commit_drafts(
            ytd,
            live,
            st.session_state.get(DRAFT_META_KEY) or {},
            current_owner=owner,
            today=date.today().isoformat(),
            operator=operator,
        )
        if committed is ytd:
            committed = copy.deepcopy(ytd)  # never edit the saved snapshot in place
        committed.with_snapshot_date()
        qualified = any(split_manual_key(k)[1] == "qualified_dividends_ytd" for k in live)
        ledger = load_ledger() if qualified or takeover or committed.statement_overrides else {}
        if qualified:
            # The statement's ordinary part was split before this qualified amount existed.
            rederive_ordinary_dividends(committed, ledger)
            # The re-split wrote the bucket's ordinary part: refresh that share only.
            retaken = settle_statement_overrides(
                committed, ledger, fields=("ordinary_dividends_ytd",)
            )
        if takeover or committed.statement_overrides:
            retaken += _apply_takeovers(ytd, committed, takeover, ledger)
        st.session_state["ytd_snapshot"] = committed
        warned = household_entry_warnings(committed, live, joint=not single)
    if dropped:
        moved.append(
            "Discarded unsaved edits for the other person (filing status is now Single): "
            + "; ".join(describe_keys(dropped))
        )
    st.session_state[_MOVED_FLASH_KEY] = moved + retaken
    st.session_state[_HOUSEHOLD_WARN_KEY] = warned
    st.session_state.pop(DRAFT_KEY, None)
    st.session_state.pop(DRAFT_META_KEY, None)
    st.session_state.pop(TAKEOVER_KEY, None)
    st.session_state[_SAVED_FLASH_KEY] = True
    st.session_state[_STALE_FLASH_KEY] = stale


def _discard() -> None:
    st.session_state.pop(DRAFT_KEY, None)
    st.session_state.pop(DRAFT_META_KEY, None)
    st.session_state.pop(TAKEOVER_KEY, None)


# --- rendering ---------------------------------------------------------------


def _select_owner(hh: Household) -> str:
    choices = _owner_choices(hh)
    default = _default_owner(hh)
    if len(choices) == 1:
        return default
    chosen = st.session_state.get(OWNER_CHOICE_KEY)
    st.session_state[OWNER_WIDGET_KEY] = chosen if chosen in choices else default
    picked = st.radio(
        "Whose numbers?",
        choices,
        format_func=OWNER_LABELS.__getitem__,
        horizontal=True,
        key=OWNER_WIDGET_KEY,
        on_change=_on_owner_change,
        help="Figures are kept per person. Household is for joint accounts and older "
        "household entries. Statement amounts are listed read-only under each field "
        "and counted in the totals.",
    )
    return picked if picked in choices else default


def _number(
    label: str,
    key: str,
    saved: float,
    drafts: dict,
    *,
    step: float,
    help: str | None = None,  # noqa: A002 -- matches st.number_input; an AST test reads it
    min_value: float | None = None,
) -> None:
    """A manual-entry number input whose value lives in the drafts.

    Re-seeded before creation on every run, from the draft or else the saved
    value -- that is what restores it after Streamlit drops an unrendered
    widget's state, and what keeps it from showing a value an import replaced.
    """
    field_name = split_manual_key(key)[1]
    if not math.isfinite(saved):
        st.warning(f"The saved {label} is not a valid number; it is shown as 0.")
    entry = drafts.get(key)
    value = entry["value"] if entry else shown(field_name, saved)
    is_float = field_name in FLOAT_FIELDS
    st.session_state[_widget_key(key)] = float(value) if is_float else int(value)
    st.number_input(
        label,
        key=_widget_key(key),
        step=float(step) if is_float else int(step),
        format="%.2f" if is_float else "%d",
        min_value=min_value,
        help=help,
        on_change=_on_value_edit,
        args=(key,),
    )
    note = (st.session_state.get(_STATEMENT_NOTES_KEY) or {}).get(field_name)
    if note:
        st.caption(note)
    _render_override_control(key, bool(note))


def _render_override_control(key: str, has_statement: bool) -> None:
    """ "Revert to statements" under an overridden field, else the takeover tick."""
    field_name = split_manual_key(key)[1]
    if field_name in (st.session_state.get(_OVERRIDDEN_KEY) or ()):
        st.button(
            "Revert to statements",
            key=_revert_key(key),
            on_click=_revert,
            args=(key,),
            help="Clear your figure for this field; the statement amount counts again.",
        )
    elif has_statement and field_name in STATEMENT_OVERRIDE_FIELDS:
        st.session_state[_takeover_widget_key(key)] = key in _takeovers()
        st.checkbox(
            "Use my figure instead of statements",
            key=_takeover_widget_key(key),
            on_change=_on_takeover_toggle,
            args=(key,),
            help="On Save, the figure in the box replaces this person's statement amount "
            "for this field. A statement dated after the As-of date takes it back. "
            "Unticking discards this box's unsaved edit.",
        )


def _dollars_md(value: float) -> str:
    # Escaped: two bare "$" in one markdown string render as LaTeX.
    return fmt_dollars(value).replace("$", "\\$")


def _statement_notes(
    amounts: dict[str, dict[str, float]], owner: str, ytd: YTDSnapshot | None = None
) -> dict[str, str]:
    """ "From statements: $X" per field, for the statement rows *owner* holds.

    A field *owner* overrides says so: its statement amount is not counted.
    """
    notes = {
        f: f"From statements: {_dollars_md(parts[owner])}"
        for f, parts in amounts.items()
        if parts.get(owner)
    }
    for key, override in (ytd.statement_overrides if ytd else {}).items():
        who, f = split_manual_key(key)
        if who == owner:
            share = amounts.get(f, {}).get(owner, override.statement_share)
            notes[f] = f"From statements: {_dollars_md(share)} — overridden by your figure"
    return notes


def _overridden_fields(ytd: YTDSnapshot, owner: str) -> list[str]:
    return sorted(
        f for o, f in (split_manual_key(k) for k in ytd.statement_overrides) if o == owner
    )


def _breakdown_caption(ytd: YTDSnapshot, amounts: dict[str, dict[str, float]] | None = None) -> str:
    """Each field's household total and who holds it.

    A person's share includes the statement rows filed under them; "Household"
    is the rest of the bucket (joint accounts, sync, hand-entered household
    values). The totals are the snapshot's, unchanged.
    """
    amounts = amounts or {}
    parts = []
    for f in _FORM_OWNED_FIELDS:
        if f == "federal_withholding_ytd":
            # Redesign PR 1b: each person's total = base + UBS component.
            you, spouse = ytd.withholding_total("you"), ytd.withholding_total("spouse")
        else:
            you, spouse = ytd.owner_value("you", f), ytd.owner_value("spouse", f)
        household = ytd.household_value(f) if f in MANUAL_HOUSEHOLD_FIELDS else 0.0
        stmt = amounts.get(f, {})
        you_stmt, spouse_stmt = stmt.get("you", 0.0), stmt.get("spouse", 0.0)
        # An overridden statement share is not counted: the person's figure replaces it.
        you += 0.0 if f"you.{f}" in ytd.statement_overrides else you_stmt
        spouse += 0.0 if f"spouse.{f}" in ytd.statement_overrides else spouse_stmt
        household = round(household - you_stmt - spouse_stmt, 2)
        if f not in _PAYCHECK_FIELDS and not (you or spouse or household):
            continue
        shares = f"You {_dollars_md(you)} + Spouse {_dollars_md(spouse)}"
        if household:
            shares += f" + Household {_dollars_md(household)}"
        parts.append(f"{FIELD_LABELS[f]} {_dollars_md(you + spouse + household)} ({shares})")
    return "Household totals: " + " · ".join(parts)


def _mark_rows(ytd: YTDSnapshot) -> list[dict[str, str]]:
    rows = []
    for key, mark in sorted(ytd.manual_marks.items()):
        owner, field_name = split_manual_key(key)
        rows.append(
            {
                "Field": FIELD_LABELS.get(field_name, field_name),
                "Whose": OWNER_LABELS[owner],
                "Value": fmt_dollars(mark.value),
                "As of": mark.as_of,
                "Note": mark.note,
            }
        )
    return rows


def _render_draft_status(drafts: dict, stale: list[str]) -> None:
    if st.session_state.pop(_SAVED_FLASH_KEY, False) is True:
        st.success("Saved.")
    moved_notes = st.session_state.pop(_MOVED_FLASH_KEY, None)
    for note in moved_notes if isinstance(moved_notes, list) else []:
        st.info(note)
    warn_notes = st.session_state.pop(_HOUSEHOLD_WARN_KEY, None)
    for note in warn_notes if isinstance(warn_notes, list) else []:
        st.warning(note)
    flashed = st.session_state.pop(_STALE_FLASH_KEY, None)
    stale = stale + (flashed if isinstance(flashed, list) else [])
    if stale:
        st.warning(
            "These values changed since you started editing them (an import updated "
            "them), so your unsaved edits were discarded: " + "; ".join(describe_keys(stale)) + "."
        )
    if drafts:
        # The browser (stlite) build has no persistent storage: a reload loses
        # saved entries too, so "Save to keep them" would be a false promise there.
        keep = (
            "Click **Save entries** to apply them. In this browser version a full page "
            "reload also loses saved entries."
            if is_pyodide()
            else "Click **Save entries** to keep them."
        )
        st.warning(
            "You have unsaved changes: "
            + "; ".join(describe_keys(drafts))
            + ". They are kept while you move around the app, but a full page reload "
            "loses them. " + keep
        )


def _render_save_discard(owner: str, operator: str, drafts: dict, single: bool) -> None:
    save_col, discard_col = st.columns([1, 1])
    with save_col:
        st.button(
            "Save entries",
            type="primary",
            key="ytd_manual_save",
            on_click=_save,
            args=(owner, operator, single),
        )
    with discard_col:
        if drafts:
            st.button("Discard changes", key="ytd_manual_discard", on_click=_discard)


def render_manual_entry_partial(hh: Household) -> YTDSnapshot:
    manual = st.checkbox(
        "Manual entry",
        value=st.session_state.get("ytd_manual_entry", True),
        key="ytd_manual_entry",
        on_change=_mark_manual_entry_explicit,
    )

    # Get existing snapshot or create empty
    ytd: YTDSnapshot = st.session_state.get("ytd_snapshot", YTDSnapshot())
    ledger = load_ledger()
    # A statement newer than an override takes the field back (notice shown once).
    # Only a take-back here: the bucket was not re-derived, so shares stay.
    retaken = check_statement_takebacks(ytd, ledger) if ytd.statement_overrides else []
    amounts = _form_amounts(ledger, ytd)
    drafts, stale = reconcile_drafts(st.session_state.get(DRAFT_KEY), ytd)
    drafts = {k: v for k, v in drafts.items() if split_manual_key(k)[0] != HOUSEHOLD}
    st.session_state[DRAFT_KEY] = drafts
    if stale and TAKEOVER_KEY in st.session_state:
        st.session_state[TAKEOVER_KEY] = sorted(_takeovers() - set(stale))
    for note in retaken:
        st.info(note)

    if not manual:
        # Unsaved drafts stay reachable when manual entry is switched off
        # (e.g. auto-deselected by a sync): warn and offer Save / Discard.
        _render_draft_status(drafts, stale)
        if drafts:
            default = _default_owner(hh)
            _render_save_discard(
                default, _save_operator(hh, default), drafts, len(_owner_choices(hh)) == 1
            )
        return ytd

    owner = _select_owner(hh)
    if not ytd.by_owner:
        # Same migration the data bridge applies (bridge_import R5): a legacy
        # household total belongs to the instance operator.
        ytd = ytd.attribute_unowned(_default_owner(hh))
    multi = len(_owner_choices(hh)) > 1
    st.session_state[_STATEMENT_NOTES_KEY] = _statement_notes(amounts, owner, ytd)
    st.session_state[_OVERRIDDEN_KEY] = (
        _overridden_fields(ytd, owner) if owner in YTD_OWNERS else []
    )
    _render_draft_status(drafts, stale)
    if owner == HOUSEHOLD:
        _render_household_readonly(ytd, amounts)
    else:
        st.caption(
            "Boxes show hand-entered figures only; amounts from statements are listed under "
            "each field and are included in totals."
        )
        if multi:
            st.caption(
                f"Every figure below is {owner_possessive(OWNER_LABELS[owner], standalone=True)}. "
                "Each person's statement amounts are listed under the field, read-only."
            )
        if any(parts.get(owner) for parts in amounts.values()):
            st.button(
                "Update from statements",
                key=f"ytd_update_from_statements_{owner}",
                on_click=_update_from_statements,
                args=(owner,),
                help="Fill these boxes with the statement amounts, to correct them by hand. "
                "Nothing changes until Save; on Save each ticked field's figure replaces "
                "the statement amount instead of adding to it.",
            )
        _render_person_form(hh, ytd, owner, drafts, multi)
    return _render_tail(hh, ytd, amounts, multi)


def _render_household_readonly(ytd: YTDSnapshot, amounts: dict[str, dict[str, float]]) -> None:
    """The household bucket per field, display only: no inputs and no Save."""
    st.caption(
        "Household: figures not owned by one person, such as joint accounts and "
        "household entries made before figures were kept per person. This view is "
        "read-only; enter figures under You or Spouse."
    )
    rows = []
    for f in MANUAL_HOUSEHOLD_FIELDS:
        parts = amounts.get(f, {})
        total = round(ytd.household_value(f) - parts.get("you", 0.0) - parts.get("spouse", 0.0), 2)
        joint = round(parts.get(HOUSEHOLD, 0.0), 2)
        manual = round(total - joint, 2)
        mark = ytd.manual_marks.get(manual_key(f))
        has_manual_part = mark is not None and mark.value > 0
        if total or joint or manual:
            rows.append(
                {
                    "Field": FIELD_LABELS[f],
                    "Entered by hand": fmt_dollars(manual) if has_manual_part else "$0",
                    "Other (synced/earlier)": fmt_dollars(manual) if not has_manual_part else "$0",
                    "Joint statements": fmt_dollars(joint),
                    "Household": fmt_dollars(total),
                }
            )
    if rows:
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    else:
        st.caption("No household figures.")


def _render_person_form(
    hh: Household, ytd: YTDSnapshot, owner: str, drafts: dict, multi: bool
) -> None:
    meta = (st.session_state.get(DRAFT_META_KEY) or {}).get(owner, {})
    st.session_state[_as_of_key(owner)] = date.fromisoformat(
        meta.get("as_of") or date.today().isoformat()
    )
    st.session_state[_note_key(owner)] = meta.get("note", "")
    as_of_col, note_col = st.columns([1, 3])
    with as_of_col:
        st.date_input(
            "As of",
            key=_as_of_key(owner),
            max_value=date.today(),
            on_change=_on_meta_edit,
            args=(owner,),
            help="The date these figures are current to, such as the paystub date. "
            "An import only replaces a hand-entered value when its data is at "
            "least this recent.",
        )
    with note_col:
        st.text_input(
            "Source note (optional)",
            key=_note_key(owner),
            on_change=_on_meta_edit,
            args=(owner,),
            placeholder="e.g. paystub dated 9/30",
        )

    def own(f: str) -> str:
        return manual_key(f, owner)

    col1, col2, col3 = st.columns(3)
    with col1:
        _number(
            "Wages YTD", own("wages_ytd"), ytd.owner_value(owner, "wages_ytd"), drafts, step=5_000
        )
        _number(
            "1099-NEC / Self-Employment Income YTD",
            own("nec_income_ytd"),
            ytd.owner_value(owner, "nec_income_ytd"),
            drafts,
            step=1_000,
            help="Self-employment or contractor income year-to-date.",
        )
        _number(
            "Long-Term Capital Gains YTD",
            own("ltcg_ytd"),
            ytd.owner_value(owner, "ltcg_ytd"),
            drafts,
            step=10_000,
            help="From stop-loss triggers, mutual fund distributions, etc.",
        )
    with col2:
        _number(
            "Short-Term Capital Gains YTD",
            own("stcg_ytd"),
            ytd.owner_value(owner, "stcg_ytd"),
            drafts,
            step=5_000,
        )
        div_col1, div_col2 = st.columns(2)
        with div_col1:
            _number(
                "Qualified dividends YTD",
                own("qualified_dividends_ytd"),
                ytd.owner_value(owner, "qualified_dividends_ytd"),
                drafts,
                step=500,
                help=f"Taxed at LTCG rates ({fmt_pct(LTCG_RATES_MFJ[0], 0)}/{fmt_pct(LTCG_RATES_MFJ[1], 0)}/{fmt_pct(LTCG_RATES_MFJ[2], 0)}); counts toward MAGI but not ordinary brackets.",
            )
        with div_col2:
            _number(
                "Ordinary dividends YTD",
                own("ordinary_dividends_ytd"),
                ytd.owner_value(owner, "ordinary_dividends_ytd"),
                drafts,
                step=500,
                help="Taxed as ordinary income; stacks into brackets and SS taxation.",
            )
    with col3:
        _number(
            "Interest YTD",
            own("interest_ytd"),
            ytd.owner_value(owner, "interest_ytd"),
            drafts,
            step=1_000,
        )
        _number(
            "Tax-exempt (muni) interest YTD",
            own("tax_exempt_interest_ytd"),
            ytd.owner_value(owner, "tax_exempt_interest_ytd"),
            drafts,
            step=1_000,
            help="Muni bond interest — counts toward MAGI/IRMAA and SS provisional income, not ordinary brackets.",
        )
        _number(
            "Federal Tax Withheld YTD",
            own("federal_withholding_ytd"),
            ytd.owner_value(owner, "federal_withholding_ytd"),
            drafts,
            step=1_000,
            help="Paycheck (W-2) federal income tax withheld year-to-date; counts as "
            "'Already paid' toward safe-harbor. Withholding on option exercises from a "
            "UBS CSV is added on top automatically.",
        )
        ubs = ytd.ubs_withholding_by_owner.get(owner, 0.0)
        if ubs:
            st.caption(
                f"+ {_dollars_md(ubs)} withheld on option exercises (UBS CSV, read-only) "
                f"= {_dollars_md(ytd.withholding_total(owner))} total"
            )
        _number(
            "Estimated tax payments YTD",
            own("estimated_payments_ytd"),
            ytd.owner_value(owner, "estimated_payments_ytd"),
            drafts,
            step=1_000,
            help="Quarterly estimated tax payments (Form 1040-ES) made year-to-date; counts as 'Already paid' toward safe-harbor.",
        )

    st.markdown("##### Above-the-line adjustments")
    st.caption(
        "These reduce MAGI (IRMAA/NIIT/ACA) AND ordinary bracket room — they lower AGI "
        "before either is computed."
    )
    atl_col1, atl_col2 = st.columns(2)
    with atl_col1:
        _number(
            "HSA contribution YTD",
            own("hsa_contribution_ytd"),
            ytd.owner_value(owner, "hsa_contribution_ytd"),
            drafts,
            step=500,
            min_value=0,
            help="Deductible HSA contribution (Form 8889). Above-the-line: lowers AGI/MAGI and widens bracket room.",
        )
    with atl_col2:
        _number(
            "Deductible IRA contribution YTD",
            own("deductible_ira_contribution_ytd"),
            ytd.owner_value(owner, "deductible_ira_contribution_ytd"),
            drafts,
            step=500,
            min_value=0,
            help="Deductible traditional-IRA contribution (Schedule 1). Above-the-line: lowers AGI/MAGI and widens bracket room.",
        )

    st.markdown("##### Crypto (from Koinly)")
    st.caption(
        "These numbers come from a Koinly tax report (short-term gains / "
        "long-term gains / income). Short-term gains and income are ordinary-rate "
        "and hit brackets + MAGI; long-term gains are preferential-rate (MAGI + NIIT, "
        "not brackets); income (staking/DeFi/airdrops) hits brackets + MAGI but not NIIT, "
        "except its lending-interest part, which is also subject to NIIT."
    )
    crypto_col1, crypto_col2, crypto_col3, crypto_col4 = st.columns(4)
    with crypto_col1:
        _number(
            "Crypto short-term gains YTD",
            own("crypto_stcg_ytd"),
            ytd.owner_value(owner, "crypto_stcg_ytd"),
            drafts,
            step=100,
            help="Koinly short-term capital gains. Ordinary-rate: hits brackets, MAGI, and NIIT.",
        )
    with crypto_col2:
        _number(
            "Crypto long-term gains YTD",
            own("crypto_ltcg_ytd"),
            ytd.owner_value(owner, "crypto_ltcg_ytd"),
            drafts,
            step=100,
            help="Koinly long-term capital gains. Preferential-rate: hits MAGI and NIIT but not ordinary brackets.",
        )
    with crypto_col3:
        _number(
            "Crypto income YTD (staking/DeFi)",
            own("crypto_income_ytd"),
            ytd.owner_value(owner, "crypto_income_ytd"),
            drafts,
            step=100,
            help="Koinly income report (staking, DeFi, airdrops). Ordinary income: hits brackets and MAGI.",
        )
    with crypto_col4:
        _number(
            "Of which: lending interest",
            own("crypto_interest_ytd"),
            ytd.owner_value(owner, "crypto_interest_ytd"),
            drafts,
            step=100,
            min_value=0.0,
            help="The Koinly 'Lending interest' part of crypto income. Already inside the "
            "crypto income figure (not added again); it also counts as net investment "
            "income for NIIT. Capped at crypto income.",
        )

    _render_save_discard(owner, _save_operator(hh, owner), drafts, not multi)


def _render_tail(
    hh: Household, ytd: YTDSnapshot, amounts: dict[str, dict[str, float]], multi: bool
) -> YTDSnapshot:
    if multi or any(ytd.household_value(f) for f in MANUAL_HOUSEHOLD_FIELDS):
        st.caption(_breakdown_caption(ytd, amounts))
    if ytd.manual_marks:
        st.markdown("##### Entered by hand")
        st.dataframe(pd.DataFrame(_mark_rows(ytd)), hide_index=True, width="stretch")
        st.caption(
            "Values not listed here came from an import or a statement. An import "
            "replaces a hand-entered value only when its data is at least as recent "
            "as that value's 'As of' date."
        )

    income_events = render_event_log_partial(hh, ytd)

    # Only events dated in the tax year count toward it (audit-1101 F-18).
    year = hh.base_year
    conversions_done = sum_income_events(
        income_events, kind="conversion", owner="you", tax_year=year
    )
    spouse_conversions_done = sum_income_events(
        income_events, kind="conversion", owner="spouse", tax_year=year
    )
    distributions_done = sum_income_events(income_events, kind="distribution", tax_year=year)

    # Overlay the event-log totals onto the previously-persisted snapshot
    # (audit-0805 C42): a fresh YTDSnapshot(...) here would drop every field
    # this form has no widget for (e.g. nqo_exercise_ytd). Field values are
    # written only by Save (redesign PR 1b).
    logged = {
        "ira_conversions_ytd": conversions_done,
        "spouse_ira_conversions_ytd": spouse_conversions_done,
        "ira_distributions_ytd": distributions_done,
        "income_events": income_events,
    }
    changed = any(getattr(ytd, name) != value for name, value in logged.items())
    ytd = ytd.overlay(tax_year=hh.base_year, manually_entered=True, **logged)
    # Only a real change is dated: re-dating on every render made merely
    # viewing the page clear the stale-data warning (audit-1101 F-16).
    if changed:
        ytd.with_snapshot_date()

    st.session_state.ytd_snapshot = ytd
    return ytd
