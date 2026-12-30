"""Mark one ledger row (a brokerage statement or a Koinly report) as ignored. No Streamlit.

The flag lives ON the row (``ignored`` / ``ignored_note`` / ``ignored_at``, see
engine.pdf_ledger.IGNORE_KEYS), so it travels with the row through export,
import and the mirror swap with no separate sync, and a row without it is
active. Every total reads engine.pdf_ledger.active_records, so an ignored row
stays in the ledger but is never counted.

Exports carry an ignored row with its flag, note and date, so a restore or a
spouse's import keeps the decision. A bundle carrying one is stamped format 7
(engine.bridge_bundle), which a reader that predates the flag refuses instead
of counting the row.

Rules (a dedupe never trades an ACTIVE copy for an ignored one: a lost ignore
decision is visible and recoverable, lost counted income is not):

- A scan (write_brokerage_contribution / write_koinly_contribution): the SAME
  statement (same account and period end) or the SAME Koinly report scanned
  again keeps the flag when every copy of it is ignored. When an active copy
  exists the result is active (the note is kept, IGNORE_CLEARED_NOTICE says
  so). A newer statement, or a different report for the year, replacing an
  ignored row is a new row and is active.
- Counting a row again (set_ignored, ignored=False) while an active copy of it
  is held elsewhere removes the row instead, so it is counted once.
- A bundle import (keep_local_ignores): the incoming row's flag wins -- it is
  the sender's decision -- and replaces the matching local copy (slot
  replacement, or the household merge), except that a row ignored here stays
  ignored when the incoming row has the same content: scan metadata (capture
  time, parser version, source, provenance) and the ignore keys are not
  compared, and an optional key a row lacks counts as its default, so a
  separate scan of the same PDF, or an older row, is still the same row.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from datetime import date
from typing import Any

from engine.brokerage_statement_pdf import statement_year
from engine.pdf_ledger import (
    PdfLedger,
    _find_account_key,
    _lending_interest,
    _same_report,
    _well_formed,
    ignore_fields,
    is_ignored,
    koinly_slots,
    without_ignore,
)

# Optional row keys older builds did not write, with the value their absence means.
_OPTIONAL_DEFAULTS: dict[str, Any] = {"owner_key": None}
_BROKERAGE_OPTIONAL_DEFAULTS: dict[str, Any] = {"missing_fields": [], "ending_value": None}

# Keys that differ between two scans of the same PDF; never part of a row's content.
_SCAN_METADATA_KEYS = frozenset({"captured_at", "parser_version", "source", "provenance"})

_BROKERAGE_FIGURES = (
    ("Interest", "interest_taxable_ytd"),
    ("Dividends", "dividends_taxable_ytd"),
    ("STCG", "stcg_net_ytd"),
    ("LTCG", "ltcg_net_ytd"),
)
_KOINLY_FIGURES = (("STCG", "stcg"), ("LTCG", "ltcg"), ("Income", "income"))


@dataclass(frozen=True)
class LedgerRow:
    """One ledger row as the Import Statements list shows it."""

    section: str  # "brokerage" | "koinly"
    owner: str
    key: str  # the row's storage key (a Koinly report's tax year)
    label: str
    figures: tuple[tuple[str, float], ...]
    ignored: bool
    note: str


def _figure(rec: dict[str, Any], name: str) -> float:
    try:
        return float(rec.get(name) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _row(section: str, owner: str, key: str, rec: dict[str, Any]) -> LedgerRow:
    names: tuple[tuple[str, str], ...]
    if section == "koinly":
        label = f"Koinly report {rec.get('tax_year', key)} ({owner})"
        names = _KOINLY_FIGURES
    else:
        label = (
            f"{str(rec.get('broker', '')).title()} account {rec.get('account_number', key)}, "
            f"statement ending {rec.get('statement_period_end', '?')} ({owner})"
        )
        names = _BROKERAGE_FIGURES
    return LedgerRow(
        section=section,
        owner=owner,
        key=key,
        label=label,
        figures=tuple((name, _figure(rec, field)) for name, field in names),
        ignored=is_ignored(rec),
        note=str(rec.get("ignored_note") or ""),
    )


def ledger_rows(ledger: Any) -> list[LedgerRow]:
    """Every row in *ledger*, active and ignored: brokerage first, then Koinly, sorted."""
    clean = _well_formed(ledger)
    rows: list[LedgerRow] = []
    for section in ("brokerage", "koinly"):
        for owner, entry in sorted(clean.get(section, {}).items()):
            slots = koinly_slots(entry) if section == "koinly" else entry
            rows += [_row(section, owner, key, rec) for key, rec in sorted(slots.items())]
    return rows


def set_ignored(
    ledger: PdfLedger,
    section: str,
    owner: str,
    key: str,
    *,
    ignored: bool,
    note: str = "",
    today: str | None = None,
) -> PdfLedger:
    """A NEW ledger with one row marked ignored (with an optional note and the date) or active.

    Making a row active removes all three ignore keys; when an active copy of
    the row is already held (active_duplicate) the row is removed instead, so
    it is counted once. Raises KeyError when the row does not exist. A legacy
    flat Koinly slot is stored as a per-year map.
    """
    out = copy.deepcopy(ledger)
    entries = out.get(section)
    entry = entries.get(owner) if isinstance(entries, dict) else None
    slots = dict(koinly_slots(entry)) if section == "koinly" else entry
    if not isinstance(entries, dict) or not isinstance(slots, dict):
        raise KeyError(f"no ledger row {section}/{owner}/{key}")
    rec = slots.get(key)
    if not isinstance(rec, dict):
        raise KeyError(f"no ledger row {section}/{owner}/{key}")
    updated = without_ignore(rec)
    if ignored:
        updated["ignored"] = True
        if note.strip():
            updated["ignored_note"] = note.strip()
        updated["ignored_at"] = today or date.today().isoformat()
        slots[key] = updated
    elif active_duplicate(ledger, section, owner, key) is not None:
        del slots[key]
    else:
        slots[key] = updated
    entries[owner] = slots
    return out


def _same_row(section: str, rec: dict[str, Any], other: Any) -> bool:
    """True when *other* is a copy of the ledger row *rec* (the identity a scan dedupes by)."""
    if not isinstance(other, dict):
        return False
    if section == "koinly":
        return _same_report(rec, other)
    return all(
        str(rec.get(f, "")) == str(other.get(f, ""))
        for f in ("broker", "account_number", "statement_period_end")
    )


def active_duplicate(ledger: Any, section: str, owner: str, key: str) -> tuple[str, str] | None:
    """(owner, key) of another ACTIVE copy of the row *section*/*owner*/*key*, or None."""
    clean = _well_formed(ledger).get(section, {})
    rec = (koinly_slots(clean.get(owner)) if section == "koinly" else clean.get(owner, {})).get(key)
    if not isinstance(rec, dict):
        return None
    for other_owner, entry in sorted(clean.items()):
        slots = koinly_slots(entry) if section == "koinly" else entry
        for other_key, other in sorted(slots.items()):
            if (other_owner, other_key) == (owner, key) or is_ignored(other):
                continue
            if _same_row(section, rec, other):
                return other_owner, other_key
    return None


def _content(rec: dict[str, Any]) -> dict[str, Any]:
    """*rec* without its ignore keys and scan metadata: what a separate scan reproduces.

    Optional keys a row written by an older build lacks are filled with their
    default first, so an older copy compares equal to a newer one: a Koinly
    slot's ``interest`` is the provenance's lending interest (what
    derive_koinly_interest falls back to); the rest are empty or None.
    """
    if "account_number" in rec:
        full = {**_OPTIONAL_DEFAULTS, **_BROKERAGE_OPTIONAL_DEFAULTS, **without_ignore(rec)}
        full["missing_fields"] = list(full["missing_fields"] or [])
    else:
        full = {**_OPTIONAL_DEFAULTS, **without_ignore(rec)}
        full.setdefault("interest", _lending_interest(rec.get("provenance")))
    return {k: v for k, v in full.items() if k not in _SCAN_METADATA_KEYS}


def _kept_ignore(local: Any, incoming: dict[str, Any]) -> dict[str, Any]:
    """The local ignore keys to keep on *incoming*: only when it is the same row, flag aside."""
    if not is_ignored(local) or is_ignored(incoming):
        return {}
    return ignore_fields(local) if _content(local) == _content(incoming) else {}


def apply_ignore_flags(local_slice: Any, incoming_slice: Any) -> dict[str, Any]:
    """One owner's local ledger slice with only the ignore decisions of *incoming_slice*. Pure.

    For an import slot whose only content is ignored rows: each incoming
    ignored row marks the local row it is a copy of (same tax year /
    account-and-year, same content apart from scan metadata, see _content)
    ignored with its note, and is added as ignored when no local row holds
    that report or account-year. A local row with different figures is a
    different statement and is left alone; nothing else is replaced.
    """
    local = local_slice if isinstance(local_slice, dict) else {}
    incoming = incoming_slice if isinstance(incoming_slice, dict) else {}
    koinly = copy.deepcopy(dict(koinly_slots(local.get("koinly"))))
    for year, slot in koinly_slots(incoming.get("koinly")).items():
        _merge_flag(koinly, year if year in koinly else None, year, slot)
    held = local.get("brokerage")
    brokerage = copy.deepcopy(held) if isinstance(held, dict) else {}
    incoming_brokerage = incoming.get("brokerage")
    for key, rec in (incoming_brokerage if isinstance(incoming_brokerage, dict) else {}).items():
        if not isinstance(rec, dict):
            continue
        match = _find_account_key(
            brokerage,
            str(rec.get("broker", "")),
            str(rec.get("account_number", "")),
            statement_year(rec.get("statement_period_end")),
        )
        new_key = key if key not in brokerage else f"{key}:ignored"
        _merge_flag(brokerage, match, new_key, rec)
    return {"koinly": koinly, "brokerage": brokerage}


def _merge_flag(rows: dict[str, Any], match: str | None, new_key: str, incoming: Any) -> None:
    """Mark *rows*[match] with *incoming*'s ignore keys when it is the same row,
    or add *incoming* under *new_key* when there is no match. IN PLACE."""
    if not is_ignored(incoming):
        return
    if match is None:
        rows[new_key] = copy.deepcopy(incoming)
    elif _content(rows[match]) == _content(incoming):
        rows[match] = {**without_ignore(rows[match]), **ignore_fields(incoming)}


def keep_local_ignores(local_slice: Any, new_slice: dict[str, Any]) -> dict[str, Any]:
    """*new_slice* (an owner's incoming ledger slice) with the local ignore flags kept
    on rows identical to an ignored local row apart from the flag. Pure.

    Koinly rows are matched by tax year, brokerage rows by (broker, account,
    tax year), as merge_owner_slots matches them.
    """
    out = copy.deepcopy(new_slice)
    local = local_slice if isinstance(local_slice, dict) else {}
    local_koinly = koinly_slots(local.get("koinly"))
    incoming_koinly = dict(koinly_slots(out.get("koinly")))
    carried = False
    for year, slot in incoming_koinly.items():
        kept = _kept_ignore(local_koinly.get(year), slot)
        if kept:
            incoming_koinly[year] = {**slot, **kept}
            carried = True
    if carried:
        out["koinly"] = incoming_koinly
    local_brokerage = local.get("brokerage")
    incoming_brokerage = out.get("brokerage")
    if not isinstance(local_brokerage, dict) or not isinstance(incoming_brokerage, dict):
        return out
    for rec in incoming_brokerage.values():
        if not isinstance(rec, dict):
            continue
        key = _find_account_key(
            local_brokerage,
            str(rec.get("broker", "")),
            str(rec.get("account_number", "")),
            statement_year(rec.get("statement_period_end")),
        )
        if key is not None:
            rec.update(_kept_ignore(local_brokerage[key], rec))
    return out
