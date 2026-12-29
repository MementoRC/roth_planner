"""Regression tests for the first review of the mirrored spouse import. All figures are synthetic."""

from __future__ import annotations

import json

import pytest

from engine.bridge_bundle import build_bundle_v5, mirror_bundle, parse_v5
from engine.bridge_direction import (
    SPOUSE_COPY_OF_YOU_WARNING,
    UNRECOGNISED_PLANNER_WARNING,
    slot_labels,
)
from engine.bridge_import import LocalState
from engine.instance_identity import (
    CorruptInstanceOwnerError,
    get_or_create_instance_id,
    load_known_sources,
    remember_known_source,
)
from engine.portfolio_sync.shapes import AccountSummary, EquityGrant, PortfolioSnapshot
from engine.store.namespaces import INSTANCE_OWNER
from tests.test_bridge_mirror_import import (
    OWNER_ID,
    _import,
    _importer_local,
    _owner_bundle,
)
from tests.test_bridge_mirror_import_r3 import semantic_form
from tests.test_data_bridge_export_v5 import _export_app, _exported_payload, _patch_export
from tests.test_data_bridge_preview import (  # noqa: F401  (bridge_env is a fixture)
    _app,
    _texts,
    _upload,
    _v5,
    _widget,
    bridge_env,
)


def _mine() -> list[EquityGrant]:
    return [EquityGrant("mine", "NQO", "2020-02-01", 5, 5, 400.0)]


# --- 1 / 2: mirror shape ---------------------------------------------------


class TestMirrorKeepsShape:
    def test_flat_and_nested_overrides_survive_a_double_mirror(self) -> None:
        bundle = _owner_bundle()
        bundle["records"]["account_type_overrides"] = {
            "IRA": "trad_ira",
            "U1": {"type": "trad_ira", "owner": "you", "note": "keep me"},
            "U4": {"type": "roth_ira"},
        }
        mirrored = mirror_bundle(bundle)
        assert semantic_form(mirror_bundle(mirrored)) == semantic_form(bundle)
        overrides = mirrored["records"]["account_type_overrides"]
        assert overrides["U1"]["note"] == "keep me"
        parsed = parse_v5(mirrored).records.account_type_overrides
        assert [parsed[k]["owner"] for k in ("IRA", "U1", "U4")] == ["spouse"] * 3

    def test_ownerless_income_event_lands_in_the_mirrored_slot(self) -> None:
        bundle = _owner_bundle()
        bundle["slots"]["you"]["ytd"]["income_events"] = [
            {"date": "2026-05-01", "amount": 9.0, "kind": "distribution"}
        ]
        direct = parse_v5(bundle).slots["you"].ytd
        assert direct is not None
        assert [e.amount for e in direct.income_events] == [9.0]
        mirrored = parse_v5(mirror_bundle(bundle)).slots["spouse"].ytd
        assert mirrored is not None
        assert [(e.amount, e.owner) for e in mirrored.income_events] == [(9.0, "spouse")]


# --- 3: unrecognised planner notice ----------------------------------------


@pytest.mark.usefixtures("bridge_env")
class TestUnrecognisedPlannerNotice:
    def test_unknown_id_shows_the_notice(self) -> None:
        at = _app(owner="you")
        _upload(at, _owner_bundle())
        assert UNRECOGNISED_PLANNER_WARNING in _texts(at.warning)

    def test_missing_id_shows_the_notice(self) -> None:
        at = _app(owner="you")
        _upload(at, _owner_bundle(instance_id=None))
        assert UNRECOGNISED_PLANNER_WARNING in _texts(at.warning)

    def test_same_id_shows_no_notice(self) -> None:
        local_id = get_or_create_instance_id()
        at = _app(owner="you")
        _upload(at, _owner_bundle(instance_id=local_id))
        assert UNRECOGNISED_PLANNER_WARNING not in _texts(at.warning)

    def test_remembered_id_shows_no_notice(self) -> None:
        remember_known_source(OWNER_ID, "spouse")
        at = _app(owner="you")
        _upload(at, _owner_bundle())
        assert UNRECOGNISED_PLANNER_WARNING not in _texts(at.warning)


# --- 4: grants and strikes -------------------------------------------------


def _local_with_grants(owner: str) -> LocalState:
    local = _importer_local()
    local.snapshot.equity_grants = _mine()
    local.snapshot.equity_grants_owner = owner
    local.scalars = {**local.scalars, "_user_grant_strikes": {"2020": 130.0}}
    return local


