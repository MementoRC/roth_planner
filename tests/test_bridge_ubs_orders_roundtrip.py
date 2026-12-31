"""UBS exercise orders travel in the v5 .enc bundle (synthetic data only).

The #165 STCG correction is re-derived from the stored orders. They live in a
store the bundle never carried, so a receiver corrected nothing. Drives the real
chain: build_bundle_v5 -> seal -> unseal -> _parse_payload -> plan_import ->
_apply_ready_import, over an empty store and session (as on Pages).
"""

from __future__ import annotations

import json
from datetime import date
from typing import Any

import pytest

import engine.demo_mode as demo_mod
import engine.ubs_activity_store as ubs
import views.setup.data_bridge as db
from engine.bridge_bundle import build_bundle_v5, mirror_bundle, parse_v5
from engine.bridge_import import plan_import
from engine.data_bridge_crypto import derive_pubkey, seal, unseal
from engine.portfolio_sync.shapes import AccountSummary, PortfolioSnapshot
from engine.store import SINGLE_KEY, get_store
from engine.store.namespaces import UBS_ACTIVITY
from models.ytd_income import YTDSnapshot
from tests.test_ubs_exercise_ytd import _ledger_with_ubs_record, _make_order
from views.setup._state import _drain_pending_defaults

_PRIV = bytes(range(1, 33))
_NOW = "2026-12-01T10:00:00+00:00"
BARGAIN = 20_000.0
FEES = 40.0


def _orders() -> list:
    return [
        _make_order("REF1", date(2026, 3, 10), bargain_element=BARGAIN, fees=FEES),
        _make_order("REF2", date(2026, 4, 2), bargain_element=1_000.0, fees=5.0),
    ]


def _bundle(orders: list | None, *, exporter: str = "you") -> dict:
    return build_bundle_v5(
        setup_scalars={"your_age": 61, "spouse_age": 55, "filing_status": "MFJ"},
        snapshot=PortfolioSnapshot(
            accounts=[AccountSummary("brokerage", exporter, "Example Taxable", total_value=1.0e5)]
        ),
        # One UBS statement whose STCG is exactly the first order's covered gain.
        ledger=_ledger_with_ubs_record("2026-06-30", BARGAIN - FEES),
        ytd=YTDSnapshot(
            snapshot_date="2026-11-30", tax_year=2026, by_owner={"you": {}, "spouse": {}}
        ),
        grants=None,
        exporter=exporter,
        slot_captured_at={},
        now=_NOW,
        orders=orders,
    )


def _enc(bundle: dict) -> bytes:
    return seal(json.dumps(bundle, sort_keys=True).encode(), derive_pubkey(_PRIV))


def _run_import(
    monkeypatch: pytest.MonkeyPatch,
    data: dict,
    *,
    selected: frozenset[str] = frozenset({"you"}),
    operator: str = "you",
    source: str = "own",
    flipped: bool = False,
    errors: list[str] | None = None,
) -> dict[str, Any]:
    session: dict[str, Any] = {}
    monkeypatch.setattr(db.st, "session_state", session)
    for name in ("rerun", "success", "warning", "caption"):
        monkeypatch.setattr(db.st, name, lambda *a, **k: None)
    monkeypatch.setattr(
        db.st, "error", lambda msg, *a, **k: errors.append(msg) if errors is not None else None
    )
    monkeypatch.setattr(db, "save_user_defaults", lambda *a, **k: None)
    monkeypatch.setattr(db, "_persist_slot_captured_at", lambda *a: None)

    version, bundle = db._parse_payload(data)
    local = db._local_state()
    plan = plan_import(bundle, local, v4_target="spouse", operator=operator)
    ready = db._ReadyImport(
        version, bundle, data, plan, selected, local, operator, source=source, flipped=flipped
    )
    db._apply_ready_import(ready, "synthetic.enc")
    _drain_pending_defaults()
    return session


def _through_the_wire(bundle: dict) -> dict:
    return json.loads(unseal(_enc(bundle), _PRIV))


def _stcg(session: dict[str, Any]) -> float:
    return session["ytd_snapshot"].household_value("stcg_ytd")


def _notices(session: dict[str, Any]) -> list[str]:
    return [text for _, text in session.get(db.IMPORT_NOTICES_KEY, [])]


def test_roundtrip_carries_orders_and_the_correction(store, monkeypatch):
    originals = _orders()
    session = _run_import(monkeypatch, _through_the_wire(_bundle(originals)))
    assert ubs.load_ubs_orders() == originals
    # Uncorrected the statement's STCG would be BARGAIN - FEES; the orders cut it.
    # Order 1 cancels the statement's whole STCG; order 2 (5.0 fees) leaves -5.0.
    assert _stcg(session) == pytest.approx(-5.0)


