"""Brokerage statements that may sit in BOTH people's ledger slots. No Streamlit.

A joint account's statement can reach the ledger twice -- once under each
person -- after an import, and the derived totals would then count it twice.
This module only DETECTS that: nothing is merged or removed, because deciding
that two records are one statement on weak evidence deletes real data. The
user fixes it by hand under "Statement account attribution".

Evidence is deliberately strict: the same broker, the same tax year and the
same FULL account identifier. A masked number, one with fewer than four
digits, a report with no broker name, an undated period and any owner other
than you/spouse/household never match; they are skipped silently.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from engine.brokerage_statement_pdf import statement_year
from engine.pdf_ledger import is_ignored

_OWNERS: tuple[str, ...] = ("you", "spouse", "household")
_MASK_CHARS = "*•●#.…"
_MASKED_RUN = re.compile(r"[xX]{2,}")
_MIN_DIGITS = 4


@dataclass(frozen=True)
class DoubleCountSuspect:
    """One statement (broker, account, tax year) held under more than one owner."""

    broker: str
    last4: str
    tax_year: int

    def message(self) -> str:
        return (
            f"Possible double count: a {self.broker} statement for account ending "
            f"{self.last4}, tax year {self.tax_year}, is held under more than one owner. If it is "
            "one statement it is counted twice. Nothing was removed; fix it under "
            "Statement account attribution."
        )


def _full_account_id(number: Any) -> str | None:
    """The comparable form of a full account number, or None for a masked or short one."""
    text = str(number).strip() if number is not None else ""
    if not text or any(c in text for c in _MASK_CHARS) or _MASKED_RUN.search(text):
        return None
    if sum(c.isdigit() for c in text) < _MIN_DIGITS:
        return None
    return re.sub(r"[\s-]", "", text).upper()


def _identities(records: Any) -> dict[tuple[str, str, int], str]:
    """(broker, account, tax year) -> the broker's display name, for one owner's records."""
    found: dict[tuple[str, str, int], str] = {}
    if not isinstance(records, Mapping):
        return found
    for rec in records.values():
        if not isinstance(rec, Mapping) or is_ignored(rec):
            continue  # an ignored row is counted nowhere, so it cannot be counted twice
        broker = str(rec.get("broker") or "").strip()
        account = _full_account_id(rec.get("account_number"))
        year = statement_year(rec.get("statement_period_end"))
        if broker and account and year is not None:
            found[(broker.casefold(), account, year)] = broker
    return found


def possible_double_counts(ledger: Mapping[str, Any] | None) -> tuple[DoubleCountSuspect, ...]:
    """Statements held under both people on the same evidence, oldest tax year first. Pure."""
    by_owner = ledger.get("brokerage") if isinstance(ledger, Mapping) else None
    if not isinstance(by_owner, Mapping):
        return ()
    held = {slot: _identities(by_owner.get(slot)) for slot in _OWNERS}
    names: dict[tuple[str, str, int], str] = {}
    shared: set[tuple[str, str, int]] = set()
    for i, a in enumerate(_OWNERS):
        for b in _OWNERS[i + 1 :]:
            shared |= set(held[a]) & set(held[b])
            names.update({k: held[a].get(k) or held[b][k] for k in set(held[a]) & set(held[b])})
    ordered = sorted(shared, key=lambda k: (k[2], k[0], k[1]))
    return tuple(DoubleCountSuspect(names[k], k[1][-4:], k[2]) for k in ordered)