class TestGrantsAreNotOverwritten:
    def test_spouse_only_import_keeps_the_importers_grants_and_strikes(self) -> None:
        plan, result = _import(_owner_bundle(), _local_with_grants(""), flip=True)
        assert [g.grant_id for g in result.snapshot.equity_grants] == ["mine"]
        assert "_user_grant_strikes" not in result.scalar_updates
        assert result.notices
        assert plan.slots["spouse"].grants_replaced is False

    def test_empty_local_grants_are_replaced_and_owned_by_the_slot(self) -> None:
        local = _importer_local()
        _, result = _import(_owner_bundle(), local, flip=True)
        assert [g.grant_id for g in result.snapshot.equity_grants] == ["g1"]
        assert result.snapshot.equity_grants_owner == "spouse"
        assert result.scalar_updates["_user_grant_strikes"] == {"2019": 98.0}
        assert not result.notices

    def test_grants_already_owned_by_the_slot_are_replaced(self) -> None:
        _, result = _import(_owner_bundle(), _local_with_grants("spouse"), flip=True)
        assert [g.grant_id for g in result.snapshot.equity_grants] == ["g1"]
        assert result.scalar_updates["_user_grant_strikes"] == {"2019": 98.0}


# --- 5: ledger of an unselected slot ---------------------------------------


def _brokerage_bundle(period_end: str) -> dict:
    return build_bundle_v5(
        setup_scalars={"your_age": 61},
        snapshot=PortfolioSnapshot(accounts=[AccountSummary("brokerage", "you", "Joint X")]),
        ledger={
            "koinly": {},
            "brokerage": {
                "you": {
                    "k1": {
                        "broker": "B",
                        "account_number": "123",
                        "statement_period_end": period_end,
                    }
                }
            },
        },
        ytd=None,
        grants=None,
        exporter="you",
        slot_captured_at=None,
        now="2026-12-01T10:00:00",
        instance_id=OWNER_ID,
    )


class TestLedgerOfUnselectedSlotIsUntouched:
    def test_spouse_only_import_keeps_the_importers_newer_statement(self) -> None:
        local = _importer_local()
        mine = {"broker": "B", "account_number": "123", "statement_period_end": "2026-10-31"}
        local.ledger = {"koinly": {}, "brokerage": {"you": {"k9": mine}}}
        _, result = _import(_brokerage_bundle("2026-02-28"), local, flip=True)
        assert result.ledger["brokerage"]["you"] == {"k9": mine}
        assert "k1" in result.ledger["brokerage"]["spouse"]


# --- 6: override collisions ------------------------------------------------


class TestOverrideCollision:
    def test_incoming_override_does_not_replace_an_unselected_slots_entry(self) -> None:
        bundle = _owner_bundle()
        bundle["records"]["account_type_overrides"] = {
            "Rollover IRA": {"type": "roth_ira", "owner": "you"}
        }
        local = _importer_local()
        mine = {"type": "trad_ira", "owner": "you"}
        local.account_type_overrides = {"Rollover IRA": mine}
        _, result = _import(bundle, local, flip=True)
        assert result.account_type_overrides["Rollover IRA"] == mine
        assert any("Rollover IRA" in n for n in result.notices)

    def test_free_name_is_taken_for_the_selected_slot(self) -> None:
        bundle = _owner_bundle()
        bundle["records"]["account_type_overrides"] = {
            "Rollover IRA": {"type": "roth_ira", "owner": "you"}
        }
        _, result = _import(bundle, _importer_local(), flip=True)
        assert result.account_type_overrides["Rollover IRA"]["owner"] == "spouse"


# --- 7: corrupt known_sources ----------------------------------------------


class TestCorruptKnownSources:
    def test_non_dict_known_sources_is_corrupt_and_never_overwritten(self, store) -> None:
        doc = {"version": 2, "instance_owner": "you", "known_sources": []}
        store.put(INSTANCE_OWNER, doc)
        with pytest.raises(CorruptInstanceOwnerError):
            load_known_sources()
        with pytest.raises(CorruptInstanceOwnerError):
            remember_known_source(OWNER_ID, "own")
        assert store.get(INSTANCE_OWNER) == doc

    @pytest.mark.usefixtures("bridge_env")
    def test_the_import_page_does_not_crash_over_it(self, store) -> None:
        store.put(INSTANCE_OWNER, {"version": 2, "instance_owner": "you", "known_sources": []})
        at = _app(owner="you")
        _upload(at, _owner_bundle())
        assert not at.exception
        assert UNRECOGNISED_PLANNER_WARNING in _texts(at.warning)


