"""Shared view primitives for the Command Center input-consolidation migration.

Reusable pieces every later wave depends on:

1. ``command_center_button`` — a button that navigates to the Setup / Command
   Center page on the next rerun by setting the sidebar navigation's session
   key. Uses ``on_click`` so the nav key is mutated before the sidebar
   re-renders (callbacks fire before the script reruns, so the new page is
   drawn on that same rerun).

2. ``render_canonical_field`` — a read-only display of a canonical ``Household``
   value with a provenance chip (when the value carries one) plus a jump button
   to the Household & Accounts page that edits it. Replaces the old "editable
   local copy that silently writes nowhere" widgets.

2a. ``edit_link_button`` — the generic form of ``command_center_button``: a
   button that jumps to any page (by page id) on the next rerun.

2b. ``render_readonly_input`` — a read-only display (label, pre-formatted
   value with ``$`` escaped, source caption) of an input whose one editable
   home is another page, plus an ``edit_link_button`` to that home.

3.``run_folder_scan`` — the SINGLE view-layer writer of
   ``st.session_state["_pdf_1040_scanned"]``. Wraps
   ``engine.data_sources.scan_ingest.scan_and_record`` (which does the actual
   scan + candidate-record + cache-persist) and writes one canonical session
   shape (W2 Part A — kills the ``_pdf_1040_scanned`` dual-writer between
   ``views/ytd_income.py`` and ``views/setup/parameters.py``).

   ``run_uploaded_scan`` is its bytes-based sibling for the public (Pyodide)
   site, which has no filesystem and can only hand over uploaded PDF bytes —
   wraps ``scan_documents_and_record`` instead, writes the identical session
   shape, so the two entry points cannot silently diverge.

4. ``sync_everything`` — the Command Center's "Sync everything" action (W2
   Part B). Fans out to the four already-candidate-based ingestion paths
   (FinExtract portfolio, FinExtract SS, unified PDF folder scan, Yahoo
   employer-stock quote), independently error-isolated so one unreachable
   source never blocks the others. Every produced value lands PENDING via
   the existing candidate paths (``record_snapshot_candidates``,
   ``record_ss_fra_candidate`` via ``_sync_ssa_for``, ``run_folder_scan``,
   ``handle_stock_quote_fetch``) — the freeze-until-confirm gate is untouched,
   nothing here ever commits.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import requests
import streamlit as st

from config.scalar_registry import scalar_default
from engine.data_sources.candidate_store import CandidateStore
from engine.data_sources.committed import (
    CorruptCommittedCacheError,
    load_committed,
    save_committed,
)
from engine.data_sources.confirm import confirm_as_is
from engine.data_sources.scan_ingest import (
    ScanIngestResult,
    scan_and_record,
    scan_documents_and_record,
)
from engine.data_sources.snapshot_ingest import record_snapshot_candidates
from engine.data_status import (
    SETUP_STEP_GROUPS,
    DataStatusItem,
    compute_data_completeness,
    governed_fields_for_step,
)
from engine.instance_identity import CorruptInstanceOwnerError, load_instance_owner
from engine.store import get_store
from models.household import Household
from models.sourced import Source

# The sidebar navigation's session key (see views/navigation.py). Kept here so
# views never hardcode it. It holds a page ID, not a label.
NAV_KEY = "nav_page"
# Page id of Review Changes (Command Center) in views/navigation.PAGES.
REVIEW_PAGE = "review"


def operator_slot() -> str:
    """The person-slot ("you"/"spouse") of whoever is operating this instance.

    Used to attribute owner-less YTD writes (manual entry, NQO exercise sync)
    to one person's ``YTDSnapshot.by_owner`` slot (issue #496). Defaults to
    "you" when identity is unset or corrupt -- the public site never persists
    identity, and a YTD write must not block on it.
    """
    owner = st.session_state.get("instance_owner")
    if owner is None:
        try:
            owner = load_instance_owner()
        except CorruptInstanceOwnerError:
            owner = None
    return owner if owner in ("you", "spouse") else "you"


def _go_to(page_id: str) -> Callable[[], None]:
    def _cb() -> None:
        st.session_state[NAV_KEY] = page_id

    return _cb


def command_center_button(*, key: str, label: str = "Edit in Command Center →") -> None:
    """A button that navigates to the Review Changes / Command Center page on next rerun.

    Uses ``on_click`` so the nav key is set before the sidebar re-renders.
    """
    edit_link_button(key=key, page=REVIEW_PAGE, label=label)


def edit_link_button(*, key: str, page: str, label: str) -> None:
    """A button that jumps to *page* (a page id from views/navigation) on the next rerun."""
    st.button(label, key=key, on_click=_go_to(page))


def render_readonly_input(
    label: str, shown: str, *, key: str, page: str, where: str, stacked: bool = False
) -> None:
    """Read-only view of an input whose one editable home is elsewhere.

    *shown* is pre-formatted text. ``$`` is escaped because two unescaped
    dollar signs in one markdown call render as LaTeX. The button key is
    ``edit_<key>``; *key* must be unique on the page.

    *stacked* puts the button under the value instead of in a side column.
    Use it when the caller is already in a narrow column: a side column there
    is too thin and the button label wraps one character per line.
    """
    escaped = shown.replace("$", "\\$")
    if stacked:
        st.caption(label)
        st.markdown(f"**{escaped}**")
        st.caption(f"set in {where}")
        edit_link_button(key=f"edit_{key}", page=page, label=f"Edit in {where} →")
        return
    left, right = st.columns([3, 1])
    with left:
        st.caption(label)
        st.markdown(f"**{escaped}**")
        st.caption(f"set in {where}")
    with right:
        edit_link_button(key=f"edit_{key}", page=page, label=f"Edit in {where} →")


# Page id + name of Household & Accounts, the one editable home of filing
# status, ages, workplace-plan flags and IRA/Roth balances (redesign PR 2).
HOUSEHOLD_PAGE = "household"
HOUSEHOLD_PAGE_NAME = "Household & Accounts"


def render_canonical_field(
    caption: str, value: Any, *, key: str, fmt: Callable | None = None
) -> None:
    """Read-only display of a canonical ``Household`` value.

    Shows a provenance chip when *value* carries one (``SourcedValue`` has
    ``.prov``; a plain float/int/str does not), plus a jump button to the
    Household & Accounts page, where every field shown this way is edited.
    ``getattr(value, "prov", None)`` is mandatory: ages and filing status are
    plain values (never wrapped), only balances are ``SourcedValue`` after
    ``resolve_for_app``.
    """
    prov = getattr(value, "prov", None)
    shown = fmt(value) if fmt else str(value)
    left, right = st.columns([3, 1])
    with left:
        st.caption(caption)
        st.markdown(f"### {shown}")
        if prov is not None:
            st.caption(f"source: **{prov.source}** · {prov.detail or 'no detail'}")
        else:
            st.caption(f"set in {HOUSEHOLD_PAGE_NAME}")
    with right:
        edit_link_button(
            key=f"nav_{key}", page=HOUSEHOLD_PAGE, label=f"Edit in {HOUSEHOLD_PAGE_NAME} →"
        )


def run_folder_scan(folder_path: Path, *, recorded_at: datetime | None = None) -> ScanIngestResult:
    """Scan *folder_path* and write the single canonical ``_pdf_1040_scanned``.

    Delegates the scan + 1040-candidate-record + cache-persist work entirely
    to ``scan_and_record`` (no streamlit there) and only writes
    ``st.session_state["_pdf_1040_scanned"]`` here — the one place that key is
    ever written. Only writes it when the scan found at least one Form 1040
    this pass, matching the prior per-view handlers' behavior (a scan with no
    new 1040s leaves whatever was already in session state untouched).
    """
    result = scan_and_record(folder_path, recorded_at=recorded_at)
    if result.form_1040_count:
        st.session_state["_pdf_1040_scanned"] = result.pdf_cache
    return result


def auto_deselect_manual_entry(session_state: Any) -> bool:
    """Switch the page to synced-data display after a successful sync/scan,
    UNLESS the user explicitly chose the manual-entry setting themselves.

    The "Manual entry" checkbox (``views/ytd_income/_partials/_manual_entry.py``,
    key ``ytd_manual_entry``) attaches an ``on_change`` callback that sets
    ``st.session_state["ytd_manual_entry_explicit"]`` the moment a user touches
    it directly. A prior sync/scan/import unconditionally forcing the checkbox
    back off overrode that deliberate choice with no explanation — the real
    scenario being a PDF that will not parse, so the user switches to manual
    entry on purpose, only to have the next scan silently flip it back.

    Shared by every sync/scan/import call site (``views/ytd_income/_partials/
    _sync_scan.py`` and ``views/setup/data_bridge.py``) so the "did the user
    choose this" check cannot drift between them. Lives here rather than in
    ``_manual_entry.py`` because ``data_bridge.py`` (``views/setup/``) has no
    import path to ``views/ytd_income/`` without a circular import risk;
    ``views/_shared.py`` imports nothing from either package and is already a
    dependency of both.

    Takes *session_state* as a parameter (the caller's own ``st.session_state``)
    rather than reaching for a module-level ``st`` here -- every call site
    already has its own ``st`` bound (and, in tests, its own patched mock), so
    this stays reachable through whichever ``st`` the caller is using without
    a second, easy-to-forget patch target of its own.

    Returns whether it actually deselected manual entry, so the caller can
    surface a short note when it did NOT (the explicit-choice case) --  when
    it DID, the caller's existing success message already covers it.
    """
    if session_state.get("ytd_manual_entry_explicit"):
        return False
    session_state["ytd_manual_entry"] = False
    return True


def run_uploaded_scan(
    documents: list[tuple[str, bytes]], *, recorded_at: datetime | None = None
) -> ScanIngestResult:
    """Scan uploaded PDF bytes and write the single canonical ``_pdf_1040_scanned``.

    Bytes-based sibling of :func:`run_folder_scan` for the public (Pyodide)
    site, which has no filesystem and can only hand over uploaded bytes.
    Delegates to :func:`~engine.data_sources.scan_ingest.scan_documents_and_record`
    (the bytes-based sibling of ``scan_and_record``) so the 1040-cache-merge
    and MAGI-candidate recording cannot drift from the folder path -- same
    session-state write, same only-when-a-1040-was-found condition.
    """
    result = scan_documents_and_record(documents, recorded_at=recorded_at)
    if result.form_1040_count:
        st.session_state["_pdf_1040_scanned"] = result.pdf_cache
    return result


# Portfolio-sourced scalar/list fields that ``record_snapshot_candidates`` may
# record (SS fields are a separate source in "Sync everything" — see
# ``_sync_ss_source`` — so they're excluded here).
_PORTFOLIO_CANDIDATE_FIELDS = [
    "your_ira",
    "spouse_ira",
    "your_roth",
    "spouse_roth",
    "stock_price_now",
]


def _count_candidates_from(store: CandidateStore, field_keys: list[str], source: Source) -> int:
    """Count how many of *field_keys* now carry a candidate from *source*."""
    return sum(
        1 for key in field_keys if any(c.prov.source == source for c in store.candidates_for(key))
    )


_log = logging.getLogger(__name__)


def friendly_sync_error(exc: BaseException, source: str = "FinExtract") -> str:
    """Short, user-facing text for a failed network sync (raw text goes to logs/details).

    Timeout is checked before ConnectionError: ``ConnectTimeout`` subclasses both.
    """
    if isinstance(exc, requests.Timeout):
        return f"{source} timed out."
    if isinstance(exc, requests.ConnectionError):
        return f"{source} isn't reachable — is it running?"
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        return f"{source} returned HTTP {exc.response.status_code}."
    return f"{type(exc).__name__} (see details)"


_TIMEOUT_MARKERS = ("timed out", "connecttimeout", "readtimeout")
_UNREACHABLE_MARKERS = (
    "max retries exceeded",
    "connection refused",
    "failed to establish a new connection",
    "connectionerror",
    "connection aborted",
    "connection reset",
    "nameresolutionerror",
)
_UNREADABLE_MARKERS = ("expecting value", "jsondecodeerror", "malformed response", "extra data")
_REDIRECT_RE = re.compile(r"redirect\s*\((\d{3})\)", re.IGNORECASE)
_HTTP_STATUS_RE = re.compile(r"\bHTTP\s+(\d{3})\b|\b(\d{3})\s+(?:Client|Server)\s+Error\b", re.I)


def friendly_sync_error_text(raw: str | None, source: str = "FinExtract") -> str:
    """Short, user-facing text for an engine-returned error *string* (never echoes it).

    String twin of :func:`friendly_sync_error` for fetchers that return their
    failure in an ``.error`` field instead of raising. Callers keep the raw
    text for logs/details.
    """
    if not raw:
        return f"{source} sync failed."
    low = raw.lower()
    if any(m in low for m in _TIMEOUT_MARKERS):
        return f"{source} timed out."
    if any(m in low for m in _UNREACHABLE_MARKERS):
        return f"{source} isn't reachable — is it running?"
    if m := _REDIRECT_RE.search(raw):
        return f"{source} returned an unexpected redirect (HTTP {m.group(1)})."
    if m := _HTTP_STATUS_RE.search(raw):
        return f"{source} returned HTTP {m.group(1) or m.group(2)}."
    if any(mark in low for mark in _UNREADABLE_MARKERS):
        return f"{source} sent an unreadable response."
    return f"{source} sync failed (see details)."


@dataclass(frozen=True)
class PortfolioSyncSummary:
    """One leg of ``sync_everything`` — the FinExtract portfolio + MAGI sync."""

    candidates_recorded: int
    server_available: bool
    error: str | None


def _sync_portfolio_source(hh: Household) -> PortfolioSyncSummary:
    """Run the FinExtract portfolio sync core and record its candidates immediately.

    Reuses ``views.setup.portfolio.sync_portfolio_from_finextract`` (the same
    core the "Sync from FinExtract" button calls) then, unlike the button
    (which relies on the NEXT ``app.get_household()`` render to record
    candidates), calls ``record_snapshot_candidates`` here so the values are
    pending right away — required for "Sync everything" to report an
    accurate count in the same pass.
    """
    from views.setup.portfolio import sync_portfolio_from_finextract

    try:
        # Option exercises come from the UBS import, not FinExtract.
        outcome = sync_portfolio_from_finextract(hh, include_option_exercises=False)
    except Exception as exc:  # noqa: BLE001 -- one source failing must not abort the others
        _log.warning("Portfolio sync failed", exc_info=True)
        return PortfolioSyncSummary(
            candidates_recorded=0, server_available=False, error=friendly_sync_error(exc)
        )

    if not outcome.snap.server_available:
        _log.warning("Portfolio sync unavailable: %s", outcome.snap.error)
        return PortfolioSyncSummary(
            candidates_recorded=0,
            server_available=False,
            error=friendly_sync_error_text(outcome.snap.error),
        )

    if outcome.snap.error:
        # Partial failure (audit-1101 F-11): the saved grants/shares were kept.
        _log.warning("Portfolio sync partial: %s", outcome.snap.error)

    store = CandidateStore.load()
    record_snapshot_candidates(store, outcome.snap, datetime.now())
    store.save()

    scalar_recorded = _count_candidates_from(
        store, _PORTFOLIO_CANDIDATE_FIELDS, Source.FINEXTRACT_LIVE
    )
    return PortfolioSyncSummary(
        candidates_recorded=scalar_recorded + outcome.magi_candidates_recorded,
        server_available=True,
        error=None,
    )


@dataclass(frozen=True)
class SsSyncSummary:
    """One leg of ``sync_everything`` — the FinExtract SS-at-FRA sync (per person)."""

    candidates_recorded: int
    warnings: list[str]


def _sync_ss_source() -> SsSyncSummary:
    """Sync SS-at-FRA for both people (skipping spouse when filing Single).

    Reuses ``views.setup._partials._sync_ssa_for`` — the same per-person
    callable each owner's inline "Sync SS from FinExtract" button
    (``render_accounts_partial``, Task 4 of the ui-shell-theme-toggle plan)
    calls — which already records through ``record_ss_fra_candidate`` (W2
    Part C).
    """
    from views.setup._partials import _sync_ssa_for

    warnings: list[str] = []
    recorded = 0
    is_single = st.session_state.get("filing_status", scalar_default("filing_status")) == "Single"
    people = [("you", "your_fra_age")] + ([] if is_single else [("spouse", "spouse_fra_age")])
    for owner, fra_key in people:
        fra_age = st.session_state.get(fra_key, scalar_default(fra_key))
        try:
            warning = _sync_ssa_for(owner, fra_age)
        except Exception as exc:  # noqa: BLE001 -- one source failing must not abort the others
            _log.warning("SS sync (%s) failed", owner, exc_info=True)
            warning = f"SS sync ({owner}) failed: {friendly_sync_error(exc)}"
        if warning:
            warnings.append(warning)
        else:
            recorded += 1
    # A single FinExtract failure yields the same text for every owner; show it once.
    return SsSyncSummary(candidates_recorded=recorded, warnings=list(dict.fromkeys(warnings)))


@dataclass(frozen=True)
class ScanSyncSummary:
    """One leg of ``sync_everything`` — the unified PDF-folder scan."""

    result: ScanIngestResult | None
    error: str | None


def _sync_scan_source() -> ScanSyncSummary:
    """Scan the canonical statement folder via ``run_folder_scan``, if configured."""
    from engine.brokerage_statement_pdf import load_statement_folder_path
    from views.ubs_worksheet_review import queue_worksheets

    folder = load_statement_folder_path()
    if not folder:
        return ScanSyncSummary(result=None, error="no folder configured")
    try:
        result = run_folder_scan(Path(folder))
    except Exception as exc:  # noqa: BLE001 -- one source failing must not abort the others
        return ScanSyncSummary(result=None, error=str(exc))
    # UBS worksheets carry a tax RATE for a pending order: queue them for the same
    # review panel the PDF scan uses (a repeat scan of the same file queues it once).
    queue_worksheets(st.session_state, result.raw.ubs_worksheets)
    return ScanSyncSummary(result=result, error=None)


@dataclass(frozen=True)
class MarketQuoteSyncSummary:
    """One leg of ``sync_everything`` — the Yahoo Finance employer-stock quote refresh."""

    candidates_recorded: int
    error: str | None


def _sync_market_quote_source() -> MarketQuoteSyncSummary:
    """Fetch a live quote for the configured ticker via Yahoo Finance and
    record it as a candidate.

    Reuses ``handle_stock_quote_fetch`` (the same call the option-exercise
    page's "Fetch <ticker> quote (Yahoo)" button makes), so the fetch + candidate
    -record logic lives in exactly one place. A Yahoo failure (network error,
    bad payload, non-200) must not abort the rest of "Sync everything" —
    it degrades to a reported error, matching the portfolio/ss/scan legs'
    error-isolation pattern (this source never raises out of here).
    """
    from views.option_exercise._partials._helpers import handle_stock_quote_fetch

    try:
        result = handle_stock_quote_fetch()
    except Exception as exc:  # noqa: BLE001 -- one source failing must not abort the others
        _log.warning("Market quote sync failed", exc_info=True)
        return MarketQuoteSyncSummary(
            candidates_recorded=0, error=friendly_sync_error(exc, "Yahoo Finance")
        )

    if not result.ok:
        _log.warning("Market quote unavailable: %s", result.error)
        return MarketQuoteSyncSummary(
            candidates_recorded=0, error=friendly_sync_error_text(result.error, "Yahoo Finance")
        )
    return MarketQuoteSyncSummary(candidates_recorded=1, error=None)


@dataclass(frozen=True)
class SyncEverythingResult:
    """Combined summary of the Command Center's "Sync everything" action.

    Every produced value lands PENDING via the existing candidate paths —
    the freeze-until-confirm gate is unchanged and nothing here ever commits.
    """

    portfolio: PortfolioSyncSummary
    ss: SsSyncSummary
    scan: ScanSyncSummary
    market_quote: MarketQuoteSyncSummary


def sync_everything(hh: Household) -> SyncEverythingResult:
    """Fan out to the portfolio/SS/scan/market-quote sources, independently
    error-isolated.

    Each source is wrapped so a failure in one (e.g. FinExtract or Yahoo
    unreachable) never prevents the others from running. Records everything
    through the existing candidate paths only — never commits, never writes
    ``Household`` directly.
    """
    return SyncEverythingResult(
        portfolio=_sync_portfolio_source(hh),
        ss=_sync_ss_source(),
        scan=_sync_scan_source(),
        market_quote=_sync_market_quote_source(),
    )


def _all_governed_fields(hh: Household) -> list[str]:
    """Every governed field across all 5 Setup steps (the same universe
    Dashboard's original badge iterated) -- not step-scoped, since this
    badge is a whole-household completeness signal, not a per-step one.
    """
    fields: list[str] = []
    for step_key, _label, _f in SETUP_STEP_GROUPS:
        fields.extend(governed_fields_for_step(hh, step_key))
    return fields


def render_completeness_badge(hh: Household) -> None:
    """Caption-only data-completeness badge, reusing the Setup validator.

    Byte-for-byte the same caption shape as Dashboard's original inline
    badge (see the Phase 4 design spec's Track 1 architecture section):
    a percent-complete line when fully populated, an issue-count line
    otherwise. Fields pending Command Center review (``_pending_review``) are
    reported as ``conflict``: the resolved household carries an unconfirmed
    candidate's own provenance, which would otherwise read ``ok``/``stale``
    and offer a "Mark as confirmed" button that cannot act (audit-1018 F-22).
    """
    completeness = compute_data_completeness(
        hh,
        _all_governed_fields(hh),
        pending_candidates=set(st.session_state.get("_pending_review") or ()),
        now=datetime.now(),
    )
    pct = round(completeness.fraction * 100)
    if completeness.is_complete and "unconfirmed" not in completeness.by_severity:
        st.caption(f"Data completeness: {pct}% -- all key inputs present")
    else:
        st.caption(
            f"Data completeness: {pct}% -- {len(completeness.issues)} item(s) need attention"
        )
    note = st.session_state.pop(CONFIRM_AS_IS_NOTICE_KEY, None)
    if note:
        st.success(note)
    with st.expander("Data sources", expanded=False):
        st.markdown(data_source_table(completeness.items))
        _render_confirm_as_is_buttons(completeness.items)


CONFIRMABLE_SEVERITIES = ("unconfirmed", "stale")
# A "Mark X as confirmed" note, carried over the st.rerun() that follows it and
# drawn once by the badge (issue #99; same pattern as Review Changes' Confirm).
CONFIRM_AS_IS_NOTICE_KEY = "_confirm_as_is_notice"


def _confirm_as_is_and_save(field_key: str) -> bool:
    """Re-stamp *field_key* as a MANUAL confirmation in the committed baseline.

    Same persistence path as the Command Center's Confirm button
    (``load_committed`` -> mutate -> ``save_committed()``); the
    next ``get_household()`` picks it up via ``resolve_for_app``. Warns and
    returns False when there is nothing to confirm or the baseline is unreadable.
    """
    try:
        # One transaction (spec §2): the read, the re-stamp and the save cannot
        # interleave with another session's write to the baseline.
        with get_store().transaction():
            committed_json = load_committed()
            if committed_json is None:
                st.warning("No committed baseline to confirm against yet.")
                return False
            confirm_as_is(committed_json, field_key, datetime.now())
            save_committed(committed_json)
    except CorruptCommittedCacheError:
        st.warning("Committed baseline is unreadable; left untouched.")
        return False
    except ValueError as exc:
        st.warning(str(exc))
        return False
    return True


def _render_confirm_as_is_buttons(items: tuple[DataStatusItem, ...]) -> None:
    """One "Mark X as confirmed" button per unconfirmed/stale item (value unchanged)."""
    for item in items:
        if item.severity not in CONFIRMABLE_SEVERITIES:
            continue
        clicked = st.button(f"Mark {item.label} as confirmed", key=f"confirm_asis_{item.field}")
        if clicked and _confirm_as_is_and_save(item.field):
            st.session_state[CONFIRM_AS_IS_NOTICE_KEY] = f"Confirmed {item.label}."
            st.rerun()


SOURCE_LABELS: dict[Source, str] = {
    Source.MANUAL: "Manual entry",
    Source.PDF: "Statement PDF",
    Source.FINEXTRACT_LIVE: "FinExtract",
    Source.MARKET_QUOTE: "Market quote",
    Source.ESTIMATE: "Estimate",
    Source.BUNDLE: "Backup import",
    Source.DEFAULT: "Seed default",
    Source.UNKNOWN: "Not recorded",
}


def data_source_rows(items: tuple[DataStatusItem, ...]) -> list[dict[str, str]]:
    """One display row per governed field: label, status, source, as-of date."""
    return [
        {
            "Field": item.label,
            "Status": item.severity,
            "Source": SOURCE_LABELS.get(item.source, item.source.value) if item.source else "—",
            "As of": item.as_of.strftime("%Y-%m-%d") if item.as_of else "—",
        }
        for item in items
    ]


def data_source_table(items: tuple[DataStatusItem, ...]) -> str:
    """Markdown table of ``data_source_rows`` (markdown, not st.dataframe, so
    pages' own ``at.dataframe`` lookups and stlite are unaffected)."""
    rows = data_source_rows(items)
    columns = ("Field", "Status", "Source", "As of")
    lines = ["| " + " | ".join(columns) + " |", "|" + "---|" * len(columns)]
    lines += ["| " + " | ".join(row[c] for c in columns) + " |" for row in rows]
    return "\n".join(lines)
