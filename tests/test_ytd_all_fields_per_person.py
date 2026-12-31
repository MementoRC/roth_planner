"""Every manual-entry YTD field is per person (you + spouse) plus a household bucket.

The household bucket holds what statement imports and portfolio sync write. The
snapshot attribute of each field is the TOTAL: you + spouse + bucket. Synthetic
figures only.
"""

from __future__ import annotations

import json

import pytest

from engine.bridge_bundle import build_bundle_v5, mirror_bundle, parse_v5
from engine.bridge_import import LocalState, apply_import, plan_import
from engine.portfolio_sync.shapes import PortfolioSnapshot
from engine.portfolio_sync.ytd import (
    apply_brokerage_totals,
    ytd_from_dict,
    ytd_to_dict,
)
from models.ytd_income import (
    MANUAL_HOUSEHOLD_FIELDS,
    PERSON_YTD_FIELDS,
    YTDSnapshot,
    manual_key,
)

AS_OF = "2026-12-20"
NOW = "2026-12-28T10:00:00"


def _household_snapshot() -> YTDSnapshot:
    """An attributed snapshot: bucket = 10, you = 1 for every one of the 12 fields."""
    legacy = YTDSnapshot(**dict.fromkeys(MANUAL_HOUSEHOLD_FIELDS, 10.0))
    out = legacy.attribute_unowned("you")
    out.set_owned("you", **dict.fromkeys(MANUAL_HOUSEHOLD_FIELDS, 1.0))
    return out


def _total(ytd: YTDSnapshot, name: str) -> float:
    return getattr(ytd, name)


@pytest.mark.parametrize("name", MANUAL_HOUSEHOLD_FIELDS)
def test_manual_save_for_spouse_lands_in_spouse_slot(name: str) -> None:
    base = _household_snapshot()
    out = base.with_manual_values(
        owner="spouse", owned={name: 400.0}, household={}, as_of=AS_OF, note="n"
    )
    assert out.by_owner["spouse"][name] == 400.0
    assert out.by_owner["you"][name] == 1.0
    assert out.household_value(name) == 10.0
    assert _total(out, name) == 1.0 + 400.0 + 10.0
    assert manual_key(name, "spouse") in out.manual_marks
    assert out.manual_marks[manual_key(name, "spouse")].value == 400.0
    # No other field moved and the household bucket is untouched.
    for other in MANUAL_HOUSEHOLD_FIELDS:
        if other != name:
            assert _total(out, other) == 11.0


def test_old_snapshot_with_top_level_values_loads_into_the_bucket() -> None:
    old = {
        "tax_year": 2026,
        "wages_ytd": 5_000.0,
        "ltcg_ytd": 700.0,
        "interest_ytd": 30.0,
        "crypto_income_ytd": 12.0,
        "by_owner": {"you": {"wages_ytd": 5_000.0}},
        "manual_marks": {"household.ltcg_ytd": {"value": 700.0, "as_of": AS_OF, "note": ""}},
    }
    ytd = ytd_from_dict(old)
    assert ytd.ltcg_ytd == 700.0
    assert ytd.interest_ytd == 30.0
    assert ytd.crypto_income_ytd == 12.0
    assert ytd.household_value("ltcg_ytd") == 700.0
    assert ytd.owner_value("you", "ltcg_ytd") == 0.0
    assert "household.ltcg_ytd" in ytd.manual_marks
    assert ytd.manual_value("household.ltcg_ytd") == 700.0
    # A spouse entry adds on top; nothing is lost or counted twice.
    out = ytd.with_manual_values(
        owner="spouse", owned={"ltcg_ytd": 50.0}, household={}, as_of=AS_OF
    )
    assert out.ltcg_ytd == 750.0


def test_unattributed_snapshot_attribution_keeps_values_in_the_bucket() -> None:
    legacy = YTDSnapshot(wages_ytd=100.0, ltcg_ytd=900.0, stcg_ytd=-40.0)
    out = legacy.attribute_unowned("spouse")
    assert out.by_owner["spouse"]["wages_ytd"] == 100.0
    assert "ltcg_ytd" not in out.by_owner["spouse"]
    assert out.household_value("ltcg_ytd") == 900.0
    assert (out.ltcg_ytd, out.stcg_ytd) == (900.0, -40.0)


