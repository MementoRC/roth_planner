"""Data-bridge import preview: what a file declares and what Apply would change.

Spec ``docs/superpowers/specs/2026-09-20-import-data-ownership-design.md`` §5,
stage 4. Renders an :class:`engine.bridge_import.ImportPlan` and collects the
user's choices, in the same script run as the Apply button beneath it, so
nothing is written until Apply is clicked.

The labels are the ones of :mod:`engine.bridge_direction`: absolute for a direct
merge (the ``you`` slot is "Your data", the ``your_*`` fields, exactly as
``Household`` stores it), viewer-relative when the file from the spouse's
planner was mirrored first ("Your data" / "Spouse data").
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import streamlit as st

from engine.bridge_direction import (
    SOURCE_LABELS,
    SPOUSE_COPY_OF_YOU_WARNING,
    exporter_label,
    slot_labels,
    warns_on_local_slot,
)
from engine.bridge_import import ImportPlan, SlotPlan

SLOT_ORDER: tuple[str, ...] = ("you", "spouse")
# A legacy v4 file cannot say whose data it holds, so its picker stays absolute.
_V4_ABSOLUTE_LABELS: dict[str, str] = {"you": "Your data", "spouse": "Spouse's data"}
SLOT_LABELS: dict[str, str] = _V4_ABSOLUTE_LABELS
_V4_SLOT_LABELS: dict[str, str] = {
    "spouse": "Spouse's slot",
    "you": "Your slot — restore my own backup",
}
# Long overwrite lists are truncated; the counts above them stay exact.
_MAX_LISTED = 12


def _fmt(value: Any) -> str:
    """A compact, human-readable rendering of one preview value."""
    if value is None:
        return "—"
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int | float):
        return f"{value:,.0f}" if abs(value) >= 1000 else f"{value:g}"
    text = str(value)
    return text if len(text) <= 60 else text[:57] + "…"


def _change_lines(writes: dict[str, tuple[Any, Any]]) -> list[str]:
    lines = [f"- `{k}`: {_fmt(old)} → {_fmt(new)}" for k, (old, new) in sorted(writes.items())]
    if len(lines) > _MAX_LISTED:
        hidden = len(lines) - _MAX_LISTED
        lines = [*lines[:_MAX_LISTED], f"- …and {hidden} more"]
    return lines


def v4_slot_key(token: str) -> str:
    """The v4 slot picker's widget key, one per uploaded file (*token* is its digest)."""
    return f"import_v4_slot|{token}"


def remember_key(token: str) -> str:
    """The "Remember this planner" checkbox's widget key, one per uploaded file."""
    return f"remember_planner|{token}"


def render_remember_choice(token: str) -> bool:
    """Opt-in to remembering a source that was only preselected; off unless ticked."""
    return bool(
        st.checkbox(
            "Remember this planner",
            value=False,
            key=remember_key(token),
            help="Next time a file from this planner is uploaded, preselect the source above.",
        )
    )


def render_double_count_warnings(warnings: Sequence[str]) -> None:
    """Non-blocking notes about statements that may be counted twice. Nothing is removed."""
    for text in warnings:
        st.warning(text)


def render_v4_slot_picker(token: str = "") -> str:
    """Absolute slot picker for a legacy v4 file, which cannot declare its own slot.

    Defaults to Spouse (the user's rule for legacy files); "Your slot" is how a
    user restores their own backup. Keyed per uploaded file (*token*), so
    replacing the file starts from the default whatever the browser resends.
    """
    st.caption(
        "This is an older (v4) file. It does not say whose data it holds, so "
        "choose the slot it lands in:"
    )
    choice = st.radio(
        "Import this file into",
        list(_V4_SLOT_LABELS),
        index=0,
        key=v4_slot_key(token),
        format_func=_V4_SLOT_LABELS.__getitem__,
    )
    return str(choice)


def source_key(token: str) -> str:
    """The source radio's widget key, one per uploaded file (*token* is its digest)."""
    return f"import_source|{token}"


def slot_key(slot: str, token: str, source: str | None) -> str:
    """A slot checkbox's widget key, one per (file, direction).

    Deleting a keyed widget's session value does not make the browser forget
    it: the same key is resent on the next run. A new file or a changed
    direction therefore needs NEW keys, so every widget starts at its default.
    """
    return f"import_slot_{slot}|{token}|{source}"


def render_source_picker(default: str, token: str = "") -> str:
    """ "This file is from:" for a v5 file; returns "own" or "spouse".

    *default* is the preselection (:func:`engine.bridge_direction.default_source`);
    the user can always change it.
    """
    options = list(SOURCE_LABELS)
    choice = st.radio(
        "This file is from:",
        options,
        index=options.index(default),
        key=source_key(token),
        format_func=SOURCE_LABELS.__getitem__,
    )
    return str(choice)


