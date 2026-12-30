"""Per-owner PDF contribution ledger -- the source of truth for Koinly and
brokerage-statement-derived YTD figures, keyed by owner.

Fixes the override bug (docs/superpowers/specs/2026-07-13-spouse-pdf-owner-
attribution-design.md): today, scanning a Koinly report direct-assigns
crypto_stcg_ytd/crypto_ltcg_ytd/crypto_income_ytd on the snapshot, so a second
owner's report silently overwrites the first. This ledger stores one slot per
(doc_type, owner) and the snapshot value becomes SUM(slot) across owners --
one owner behaves identically to today; two owners add.

Brokerage contributions already dedup by account_number (see
engine.brokerage_statement_pdf.pick_latest_per_account); this ledger adds the
owner dimension on top so two owners' distinct accounts both survive a
re-scan, while re-scanning the SAME owner's SAME account still replaces (not
duplicates) that slot -- identical to today's pick_latest_per_account
semantics, just owner-scoped.

Pure functions + per-owner rows in the document store. No Streamlit import (engine/ purity rule).
"""

from __future__ import annotations

import copy
import math
from typing import Any

from engine.brokerage_statement_pdf import (
    BrokerageStatementRecord,
    find_slot_key,
    new_slot_key,
    statement_year,
)
from engine.koinly_report_pdf import KoinlyReport
from engine.store import CorruptStoreError, get_store
from engine.store.namespaces import PDF_LEDGER
from models.ytd_income import HOUSEHOLD, YTD_OWNERS, YTDSnapshot, iso_day

# The YTD fields the statement ledger (brokerage + Koinly) writes to the bucket.
STATEMENT_YTD_FIELDS: tuple[str, ...] = (
    "interest_ytd",
    "tax_exempt_interest_ytd",
    "ordinary_dividends_ytd",
    "stcg_ytd",
    "ltcg_ytd",
    "crypto_stcg_ytd",
    "crypto_ltcg_ytd",
    "crypto_income_ytd",
    "crypto_interest_ytd",
)

# Ledger shape:
# {
#   "koinly": {"<owner>": {"<tax_year>": {"tax_year": int,
#                            "stcg": float, "ltcg": float, "income": float,
#                            "interest": float,  # lending-interest part of income
#                            "captured_at": str, "source": str,
#                            "parser_version": str, "provenance": dict,
#                            "owner_key": str | None}}},
#   "brokerage": {"<owner>": {"<account_number>": {...record.to_dict()...}}},
# }
# Each owner keeps one Koinly slot per tax year (audit-1101 F-10). A ledger
# saved before that holds ONE flat slot per owner; koinly_slots() reads both.
# A second broker's account reusing a number already held by the same owner is
# keyed "<broker>:<account_number>" (see _slot_key_for); readers should take
# the account number from the record dict, not the key.
PdfLedger = dict[str, dict[str, Any]]

_REPORT_IDENTITY_FIELDS = (
    "tax_year",
    "source",
    "parser_version",
    "stcg",
    "ltcg",
    "income",
    "provenance",
    "owner_key",
)


# A row the user marked as ignored (see engine.ledger_ignore): kept in the
# ledger, carried ON the row through export/import/mirror, but left out of every
# total. A missing flag means active, so older ledgers and bundles read as before.
IGNORE_KEYS: tuple[str, ...] = ("ignored", "ignored_note", "ignored_at")


def is_ignored(rec: Any) -> bool:
    """True when the ledger row *rec* is marked ignored (only a literal ``True`` counts)."""
    return isinstance(rec, dict) and rec.get("ignored") is True


def ignore_fields(rec: Any) -> dict[str, Any]:
    """The ignore keys an ignored row holds; empty for an active row."""
    if not is_ignored(rec):
        return {}
    return {k: rec[k] for k in IGNORE_KEYS if k in rec}


def without_ignore(rec: dict[str, Any]) -> dict[str, Any]:
    """*rec* without its ignore keys (a new dict)."""
    return {k: v for k, v in rec.items() if k not in IGNORE_KEYS}


def active_records(ledger: Any) -> PdfLedger:
    """The well-formed *ledger* without ignored rows: what every total reads.

    Koinly entries come back as per-year maps (koinly_slots reads both shapes);
    an owner left with no active row is dropped from that section. Shallow:
    the row dicts are the input's own.
    """
    out: PdfLedger = {}
    clean = _well_formed(ledger)
    older = {(o, k) for o, k, _, _ in superseded_statements(clean)}
    for section, entries in clean.items():
        kept: dict[str, Any] = {}
        for owner, entry in entries.items():
            rows = koinly_slots(entry) if section == "koinly" else entry
            active = {
                k: r
                for k, r in rows.items()
                if not is_ignored(r) and not (section == "brokerage" and (owner, k) in older)
            }
            if active:
                kept[owner] = active
        out[section] = kept
    return out


def superseded_statements(ledger: Any) -> list[tuple[str, str, str, int]]:
    """Active brokerage rows a newer active statement of the same account and
    tax year supersedes, under any owner: ``(owner, key, account, year)``.

    YTD columns are cumulative, so only the LATEST active statement per
    account-year counts; an older period never adds on top of a newer one.
    Statements with the same period end are all kept (a possible double count
    is flagged by engine.ledger_overlap, never silently dropped).
    """
    groups: dict[tuple[str, str, int], list[tuple[str, str, str]]] = {}
    for owner, accounts in _well_formed(ledger).get("brokerage", {}).items():
        for key, rec in accounts.items():
            year = statement_year(rec.get("statement_period_end"))
            if is_ignored(rec) or year is None:
                continue
            account = str(rec.get("account_number", key))
            ident = (str(rec.get("broker", "")), account, year)
            groups.setdefault(ident, []).append(
                (owner, key, str(rec.get("statement_period_end", "")))
            )
    out = []
    for (_, account, year), rows in sorted(groups.items()):
        newest = max(period for _, _, period in rows)
        out += [(o, k, account, year) for o, k, period in sorted(rows) if period < newest]
    return out


