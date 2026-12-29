"""Regression tests for the second review of the mirrored spouse import. All figures are synthetic."""

from __future__ import annotations

import copy
import json

import pytest

from engine.bridge_bundle import build_bundle_v5, mirror_bundle, parse_v5
from engine.bridge_direction import exporter_label
from engine.demo_mode import enter_demo_mode, leave_demo_mode
from engine.instance_identity import get_or_create_instance_id, load_known_sources
from engine.ledger_overlap import possible_double_counts
from engine.portfolio_sync.shapes import AccountSummary, PortfolioSnapshot
from tests.test_bridge_mirror_import import (
    OWNER_ID,
    _import,
    _importer_local,
    _owner_bundle,
)
from tests.test_data_bridge_preview import (  # noqa: F401  (bridge_env is a fixture)
    _app,
    _apply_button,
    _click_apply,
    _texts,
    _upload,
    _v4,
    _v5,
    _widget,
    bridge_env,
)

NOW = "2026-12-01T10:00:00"


def _rec(broker="Fidelity", number="Z12345678", end="2026-06-30", **extra) -> dict:
    return {"broker": broker, "account_number": number, "statement_period_end": end, **extra}


def _ledger(you=None, spouse=None, household=None) -> dict:
    brokerage = {}
    for slot, recs in (("you", you), ("spouse", spouse), ("household", household)):
        if recs:
            brokerage[slot] = {f"k{i}": r for i, r in enumerate(recs)}
    return {"koinly": {}, "brokerage": brokerage}


def _statement_bundle(rec: dict, *, instance_id: str | None = OWNER_ID) -> dict:
    """The owner's export (exporter "you") holding one brokerage statement."""
    return build_bundle_v5(
        setup_scalars={"your_age": 61},
        snapshot=PortfolioSnapshot(accounts=[AccountSummary("brokerage", "you", "Joint X")]),
        ledger=_ledger(you=[rec]),
        ytd=None,
        grants=None,
        exporter="you",
        slot_captured_at=None,
        now=NOW,
        instance_id=instance_id,
    )


# --- A: possible double count (detection only) -----------------------------


class TestPossibleDoubleCounts:
    def test_same_broker_year_and_full_account_in_both_slots_is_flagged(self) -> None:
        found = possible_double_counts(_ledger(you=[_rec()], spouse=[_rec()]))
        assert [(s.broker, s.last4, s.tax_year) for s in found] == [("Fidelity", "5678", 2026)]
        text = found[0].message()
        for part in ("Fidelity", "5678", "2026"):
            assert part in text
        assert "Statement account attribution" in text

    def test_formatting_and_case_differences_still_match(self) -> None:
        a = _ledger(you=[_rec(broker="Fidelity", number="z1234-5678")])
        b = _ledger(spouse=[_rec(broker="FIDELITY ", number="Z1234 5678", end="2026-12-31")])
        merged = {"koinly": {}, "brokerage": {**a["brokerage"], **b["brokerage"]}}
        assert len(possible_double_counts(merged)) == 1

    @pytest.mark.parametrize(
        "number", ["XXXX5678", "****5678", "xx-5678", "••••5678", "123", "12", "", None]
    )
    def test_masked_and_short_numbers_never_match(self, number) -> None:
        rec = _rec(number=number)
        assert possible_double_counts(_ledger(you=[rec], spouse=[dict(rec)])) == ()

    @pytest.mark.parametrize(
        "other",
        [
            _rec(broker="Schwab"),
            _rec(number="Z12345679"),
            _rec(end="2025-12-31"),
            _rec(broker=""),
            _rec(end=None),
            _rec(end="not a date"),
        ],
    )
    def test_different_or_missing_evidence_never_matches(self, other) -> None:
        assert possible_double_counts(_ledger(you=[_rec()], spouse=[other])) == ()

    def test_nameless_and_undated_on_both_sides_are_skipped(self) -> None:
        nameless = _rec(broker="")
        undated = _rec(end=None)
        assert possible_double_counts(_ledger(you=[nameless], spouse=[dict(nameless)])) == ()
        assert possible_double_counts(_ledger(you=[undated], spouse=[dict(undated)])) == ()

    def test_household_and_unknown_owners_are_not_compared(self) -> None:
        assert possible_double_counts(_ledger(you=[_rec()], household=[_rec()])) == ()
        ledger = {"koinly": {}, "brokerage": {"you": {"k": _rec()}, "": {"k": _rec()}}}
        assert possible_double_counts(ledger) == ()

    def test_malformed_ledgers_are_ignored(self) -> None:
        assert possible_double_counts(None) == ()
        assert possible_double_counts({"brokerage": []}) == ()
        assert possible_double_counts({"brokerage": {"you": [], "spouse": {"k": 3}}}) == ()