def test_save_and_load_round_trip_keeps_the_bucket() -> None:
    ytd = _household_snapshot().with_manual_values(
        owner="spouse", owned={"interest_ytd": 5.0}, household={}, as_of=AS_OF
    )
    loaded = ytd_from_dict(json.loads(json.dumps(ytd_to_dict(ytd))))
    assert loaded.household_bucket == ytd.household_bucket
    assert loaded.by_owner == ytd.by_owner
    assert loaded.interest_ytd == 16.0


def test_household_write_from_statements_lands_in_the_bucket_and_counts_once() -> None:
    ytd = _household_snapshot().with_manual_values(
        owner="spouse", owned={"interest_ytd": 5.0, "ltcg_ytd": 20.0}, household={}, as_of=AS_OF
    )
    totals = {
        "interest_ytd": 300.0,
        "tax_exempt_interest_ytd": 0.0,
        "ordinary_dividends_ytd": 0.0,
        "stcg_ytd": 0.0,
        "ltcg_ytd": 900.0,
    }
    apply_brokerage_totals(ytd, totals)
    assert ytd.household_value("interest_ytd") == 300.0
    assert ytd.household_value("ltcg_ytd") == 900.0
    assert ytd.interest_ytd == 1.0 + 5.0 + 300.0
    assert ytd.ltcg_ytd == 1.0 + 20.0 + 900.0
    # The same statement applied again replaces the bucket, never adds.
    apply_brokerage_totals(ytd, totals)
    assert ytd.interest_ytd == 306.0
    # A plain overlay on an attributed snapshot is a household write too.
    out = ytd.overlay(crypto_ltcg_ytd=77.0)
    assert out.household_value("crypto_ltcg_ytd") == 77.0
    assert out.crypto_ltcg_ytd == 1.0 + 77.0


def test_totals_include_both_persons_new_fields() -> None:
    ytd = YTDSnapshot().attribute_unowned("you")
    ytd.set_owned("you", wages_ytd=1_000.0, ordinary_dividends_ytd=200.0, interest_ytd=30.0)
    ytd.set_owned(
        "spouse",
        ordinary_dividends_ytd=400.0,
        interest_ytd=60.0,
        crypto_income_ytd=500.0,
        ltcg_ytd=3_000.0,
        tax_exempt_interest_ytd=70.0,
        hsa_contribution_ytd=100.0,
    )
    ytd.interest_ytd = 5.0  # a household (statement) write
    assert ytd.interest_ytd == 95.0
    assert ytd.total_ordinary_income == 1_000.0 + 600.0 + 95.0 + 500.0 - 100.0
    assert ytd.magi_ytd == ytd.total_ordinary_income + 3_000.0 + 70.0
    assert ytd.total_investment_income == 600.0 + 95.0 + 3_000.0


def _exporter_bundle() -> dict:
    """The spouse's own planner (she is "Me"): her figures are in the "you" slot."""
    ytd = YTDSnapshot().attribute_unowned("you")
    ytd.set_owned(
        "you",
        wages_ytd=2_000.0,
        ordinary_dividends_ytd=1_200.0,
        interest_ytd=340.0,
        ltcg_ytd=5_000.0,
        crypto_income_ytd=250.5,
    )
    ytd.interest_ytd = 9_999.0  # her household bucket must never travel
    return build_bundle_v5(
        setup_scalars={"your_age": 55},
        snapshot=None,
        ledger=None,
        ytd=ytd,
        grants=None,
        exporter="you",
        slot_captured_at=None,
        now=NOW,
    )


def _owner_local() -> LocalState:
    ytd = YTDSnapshot(interest_ytd=70.0).attribute_unowned("you")
    ytd.set_owned("you", wages_ytd=900.0, ltcg_ytd=1_000.0, ordinary_dividends_ytd=15.0)
    return LocalState(
        persisted_scalars={"filing_status": "MFJ"},
        snapshot=PortfolioSnapshot(),
        ytd=ytd,
    )