def has_ignored_rows(ledger: Any) -> bool:
    """True when any row of *ledger* (brokerage or Koinly, any owner) is ignored."""
    for section, entries in _well_formed(ledger).items():
        for entry in entries.values():
            rows = koinly_slots(entry) if section == "koinly" else entry
            if any(is_ignored(r) for r in rows.values()):
                return True
    return False


def without_ignored_rows(ledger: Any) -> PdfLedger:
    """A deep copy of *ledger* with every ignored row removed.

    The legacy format-4 export uses it: that format cannot tell an older
    reader to skip a row, so it never carries an ignored one. Malformed
    entries are copied unchanged (the bundle parser judges them).
    """
    out: PdfLedger = copy.deepcopy(ledger) if isinstance(ledger, dict) else {}
    for section in _SECTIONS:
        entries = out.get(section)
        if not isinstance(entries, dict):
            continue
        for owner, entry in list(entries.items()):
            if not isinstance(entry, dict):
                continue
            rows = koinly_slots(entry) if section == "koinly" else entry
            if any(is_ignored(r) for r in rows.values()):
                entries[owner] = {k: r for k, r in rows.items() if not is_ignored(r)}
    return out


def _same_report(slot: dict[str, Any], other: dict[str, Any]) -> bool:
    """True when two Koinly slots are the identical report (see
    write_koinly_contribution for why identity is inferred from content)."""
    return all(slot.get(f) == other.get(f) for f in _REPORT_IDENTITY_FIELDS)


def koinly_slots(owner_entry: Any) -> dict[str, dict[str, Any]]:
    """One owner's Koinly slots keyed by tax year (as a string).

    Reads both shapes: the per-year map written since audit-1101 F-10, and
    the single flat slot of a ledger saved before it (recognised by its own
    ``tax_year`` / ``stcg`` keys), which is returned under its tax year.
    """
    if not isinstance(owner_entry, dict):
        return {}
    if "tax_year" in owner_entry or "stcg" in owner_entry:
        year = _koinly_year(owner_entry)
        return {str(year) if year is not None else "unknown": owner_entry}
    return {k: v for k, v in owner_entry.items() if isinstance(v, dict)}


def _iter_koinly(ledger: PdfLedger) -> list[tuple[str, dict[str, Any]]]:
    """Every active (owner, slot) Koinly pair in *ledger*, across all tax years."""
    return [
        (owner, slot)
        for owner, entry in active_records(ledger).get("koinly", {}).items()
        for slot in entry.values()
    ]


def prune_duplicates_elsewhere(
    ledger: PdfLedger, owners: frozenset[str], protected: frozenset[str] = frozenset()
) -> PdfLedger:
    """Return a NEW ledger where every Koinly report / brokerage account held
    by an owner in *owners* is removed from all owners NOT in *owners*.

    Owners in *protected* are never touched (an import must not edit the
    ledger of a person it was not asked to import).

    The bundle-import path writes whole owner slices (replace_owner) and so
    bypasses the move-not-copy prune that write_koinly_contribution and
    write_brokerage_contribution do; without this, the same joint account or
    report filed under a different owner on the receiver is summed twice by
    derive_*_totals (audit-1018 F-08). The incoming (authoritative) owners win.
    """
    out = copy.deepcopy(ledger)
    koinly = out.get("koinly", {})
    for kept in [o for o in owners if o in koinly]:
        kept_slots = koinly_slots(koinly[kept]).values()
        for other in [o for o in koinly if o not in owners and o not in protected]:
            slots = koinly_slots(koinly[other])
            remaining = {
                year: slot
                for year, slot in slots.items()
                if not any(_same_report(slot, k) for k in kept_slots)
            }
            if not remaining:
                del koinly[other]
            elif len(remaining) < len(slots):
                koinly[other] = remaining
    brokerage = out.get("brokerage", {})
    for kept in [o for o in owners if o in brokerage]:
        for other in [o for o in brokerage if o not in owners and o not in protected]:
            for key, rec in list(brokerage[other].items()):
                if isinstance(rec, dict) and _find_account_key(
                    brokerage[kept],
                    str(rec.get("broker", "")),
                    str(rec.get("account_number", key)),
                    statement_year(rec.get("statement_period_end")),
                ):
                    del brokerage[other][key]
    return out


