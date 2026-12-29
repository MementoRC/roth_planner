"""Regression tests for the third review of the mirrored spouse import. All figures are synthetic."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from config.scalar_registry import scalar_default
from engine.bridge_bundle import build_bundle_v5, mirror_bundle
from engine.bridge_direction import default_source, planner_is_empty, preselection_is_a_guess
from engine.instance_identity import (
    adopt_instance_id,
    get_or_create_instance_id,
    load_instance_owner,
    save_instance_owner,
)
from engine.ledger_overlap import possible_double_counts
from engine.portfolio_sync.shapes import AccountSummary, EquityGrant, PortfolioSnapshot
from tests.test_bridge_mirror_import import (
    LOCAL_ID,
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
    _widget,
    bridge_env,
)

NOW = "2026-12-01T10:00:00"
UNKNOWN_ID = "c" * 32


def semantic_form(bundle: dict) -> dict:
    """*bundle* with every implicit owner written out (what a mirror makes explicit)."""
    out = copy.deepcopy(bundle)
    out.pop("_mirror_undo", None)
    for slot in (out.get("slots") or {}).values():
        events = ((slot or {}).get("ytd") or {}).get("income_events")
        for event in events if isinstance(events, list) else []:
            if isinstance(event, dict):
                event.setdefault("owner", "you")
    overrides = (out.get("records") or {}).get("account_type_overrides")
    if isinstance(overrides, dict):
        for key, entry in list(overrides.items()):
            if isinstance(entry, str):
                overrides[key] = {"type": entry, "owner": "you"}
            elif isinstance(entry, dict):
                entry.setdefault("owner", "you")
    survivor = (out.get("joint") or {}).get("survivor")
    if isinstance(survivor, dict):
        survivor.setdefault("who_dies", "you")
    return out


def _rec(broker="Fidelity", number="Z12345678", end="2026-06-30", **extra) -> dict:
    return {"broker": broker, "account_number": number, "statement_period_end": end, **extra}


def _ledger(**by_owner: list[dict]) -> dict:
    return {
        "koinly": {},
        "brokerage": {o: {f"k{i}": r for i, r in enumerate(recs)} for o, recs in by_owner.items()},
    }


def _bundle(*, scalars: dict, ledger: dict | None = None, joint_extra: dict | None = None) -> dict:
    bundle = build_bundle_v5(
        setup_scalars=scalars,
        snapshot=PortfolioSnapshot(accounts=[AccountSummary("brokerage", "you", "Joint X")]),
        ledger=ledger,
        ytd=None,
        grants=None,
        exporter="you",
        slot_captured_at=None,
        now=NOW,
        instance_id=OWNER_ID,
    )
    bundle["joint"].update(joint_extra or {})
    return bundle


# --- blocker 2: an import never deletes a row outside the selected slots ------


class TestImportNeverDeletesHouseholdRows:
    def test_a_household_statement_survives_and_is_flagged(self) -> None:
        local = _importer_local()
        local.ledger = _ledger(household=[_rec(end="2026-12-31")])
        bundle = _bundle(scalars={"your_age": 61}, ledger=_ledger(you=[_rec()]))
        _, result = _import(bundle, local, flip=True)
        assert result.ledger["brokerage"]["household"] == local.ledger["brokerage"]["household"]
        assert len(result.ledger["brokerage"]["spouse"]) == 1
        assert any("Possible double count" in n and "5678" in n for n in result.notices)

    def test_household_versus_person_overlap_is_detected(self) -> None:
        found = possible_double_counts(_ledger(you=[_rec()], household=[_rec()]))
        assert [(s.broker, s.last4, s.tax_year) for s in found] == [("Fidelity", "5678", 2026)]

    def test_one_statement_under_three_owners_is_reported_once(self) -> None:
        ledger = _ledger(you=[_rec()], spouse=[_rec()], household=[_rec()])
        assert len(possible_double_counts(ledger)) == 1


# --- blocker 3: _mirror_undo is gone and never steers a mirror ---------------


class TestMirrorUndoIsIgnored:
    @pytest.mark.parametrize(
        "stray",
        [
            {"version": 1, "ownerless": {"spouse": [0, 99]}, "shapes": {"IRA": "flat"}},
            {"version": 1, "check": "x", "displaced": {"a": 1}},
            "text",
            5,
            None,
        ],
    )
    def test_a_supplied_undo_record_changes_nothing(self, stray: Any) -> None:
        plain = _owner_bundle()
        plain["slots"]["you"]["ytd"]["income_events"] = [{"date": "2026-05-01", "amount": 9.0}]
        plain["records"]["account_type_overrides"] = {"IRA": "trad_ira"}
        crafted = copy.deepcopy(plain)
        crafted["_mirror_undo"] = stray
        assert mirror_bundle(crafted) == mirror_bundle(plain)
        assert "_mirror_undo" not in mirror_bundle(crafted)

    def test_a_mirror_of_a_mirror_is_semantically_the_original(self) -> None:
        bundle = _owner_bundle()
        bundle["records"]["account_type_overrides"] = {"IRA": "trad_ira", "U4": {"type": "x"}}
        bundle["slots"]["you"]["ytd"]["income_events"] = [{"date": "2026-05-01", "amount": 9.0}]
        assert mirror_bundle(mirror_bundle(bundle)) == semantic_form(bundle)

    @pytest.mark.usefixtures("bridge_env")
    def test_the_view_previews_a_crafted_undo_record_without_crashing(self) -> None:
        bundle = _owner_bundle()
        bundle["_mirror_undo"] = {"version": 1, "ownerless": {"spouse": [99]}, "check": "x"}
        at = _app(owner="you")
        _upload(at, bundle)
        assert not at.exception
        assert _widget(at.radio, "import_source").value == "spouse"
        assert _apply_button(at).disabled is False


# --- blocker 4: strikes-only imports are owned -------------------------------


class TestStrikesOnlyImportIsOwned:
    def _strikes_bundle(self) -> dict:
        return _bundle(scalars={"your_age": 61, "grant_strikes": {"2019": 98.0}})

    def test_the_imported_slots_owner_is_stamped(self) -> None:
        _, result = _import(self._strikes_bundle(), _importer_local(), flip=True)
        assert result.scalar_updates["_user_grant_strikes"] == {"2019": 98.0}
        assert not result.snapshot.equity_grants
        assert result.snapshot.equity_grants_owner == "spouse"

    def test_the_re_export_files_the_strikes_under_the_spouse_slot(self) -> None:
        _, result = _import(self._strikes_bundle(), _importer_local(), flip=True)
        out = build_bundle_v5(
            setup_scalars={"grant_strikes": result.scalar_updates["_user_grant_strikes"]},
            snapshot=result.snapshot,
            ledger=None,
            ytd=None,
            grants=result.snapshot.equity_grants,
            exporter="you",
            slot_captured_at=None,
            now=NOW,
            grants_owner=result.snapshot.equity_grants_owner,
        )
        assert out["slots"]["spouse"]["grant_strikes"] == {"2019": 98.0}
        assert out["slots"]["you"]["grant_strikes"] == {}

    def test_the_spouses_next_update_is_not_refused(self) -> None:
        _, first = _import(self._strikes_bundle(), _importer_local(), flip=True)
        local = _importer_local()
        local.snapshot = first.snapshot
        local.scalars = {**local.scalars, "_user_grant_strikes": {"2019": 98.0}}
        newer = _bundle(scalars={"your_age": 62, "grant_strikes": {"2019": 99.0}})
        _, again = _import(newer, local, flip=True)
        assert again.scalar_updates["_user_grant_strikes"] == {"2019": 99.0}
        assert not any("Kept your stock-option" in n for n in again.notices)


# --- blocker 5: an implicit survivor owner is resolved in the sender's frame --


class TestImplicitSurvivorOwner:
    def _bundle_with_survivor(self) -> dict:
        return _bundle(
            scalars={"your_age": 61},
            joint_extra={"survivor": {"death_year": 2040, "enabled": True}},
        )

    def test_the_mirror_names_the_senders_default_explicitly(self) -> None:
        mirrored = mirror_bundle(self._bundle_with_survivor())
        assert mirrored["joint"]["survivor"]["who_dies"] == "spouse"

    def test_apply_projects_the_senders_person_dying(self) -> None:
        _, result = _import(self._bundle_with_survivor(), _importer_local(), flip=True)
        survivor = result.scalar_updates["survivor"]
        assert (survivor["who_dies"], survivor["death_year"]) == ("spouse", 2040)

    def test_an_unmirrored_restore_keeps_the_senders_default(self) -> None:
        _, result = _import(
            self._bundle_with_survivor(), _importer_local(), flip=False, selected=("you",)
        )
        assert result.scalar_updates["survivor"].get("who_dies", "you") == "you"


# --- the empty-planner rule -------------------------------------------------


def _empty(**overrides: Any) -> bool:
    kwargs: dict[str, Any] = {
        "scalars": {},
        "persisted_scalars": {},
        "ledger": {},
        "snapshot": None,
        "import_applied": False,
    }
    return planner_is_empty(**{**kwargs, **overrides})


class TestPlannerIsEmpty:
    def test_nothing_loaded_is_empty(self) -> None:
        assert _empty()
        assert _empty(ledger={"koinly": {}, "brokerage": {}}, snapshot=PortfolioSnapshot())

    def test_default_person_scalars_are_still_empty(self) -> None:
        defaults = {k: scalar_default(k) for k in ("your_age", "spouse_age")}
        assert _empty(scalars={**defaults, "filing_status": "MFJ"})

    @pytest.mark.parametrize("key", ["your_age", "spouse_age"])
    def test_a_non_default_person_scalar_is_not_empty(self, key: str) -> None:
        assert not _empty(scalars={key: scalar_default(key) + 1})
        assert not _empty(persisted_scalars={key: scalar_default(key) + 1})

    def test_a_ledger_entry_is_not_empty(self) -> None:
        assert not _empty(ledger=_ledger(you=[_rec()]))
        assert not _empty(ledger={"koinly": {"you": {"stcg": 1.0}}, "brokerage": {}})

    def test_accounts_or_grants_are_not_empty(self) -> None:
        assert not _empty(
            snapshot=PortfolioSnapshot(accounts=[AccountSummary("trad_ira", "you", "A")])
        )
        grants = [EquityGrant("g", "NQO", "2020-02-01", 5, 5, 400.0)]
        assert not _empty(snapshot=PortfolioSnapshot(equity_grants=grants))

    def test_an_applied_import_is_not_empty(self) -> None:
        assert not _empty(import_applied=True)

    def test_an_empty_planner_preselects_own_without_a_guess_warning(self) -> None:
        for file_id in (UNKNOWN_ID, None, OWNER_ID):
            assert default_source(file_id, LOCAL_ID, planner_empty=True) == "own"
            assert not preselection_is_a_guess(file_id, LOCAL_ID, planner_empty=True)

    def test_a_non_empty_planner_keeps_the_old_rules(self) -> None:
        assert default_source(UNKNOWN_ID, LOCAL_ID) == "spouse"
        assert default_source(None, LOCAL_ID) == "spouse"
        assert default_source(LOCAL_ID, LOCAL_ID) == "own"
        assert preselection_is_a_guess(UNKNOWN_ID, LOCAL_ID)


class TestAdoptInstanceId:
    def test_the_adopted_id_replaces_the_local_one_and_keeps_the_owner(self, store) -> None:
        save_instance_owner("you")
        before = get_or_create_instance_id()
        adopt_instance_id(OWNER_ID)
        assert before != OWNER_ID
        assert get_or_create_instance_id() == OWNER_ID
        assert load_instance_owner() == "you"

    def test_an_empty_id_is_refused(self, store) -> None:
        with pytest.raises(ValueError, match="instance_id"):
            adopt_instance_id("")


@pytest.mark.usefixtures("bridge_env")
class TestEmptyPlannerInTheView:
    def test_a_fresh_own_restore_preselects_own_with_no_warning(self) -> None:
        at = _app(owner="you", fresh=True)
        _upload(at, _owner_bundle())
        assert _widget(at.radio, "import_source").value == "own"
        assert not any("isn't recognised" in w for w in _texts(at.warning))

    def test_applying_as_own_adopts_the_files_id_for_later_files(self) -> None:
        at = _app(owner="you", fresh=True)
        _upload(at, _owner_bundle())
        _click_apply(at)
        assert get_or_create_instance_id() == OWNER_ID

        # A later file with the same id is the same planner.
        _upload(at, _owner_bundle())
        assert _widget(at.radio, "import_source").value == "own"
        assert not any("isn't recognised" in w for w in _texts(at.warning))

    def test_after_an_own_restore_another_planners_file_preselects_spouse(self) -> None:
        at = _app(owner="you", fresh=True)
        _upload(at, _owner_bundle())
        _click_apply(at)
        _upload(at, _owner_bundle(instance_id=UNKNOWN_ID))
        assert _widget(at.radio, "import_source").value == "spouse"
        assert any("isn't recognised" in w for w in _texts(at.warning))
        _upload(at, _owner_bundle(instance_id=None))
        assert _widget(at.radio, "import_source").value == "spouse"

    def test_applying_as_spouse_does_not_adopt_the_id(self) -> None:
        at = _app(owner="you")
        local_id = get_or_create_instance_id()
        _upload(at, _owner_bundle())
        _click_apply(at)
        assert get_or_create_instance_id() == local_id

    def test_a_populated_planner_keeps_the_unrecognised_warning(self) -> None:
        at = _app(owner="you", seed={"your_age": scalar_default("your_age") + 1}, fresh=True)
        _upload(at, _owner_bundle())
        assert _widget(at.radio, "import_source").value == "spouse"
        assert any("isn't recognised" in w for w in _texts(at.warning))


# --- non-blocking 7: the warning preview never aborts the page ---------------


@pytest.mark.usefixtures("bridge_env")
class TestWarningPreviewIsSafe:
    def test_a_bad_magi_year_shows_an_error_and_disables_apply(self) -> None:
        bundle = _owner_bundle()
        bundle["joint"]["prior_year_magi"] = {"not-a-year": 5.0}
        at = _app(owner="you")
        _upload(at, bundle)
        assert not at.exception
        assert any("MAGI is malformed" in e for e in _texts(at.error)), _texts(at.error)
        assert _apply_button(at).disabled is True
        _apply_button(at).set_value(True)
        at.run()
        assert not at.exception

    def test_an_exception_while_applying_shows_an_error_and_never_raises(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import views.setup.data_bridge as bridge_view

        def boom(*_a: Any, **_k: Any) -> None:
            raise ValueError("synthetic apply failure")

        monkeypatch.setattr(bridge_view, "_apply_ready_import", boom)
        at = _app(owner="you")
        _upload(at, _owner_bundle())
        _click_apply(at)
        assert any("synthetic apply failure" in e for e in _texts(at.error)), _texts(at.error)


# --- r4: empty-planner rule counts YTD entries and strikes; survivor {} stays empty ---


class TestR4:
    def test_ytd_entries_or_strikes_make_the_planner_non_empty(self) -> None:
        from models.ytd_income import YTDSnapshot

        assert _empty(ytd=YTDSnapshot())
        assert not _empty(ytd=YTDSnapshot(wages_ytd=1.0))
        assert not _empty(ytd=YTDSnapshot(by_owner={"you": {"wages_ytd": 1.0}}))
        assert not _empty(holds_strikes=True)

    def test_mirroring_an_empty_survivor_stays_empty_and_disabled(self) -> None:
        bundle = _bundle(scalars={"your_age": 61}, joint_extra={"survivor": {}})
        assert mirror_bundle(bundle)["joint"]["survivor"] == {}
        _, result = _import(bundle, _importer_local(), flip=True)
        assert result.scalar_updates["survivor"] == {}
        assert result.scalar_updates["_survivor_enabled"] is False