def _import(bundle: dict, local: LocalState):
    parsed = parse_v5(mirror_bundle(json.loads(json.dumps(bundle))))
    plan = plan_import(parsed, local, operator="you")
    return apply_import(parsed, plan, local, selected=frozenset({"spouse"}), operator="you")


def test_exported_slot_carries_all_per_person_fields_but_not_the_bucket() -> None:
    values = _exporter_bundle()["slots"]["you"]["ytd"]["values"]
    assert values["ordinary_dividends_ytd"] == 1_200.0
    assert values["interest_ytd"] == 340.0
    assert values["ltcg_ytd"] == 5_000.0
    assert values["crypto_income_ytd"] == 250.5
    assert set(values) <= set(PERSON_YTD_FIELDS)


def test_mirrored_import_puts_her_numbers_in_the_spouse_slot() -> None:
    local = _owner_local()
    result = _import(_exporter_bundle(), local)
    ytd = result.ytd
    spouse = ytd.by_owner["spouse"]
    assert spouse["ordinary_dividends_ytd"] == 1_200.0
    assert spouse["interest_ytd"] == 340.0
    assert spouse["ltcg_ytd"] == 5_000.0
    assert spouse["crypto_income_ytd"] == 250.5
    # The owner's own values and the household bucket are untouched.
    assert ytd.by_owner["you"]["ltcg_ytd"] == 1_000.0
    assert ytd.household_value("interest_ytd") == 70.0
    assert ytd.ltcg_ytd == 1_000.0 + 5_000.0
    assert ytd.interest_ytd == 70.0 + 340.0
    assert ytd.ordinary_dividends_ytd == 15.0 + 1_200.0
    assert ytd.crypto_income_ytd == 250.5
    assert local.ytd.ltcg_ytd == 1_000.0  # the caller's snapshot is never mutated


def test_reimport_does_not_double_count() -> None:
    first = _import(_exporter_bundle(), _owner_local())
    again_local = LocalState(
        persisted_scalars={"filing_status": "MFJ"}, snapshot=PortfolioSnapshot(), ytd=first.ytd
    )
    second = _import(_exporter_bundle(), again_local)
    for name in MANUAL_HOUSEHOLD_FIELDS:
        assert getattr(second.ytd, name) == getattr(first.ytd, name)
    assert second.ytd.household_bucket == first.ytd.household_bucket
    assert second.ytd.by_owner == first.ytd.by_owner


def test_older_bundle_without_the_new_fields_imports_and_keeps_local_values() -> None:
    raw = json.loads(json.dumps(_exporter_bundle()))
    values = raw["slots"]["you"]["ytd"]["values"]
    for name in MANUAL_HOUSEHOLD_FIELDS:
        values.pop(name, None)
    local = _owner_local()
    held = local.ytd.with_manual_values(
        owner="spouse", owned={"ltcg_ytd": 40.0}, household={}, as_of=AS_OF
    )
    local = LocalState(persisted_scalars=local.persisted_scalars, snapshot=local.snapshot, ytd=held)
    result = _import(raw, local)
    assert result.ytd.by_owner["spouse"]["wages_ytd"] == 2_000.0
    assert result.ytd.by_owner["spouse"]["ltcg_ytd"] == 40.0  # kept, not zeroed
    assert result.ytd.ltcg_ytd == 1_000.0 + 40.0
    assert any("ltcg_ytd" in n and "kept" in n for n in result.notices)


def _household_entry(field: str, value: float) -> YTDSnapshot:
    """An attributed snapshot whose household bucket holds a hand-entered *value*."""
    return (
        YTDSnapshot()
        .attribute_unowned("you")
        .with_manual_values(owner="you", owned={}, household={field: value}, as_of=AS_OF)
    )


def test_person_save_never_moves_a_manual_household_entry() -> None:
    base = _household_entry("interest_ytd", 500.0)
    assert base.interest_ytd == 500.0
    out = base.with_manual_values(
        owner="you", owned={"interest_ytd": 500.0}, household={}, as_of=AS_OF
    )
    assert out.interest_ytd == 1_000.0  # both counted: no silent change
    assert out.household_value("interest_ytd") == 500.0
    assert "household.interest_ytd" in out.manual_marks
    assert "you.interest_ytd" in out.manual_marks


