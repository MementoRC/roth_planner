"""Mirrored import: both people run "Me"; a spouse's file lands in the spouse_* fields.

Covers the pure mirror, the persisted instance id and remembered directions,
the direction rules, an engine-level end to end, and the preview labels/opt-in.
All figures are synthetic.
"""

from __future__ import annotations

import copy
import json

import pytest

from config.scalar_registry import SCALAR_REGISTRY
from engine.bridge_bundle import (
    SLOT_PREFIX,
    BundleV5,
    build_bundle_v5,
    mirror_bundle,
    parse_v5,
)
from engine.bridge_direction import (
    SPOUSE_COPY_OF_YOU_WARNING,
    default_source,
    exporter_label,
    should_flip,
    slot_labels,
)
from engine.bridge_import import LocalState, apply_import, plan_import
from engine.instance_identity import (
    CorruptInstanceOwnerError,
    get_or_create_instance_id,
    load_instance_owner,
    load_known_sources,
    remember_known_source,
    save_instance_owner,
)
from engine.portfolio_sync.shapes import AccountSummary, EquityGrant, PortfolioSnapshot
from engine.store.namespaces import INSTANCE_OWNER
from models.ytd_income import IncomeEvent, YTDSnapshot
from tests.test_data_bridge_preview import (  # noqa: F401  (bridge_env is a fixture)
    _app,
    _apply_button,
    _click_apply,
    _texts,
    _upload,
    _widget,
    bridge_env,
)

NOW = "2026-12-01T10:00:00"
OWNER_ID = "a" * 32
LOCAL_ID = "b" * 32


def _owner_bundle(instance_id: str | None = OWNER_ID, captured: dict | None = None) -> dict:
    """The owner's v5 export: exporter "you", with the owner's copy of the spouse too."""
    ytd = YTDSnapshot(
        by_owner={"you": {"wages_ytd": 100.0}, "spouse": {"wages_ytd": 7.0}},
        ira_conversions_ytd=30.0,
        spouse_ira_conversions_ytd=5.0,
        income_events=[
            IncomeEvent("2026-03-01", 30.0, "conversion", "you"),
            IncomeEvent("2026-04-01", 5.0, "conversion", "spouse"),
        ],
        ubs_withholding_by_owner={"you": 11.0},
    )
    snapshot = PortfolioSnapshot(
        accounts=[
            AccountSummary("trad_ira", "you", "Acct One", total_value=900.0),
            AccountSummary("trad_ira", "spouse", "Acct Two", total_value=800.0),
            AccountSummary("brokerage", "household", "Joint", total_value=10.0),
        ]
    )
    return build_bundle_v5(
        setup_scalars={
            "your_age": 61,
            "your_ira": 900,
            "spouse_age": 55,
            "spouse_ira": 800,
            "filing_status": "MFJ",
            "grant_strikes": {"2019": 98.0},
            "account_type_overrides": {
                "U1": {"type": "trad_ira", "owner": "you"},
                "U2": {"type": "roth_ira", "owner": "spouse"},
                "U3": {"type": "roth_ira", "owner": "household"},
            },
        },
        snapshot=snapshot,
        ledger={
            "koinly": {"you": {"stcg": 1.0}, "spouse": {"stcg": 2.0}, "household": {"stcg": 3.0}},
            "brokerage": {"you": {"R1": {"owner_key": "jane doe"}}, "spouse": {"S1": {}}},
        },
        ytd=ytd,
        grants=[EquityGrant("g1", "NQO", "2019-02-01", 10, 10, 500.0)],
        exporter="you",
        slot_captured_at={"spouse": captured.get("spouse") if captured else None},
        now=NOW,
        instance_id=instance_id,
    )


# --------------------------------------------------------------------------
# mirror_bundle
# --------------------------------------------------------------------------


