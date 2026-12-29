"""Keep the newer statement, once, when two slots hold the same one. Synthetic data."""

from __future__ import annotations

from types import SimpleNamespace

from engine.bridge_import import _apply_ledger


def _rec(end: str, number: str = "123") -> dict:
    return {"broker": "B", "account_number": number, "statement_period_end": end}


def _ledger(**owners: dict) -> dict:
    return {"koinly": {}, "brokerage": dict(owners)}


def _bundle(ledger: dict) -> SimpleNamespace:
    return SimpleNamespace(records=SimpleNamespace(ledger=ledger))


def _run(local: dict, incoming: dict, slots: set[str]) -> tuple[dict, list[str]]:
    notices: list[str] = []
    out = _apply_ledger(local, _bundle(incoming), frozenset(slots), True, notices)
    return out, notices


def test_local_newer_keeps_local_drops_incoming() -> None:
    mine = _rec("2026-10-31")
    out, notices = _run(
        _ledger(you={"k9": mine}), _ledger(spouse={"k1": _rec("2026-02-28")}), {"spouse"}
    )
    assert out["brokerage"]["you"] == {"k9": mine}
    assert out["brokerage"].get("spouse", {}) == {}
    assert len(notices) == 1
    assert "ending 123" in notices[0]
    assert "2026" in notices[0]
    assert "existing" in notices[0]


def test_local_older_in_unselected_slot_is_dropped() -> None:
    newer = _rec("2026-10-31")
    out, notices = _run(
        _ledger(you={"k9": _rec("2026-02-28")}), _ledger(spouse={"k1": newer}), {"spouse"}
    )
    assert out["brokerage"]["spouse"] == {"k1": newer}
    assert out["brokerage"].get("you", {}) == {}
    assert len(notices) == 1
    assert "imported copy" in notices[0]


def test_tie_keeps_local() -> None:
    mine = _rec("2026-06-30")
    out, notices = _run(
        _ledger(you={"k9": mine}), _ledger(spouse={"k1": _rec("2026-06-30")}), {"spouse"}
    )
    assert out["brokerage"]["you"] == {"k9": mine}
    assert out["brokerage"].get("spouse", {}) == {}
    assert len(notices) == 1


def test_different_tax_years_keep_both() -> None:
    out, notices = _run(
        _ledger(you={"k9": _rec("2025-12-31")}),
        _ledger(spouse={"k1": _rec("2026-06-30")}),
        {"spouse"},
    )
    assert list(out["brokerage"]["you"]) == ["k9"]
    assert list(out["brokerage"]["spouse"]) == ["k1"]
    assert notices == []


def test_household_entry_keeps_its_slot_with_newer_content() -> None:
    newer = _rec("2026-10-31")
    local = _ledger(you={"k9": newer})
    incoming = _ledger(spouse={}, household={"h1": _rec("2026-02-28")})
    out, notices = _run(local, incoming, {"spouse"})
    assert list(out["brokerage"]["household"].values()) == [newer]
    assert out["brokerage"].get("you", {}) == {}
    assert len(notices) == 1


def test_fully_selected_import_still_moves_not_copies() -> None:
    out, notices = _run(
        _ledger(you={"k9": _rec("2026-10-31")}),
        _ledger(spouse={"k1": _rec("2026-02-28")}),
        {"you", "spouse"},
    )
    assert out["brokerage"].get("you", {}) == {}
    assert list(out["brokerage"]["spouse"]) == ["k1"]
    assert notices == []