def test_person_save_adds_to_a_pdf_origin_household_bucket() -> None:
    base = YTDSnapshot().attribute_unowned("you")
    base.set_household("interest_ytd", 500.0)  # statement import: no mark
    out = base.with_manual_values(
        owner="you", owned={"interest_ytd": 500.0}, household={}, as_of=AS_OF
    )
    assert out.interest_ytd == 1_000.0
    assert out.household_value("interest_ytd") == 500.0


def test_person_save_of_a_different_figure_keeps_the_manual_household_entry() -> None:
    out = _household_entry("interest_ytd", 500.0).with_manual_values(
        owner="you", owned={"interest_ytd": 50.0}, household={}, as_of=AS_OF
    )
    assert out.interest_ytd == 550.0
    assert "household.interest_ytd" in out.manual_marks


def test_person_save_leaves_a_bucket_that_no_longer_matches_its_mark() -> None:
    base = _household_entry("interest_ytd", 500.0)
    base.set_household("interest_ytd", 800.0)  # a statement overwrote the hand entry
    out = base.with_manual_values(
        owner="spouse", owned={"interest_ytd": 50.0}, household={}, as_of=AS_OF
    )
    assert out.household_value("interest_ytd") == 800.0
    assert out.interest_ytd == 850.0


def test_person_save_with_a_household_entry_warns_that_it_is_still_counted() -> None:
    from views.ytd_drafts import household_entry_warnings

    saved = _household_entry("interest_ytd", 500.0).with_manual_values(
        owner="you", owned={"interest_ytd": 500.0}, household={}, as_of=AS_OF
    )
    drafts = {manual_key("interest_ytd", "you"): {"value": 500.0, "base": 0.0}}
    assert household_entry_warnings(saved, drafts) == [
        "An earlier household entry of $500 for Interest is still counted in the total; "
        "it's listed under Whose numbers > Household."
    ]
    other = {manual_key("wages_ytd", "you"): {"value": 5.0, "base": 0.0}}
    assert household_entry_warnings(saved, other) == []


def test_spouse_save_of_an_equal_value_keeps_the_household_entry() -> None:
    out = _household_entry("interest_ytd", 500.0).with_manual_values(
        owner="spouse", owned={"interest_ytd": 500.0}, household={}, as_of=AS_OF
    )
    assert out.household_value("interest_ytd") == 500.0
    assert "household.interest_ytd" in out.manual_marks
    assert out.interest_ytd == 1_000.0


def _v5_for_year(year: int | None, exported_at: str = NOW) -> dict:
    bundle = json.loads(json.dumps(_exporter_bundle()))
    bundle["exported_at"] = exported_at
    if year is None:
        bundle["slots"]["you"]["ytd"].pop("tax_year", None)
    else:
        bundle["slots"]["you"]["ytd"]["tax_year"] = year
    return bundle


def test_export_carries_the_snapshot_tax_year() -> None:
    assert _exporter_bundle()["slots"]["you"]["ytd"]["tax_year"] == 2026


def test_same_year_slot_ytd_imports() -> None:
    result = _import(_v5_for_year(2026), _owner_local())
    assert result.ytd.by_owner["spouse"]["interest_ytd"] == 340.0
    assert not [n for n in result.notices if "not imported" in n]


def test_different_year_slot_ytd_is_skipped_with_a_notice() -> None:
    local = _owner_local()
    result = _import(_v5_for_year(2025), local)
    assert result.ytd.by_owner.get("spouse", {}).get("interest_ytd", 0.0) == 0.0
    assert result.ytd.ltcg_ytd == 1_000.0
    assert "Spouse's year-to-date figures are for 2025, not 2026; not imported" in result.notices


def test_legacy_slot_ytd_without_tax_year_imports_whatever_exported_at() -> None:
    result = _import(_v5_for_year(None, "2027-03-01T10:00:00"), _owner_local())
    assert result.ytd.by_owner["spouse"]["interest_ytd"] == 340.0
    assert not [n for n in result.notices if "not imported" in n]