def drop_duplicate_koinly(
    ledger: PdfLedger, imported: frozenset[str], originals: frozenset[str]
) -> tuple[PdfLedger, list[str]]:
    """A NEW ledger without the Koinly reports of *imported* owners that an
    *originals* owner already holds (same report, see _same_report), plus a
    plain-language note per report dropped.

    An import writes whole owner slices, so a report the receiver already held
    under its own owner can arrive again under the mirrored one and be summed
    twice. The copy that was there before the import is the original; it keeps
    its owner. Reports that differ in any identity field are all kept.

    Only active reports take part: an ignored original counts nothing, so it
    never drops a copy, and an ignored import is never counted, so it is kept.
    """
    out = copy.deepcopy(ledger)
    koinly = out.get("koinly", {})
    notes: list[str] = []
    kept = {
        o: [s for s in koinly_slots(koinly[o]).values() if not is_ignored(s)]
        for o in sorted(originals - imported)
        if o in koinly
    }
    for owner in sorted(imported):
        if owner not in koinly:
            continue
        slots = koinly_slots(koinly[owner])
        remaining: dict[str, dict[str, Any]] = {}
        for year, slot in slots.items():
            holder = None
            if not is_ignored(slot):
                holder = next(
                    (o for o, held in kept.items() if any(_same_report(slot, k) for k in held)),
                    None,
                )
            if holder is None:
                remaining[year] = slot
            else:
                notes.append(
                    f"Duplicate Koinly report ignored: the {year} report under {owner} is "
                    f"identical to one already held under {holder}, so it is counted once."
                )
        if not remaining:
            del koinly[owner]
        elif len(remaining) < len(slots):
            koinly[owner] = remaining
    return out, notes