def test_orders_ride_under_the_exporter_and_keep_format_six(store):
    bundle = _bundle(_orders())
    assert set(bundle["records"]["ubs_orders"]) == {"you"}
    assert bundle["format_version"] == 6
    assert "ubs_orders" not in _bundle(None)["records"]
    assert "ubs_orders" not in _bundle([])["records"]
    parsed = parse_v5(_through_the_wire(bundle))
    assert parsed.records.ubs_orders == {"you": tuple(_orders())}


def test_old_bundle_without_the_key_still_imports(store, monkeypatch):
    data = _through_the_wire(_bundle(_orders()))
    del data["records"]["ubs_orders"]
    session = _run_import(monkeypatch, data)
    assert ubs.load_ubs_orders() == []
    assert session["your_age"] == 61
    assert _stcg(session) == pytest.approx(BARGAIN - FEES)


def test_a_local_order_wins_over_the_files_copy_of_the_same_reference(store, monkeypatch):
    local_only = _make_order("LOCAL", date(2026, 5, 5), bargain_element=7.0, fees=1.0)
    corrected = _make_order("REF1", date(2026, 3, 10), bargain_element=1.0, fees=1.0)
    ubs.save_ubs_orders([local_only, corrected])
    incoming = _orders()
    session = _run_import(monkeypatch, _through_the_wire(_bundle(incoming)))
    by_ref = {o.reference_number: o for o in ubs.load_ubs_orders()}
    assert set(by_ref) == {"LOCAL", "REF1", "REF2"}
    assert by_ref["LOCAL"] == local_only
    assert by_ref["REF1"] == corrected
    assert by_ref["REF2"] == incoming[1]
    assert any("Kept your 1 saved UBS exercise order" in n for n in _notices(session))


def test_only_the_selected_owners_orders_are_imported(store, monkeypatch):
    data = _through_the_wire(_bundle(_orders()))
    session = _run_import(monkeypatch, data, selected=frozenset({"spouse"}))
    assert ubs.load_ubs_orders() == []
    assert not any("not imported" in n for n in _notices(session))


def test_mirrored_import_writes_no_orders_and_says_so(store, monkeypatch):
    mirrored = mirror_bundle(_through_the_wire(_bundle(_orders())))
    assert set(mirrored["records"]["ubs_orders"]) == {"spouse"}
    session = _run_import(
        monkeypatch, mirrored, selected=frozenset({"spouse"}), source="spouse", flipped=True
    )
    assert ubs.load_ubs_orders() == []
    assert sum("not for the other person" in n for n in _notices(session)) == 1


def test_spouse_import_writes_no_orders_and_says_so(store, monkeypatch):
    data = _through_the_wire(_bundle(_orders(), exporter="you"))
    session = _run_import(
        monkeypatch, data, selected=frozenset({"you"}), operator="spouse", source="spouse"
    )
    assert ubs.load_ubs_orders() == []
    assert sum("not for the other person" in n for n in _notices(session)) == 1


def test_demo_mode_writes_nothing_and_says_the_correction_is_not_applied(store, monkeypatch):
    writes: list[Any] = []
    monkeypatch.setattr(ubs, "save_ubs_orders", lambda orders: writes.append(orders))
    demo_mod.enter_demo_mode()
    try:
        session = _run_import(monkeypatch, _through_the_wire(_bundle(_orders())))
    finally:
        demo_mod.leave_demo_mode()
    assert writes == []
    assert get_store().backend.get(UBS_ACTIVITY, SINGLE_KEY) is None
    assert any("not applied in demo" in n for n in _notices(session))


def _boom(*_a: object, **_k: object) -> list:
    raise ubs.UbsActivityStoreError("store is down")


@pytest.mark.parametrize("failing", ["save_ubs_orders", "load_ubs_orders"])
def test_an_order_store_failure_aborts_the_whole_import(store, monkeypatch, failing):
    monkeypatch.setattr(ubs, failing, _boom)
    errors: list[str] = []
    session = _run_import(monkeypatch, _through_the_wire(_bundle(_orders())), errors=errors)
    assert len(errors) == 1
    assert "UBS exercise orders" in errors[0]
    assert "store is down" not in errors[0]
    assert "your_age" not in session
    assert not session.get(db.IMPORT_APPLIED_KEY)
    assert db.load_snapshot() is None
    assert db.load_ytd_snapshot() is None
    monkeypatch.undo()
    assert ubs.load_ubs_orders() == []