@pytest.mark.parametrize("year", [True, 2026.0, "2026"])
def test_non_int_tax_year_is_treated_as_legacy(year: object) -> None:
    raw = _v5_for_year(2026, "2027-03-01T10:00:00")
    raw["slots"]["you"]["ytd"]["tax_year"] = year
    result = _import(raw, _owner_local())
    assert result.ytd.by_owner["spouse"]["interest_ytd"] == 340.0
    assert not [n for n in result.notices if "not imported" in n]


def test_malformed_exported_at_never_raises() -> None:
    result = _import(_v5_for_year(None, "²026-bad"), _owner_local())
    assert result.ytd.by_owner["spouse"]["interest_ytd"] == 340.0


def test_single_filer_save_warns_and_keeps_the_household_entry() -> None:
    from unittest.mock import MagicMock, patch

    import views.ytd_income._partials._manual_entry as entry_mod
    from models.household import Household
    from views.ytd_drafts import DRAFT_KEY, put_draft

    hh = Household(filing_status="Single")
    with patch.object(entry_mod, "operator_slot", return_value="spouse"):
        owner = entry_mod._default_owner(hh)
        operator = entry_mod._save_operator(hh, owner)
    assert (owner, operator) == ("you", "you")
    base = _household_entry("interest_ytd", 500.0)
    mock_st = MagicMock()
    mock_st.session_state = {
        "ytd_snapshot": base,
        DRAFT_KEY: put_draft(None, manual_key("interest_ytd", "you"), 500.0, base),
    }
    with patch.object(entry_mod, "st", mock_st):
        entry_mod._save(owner, operator, True)
    saved = mock_st.session_state["ytd_snapshot"]
    assert saved.interest_ytd == 1_000.0  # both counted, no silent move
    assert saved.household_value("interest_ytd") == 500.0
    warnings = mock_st.session_state[entry_mod._HOUSEHOLD_WARN_KEY]
    assert len(warnings) == 1
    assert warnings[0] == (
        "An earlier household entry of $500 for Interest is still counted in the total."
    )


def test_single_switch_mid_entry_does_not_commit_a_retained_spouse_draft() -> None:
    from unittest.mock import MagicMock, patch

    import views.ytd_income._partials._manual_entry as entry_mod
    from models.household import Household
    from views.ytd_drafts import DRAFT_KEY, put_draft

    hh = Household(filing_status="Single")
    with patch.object(entry_mod, "operator_slot", return_value="spouse"):
        owner = entry_mod._default_owner(hh)
        operator = entry_mod._save_operator(hh, owner)
    base = _household_entry("interest_ytd", 500.0)
    # Drafted as Spouse under MFJ, then the filer switched to Single.
    drafts = put_draft(None, manual_key("interest_ytd", "spouse"), 500.0, base)
    mock_st = MagicMock()
    mock_st.session_state = {"ytd_snapshot": base, DRAFT_KEY: drafts}
    with patch.object(entry_mod, "st", mock_st):
        entry_mod._save(owner, operator, True)
    saved = mock_st.session_state["ytd_snapshot"]
    assert saved.interest_ytd == 500.0  # not 1000
    assert saved.owner_value("spouse", "interest_ytd") == 0.0
    assert mock_st.session_state["_ytd_manual_moved"]


def test_year_notice_only_when_the_foreign_slot_has_values() -> None:
    raw = _v5_for_year(2025)
    raw["slots"]["you"]["ytd"]["values"] = {}
    raw["slots"]["you"]["ytd"]["income_events"] = []
    raw["slots"]["you"]["ytd"]["ira_conversions"] = 0
    result = _import(raw, _owner_local())
    assert not [n for n in result.notices if "not imported" in n]


def test_non_finite_ytd_value_in_a_bundle_is_dropped_with_a_warning() -> None:
    raw = json.loads(json.dumps(_exporter_bundle()))
    raw["slots"]["you"]["ytd"]["values"]["nec_income_ytd"] = 1e309
    parsed = parse_v5(mirror_bundle(raw))
    assert "nec_income_ytd" not in parsed.slots["spouse"].ytd.values
    assert any("non-finite" in w for w in parsed.warnings)
    result = _import(raw, _owner_local())
    assert result.ytd.by_owner["spouse"].get("nec_income_ytd", 0.0) == 0.0