class TestDoubleCountThroughTheImport:
    def test_apply_notice_names_the_statement_and_deletes_nothing(self) -> None:
        local = _importer_local()
        local.ledger = _ledger(you=[_rec()])
        _, result = _import(_statement_bundle(_rec()), local, flip=True)
        assert any("Fidelity" in n and "5678" in n and "2026" in n for n in result.notices)
        assert len(result.ledger["brokerage"]["you"]) == 1
        assert len(result.ledger["brokerage"]["spouse"]) == 1

    def test_no_notice_without_an_overlap(self) -> None:
        local = _importer_local()
        local.ledger = _ledger(you=[_rec(number="Z99999999")])
        _, result = _import(_statement_bundle(_rec()), local, flip=True)
        assert not any("double count" in n for n in result.notices)


@pytest.mark.usefixtures("bridge_env")
class TestDoubleCountInTheView:
    def test_preview_warns_before_apply_and_the_apply_notice_repeats_it(self, request) -> None:
        env = request.getfixturevalue("bridge_env")
        env["ledger"] = _ledger(you=[_rec()])
        at = _app(owner="you")
        _upload(at, _statement_bundle(_rec()))
        warnings = _texts(at.warning)
        assert any("Possible double count" in w and "5678" in w for w in warnings), warnings
        assert "ledger" not in env["saved"], "nothing is written before Apply"

        _click_apply(at)
        assert set(env["saved"]["ledger"]["brokerage"]) == {"you", "spouse"}
        at.run()
        assert any("Possible double count" in w for w in _texts(at.warning))

    def test_no_warning_without_an_overlap(self, request) -> None:
        env = request.getfixturevalue("bridge_env")
        env["ledger"] = _ledger(you=[_rec(number="Z99999999")])
        at = _app(owner="you")
        _upload(at, _statement_bundle(_rec()))
        assert not any("Possible double count" in w for w in _texts(at.warning))


# --- B: only a chosen source is remembered ---------------------------------


@pytest.mark.usefixtures("bridge_env")
class TestRememberOnlyAChosenSource:
    def test_a_preselected_guess_is_not_remembered_on_apply(self) -> None:
        at = _app(owner="you")
        _upload(at, _owner_bundle())
        assert _widget(at.radio, "import_source").value == "spouse"
        _click_apply(at)
        assert load_known_sources() == {}

    def test_changing_the_radio_is_remembered(self) -> None:
        at = _app(owner="you")
        _upload(at, _owner_bundle())
        _widget(at.radio, "import_source").set_value("own").run()
        _click_apply(at)
        assert load_known_sources() == {OWNER_ID: "own"}

    def test_the_explicit_checkbox_remembers_the_default(self) -> None:
        at = _app(owner="you")
        _upload(at, _owner_bundle())
        box = _widget(at.checkbox, "remember_planner")
        assert box.value is False
        box.check().run()
        _click_apply(at)
        assert load_known_sources() == {OWNER_ID: "spouse"}

    def test_a_missing_id_has_nothing_to_remember(self) -> None:
        at = _app(owner="you")
        _upload(at, _owner_bundle(instance_id=None))
        assert not any((c.key or "").startswith("remember_planner|") for c in at.checkbox)
        _click_apply(at)
        assert load_known_sources() == {}

    def test_an_own_planner_match_needs_no_remembering(self) -> None:
        local_id = get_or_create_instance_id()
        at = _app(owner="you")
        _upload(at, _owner_bundle(instance_id=local_id))
        assert not any((c.key or "").startswith("remember_planner|") for c in at.checkbox)
        _click_apply(at)
        assert load_known_sources() == {}

    def test_the_default_is_still_spouse_with_the_warning(self) -> None:
        at = _app(owner="you")
        _upload(at, _owner_bundle())
        assert _widget(at.radio, "import_source").value == "spouse"
        assert any("isn't recognised" in w for w in _texts(at.warning))