class TestMirror:
    def test_mirror_is_an_involution(self) -> None:
        bundle = _owner_bundle()
        assert mirror_bundle(mirror_bundle(bundle)) == bundle

    def test_input_is_not_mutated(self) -> None:
        bundle = _owner_bundle()
        before = copy.deepcopy(bundle)
        mirror_bundle(bundle)
        assert bundle == before

    def test_slots_exporter_and_scalar_prefixes_flip(self) -> None:
        bundle = _owner_bundle()
        mirrored = mirror_bundle(bundle)
        assert mirrored["exported_by"] == "spouse"
        assert set(mirrored["slots"]) == {"you", "spouse"}
        assert mirrored["slots"]["spouse"]["setup_scalars"] == {
            "spouse_age": 61,
            "spouse_ira": 900,
        }
        assert mirrored["slots"]["you"]["setup_scalars"] == {"your_age": 55, "your_ira": 800}
        assert mirrored["slots"]["spouse"]["captured_at"] == NOW

    def test_grants_and_ytd_travel_with_the_swapped_slot(self) -> None:
        bundle = _owner_bundle()
        mirrored = mirror_bundle(bundle)
        assert mirrored["slots"]["spouse"]["grants"] == bundle["slots"]["you"]["grants"]
        assert mirrored["slots"]["spouse"]["grant_strikes"] == {"2019": 98.0}
        assert mirrored["slots"]["spouse"]["ytd"]["ubs_federal_withholding"] == 11.0
        events = mirrored["slots"]["spouse"]["ytd"]["income_events"]
        assert [(e["amount"], e["owner"]) for e in events] == [(30.0, "spouse")]
        events = mirrored["slots"]["you"]["ytd"]["income_events"]
        assert [(e["amount"], e["owner"]) for e in events] == [(5.0, "you")]

    def test_record_owners_flip_but_household_does_not(self) -> None:
        mirrored = mirror_bundle(_owner_bundle())
        owners = {a["account_name"]: a["owner"] for a in mirrored["records"]["portfolio"]}
        assert owners == {"Acct One": "spouse", "Acct Two": "you", "Joint": "household"}
        koinly = mirrored["records"]["ledger"]["koinly"]
        assert koinly == {"spouse": {"stcg": 1.0}, "you": {"stcg": 2.0}, "household": {"stcg": 3.0}}
        assert set(mirrored["records"]["ledger"]["brokerage"]) == {"spouse", "you"}
        overrides = mirrored["records"]["account_type_overrides"]
        assert {k: v["owner"] for k, v in overrides.items()} == {
            "U1": "spouse",
            "U2": "you",
            "U3": "household",
        }

    def test_joint_instance_id_and_personal_strings_are_untouched(self) -> None:
        bundle = _owner_bundle()
        mirrored = mirror_bundle(bundle)
        assert mirrored["joint"] == bundle["joint"]
        assert mirrored["instance_id"] == OWNER_ID
        assert mirrored["records"]["ledger"]["brokerage"]["spouse"] == {
            "R1": {"owner_key": "jane doe"}
        }

    def test_mirrored_bundle_still_parses_without_dropped_scalars(self) -> None:
        parsed = parse_v5(mirror_bundle(_owner_bundle()))
        assert parsed.exported_by == "spouse"
        assert not [w for w in parsed.warnings if "dropped scalar" in w], parsed.warnings

    def test_every_per_person_key_has_a_mirror_counterpart(self) -> None:
        you_keys = {
            (s.config_key or s.session_key)
            for s in SCALAR_REGISTRY
            if s.scope == "per_person" and (s.config_key or s.session_key).startswith("your_")
        }
        spouse_keys = {
            (s.config_key or s.session_key)
            for s in SCALAR_REGISTRY
            if s.scope == "per_person" and (s.config_key or s.session_key).startswith("spouse_")
        }
        swapped = {SLOT_PREFIX["spouse"] + k[len(SLOT_PREFIX["you"]) :] for k in you_keys}
        assert swapped <= spouse_keys


# --------------------------------------------------------------------------
# envelope + instance id
# --------------------------------------------------------------------------