def test_manual_entry_form_renders_a_stored_non_finite_value() -> None:
    from unittest.mock import MagicMock, patch

    import views.ytd_income._partials._manual_entry as entry_mod
    from views.ytd_drafts import shown

    assert shown("nec_income_ytd", float("inf")) == 0.0
    mock_st = MagicMock()
    mock_st.session_state = {}
    with patch.object(entry_mod, "st", mock_st):
        entry_mod._number("NEC", "you.nec_income_ytd", float("inf"), {}, step=100)
    mock_st.warning.assert_called_once()
    assert mock_st.session_state["ytd_w_you_nec_income_ytd"] == 0


def test_oversized_json_integers_load_as_zero_never_raise() -> None:
    huge = 10**400
    data = {
        "by_owner": {"you": {"interest_ytd": huge}},
        "household_bucket": {"interest_ytd": huge},
        "manual_marks": {
            "household.interest_ytd": {"value": huge, "as_of": "2026-11-30", "note": ""}
        },
        "ubs_withholding_by_owner": {"you": huge},
    }
    ytd = ytd_from_dict(data)
    assert ytd.owner_value("you", "interest_ytd") == 0.0
    assert ytd.household_value("interest_ytd") == 0.0
    assert "household.interest_ytd" not in ytd.manual_marks
    assert ytd.ubs_withholding_by_owner in ({}, {"you": 0.0})


def test_null_top_level_interest_counts_as_zero() -> None:
    legacy = ytd_from_dict({"interest_ytd": None, "by_owner": {"you": {"wages_ytd": 5.0}}})
    assert legacy.household_value("interest_ytd") == 0.0
    plain = ytd_from_dict({"interest_ytd": None})
    assert plain.household_value("interest_ytd") == 0.0
    assert plain.interest_ytd == 0.0


def test_non_dict_brokerage_owner_payload_is_skipped_at_parse() -> None:
    raw = json.loads(json.dumps(_exporter_bundle()))
    raw["records"] = {"ledger": {"brokerage": {"you": [1, 2], "spouse": {"acct": {}}}}}
    parsed = parse_v5(raw)
    assert "you" not in parsed.records.ledger["brokerage"]
    assert parsed.records.ledger["brokerage"]["spouse"] == {"acct": {}}
    assert any("malformed payload" in w for w in parsed.warnings)


def test_malformed_brokerage_payload_leaves_local_ledger_untouched_on_apply() -> None:
    local = _owner_local()
    local_ledger = {
        "koinly": {},
        "brokerage": {
            "spouse": {"acct-s": {"broker": "schwab", "interest": 5.0}},
            "you": {"acct-y": {"broker": "fidelity", "interest": 7.0}},
        },
    }
    local = LocalState(
        persisted_scalars=local.persisted_scalars,
        snapshot=local.snapshot,
        ledger=local_ledger,
        ytd=local.ytd,
    )
    raw = json.loads(json.dumps(_exporter_bundle()))
    # Exporter "you" -> local spouse (mirrored) is malformed; the household payload is valid.
    raw["records"] = {"ledger": {"brokerage": {"you": [1, 2], "household": {"acct-n": {"x": 1.0}}}}}
    parsed = parse_v5(mirror_bundle(raw))
    plan = plan_import(parsed, local, operator="you")
    result = apply_import(parsed, plan, local, selected=frozenset({"spouse"}), operator="you")
    assert result.ledger["brokerage"]["spouse"] == local_ledger["brokerage"]["spouse"]
    assert result.ledger["brokerage"]["you"] == local_ledger["brokerage"]["you"]
    assert list(result.ledger["brokerage"]["household"].values()) == [{"x": 1.0}]
    assert any("malformed payload" in w for w in parsed.warnings)