# --- C: strikes are owned by the operator ----------------------------------


class TestConfiguredStrikesAreProtected:
    def test_session_strikes_without_grants_survive_a_spouse_only_import(self) -> None:
        local = _importer_local()
        local.scalars = {**local.scalars, "_user_grant_strikes": {"2020": 130.0}}
        plan, result = _import(_owner_bundle(), local, flip=True)
        assert "_user_grant_strikes" not in result.scalar_updates
        assert not result.snapshot.equity_grants
        assert result.notices
        assert plan.slots["spouse"].grants_replaced is False

    def test_saved_strikes_without_grants_survive_a_spouse_only_import(self) -> None:
        local = _importer_local()
        local.persisted_scalars = {**local.persisted_scalars, "grant_strikes": {"2020": 130.0}}
        _, result = _import(_owner_bundle(), local, flip=True)
        assert "_user_grant_strikes" not in result.scalar_updates
        assert not result.snapshot.equity_grants

    def test_the_operators_own_restore_still_replaces_them(self) -> None:
        local = _importer_local()
        local.scalars = {**local.scalars, "_user_grant_strikes": {"2020": 130.0}}
        _, result = _import(_owner_bundle(), local, flip=False, selected=("you",))
        assert result.scalar_updates["_user_grant_strikes"] == {"2019": 98.0}

    def test_strikes_labelled_as_the_spouses_are_replaced_by_the_spouse_slot(self) -> None:
        local = _importer_local()
        local.scalars = {**local.scalars, "_user_grant_strikes": {"2020": 130.0}}
        local.snapshot.equity_grants_owner = "spouse"
        _, result = _import(_owner_bundle(), local, flip=True)
        assert result.scalar_updates["_user_grant_strikes"] == {"2019": 98.0}


# --- D: joint person references flip ---------------------------------------


def _joint_bundle() -> dict:
    bundle = _owner_bundle()
    bundle["joint"]["survivor"] = {"who_dies": "you", "enabled": True}
    bundle["joint"]["inherited_iras"] = [
        {"owner": "you", "balance": 5.0},
        {"owner": "spouse", "balance": 6.0},
        {"owner": "household", "balance": 7.0},
        {"balance": 8.0},
        {"owner": None, "balance": 9.0},
    ]
    return bundle


class TestJointPersonReferencesFlip:
    def test_who_dies_and_inherited_owners_swap(self) -> None:
        joint = mirror_bundle(_joint_bundle())["joint"]
        assert joint["survivor"] == {"who_dies": "spouse", "enabled": True}
        assert [i.get("owner", "-") for i in joint["inherited_iras"]] == [
            "spouse",
            "you",
            "household",
            "-",
            None,
        ]
        assert joint["filing_status"] == "MFJ"

    def test_household_who_dies_is_left_alone(self) -> None:
        bundle = _joint_bundle()
        bundle["joint"]["survivor"]["who_dies"] = "household"
        assert mirror_bundle(bundle)["joint"]["survivor"]["who_dies"] == "household"

    def test_the_double_mirror_is_exact(self) -> None:
        bundle = _joint_bundle()
        assert json.dumps(mirror_bundle(mirror_bundle(bundle)), sort_keys=True) == json.dumps(
            bundle, sort_keys=True
        )

    def test_a_receiver_without_a_setting_adopts_the_flipped_values(self) -> None:
        _, result = _import(_joint_bundle(), _importer_local(), flip=True)
        assert result.scalar_updates["survivor"]["who_dies"] == "spouse"
        assert [i.get("owner") for i in result.scalar_updates["inherited_iras"]][:3] == [
            "spouse",
            "you",
            "household",
        ]


# --- E: the v4 picker is keyed per file ------------------------------------