def test_malformed_orders_are_skipped_with_a_warning(store):
    data = _through_the_wire(_bundle(_orders()))
    data["records"]["ubs_orders"]["you"].append({"reference_number": "BAD"})
    data["records"]["ubs_orders"]["household"] = []
    parsed = parse_v5(data)
    assert parsed.records.ubs_orders == {"you": tuple(_orders())}
    assert sum("ubs_orders" in w for w in parsed.warnings) == 2


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf"), -1.0, 10**13, 1e13])
def test_an_order_with_a_nonfinite_negative_or_oversized_fee_is_dropped(store, value):
    data = _through_the_wire(_bundle(_orders()))
    data["records"]["ubs_orders"]["you"][0]["lots"][0]["total_fees"] = value
    parsed = parse_v5(data)
    assert parsed.records.ubs_orders == {"you": (_orders()[1],)}
    assert any("malformed order" in w for w in parsed.warnings)


def test_a_nan_price_and_a_negative_quantity_are_dropped(store):
    data = _through_the_wire(_bundle(_orders()))
    data["records"]["ubs_orders"]["you"][0]["execution_price"] = float("nan")
    data["records"]["ubs_orders"]["you"][1]["quantity"] = -5
    assert parse_v5(data).records.ubs_orders == {}


def test_an_in_bundle_duplicate_reference_is_counted_once(store, monkeypatch):
    first, second = _orders()
    bundle = _bundle([first, second, second])
    session = _run_import(monkeypatch, _through_the_wire(bundle))
    assert [o.reference_number for o in ubs.load_ubs_orders()] == ["REF1", "REF2"]
    assert _stcg(session) == pytest.approx(-5.0)  # not -10
    assert any("Ignored 1 UBS exercise order" in n for n in _notices(session))


def test_the_correction_uses_the_merged_orders_when_the_post_write_load_raises(store, monkeypatch):
    real_save = ubs.save_ubs_orders
    saved: list[bool] = []

    def save(orders):
        real_save(orders)
        saved.append(True)

    def load_after_write_fails(*a, **k):
        if saved:
            raise ubs.UbsActivityStoreError("read failed after the write")
        return real_load()

    real_load = ubs.load_ubs_orders
    monkeypatch.setattr(ubs, "save_ubs_orders", save)
    monkeypatch.setattr(ubs, "load_ubs_orders", load_after_write_fails)
    session = _run_import(monkeypatch, _through_the_wire(_bundle(_orders())))
    assert saved
    assert _stcg(session) == pytest.approx(-5.0)


def test_a_correction_that_cannot_be_computed_aborts_the_import(store, monkeypatch):
    import engine.ubs_exercise_ytd as ytd_mod

    def broken(*a, **k):
        raise RuntimeError("cannot compute")

    monkeypatch.setattr(ytd_mod, "correct_ubs_option_basis", broken)
    errors: list[str] = []
    session = _run_import(monkeypatch, _through_the_wire(_bundle(_orders())), errors=errors)
    assert len(errors) == 1
    assert "UBS" in errors[0]
    assert not session.get(db.IMPORT_APPLIED_KEY)
    assert db.load_ytd_snapshot() is None
    monkeypatch.undo()
    assert ubs.load_ubs_orders() == []


def test_the_order_merge_happens_inside_the_transaction(store, monkeypatch):
    """A local order saved after the plan but before the write must survive."""
    concurrent = _make_order("CONCURRENT", date(2026, 5, 5), bargain_element=7.0, fees=1.0)
    real_write = db._write_ubs_orders

    def concurrent_save_inside_the_transaction(incoming, notes):
        # _write_ubs_orders runs inside the import transaction, before its own load.
        ubs.save_ubs_orders([concurrent])
        return real_write(incoming, notes)

    monkeypatch.setattr(db, "_write_ubs_orders", concurrent_save_inside_the_transaction)
    _run_import(monkeypatch, _through_the_wire(_bundle(_orders())))
    refs = {o.reference_number for o in ubs.load_ubs_orders()}
    assert refs == {"CONCURRENT", "REF1", "REF2"}


def test_an_unsupported_transaction_type_is_dropped_reported_and_leaves_stcg(store, monkeypatch):
    data = _through_the_wire(_bundle(_orders()[:1]))
    data["records"]["ubs_orders"]["you"][0]["transaction_type"] = "XYZ"
    parsed = parse_v5(data)
    assert parsed.records.ubs_orders == {}
    assert any("malformed order" in w for w in parsed.warnings)
    session = _run_import(monkeypatch, data)
    assert ubs.load_ubs_orders() == []
    assert _stcg(session) == pytest.approx(BARGAIN - FEES)  # no same-day-sale cut


def test_an_order_with_a_wrong_typed_field_is_dropped_and_reported(store):
    data = _through_the_wire(_bundle(_orders()))
    data["records"]["ubs_orders"]["you"][0]["lots"][0]["total_fees"] = "forty"
    parsed = parse_v5(data)
    assert parsed.records.ubs_orders == {"you": (_orders()[1],)}
    assert any("malformed order" in w for w in parsed.warnings)
    plan = plan_import(parsed, db._local_state(), v4_target="spouse", operator="you")
    assert any("malformed order" in w for w in plan.warnings)