def test_ytd_from_dict_cleans_oversized_and_wrong_type_amounts() -> None:
    out = ytd_from_dict(
        {
            "wages_ytd": 10**400,
            "interest_ytd": "abc",
            "ltcg_ytd": float("nan"),
            "stcg_ytd": 12.5,
        }
    )
    assert (out.wages_ytd, out.interest_ytd, out.ltcg_ytd, out.stcg_ytd) == (0.0, 0.0, 0.0, 12.5)
    assert out.total_ordinary_income == 12.5


def test_ytd_from_dict_invalid_tax_year_is_unknown_not_the_default() -> None:
    # #129: a null/invalid year is "unknown", never silently the model default.
    assert ytd_from_dict({"tax_year": None}).tax_year is None
    assert ytd_from_dict({"tax_year": "2026"}).tax_year is None
    assert ytd_from_dict({"tax_year": 2025}).tax_year == 2025


def test_ytd_from_dict_cleans_event_amounts() -> None:
    out = ytd_from_dict(
        {
            "gain_events": [
                {
                    "date": "2026-02-01",
                    "description": "x",
                    "proceeds": 10**400,
                    "cost_basis": None,
                    "holding_period": "long",
                }
            ],
            "income_events": [
                {"date": "2026-02-01", "amount": None, "kind": "conversion"},
                {"date": "2026-02-02", "amount": 10**400, "kind": "conversion"},
                {"date": "2026-02-03", "amount": 250.0, "kind": "conversion"},
            ],
        }
    )
    assert (out.gain_events[0].proceeds, out.gain_events[0].cost_basis) == (0.0, 0.0)
    assert [e.amount for e in out.income_events] == [0.0, 0.0, 250.0]


def test_v5_slot_ytd_oversized_and_non_finite_values_are_dropped() -> None:
    raw = json.loads(json.dumps(_exporter_bundle()))
    raw["slots"]["you"]["ytd"] = {
        "values": {"wages_ytd": 10**400, "interest_ytd": 3.0},
        "ira_conversions": 10**400,
        "income_events": [
            {"date": "2026-01-02", "amount": 10**400, "kind": "conversion", "owner": "you"}
        ],
        "ubs_federal_withholding": float("nan"),
    }
    ytd = parse_v5(raw).slots["you"].ytd
    assert ytd is not None
    assert ytd.values == {"interest_ytd": 3.0}
    assert ytd.ira_conversions == 0.0
    assert ytd.income_events[0].amount == 0.0
    assert ytd.ubs_federal_withholding is None


def test_legacy_apply_bundle_keeps_local_ledger_for_malformed_brokerage_payload() -> None:
    from engine.bridge_bundle import apply_bundle

    existing = {"koinly": {}, "brokerage": {"you": {"acct": {"broker": "schwab"}}}}
    bundle = {"sections": {"ledger": {"koinly": {}, "brokerage": "oops"}}}
    _, ledger = apply_bundle(
        "you", bundle, existing_snapshot=PortfolioSnapshot(), existing_ledger=existing
    )
    assert ledger["brokerage"]["you"] == {"acct": {"broker": "schwab"}}
    bundle = {"sections": {"ledger": {"koinly": {}, "brokerage": {"a": None}}}}
    _, ledger = apply_bundle(
        "you", bundle, existing_snapshot=PortfolioSnapshot(), existing_ledger=existing
    )
    assert ledger["brokerage"]["you"] == {"acct": {"broker": "schwab"}}


def test_non_object_brokerage_account_records_are_dropped_at_parse_and_read() -> None:
    from engine.ubs_exercise_ytd import correct_ubs_option_basis

    raw = json.loads(json.dumps(_exporter_bundle()))
    raw["records"] = {
        "ledger": {"brokerage": {"you": {"bad": None, "ok": {"broker": "ubs"}}, "spouse": {"x": 3}}}
    }
    parsed = parse_v5(raw)
    assert parsed.records.ledger["brokerage"]["you"] == {"ok": {"broker": "ubs"}}
    assert "spouse" not in parsed.records.ledger["brokerage"]
    assert any("dropped malformed account records" in w for w in parsed.warnings)
    ledger = {"brokerage": {"you": {"bad": None, "worse": [1], "ok": {"broker": "ubs"}}, "s": 5}}
    corrected, _ = correct_ubs_option_basis({"stcg_ytd": 1.0}, ledger, [])
    assert corrected["stcg_ytd"] == 1.0