@pytest.mark.usefixtures("bridge_env")
class TestV4PickerIsKeyedPerFile:
    @staticmethod
    def _picker(at):
        return _widget(at.radio, "import_v4_slot")

    def test_replacing_the_file_gives_a_new_key_and_the_default(self) -> None:
        at = _app(owner="you")
        _upload(at, _v4())
        first = self._picker(at)
        first.set_value("you").run()
        assert self._picker(at).value == "you"

        other = copy.deepcopy(_v4())
        other["sections"]["setup_scalars"]["your_age"] = 63
        _upload(at, other)
        second = self._picker(at)
        assert second.key != first.key
        assert second.value == "spouse"

    def test_apply_after_replacing_the_file_targets_the_new_default(self) -> None:
        at = _app(owner="you")
        _upload(at, _v4())
        self._picker(at).set_value("you").run()
        other = copy.deepcopy(_v4())
        other["sections"]["setup_scalars"]["your_age"] = 63
        _upload(at, other)
        _click_apply(at)
        pending = at.session_state["_pending_defaults"]
        assert pending["spouse_age"] == 63
        assert "your_age" not in pending


# --- F: demo-mode preview reads the session's ledger -----------------------


def _probe_held_state() -> None:
    import streamlit as st

    from views.setup.data_bridge import _held_portfolio_state

    st.session_state["_probe"] = _held_portfolio_state()


class TestDemoPreviewUsesTheSessionLedger:
    def test_held_state_reads_the_demo_session_store(self, store) -> None:
        from streamlit.testing.v1 import AppTest

        import engine.store as store_pkg
        from engine.pdf_ledger import save_ledger
        from engine.store.backend import DictBackend
        from engine.store.core import Store

        session = Store(DictBackend())
        store_pkg.set_demo_store_provider(lambda: session)
        enter_demo_mode()
        try:
            held = _ledger(you=[_rec()])
            save_ledger(held)
            at = AppTest.from_function(_probe_held_state)
            at.run()
            assert not at.exception
            _, ledger, _ = at.session_state["_probe"]
        finally:
            leave_demo_mode()
            store_pkg.set_demo_store_provider(None)
        assert ledger["brokerage"] == held["brokerage"]


# --- G: an unticked slot's records are never deleted -----------------------


class TestUntickedSlotKeepsItsRecords:
    def test_spouse_only_import_deletes_nothing_from_the_you_slot(self) -> None:
        koinly = {"2026": {"tax_year": 2026, "stcg": 1.0, "ltcg": 0.0, "income": 0.0}}
        local = _importer_local()
        local.ledger = {"koinly": {"you": koinly}, "brokerage": _ledger(you=[_rec()])["brokerage"]}
        bundle = build_bundle_v5(
            setup_scalars={"your_age": 61},
            snapshot=PortfolioSnapshot(accounts=[AccountSummary("brokerage", "you", "Joint X")]),
            ledger={
                "koinly": {"you": copy.deepcopy(koinly)},
                "brokerage": _ledger(you=[_rec()])["brokerage"],
            },
            ytd=None,
            grants=None,
            exporter="you",
            slot_captured_at=None,
            now=NOW,
            instance_id=OWNER_ID,
        )
        _, result = _import(bundle, local, flip=True)
        assert result.ledger["koinly"]["you"] == koinly
        assert result.ledger["brokerage"]["you"] == local.ledger["brokerage"]["you"]
        assert "spouse" in result.ledger["brokerage"]
        assert "spouse" in result.ledger["koinly"]

    def test_household_records_in_the_file_do_not_delete_the_unticked_slot(self) -> None:
        local = _importer_local()
        local.ledger = _ledger(you=[_rec()])
        bundle = _statement_bundle(_rec(number="Z00000001"))
        bundle["records"]["ledger"]["brokerage"]["household"] = {"h": _rec()}
        _, result = _import(bundle, local, flip=True)
        assert result.ledger["brokerage"]["you"] == local.ledger["brokerage"]["you"]
        assert "household" in result.ledger["brokerage"]


# --- H: byte-exact double mirror -------------------------------------------


def _exact(payload: dict) -> str:
    """Key order is irrelevant; values AND types are not (1 != 1.0 != True)."""
    return json.dumps(payload, sort_keys=True)