class TestEnvelopeAndInstanceId:
    def test_envelope_carries_instance_id(self) -> None:
        assert _owner_bundle()["instance_id"] == OWNER_ID
        assert parse_v5(_owner_bundle()).instance_id == OWNER_ID

    def test_file_without_instance_id_still_parses(self) -> None:
        bundle = _owner_bundle(instance_id=None)
        assert "instance_id" not in bundle
        parsed = parse_v5(bundle)
        assert isinstance(parsed, BundleV5)
        assert parsed.instance_id is None

    def test_instance_id_is_created_once_and_persists(self, store) -> None:
        first = get_or_create_instance_id()
        assert len(first) == 32
        assert get_or_create_instance_id() == first
        assert store.get(INSTANCE_OWNER)["instance_id"] == first

    def test_old_v1_record_upgrades_and_keeps_its_owner(self, store) -> None:
        store.put(INSTANCE_OWNER, {"version": 1, "instance_owner": "spouse"})
        assert load_instance_owner() == "spouse"
        new_id = get_or_create_instance_id()
        assert store.get(INSTANCE_OWNER) == {
            "version": 2,
            "instance_owner": "spouse",
            "instance_id": new_id,
        }
        assert load_instance_owner() == "spouse"

    def test_saving_the_owner_keeps_the_id_and_known_sources(self, store) -> None:
        new_id = get_or_create_instance_id()
        remember_known_source(OWNER_ID, "spouse")
        save_instance_owner("you")
        assert load_instance_owner() == "you"
        assert get_or_create_instance_id() == new_id
        assert load_known_sources() == {OWNER_ID: "spouse"}

    def test_an_id_before_an_owner_leaves_the_owner_unset(self, store) -> None:
        get_or_create_instance_id()
        assert load_instance_owner() is None

    def test_known_sources_round_trip_and_reject_bad_values(self, store) -> None:
        remember_known_source(OWNER_ID, "own")
        remember_known_source(LOCAL_ID, "spouse")
        assert load_known_sources() == {OWNER_ID: "own", LOCAL_ID: "spouse"}
        with pytest.raises(ValueError, match="direction"):
            remember_known_source(OWNER_ID, "household")

    def test_corrupt_known_sources_is_corrupt_not_ignored(self, store) -> None:
        store.put(
            INSTANCE_OWNER,
            {"version": 2, "instance_owner": "you", "known_sources": {"x": "household"}},
        )
        with pytest.raises(CorruptInstanceOwnerError):
            load_known_sources()


# --------------------------------------------------------------------------
# direction rules
# --------------------------------------------------------------------------


class TestDirection:
    def test_same_file_id_preselects_own(self) -> None:
        assert default_source(LOCAL_ID, LOCAL_ID) == "own"

    def test_remembered_id_preselects_the_remembered_value(self) -> None:
        assert default_source(OWNER_ID, LOCAL_ID, {OWNER_ID: "own"}) == "own"
        assert default_source(OWNER_ID, LOCAL_ID, {OWNER_ID: "spouse"}) == "spouse"

    def test_unknown_other_id_preselects_spouse(self) -> None:
        assert default_source(OWNER_ID, LOCAL_ID, {"c" * 32: "own"}) == "spouse"

    def test_legacy_file_without_id_preselects_spouse(self) -> None:
        assert default_source(None, LOCAL_ID) == "spouse"
        assert default_source("", LOCAL_ID, {"": "own"}) == "spouse"

    def test_flip_rule(self) -> None:
        assert should_flip("spouse", "you", "you") is True
        assert should_flip("own", "you", "you") is False
        assert should_flip("spouse", "you", "spouse") is False  # roles differ: already absolute
        assert should_flip("spouse", "spouse", "spouse") is True


# --------------------------------------------------------------------------
# end to end (engine)
# --------------------------------------------------------------------------


def _import(bundle: dict, local: LocalState, *, flip: bool, selected=None):
    raw = json.loads(json.dumps(bundle))
    if flip:
        raw = mirror_bundle(raw)
    parsed = parse_v5(raw)
    plan = plan_import(parsed, local, operator="you")
    chosen = frozenset(("spouse",)) if selected is None else frozenset(selected)
    return plan, apply_import(parsed, plan, local, selected=chosen, operator="you")


def _importer_local() -> LocalState:
    return LocalState(
        scalars={"your_age": 58, "your_ira": 700, "spouse_age": 50, "spouse_ira": 1},
        persisted_scalars={"filing_status": "MFJ"},
        snapshot=PortfolioSnapshot(
            accounts=[AccountSummary("trad_ira", "you", "Mine", total_value=700.0)]
        ),
    )


class TestEndToEnd:
    def test_owners_your_values_land_in_local_spouse_fields(self) -> None:
        _, result = _import(_owner_bundle(), _importer_local(), flip=True)
        assert result.scalar_updates["spouse_age"] == 61
        assert result.scalar_updates["spouse_ira"] == 900
        assert "your_age" not in result.scalar_updates
        assert "your_ira" not in result.scalar_updates
        owners = {a.account_name: a.owner for a in result.snapshot.accounts}
        assert owners["Acct One"] == "spouse"
        assert owners["Mine"] == "you"

    def test_restore_path_without_flip_is_a_direct_merge(self) -> None:
        _, result = _import(_owner_bundle(), _importer_local(), flip=False, selected=("you",))
        assert result.scalar_updates["your_age"] == 61
        assert "spouse_age" not in result.scalar_updates

    def test_mirrored_plan_declares_the_spouse_as_exporter(self) -> None:
        plan, _ = _import(_owner_bundle(), _importer_local(), flip=True)
        assert plan.declared_by == "spouse"
        assert set(plan.slots) == {"you", "spouse"}