def test_owner_scoped_settling_leaves_other_slots_marks_alone() -> None:
    from models.ytd_income import ManualMark

    ytd = YTDSnapshot().attribute_unowned("you")
    ytd.set_owned("you", wages_ytd=999.0)
    ytd.manual_marks["you.wages_ytd"] = ManualMark(100.0, AS_OF)
    ytd.manual_marks["household.interest_ytd"] = ManualMark(7.0, AS_OF)
    ytd.manual_marks["spouse.wages_ytd"] = ManualMark(5.0, AS_OF)
    assert ytd.settle_manual_marks(as_of="2026-01-01", owner="spouse") == ("spouse.wages_ytd",)
    assert ytd.owner_value("you", "wages_ytd") == 999.0
    assert ytd.household_value("interest_ytd") == 0.0
    assert set(ytd.manual_marks) == {"you.wages_ytd", "household.interest_ytd", "spouse.wages_ytd"}
    # The household scope drops (import newer) only household marks.
    assert ytd.settle_manual_marks(as_of="2026-12-31", owner="household") == ()
    assert set(ytd.manual_marks) == {"you.wages_ytd", "spouse.wages_ytd"}


def test_mirrored_spouse_import_keeps_the_owners_and_household_marks() -> None:
    from models.ytd_income import ManualMark

    local = _owner_local()
    local.ytd.manual_marks["you.wages_ytd"] = ManualMark(5.0, AS_OF)
    local.ytd.manual_marks["household.interest_ytd"] = ManualMark(7.0, AS_OF)
    result = _import(_exporter_bundle(), local)
    assert result.ytd.owner_value("you", "wages_ytd") == 900.0
    assert result.ytd.household_value("interest_ytd") == 70.0
    assert "you.wages_ytd" in result.ytd.manual_marks
    assert "household.interest_ytd" in result.ytd.manual_marks


def test_slot_only_import_does_not_rederive_the_household_bucket() -> None:
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    import views.setup.data_bridge as data_bridge_mod

    ytd = YTDSnapshot(tax_year=2026).attribute_unowned("you")
    ytd.set_household("interest_ytd", 500.0)
    ytd.set_household("crypto_income_ytd", 40.0)
    mock_st = MagicMock()
    mock_st.session_state = {"ytd_snapshot": ytd}
    ledger = {"koinly": {}, "brokerage": {}}
    result = SimpleNamespace(ytd=None, ledger=ledger)
    ready = SimpleNamespace(version="v5", bundle=None, local=SimpleNamespace(ledger=ledger))
    with (
        patch.object(data_bridge_mod, "st", mock_st),
        patch.object(data_bridge_mod, "save_ytd_snapshot"),
    ):
        assert data_bridge_mod._settle_ytd(result, ready) is None  # type: ignore[arg-type]
    assert ytd.household_value("interest_ytd") == 500.0
    assert ytd.household_value("crypto_income_ytd") == 40.0


def test_set_household_writes_only_the_bucket() -> None:
    attributed = YTDSnapshot().attribute_unowned("you")
    attributed.set_owned("you", interest_ytd=3.0)
    attributed.set_household("interest_ytd", 10.0)
    assert (attributed.household_value("interest_ytd"), attributed.interest_ytd) == (10.0, 13.0)
    plain = YTDSnapshot()
    plain.set_household("interest_ytd", 4.0)
    assert plain.interest_ytd == 4.0
    with pytest.raises(ValueError, match="no household bucket"):
        plain.set_household("wages_ytd", 1.0)


def test_older_bundle_into_an_empty_slot_leaves_the_new_fields_at_zero() -> None:
    raw = json.loads(json.dumps(_exporter_bundle()))
    for name in MANUAL_HOUSEHOLD_FIELDS:
        raw["slots"]["you"]["ytd"]["values"].pop(name, None)
    result = _import(raw, _owner_local())
    assert result.ytd.owner_value("spouse", "ltcg_ytd") == 0.0
    assert result.ytd.ltcg_ytd == 1_000.0
    assert not [n for n in result.notices if "does not carry" in n]