def _awkward_bundle() -> dict:
    bundle = _owner_bundle()
    bundle["slots"]["you"]["ytd"]["income_events"] = [
        {"date": "2026-05-01", "amount": 9.0, "kind": "distribution"},
        {"date": "2026-05-02", "amount": 1, "kind": "conversion", "owner": "you", "extra": [1, 2]},
        {"date": "2026-05-03", "amount": 2.5, "kind": "wages", "owner": "household"},
        "not an event",
    ]
    bundle["slots"]["spouse"]["ytd"]["income_events"][0]["_mirror_shape"] = "no_owner"
    bundle["records"]["account_type_overrides"] = {
        "IRA": "trad_ira",
        "U1": {"type": "trad_ira", "owner": "you", "note": "keep me", "n": 1},
        "U4": {"type": "roth_ira"},
        "U5": {"type": "roth_ira", "_mirror_shape": "flat", "owner": "spouse"},
        "U6": {"type": "roth_ira", "_mirror_shape": "no_owner"},
        "U7": {"type": "x", "owner": "you", "_mirror_shape": "flat"},
        "U8": None,
        "U9": ["list"],
    }
    bundle["unknown_top"] = {"a": 1, "b": [True, None, 1.0]}
    bundle["slots"]["you"]["future_field"] = {"keep": 1}
    bundle["joint"]["unknown_joint"] = 3
    return bundle


class TestDoubleMirrorIsByteExact:
    def test_awkward_payload_round_trips_exactly(self) -> None:
        bundle = _awkward_bundle()
        assert _exact(mirror_bundle(mirror_bundle(bundle))) == _exact(bundle)

    def test_a_preexisting_mirror_shape_field_is_not_consumed(self) -> None:
        bundle = _awkward_bundle()
        once = mirror_bundle(bundle)
        overrides = once["records"]["account_type_overrides"]
        assert overrides["U5"]["_mirror_shape"] == "flat"
        assert overrides["U6"]["_mirror_shape"] == "no_owner"
        assert _exact(mirror_bundle(once)) == _exact(bundle)

    def test_a_preexisting_undo_field_is_set_aside_and_restored(self) -> None:
        for stray in ({"version": 1, "check": "nope"}, "text", 5, None, {"version": 1}):
            bundle = _awkward_bundle()
            bundle["_mirror_undo"] = stray
            once = mirror_bundle(bundle)
            assert _exact(mirror_bundle(once)) == _exact(bundle)

    def test_the_mirror_stays_parseable_and_does_not_mutate_its_input(self) -> None:
        bundle = _awkward_bundle()
        before = _exact(bundle)
        once = mirror_bundle(bundle)
        assert _exact(bundle) == before
        assert parse_v5(once).exported_by == "spouse"

    def test_a_third_mirror_equals_the_first(self) -> None:
        bundle = _awkward_bundle()
        once = mirror_bundle(bundle)
        assert _exact(mirror_bundle(mirror_bundle(once))) == _exact(once)

    def test_an_edited_mirror_is_not_mistaken_for_an_undoable_one(self) -> None:
        once = mirror_bundle(_awkward_bundle())
        once["exported_by"] = "you"  # tampered after mirroring: checksum no longer matches
        again = mirror_bundle(once)
        assert again["exported_by"] == "spouse"
        assert "_mirror_undo" in again


# --- I: the exporter caption is viewer-relative ----------------------------


class TestExporterCaption:
    @pytest.mark.parametrize("declared", ["you", "spouse"])
    def test_an_own_backup_is_exported_by_you(self, declared: str) -> None:
        assert exporter_label(declared, "own") == "You"

    def test_a_spouse_file_is_exported_by_spouse(self) -> None:
        assert exporter_label("you", "spouse") == "Spouse"
        assert exporter_label("spouse", "spouse") == "Spouse"

    @pytest.mark.usefixtures("bridge_env")
    def test_the_view_captions_an_own_backup_exported_as_spouse_as_you(self) -> None:
        at = _app(owner="you")
        _upload(at, _v5(exporter="spouse", scalars={"spouse_age": 56}))
        _widget(at.radio, "import_source").set_value("own").run()
        captions = _texts(at.caption)
        assert any("This file was exported by **You**" in c for c in captions), captions
        assert _apply_button(at).disabled is False