def merge_owner_slots(owner_slice: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    """Return a NEW owner slice: *incoming*'s Koinly and brokerage slots merged into *owner_slice*.

    Slots are matched by what they hold, never by storage key (audit-1101
    F-08): a Koinly report by its tax year, a brokerage statement by (broker,
    account_number, tax year), as write_brokerage_contribution does. Brokerage
    slot keys are opaque and depend on scan order (new_slot_key), so two
    instances can file the same account-year under different keys; a keyed
    merge then kept both (summed twice) and overwrote another year's slot.

    An incoming slot replaces the matching one; a brokerage statement only
    when its period end is the same or newer (the same staleness rule as a
    scan). Unmatched slots on either side are kept.
    """
    koinly = dict(koinly_slots(owner_slice.get("koinly")))
    koinly.update(copy.deepcopy(koinly_slots(incoming.get("koinly"))))
    brokerage = copy.deepcopy(dict(owner_slice.get("brokerage") or {}))
    for rec in (incoming.get("brokerage") or {}).values():
        if not isinstance(rec, dict):
            continue
        broker = str(rec.get("broker", ""))
        number = str(rec.get("account_number", ""))
        period_end = rec.get("statement_period_end")
        key = _find_account_key(brokerage, broker, number, statement_year(period_end))
        if key is None:
            key = new_slot_key(brokerage, broker, number, period_end)
        elif str(brokerage[key].get("statement_period_end", "")) > str(period_end or ""):
            continue
        brokerage[key] = copy.deepcopy(rec)
    return {"koinly": koinly, "brokerage": brokerage}


def _koinly_slot(report: KoinlyReport) -> dict[str, Any]:
    """The ledger slot a Koinly report is stored as."""
    return {
        "tax_year": report.tax_year,
        "stcg": float(report.crypto_stcg),
        "ltcg": float(report.crypto_ltcg),
        "income": float(report.crypto_income),
        "interest": _lending_interest(report.provenance),
        "captured_at": report.captured_at,
        "source": report.source,
        "parser_version": report.parser_version,
        "provenance": report.provenance,
        "owner_key": report.owner_key,
    }


def write_koinly_contribution(ledger: PdfLedger, owner: str, report: KoinlyReport) -> PdfLedger:
    """Return a NEW ledger with *owner*'s Koinly slot for *report*'s tax year
    set to its figures, pruning that SAME report from any OTHER owner slot it
    was previously (mis)filed under.

    Each owner keeps one slot per tax year (audit-1101 F-10): a next-year
    report lands beside, not over, this year's, and an older-year report
    scanned after a newer one fills its own year instead of being skipped
    (the totals are year-gated, so neither shadows the other). Re-writing the
    same owner and tax year replaces that slot (idempotent re-scan). A
    different owner's DISTINCT report is untouched (additive across owners,
    the module's core purpose).

    Koinly reports carry no account number (unlike brokerage statements), so
    cross-owner report identity is inferred from content: tax_year, source,
    parser_version, the parsed stcg/ltcg/income figures, provenance, and
    owner_key -- everything a re-scan of the IDENTICAL PDF reproduces
    byte-for-byte. captured_at is deliberately excluded from the identity
    check: it is the one field guaranteed to differ between scans of the same
    file, so comparing it would make every re-scan look like a "different"
    report and defeat the prune entirely. Two owners' genuinely distinct
    reports would have to collide on stcg, ltcg, income, AND provenance
    (which includes a page count) to be misidentified as the same report --
    a coincidence real transaction data does not produce.

    Without this, an owner-resolution change (e.g. a scan run before
    instance identity was set lands under the "household" fallback, then a
    later re-scan after identity is set writes the identical report under
    "you") leaves BOTH slots behind, and derive_koinly_totals sums every
    owner bucket -- doubling crypto_stcg_ytd/crypto_ltcg_ytd/
    crypto_income_ytd. That OVERSTATES income, which UNDERSTATES remaining
    Roth conversion headroom -- a silent cost, not an obviously wrong number.
    """
    updated: PdfLedger = {
        "koinly": dict(ledger.get("koinly", {})),
        "brokerage": dict(ledger.get("brokerage", {})),
    }
    new_slot = _koinly_slot(report)
    # Re-scanning the SAME report keeps the user's ignore flag only when every
    # copy of it is ignored (an active copy wins, see _merged_ignore); a
    # different report for the year is a new row and is active.
    new_slot.update(_merged_ignore(_koinly_copies(updated, new_slot)))

    # Prune the same report from every OTHER owner so a stale owner
    # assignment (e.g. the "household" fallback later corrected to a named
    # owner) MOVES the slot rather than leaving a duplicate that
    # derive_koinly_totals would sum a second time.
    for other_owner, entry in list(updated["koinly"].items()):
        if other_owner == owner:
            continue
        slots = koinly_slots(entry)
        remaining = {y: s for y, s in slots.items() if not _same_report(s, new_slot)}
        if not remaining:
            del updated["koinly"][other_owner]
        elif len(remaining) < len(slots):
            updated["koinly"][other_owner] = remaining

    owner_slots = dict(koinly_slots(updated["koinly"].get(owner)))
    owner_slots[str(report.tax_year)] = new_slot
    updated["koinly"][owner] = owner_slots
    return updated


def write_brokerage_contribution(
    ledger: PdfLedger, owner: str, record: BrokerageStatementRecord
) -> PdfLedger:
    """Return a NEW ledger with *record* written into *owner*'s brokerage
    slot, keyed by account_number (broker-qualified on a number collision).

    Account identity is (broker, account_number), not account_number alone,
    and each account keeps one slot per statement tax year (audit-1026 F-15):
    a next-year statement lands beside, not over, the current year's.
    Re-writing the same account and year under the SAME owner replaces that
    slot only when *record*'s statement_period_end is the same or newer than
    the stored slot's (mirrors pick_latest_per_account's comparison, C14
    audit-0721) -- an out-of-order scan (e.g. Dec statement processed after
    Jan) leaves the newer stored record untouched.

    The same account arriving under a DIFFERENT owner MOVES the slot instead
    of duplicating it: resolve_account_owner falls back to instance_owner,
    which the user can change at Setup > Command Center, so a re-scan can
    legitimately land the same account under a new owner (audit-0823 C2).
    The staleness comparison above is therefore evaluated cross-owner (every
    owner's copy of this account, not just the target owner's), so an older
    statement arriving under a new owner cannot clobber a newer one already
    stored under the old owner. A genuinely different account_number (or the
    same number at a different broker) remains a separate, additive slot.
    """
    updated: PdfLedger = {
        "koinly": dict(ledger.get("koinly", {})),
        "brokerage": {k: dict(v) for k, v in ledger.get("brokerage", {}).items()},
    }

    # Staleness guard, evaluated across EVERY owner rather than just *owner*:
    # resolve_account_owner falls back to instance_owner, which the user can
    # change at Setup > Command Center, so the same account can arrive under a
    # different owner on a later scan (audit-0823 C2).
    for accounts in updated["brokerage"].values():
        key = _slot_key_for(accounts, record)
        if (
            key is not None
            and str(accounts[key].get("statement_period_end", "")) > record.statement_period_end
        ):
            return updated
    # Re-importing the SAME statement keeps the user's ignore flag only when
    # every copy of it is ignored (an active copy wins, see _merged_ignore); a
    # newer one replacing it is a new statement and is active.
    carried = same_statement_ignore(updated, record)

    # Prune the same account from every OTHER owner so an owner change MOVES
    # the slot rather than leaving a duplicate that derive_brokerage_totals
    # would sum a second time.
    for other_owner, accounts in updated["brokerage"].items():
        if other_owner == owner:
            continue
        key = _slot_key_for(accounts, record)
        if key is not None:
            del accounts[key]

    owner_accounts = dict(updated["brokerage"].get(owner, {}))
    key = _slot_key_for(owner_accounts, record)
    if key is None:
        # Plain account_number when free; broker- / year-qualified only when
        # another broker's account or another year of this account holds it
        # (audit-1008 F-55, audit-1026 F-15).
        key = new_slot_key(
            owner_accounts, record.broker, record.account_number, record.statement_period_end
        )
    owner_accounts[key] = {**record.to_dict(), **carried}
    updated["brokerage"][owner] = owner_accounts
    return updated


IGNORE_CLEARED_NOTICE = "Ignore flag cleared: an active copy of this statement was found."


def _statement_copies(ledger: Any, record: BrokerageStatementRecord) -> list[dict[str, Any]]:
    """Every ledgered row that IS *record*: any owner, same account, tax year and period end."""
    copies = []
    for accounts in _well_formed(ledger).get("brokerage", {}).values():
        key = _slot_key_for(accounts, record)
        if key is not None and str(accounts[key].get("statement_period_end", "")) == (
            record.statement_period_end
        ):
            copies.append(accounts[key])
    return copies


def _merged_ignore(copies: list[dict[str, Any]]) -> dict[str, Any]:
    """The ignore keys a rewrite of these copies of one row keeps.

    The flag only when EVERY copy is ignored: a dedupe never trades an active
    copy for an ignored one, because a lost ignore decision is visible and
    recoverable but lost counted income is not. With mixed flags only the
    note is kept, so the user can ignore the row again.
    """
    ignored = [c for c in copies if is_ignored(c)]
    if not ignored:
        return {}
    if len(ignored) == len(copies):
        return ignore_fields(ignored[0])
    note = ignored[0].get("ignored_note")
    return {"ignored_note": note} if note else {}


def _mixed(copies: list[dict[str, Any]]) -> bool:
    flags = {is_ignored(c) for c in copies}
    return flags == {True, False}


def same_statement_ignore(ledger: Any, record: BrokerageStatementRecord) -> dict[str, Any]:
    """The ignore keys a rescan of *record* keeps (see _merged_ignore); empty when none."""
    return _merged_ignore(_statement_copies(ledger, record))


def statement_is_ignored(ledger: Any, record: BrokerageStatementRecord) -> bool:
    """True when *record* is already in the ledger and a rescan of it stays ignored."""
    return same_statement_ignore(ledger, record).get("ignored") is True


def ignore_cleared(ledger: Any, record: BrokerageStatementRecord) -> bool:
    """True when writing *record* clears an ignore flag (an active copy of it exists)."""
    return _mixed(_statement_copies(ledger, record))


def _koinly_copies(ledger: Any, slot: dict[str, Any]) -> list[dict[str, Any]]:
    """Every Koinly slot (any owner) that is the same report as *slot*."""
    return [
        s
        for entry in _well_formed(ledger).get("koinly", {}).values()
        for s in koinly_slots(entry).values()
        if _same_report(s, slot)
    ]


def koinly_ignore_cleared(ledger: Any, report: KoinlyReport) -> bool:
    """True when writing *report* clears an ignore flag (an active copy of it exists)."""
    return _mixed(_koinly_copies(ledger, _koinly_slot(report)))


def _slot_key_for(accounts: dict[str, Any], record: BrokerageStatementRecord) -> str | None:
    """Key of *record*'s account-and-tax-year slot among one owner's
    brokerage slots, or None.

    Account identity is (broker, account_number), matching how
    account_overrides is keyed (engine.account_attribution) -- two brokers
    reusing a number string are two distinct accounts (audit-1008 F-55). Each
    account keeps one slot per statement tax year (audit-1026 F-15). Slot keys
    are opaque (see new_slot_key); a legacy year-less key matches by the year
    of the record it holds.
    """
    return _find_account_key(
        accounts,
        record.broker,
        record.account_number,
        statement_year(record.statement_period_end),
    )


def _find_account_key(
    accounts: dict[str, Any], broker: str, account_number: str, year: int | None
) -> str | None:
    """Key of (broker, account_number, tax year) among one owner's brokerage slots, or None."""
    return find_slot_key(
        (
            (
                key,
                str(rec.get("broker", "")),
                str(rec.get("account_number", key)),
                statement_year(rec.get("statement_period_end")),
            )
            for key, rec in accounts.items()
            if isinstance(rec, dict)
        ),
        broker,
        account_number,
        year,
    )


def _record_year(rec: dict[str, Any]) -> int | None:
    """Tax year a brokerage slot reports (its statement_period_end year)."""
    day = iso_day(rec.get("statement_period_end"))
    return int(day[:4]) if day else None


def _in_year(year: int | None, tax_year: int | None) -> bool:
    """True when a slot counts toward *tax_year* (None = no gate). A slot
    whose year cannot be read is kept, as before the gate existed."""
    return tax_year is None or year is None or year == tax_year


def _koinly_year(slot: dict[str, Any]) -> int | None:
    try:
        return int(slot["tax_year"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def count_rows_in_year(ledger: Any, owner: str, tax_year: int | None) -> int:
    """Rows (Koinly reports + brokerage accounts) of *owner* that count for *tax_year*.

    The same year gate the derive_* totals use, so a preview can say how many
    rows will actually land in this year's totals (ignored rows never do).
    """
    ledger = active_records(ledger)
    koinly = sum(
        1
        for slot in koinly_slots(ledger.get("koinly", {}).get(owner)).values()
        if _in_year(_koinly_year(slot), tax_year)
    )
    brokerage = sum(
        1
        for rec in (ledger.get("brokerage", {}).get(owner) or {}).values()
        if isinstance(rec, dict) and _in_year(_record_year(rec), tax_year)
    )
    return koinly + brokerage


def statement_in_tax_year(rec: BrokerageStatementRecord, tax_year: int | None) -> bool:
    """True when *rec*'s figures count toward *tax_year* (the same gate the
    year-gated totals use; a statement whose period cannot be read is kept)."""
    return _in_year(_record_year({"statement_period_end": rec.statement_period_end}), tax_year)


def off_year_contributions(
    ledger: PdfLedger,
    tax_year: int,
    *,
    koinly: bool = True,
    brokerage: bool = True,
) -> list[str]:
    """Plain-language notes for ledgered documents NOT counted in *tax_year*.

    Statement YTD columns and Koinly reports cover one tax year. A document
    from another year stays in the ledger (it is still right for its own
    year) but is skipped by the *tax_year*-gated totals (audit-1008 F-10);
    these notes tell the user why it was not applied. *koinly* / *brokerage*
    select which document kinds are described.
    """
    notes: list[str] = []
    for owner, slot in sorted(_iter_koinly(ledger) if koinly else (), key=lambda p: p[0]):
        year = _koinly_year(slot)
        if not _in_year(year, tax_year):
            notes.append(
                f"Koinly report for {year} ({owner}) was not counted: "
                f"the YTD snapshot is for {tax_year}."
            )
    held = active_records(ledger).get("brokerage", {}) if brokerage else {}
    for owner, accounts in sorted(held.items()):
        for rec in accounts.values():
            if not isinstance(rec, dict):
                continue
            year = _record_year(rec)
            if not _in_year(year, tax_year):
                notes.append(
                    _statement_off_year_text(
                        str(rec.get("broker", "")),
                        str(rec.get("account_number", "?")),
                        owner,
                        rec.get("statement_period_end"),
                        year,
                        tax_year,
                    )
                )
    return notes


def _statement_off_year_text(
    broker: str,
    account_number: str,
    owner: str,
    period_end: object,
    year: int | None,
    tax_year: int,
) -> str:
    return (
        f"{broker.title()} statement for account {account_number} ({owner}) ends "
        f"{period_end}, so its {year} figures were not counted: "
        f"the YTD snapshot is for {tax_year}."
    )


def off_year_statement_note(rec: BrokerageStatementRecord, owner: str, tax_year: int) -> str | None:
    """The off-year note for one parsed statement, or None when it counts.

    Same wording as :func:`off_year_contributions`, for a record that is not
    (yet) in the ledger -- e.g. one held for the user's confirmation.
    """
    if statement_in_tax_year(rec, tax_year):
        return None
    year = _record_year({"statement_period_end": rec.statement_period_end})
    return _statement_off_year_text(
        rec.broker, rec.account_number, owner, rec.statement_period_end, year, tax_year
    )


def derive_koinly_totals(ledger: PdfLedger, tax_year: int | None = None) -> dict[str, float]:
    """Sum Koinly stcg/ltcg/income across every owner slot in the ledger.

    Empty ledger -> all zeros. Single owner -> identical to that owner's raw
    report values (non-regression). Multiple owners -> summed (the fix).
    With *tax_year*, a report for any other year is skipped (audit-1008 F-10).
    """
    slots = [v for _, v in _iter_koinly(ledger) if _in_year(_koinly_year(v), tax_year)]
    return {
        "stcg": sum(_num(v.get("stcg")) for v in slots),
        "ltcg": sum(_num(v.get("ltcg")) for v in slots),
        "income": sum(_num(v.get("income")) for v in slots),
    }


def _lending_interest(provenance: Any) -> float:
    """The Koinly "Lending interest" income row, from a report's provenance."""
    if not isinstance(provenance, dict):
        return 0.0
    by_category = provenance.get("income_by_category")
    if not isinstance(by_category, dict):
        return 0.0
    return _num(by_category.get("Lending interest"))


def _num(value: Any) -> float:
    """*value* as a finite float; null, non-numeric and non-finite count as 0."""
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return out if math.isfinite(out) else 0.0


def derive_koinly_interest(ledger: PdfLedger, tax_year: int | None = None) -> float:
    """Sum the Koinly "Lending interest" part of crypto income across owners.

    Lending interest is interest, so it is net investment income under IRC
    §1411(c)(1)(A)(i), unlike staking rewards and airdrops (audit-1008 F-54).
    It is already inside each slot's ``income``; this is only the NII part.
    Slots written before the ``interest`` key existed fall back to the
    report's stored per-category provenance. Same *tax_year* gate as
    derive_koinly_totals.
    """
    total = 0.0
    for _, slot in _iter_koinly(ledger):
        if not _in_year(_koinly_year(slot), tax_year):
            continue
        if "interest" in slot:
            total += _num(slot.get("interest"))
        else:
            total += _lending_interest(slot.get("provenance"))
    return total


def latest_brokerage_period_end(ledger: PdfLedger, tax_year: int | None = None) -> str | None:
    """Newest ``statement_period_end`` across every ledgered brokerage record.

    The as-of of brokerage-derived YTD totals for the manual-entry supersede
    rule (redesign PR 1b). The newest, not the oldest, statement is used so
    one stale account cannot pin hand entries in place forever. Unparsable
    dates are ignored. With *tax_year*, only that year's statements count --
    the same ones derive_brokerage_totals sums for it.
    """
    dates = [
        iso_day(rec.get("statement_period_end"))
        for accounts in active_records(ledger).get("brokerage", {}).values()
        for rec in accounts.values()
        if isinstance(rec, dict) and _in_year(_record_year(rec), tax_year)
    ]
    return max((d for d in dates if d), default=None)


def latest_koinly_capture(ledger: PdfLedger, tax_year: int | None = None) -> str | None:
    """Newest Koinly report capture date: the best as-of a Koinly PDF offers.
    With *tax_year*, only reports for that year count."""
    dates = [
        iso_day(v.get("captured_at"))
        for _, v in _iter_koinly(ledger)
        if _in_year(_koinly_year(v), tax_year)
    ]
    return max((d for d in dates if d), default=None)


def apply_koinly_totals(ytd: YTDSnapshot, ledger: PdfLedger) -> tuple[str, ...]:
    """Land Koinly crypto totals on *ytd* IN PLACE, then settle manual marks.

    The one place the Koinly -> YTD mapping lives (it was duplicated in
    views/ytd_income/_partials/_sync_scan.py and views/setup/data_bridge.py).
    Only reports for ``ytd.tax_year`` count (audit-1008 F-10).
    Returns the hand-entered keys kept because they are newer than the reports.
    """
    totals = derive_koinly_totals(ledger, tax_year=ytd.tax_year)
    ytd.set_household("crypto_stcg_ytd", totals["stcg"])
    ytd.set_household("crypto_ltcg_ytd", totals["ltcg"])
    ytd.set_household("crypto_income_ytd", totals["income"])
    ytd.set_household("crypto_interest_ytd", derive_koinly_interest(ledger, tax_year=ytd.tax_year))
    return ytd.settle_manual_marks(
        as_of=latest_koinly_capture(ledger, tax_year=ytd.tax_year), owner=HOUSEHOLD
    )


def derive_brokerage_totals(ledger: PdfLedger, tax_year: int | None = None) -> dict[str, float]:
    """Sum brokerage-derived YTD fields across every (owner, account_number)
    slot in the ledger, using the same field mapping as
    engine.brokerage_statement_pdf.aggregate_to_ytd_fields.

    Deliberately re-implemented here (not delegating to
    aggregate_to_ytd_fields) because that function takes a flat
    dict[account_number, record]; the ledger is owner-scoped
    dict[owner, dict[account_number, record_dict]], so the flattening step
    (across owners) belongs in this module.

    WARNING: the returned "ordinary_dividends_ytd" key holds the FULL taxable
    dividend total (Form 1040 line 3b in substance), NOT the non-qualified
    remainder that YTDSnapshot.ordinary_dividends_ytd expects. Callers must
    land this dict via engine.portfolio_sync.ytd.apply_brokerage_totals,
    which subtracts qualified_dividends_ytd -- assigning it directly
    double-counts qualified dividends (audit-0823 C1).

    With *tax_year*, a statement whose period ends in another year is skipped:
    its YTD columns are that year's figures, not this one's (audit-1008 F-10).
    Pass the YTD snapshot's tax_year at every call site that lands totals.
    Rows the user ignored are skipped (active_records).
    """
    totals = {
        "interest_ytd": 0.0,
        "tax_exempt_interest_ytd": 0.0,
        "ordinary_dividends_ytd": 0.0,
        "stcg_ytd": 0.0,
        "ltcg_ytd": 0.0,
    }
    for owner_accounts in active_records(ledger).get("brokerage", {}).values():
        for rec_dict in owner_accounts.values():
            if not isinstance(rec_dict, dict):
                continue
            if not _in_year(_record_year(rec_dict), tax_year):
                continue
            totals["interest_ytd"] += _num(rec_dict.get("interest_taxable_ytd"))
            totals["tax_exempt_interest_ytd"] += _num(
                rec_dict.get("interest_tax_exempt_ytd")
            ) + _num(rec_dict.get("dividends_tax_exempt_ytd"))
            totals["ordinary_dividends_ytd"] += _num(rec_dict.get("dividends_taxable_ytd"))
            totals["stcg_ytd"] += _num(rec_dict.get("stcg_net_ytd"))
            totals["ltcg_ytd"] += _num(rec_dict.get("ltcg_net_ytd"))
    return totals


def _owner_ledger(ledger: PdfLedger, owner: str) -> PdfLedger:
    """*ledger* narrowed to one owner's sections (shallow: nothing is mutated)."""
    return {s: {owner: ledger[s][owner]} for s in _SECTIONS if owner in ledger.get(s, {})}


def _well_formed(ledger: Any) -> PdfLedger:
    """*ledger* without null or malformed nested records (display path only).

    Sections and owner entries that are not mappings, and brokerage account
    records that are not mappings, are skipped rather than crashing the form.
    """
    out: PdfLedger = {}
    if not isinstance(ledger, dict):
        return out
    for section in _SECTIONS:
        entries = ledger.get(section)
        if not isinstance(entries, dict):
            continue
        clean: dict[str, Any] = {}
        for owner, entry in entries.items():
            if not isinstance(entry, dict):
                continue
            if section == "brokerage":
                entry = {a: r for a, r in entry.items() if isinstance(r, dict)}
            clean[owner] = entry
        out[section] = clean
    return out


def rederive_ordinary_dividends(ytd: YTDSnapshot, ledger: PdfLedger) -> None:
    """Re-split the statements' taxable dividends after qualified dividends change. IN PLACE.

    Per owner, ordinary = that owner's taxable dividends minus that owner's
    qualified dividends, floored at 0 (a joint "household" row has no qualified
    part); the household bucket is the sum of those parts, so a qualified amount
    saved after a statement was read is never counted in both. Does nothing
    without an attributed snapshot or statement dividends for ``ytd.tax_year``.
    """
    if not ytd.by_owner:
        return
    clean = active_records(ledger)
    taxable = {
        owner: derive_brokerage_totals({"brokerage": {owner: accounts}}, ytd.tax_year)[
            "ordinary_dividends_ytd"
        ]
        for owner, accounts in clean.get("brokerage", {}).items()
    }
    if not any(v > 0 for v in taxable.values()):
        return
    ordinary = sum(
        max(0.0, v - (ytd.owner_value(o, "qualified_dividends_ytd") if o in YTD_OWNERS else 0.0))
        for o, v in taxable.items()
    )
    ytd.set_household("ordinary_dividends_ytd", ordinary)
    ytd.settle_manual_marks(
        as_of=latest_brokerage_period_end(clean, tax_year=ytd.tax_year), owner=HOUSEHOLD
    )


def statement_amounts_by_owner(ledger: PdfLedger, ytd: YTDSnapshot) -> dict[str, dict[str, float]]:
    """Per YTD field, the statement-derived amount by ledger owner (display only).

    ``{field: {"you": x, "spouse": y, "household": z}}``, zero parts and
    all-zero fields omitted. Each part is that owner's ledger rows (derived
    with the same derive_* functions that fill the bucket, one owner section
    at a time); "household" is only rows filed under the "household" owner
    (joint accounts). Nothing here is stored: the bucket total is unchanged.

    Ordinary dividends are the statement total minus qualified dividends in
    the bucket (apply_brokerage_totals), so the shares are scaled down to fit
    the bucket.
    """
    tax_year = ytd.tax_year
    raw: dict[str, dict[str, float]] = {}
    ledger = active_records(ledger)
    owners = {o for s in _SECTIONS for o in ledger.get(s, {})}
    for owner in sorted(owners):
        part = _owner_ledger(ledger, owner)
        values = dict(derive_brokerage_totals(part, tax_year=tax_year))
        koinly = derive_koinly_totals(part, tax_year=tax_year)
        values["crypto_stcg_ytd"] = koinly["stcg"]
        values["crypto_ltcg_ytd"] = koinly["ltcg"]
        values["crypto_income_ytd"] = koinly["income"]
        values["crypto_interest_ytd"] = derive_koinly_interest(part, tax_year=tax_year)
        label = owner if owner in YTD_OWNERS else HOUSEHOLD
        for field_name, amount in values.items():
            slot = raw.setdefault(field_name, {})
            slot[label] = slot.get(label, 0.0) + amount
    out: dict[str, dict[str, float]] = {}
    for field_name in STATEMENT_YTD_FIELDS:
        bucket = ytd.household_value(field_name)
        shares = raw.get(field_name, {})
        scale = 1.0
        total = sum(shares.values())
        if field_name == "ordinary_dividends_ytd":
            if ytd.by_owner:
                # The bucket rule (taxable - qualified, floored at 0), per owner.
                shares = {
                    o: max(
                        0.0,
                        v
                        - (
                            ytd.owner_value(o, "qualified_dividends_ytd")
                            if o in YTD_OWNERS
                            else 0.0
                        ),
                    )
                    for o, v in shares.items()
                }
            elif total > 0:
                scale = min(1.0, max(0.0, bucket) / total)
        parts = {o: round(v * scale, 2) for o, v in shares.items()}
        parts = {o: v for o, v in parts.items() if abs(v) >= 0.005}
        if parts:
            out[field_name] = parts
    return out


def statement_split_by_owner(ledger: PdfLedger, ytd: YTDSnapshot) -> dict[str, dict[str, float]]:
    """:func:`statement_amounts_by_owner` with "household" = the REST of the bucket.

    The parts add up to ``ytd.household_value(field)``: "you"/"spouse" are
    their statement rows, "household" is everything else in the bucket (joint
    rows, sync, hand-entered household values).
    """
    amounts = statement_amounts_by_owner(ledger, ytd)
    out: dict[str, dict[str, float]] = {}
    for field_name, parts in amounts.items():
        people = {o: v for o, v in parts.items() if o in YTD_OWNERS}
        rest = round(ytd.household_value(field_name) - sum(people.values()), 2)
        merged = {**people, HOUSEHOLD: rest}
        out[field_name] = {o: v for o, v in merged.items() if abs(v) >= 0.005}
    return out


def extract_owner(ledger: PdfLedger, owner: str) -> dict:
    """Return the exporter's owner-agnostic ledger slice: the inner values under `owner`."""
    koinly = copy.deepcopy(ledger.get("koinly", {}).get(owner, {}))
    brokerage = copy.deepcopy(ledger.get("brokerage", {}).get(owner, {}))
    return {"koinly": koinly, "brokerage": brokerage}


def replace_owner(ledger: PdfLedger, owner: str, slice_: dict) -> PdfLedger:
    """Return a new ledger with `owner`'s koinly/brokerage entries replaced by `slice_`.
    An empty section in `slice_` removes that owner from that section (full reset)."""
    out = copy.deepcopy(ledger)
    out.setdefault("koinly", {})
    out.setdefault("brokerage", {})
    for section in ("koinly", "brokerage"):
        payload = slice_.get(section) or {}
        if payload:
            out[section][owner] = copy.deepcopy(payload)
        else:
            out[section].pop(owner, None)
    return out


# ---------------------------------------------------------------------------
# Saved ledger -- document store namespace ``pdf_ledger``, one row per owner:
# {"koinly": {<tax_year>: <slot>}, "brokerage": {<account>: {...}}}, each
# section optional (an older row holds one flat Koinly slot; see koinly_slots).
# ---------------------------------------------------------------------------

_SECTIONS = ("koinly", "brokerage")


def save_ledger(ledger: PdfLedger) -> None:
    """Persist *ledger* as one row per owner; an owner no longer in it loses its row.

    One transaction. Raises CorruptStoreError, writing nothing, rather than
    replace or remove an owner's unreadable row.
    """
    owners = sorted({owner for section in _SECTIONS for owner in ledger.get(section, {})})
    store = get_store()
    with store.transaction():
        for owner in store.keys(PDF_LEDGER):
            if owner not in owners:
                store.get(PDF_LEDGER, key=owner)  # CorruptStoreError for an unreadable row
                store.delete(PDF_LEDGER, key=owner)
        for owner in owners:
            row = {s: ledger[s][owner] for s in _SECTIONS if owner in ledger.get(s, {})}
            store.put(PDF_LEDGER, row, key=owner)


def load_ledger() -> PdfLedger:
    """Assemble the ledger from its per-owner rows.

    Both doc-type keys are always present (forward compatibility, as before).
    An unreadable owner row is skipped -- today's tolerance for a corrupt
    ledger, narrowed to that owner.
    """
    store = get_store()
    ledger: PdfLedger = {"koinly": {}, "brokerage": {}}
    for owner in store.keys(PDF_LEDGER):
        try:
            row = store.get(PDF_LEDGER, key=owner)
        except CorruptStoreError:
            continue
        if not isinstance(row, dict):
            continue
        for section in _SECTIONS:
            if isinstance(row.get(section), dict):
                ledger[section][owner] = row[section]
    return ledger
