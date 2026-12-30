"""Mark one ledger row (a brokerage statement or a Koinly report) as ignored. No Streamlit.

The flag lives ON the row (``ignored`` / ``ignored_note`` / ``ignored_at``, see
engine.pdf_ledger.IGNORE_KEYS), so it travels with the row through export,
import and the mirror swap with no separate sync, and a row without it is
active. Every total reads engine.pdf_ledger.active_records, so an ignored row
stays in the ledger but is never counted.

Re-import rules:

- A scan (write_brokerage_contribution / write_koinly_contribution): the SAME
  statement (same account and period end) or the SAME Koinly report scanned
  again keeps the flag. A newer statement, or a different report for the year,
  replacing an ignored row is a new row and is active.
- A bundle import (keep_local_ignores): the incoming row's flag wins -- it is
  the sender's decision about their own row -- except that a row ignored here
  stays ignored when the incoming row is identical to it apart from the flag.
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
    _well_formed,
    ignore_fields,
    is_ignored,
    koinly_slots,
    without_ignore,
)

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

    Making a row active removes all three ignore keys. Raises KeyError when the
    row does not exist. A legacy flat Koinly slot is stored as a per-year map.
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
    entries[owner] = slots
    return out


def _kept_ignore(local: Any, incoming: dict[str, Any]) -> dict[str, Any]:
    """The local ignore keys to keep on *incoming*: only when it is the same row, flag aside."""
    if not is_ignored(local) or is_ignored(incoming):
        return {}
    return ignore_fields(local) if without_ignore(local) == without_ignore(incoming) else {}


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