def slot_details_markdown(sp: SlotPlan) -> str:
    """The markdown for one slot's changes.

    Sections are separated by blank lines: a line right after a list item is
    a lazy continuation of that item, which merged the sections that follow
    into the last change ("300,000 Accounts: 1 incoming") and hid them.
    """
    if sp.flags_only:
        who = SLOT_LABELS.get(sp.slot, sp.slot)
        lines = [
            f"Only ignore decisions for {who} — accounts and figures are kept "
            f"({sp.flags_applied} statement row(s) here would be marked ignored)."
        ]
        if sp.flags_unmatched:
            lines.append(
                f"{sp.flags_unmatched} ignore decisions not applied: no matching statement here."
            )
        return "\n\n".join(lines)
    blocks: list[str] = []
    if sp.scalar_writes:
        blocks.append(
            "\n".join(
                [
                    f"**{len(sp.scalar_writes)} setting(s) would change:**",
                    *_change_lines(sp.scalar_writes),
                ]
            )
        )
    if sp.accounts_incoming or sp.accounts_replaced or sp.accounts_removed:
        blocks.append(
            f"**Accounts:** {sp.accounts_incoming} incoming — replaces "
            f"{sp.accounts_replaced}, removes {sp.accounts_removed} held here"
        )
    if sp.ledger_rows:
        blocks.append(f"**Statement ledger:** {sp.ledger_rows} row(s) replaced")
        in_year = sp.ledger_rows if sp.ledger_rows_in_year is None else sp.ledger_rows_in_year
        if not sp.ytd_writes and in_year:
            blocks.append(
                f"This file's year-to-date figures come from {in_year} statement "
                "row(s) for the local tax year; they'll be counted in this year's totals "
                "(shown under each field), not in the hand-entry boxes."
            )
    if sp.ytd_writes:
        blocks.append(
            "\n".join(["**Year-to-date figures would change:**", *_change_lines(sp.ytd_writes)])
        )
    if sp.grants_replaced:
        blocks.append("**Stock-option grants:** replaced by the file's")
    return "\n\n".join(blocks) if blocks else "Nothing here would change."


def _render_slot_details(
    sp: SlotPlan, *, show_freshness: bool, labels: dict[str, str] = SLOT_LABELS
) -> None:
    label = labels[sp.slot]
    st.markdown(slot_details_markdown(sp))
    if sp.stale is True:
        st.warning(
            f"⚠️ This copy of **{label}** was captured {sp.incoming_captured_at}, "
            f"older than the copy this planner holds ({sp.local_captured_at}). "
            "Importing it would replace newer figures with older ones — untick "
            "it to keep yours."
        )
    elif sp.stale is None and show_freshness:
        st.caption("Freshness unknown — one or both sides have no capture time to compare.")


def _render_v5_slot_choice(
    slot: str,
    declared_by: str | None,
    labels: dict[str, str],
    *,
    own_slot: str | None,
    key: str,
) -> bool:
    """One v5 slot's checkbox and its notes; True when ticked.

    *own_slot* is the slot this planner's owner holds when the file only carries
    the exporter's copy of it: opt-in, with a warning whenever it is ticked.
    """
    is_exporters = slot == declared_by
    ticked = st.checkbox(f"Import {labels[slot]}", value=is_exporters, key=key)
    if slot == own_slot:
        if ticked:
            st.warning(SPOUSE_COPY_OF_YOU_WARNING)
        else:
            st.caption("This is your spouse's copy of your data — not imported unless you tick it.")
    elif not is_exporters and declared_by is not None:
        # No possessive built from the exporter label: "You's copy"
        # read wrongly. The caption above already names the exporter.
        st.caption(
            f"This is a copy of {labels[slot]} held by the exporter, not "
            "the original — tick it only to restore it (e.g. both people "
            "from your own backup)."
        )
    return bool(ticked)


def render_import_preview(
    plan: ImportPlan,
    *,
    source: str | None = None,
    local_owner: str = "you",
    token: str = "",
) -> frozenset[str]:
    """Render *plan* and return the slots the user has selected for import.

    A v5 file gets one checkbox per slot it carries. Only the exporter's own
    slot is selected by default: a real export always carries the exporter's
    copy of the OTHER person too, which may be stale, so importing it is
    opt-in -- one Apply click must never overwrite the receiver's own figures.
    A v4 file carries exactly one slot, already chosen by
    :func:`render_v4_slot_picker`, so there is nothing to deselect.

    *source* ("own"/"spouse") comes from the import's direction
    (:mod:`engine.bridge_direction`) and, with *token* (the file's digest),
    names the checkboxes, so a new file or direction starts from the defaults.
    *plan* describes the file as this planner holds it (mirrored or not); a
    v5 slot reads "Your data" when it is the *local_owner*'s, else "Spouse
    data", and ticking the local owner's slot when the file only carries the
    exporter's copy of it shows a warning.
    """
    labels = _V4_ABSOLUTE_LABELS if plan.version != "v5" else slot_labels(local_owner)
    ordered = [s for s in SLOT_ORDER if s in plan.slots]
    if plan.version == "v5" and plan.declared_by is not None:
        contents = ", ".join(labels[s] for s in ordered)
        st.caption(
            f"This file was exported by **{exporter_label(plan.declared_by, source)}** "
            f"and contains: {contents}."
        )

    selected: set[str] = set()
    for slot in ordered:
        sp = plan.slots[slot]
        if plan.version == "v5":
            own_slot = local_owner if warns_on_local_slot(plan.declared_by, local_owner) else None
            if _render_v5_slot_choice(
                slot,
                plan.declared_by,
                labels,
                own_slot=own_slot,
                key=slot_key(slot, token, source),
            ):
                selected.add(slot)
        else:
            st.markdown(f"**Into {labels[slot]}**")
            selected.add(slot)
        _render_slot_details(sp, show_freshness=plan.version == "v5", labels=labels)

    household = plan.household
    if household.accounts_added or household.accounts_upserted:
        st.caption(
            f"Joint (household) accounts: {household.accounts_added} added, "
            f"{household.accounts_upserted} updated — never removed."
        )
    if plan.joint_writes:
        st.markdown(
            "\n".join(
                ["**Household settings taken from the file:**", *_change_lines(plan.joint_writes)]
            )
        )
    if plan.joint_conflicts:
        listed = "; ".join(
            f"{c['field']} (yours {_fmt(c['mine'])} · theirs {_fmt(c['theirs'])})"
            for c in plan.joint_conflicts
        )
        st.caption(f"Household settings that differ — yours are kept: {listed}")
    for warning in plan.warnings:
        st.caption(f"ℹ️ {warning}")
    return frozenset(selected)