# --------------------------------------------------------------------------
# preview labels (pure) and view
# --------------------------------------------------------------------------


class TestLabels:
    def test_slot_labels_are_relative_to_the_local_role(self) -> None:
        assert slot_labels("you") == {"you": "Your data", "spouse": "Spouse data"}
        assert slot_labels("spouse") == {"you": "Spouse data", "spouse": "Your data"}

    def test_exporter_label_reads_spouse_for_a_spouse_file(self) -> None:
        assert exporter_label("spouse", "spouse") == "Spouse"
        assert exporter_label("you", "spouse") == "Spouse"

    def test_exporter_label_for_an_own_backup_is_you_whatever_the_role(self) -> None:
        assert exporter_label("you", "own") == "You"
        assert exporter_label("spouse", "own") == "You"

    def test_exporter_label_for_a_legacy_file_reads_the_declared_role(self) -> None:
        assert exporter_label("you", None) == "You"
        assert exporter_label("spouse", None) == "Spouse"


@pytest.mark.usefixtures("bridge_env")
class TestPreviewView:
    def test_spouse_file_is_mirrored_with_relative_labels(self) -> None:
        at = _app(owner="you")
        _upload(at, _owner_bundle())
        assert _widget(at.radio, "import_source").value == "spouse"
        captions = _texts(at.caption)
        expected = "This file was exported by **Spouse** and contains: Your data, Spouse data"
        assert any(expected in c for c in captions), captions
        assert _widget(at.checkbox, "import_slot_spouse").label == "Import Spouse data"
        assert _widget(at.checkbox, "import_slot_spouse").value is True
        assert _widget(at.checkbox, "import_slot_you").value is False

    def test_own_choice_is_a_direct_merge_with_absolute_labels(self) -> None:
        at = _app(owner="you")
        _upload(at, _owner_bundle())
        _widget(at.radio, "import_source").set_value("own").run()
        expected = "This file was exported by **You** and contains: Your data, Spouse data"
        assert any(expected in c for c in _texts(at.caption)), _texts(at.caption)
        assert _widget(at.checkbox, "import_slot_you").value is True
        assert _widget(at.checkbox, "import_slot_spouse").value is False

    def test_own_backup_id_preselects_own(self) -> None:
        local_id = get_or_create_instance_id()
        at = _app(owner="you")
        _upload(at, _owner_bundle(instance_id=local_id))
        assert _widget(at.radio, "import_source").value == "own"
        assert _widget(at.checkbox, "import_slot_you").value is True

    def test_roles_differ_means_no_flip(self) -> None:
        at = _app(owner="spouse")
        _upload(at, _owner_bundle())
        assert _widget(at.radio, "import_source").value == "spouse"
        assert _widget(at.checkbox, "import_slot_you").value is True  # already absolute

    def test_importer_own_slot_warns_when_ticked_even_without_capture_time(self) -> None:
        at = _app(owner="you")
        _upload(at, _owner_bundle(captured={}))
        assert _widget(at.checkbox, "import_slot_you").value is False
        assert SPOUSE_COPY_OF_YOU_WARNING not in _texts(at.warning)
        _widget(at.checkbox, "import_slot_you").check().run()
        assert SPOUSE_COPY_OF_YOU_WARNING in _texts(at.warning), _texts(at.warning)

    def test_apply_lands_owner_data_in_spouse_fields_without_remembering_a_guess(self) -> None:
        at = _app(owner="you", seed={"your_age": 58, "spouse_age": 50})
        _upload(at, _owner_bundle())
        assert _apply_button(at).disabled is False
        _click_apply(at)
        pending = at.session_state["_pending_defaults"]
        assert pending["spouse_age"] == 61
        assert "your_age" not in pending
        assert load_known_sources() == {}

    def test_remembered_own_choice_preselects_own_next_time(self) -> None:
        remember_known_source(OWNER_ID, "own")
        at = _app(owner="you")
        _upload(at, _owner_bundle())
        assert _widget(at.radio, "import_source").value == "own"

    def test_legacy_file_preselects_spouse(self) -> None:
        at = _app(owner="you")
        _upload(at, _owner_bundle(instance_id=None))
        assert _widget(at.radio, "import_source").value == "spouse"