# --- 8: export over a read-only store --------------------------------------


class TestExportWithReadOnlyStore:
    def test_export_goes_without_an_id_when_it_cannot_be_saved(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        import engine.store as store_pkg
        from engine.store.core import Store
        from engine.store.json_readonly import JsonReadOnlyBackend
        from engine.store.legacy_files import LegacyFile, single_document_reader

        (tmp_path / ".io.json").write_text(json.dumps({"version": 1, "instance_owner": "you"}))
        entry = LegacyFile(INSTANCE_OWNER, ".io.json", single_document_reader)
        store_pkg.set_store(Store(JsonReadOnlyBackend(tmp_path, [entry], reason="test")))
        spy = _patch_export(monkeypatch)
        at = _export_app("you")
        assert not at.exception
        payload = _exported_payload(spy)
        assert "instance_id" not in payload
        assert payload["exported_by"] == "you"


# --- 9: widget keys per file and direction ---------------------------------


def _keys(at) -> dict[str, set[str]]:
    return {
        "radio": {r.key for r in at.radio if r.key},
        "checkbox": {c.key for c in at.checkbox if c.key},
    }


@pytest.mark.usefixtures("bridge_env")
class TestFreshWidgetsPerFileAndDirection:
    def test_a_direction_switch_yields_new_checkbox_keys_with_default_ticks(self) -> None:
        at = _app(owner="you")
        _upload(at, _owner_bundle())
        _widget(at.checkbox, "import_slot_you").check().run()
        before = _keys(at)["checkbox"]
        _widget(at.radio, "import_source").set_value("own").run()
        _widget(at.radio, "import_source").set_value("spouse").run()
        after = _keys(at)["checkbox"]
        assert before == after  # same direction, same file -> same widgets
        _widget(at.radio, "import_source").set_value("own").run()
        own = _keys(at)["checkbox"]
        assert own.isdisjoint(before)
        # Back to Spouse: the earlier "you" tick must not come back.
        _widget(at.radio, "import_source").set_value("spouse").run()
        assert _widget(at.checkbox, "import_slot_you").value is False

    def test_a_replaced_file_yields_a_new_source_radio_key(self) -> None:
        at = _app(owner="you")
        _upload(at, _owner_bundle())
        first = _keys(at)["radio"]
        _upload(at, _owner_bundle(instance_id=None))
        assert _keys(at)["radio"].isdisjoint(first)


# --- 10: viewer-relative labels and the overwrite warning ------------------


@pytest.mark.usefixtures("bridge_env")
class TestViewerRelativeLabels:
    @pytest.mark.parametrize("local_role", ["you", "spouse"])
    @pytest.mark.parametrize("exporter", ["you", "spouse"])
    def test_every_role_combination(self, local_role: str, exporter: str) -> None:
        at = _app(owner=local_role)
        _upload(at, _v5(exporter=exporter, scalars={"your_age": 62, "spouse_age": 56}))
        labels = slot_labels(local_role)
        other = "spouse" if local_role == "you" else "you"
        assert labels[local_role] == "Your data"
        assert labels[other] == "Spouse data"
        mine = _widget(at.checkbox, f"import_slot_{local_role}")
        theirs = _widget(at.checkbox, f"import_slot_{other}")
        assert mine.label == "Import Your data"
        assert theirs.label == "Import Spouse data"
        # The file came from the spouse's planner: ticking the local slot overwrites us.
        assert SPOUSE_COPY_OF_YOU_WARNING not in _texts(at.warning)
        mine.check().run()
        assert SPOUSE_COPY_OF_YOU_WARNING in _texts(at.warning)

    def test_own_backup_restore_of_the_local_slot_has_no_overwrite_warning(self) -> None:
        local_id = get_or_create_instance_id()
        at = _app(owner="you")
        _upload(at, _owner_bundle(instance_id=local_id))
        assert _widget(at.checkbox, "import_slot_you").value is True
        assert SPOUSE_COPY_OF_YOU_WARNING not in _texts(at.warning)
