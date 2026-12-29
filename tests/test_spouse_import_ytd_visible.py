"""Diagnostic: a "spouse" upload of one's own planner file must show up in Manual Entry.

Owner report (production, stlite): a v5 export from planner A (instance "Me") was
imported into a fresh planner B as "My spouse's planner"; afterwards YTD > Manual
Entry showed 0 for both You and Spouse. All figures here are synthetic.

The flow mirrors production: A's snapshot goes through ``build_bundle_v5`` with the
arguments ``views.setup.data_bridge`` passes; B is an empty in-memory planner driven
through the real data-bridge view (AppTest). The form's prefill is read the way
``views/ytd_income/_partials/_manual_entry.py::_number`` reads it:
``shown(field, ytd.owner_value(owner, field))`` on ``session_state["ytd_snapshot"]``.
"""

from __future__ import annotations

import json

import pytest

from engine.bridge_bundle import build_bundle_v5
from models.ytd_income import YTDSnapshot
from tests.test_data_bridge_preview import (
    _app,
    _click_apply,
    _upload,
    _widget,
)
from tests.test_data_bridge_preview import bridge_env as _bridge_env_base  # noqa: F401
from views.ytd_drafts import shown


@pytest.fixture(name="bridge_env")
def _bridge_env(request: pytest.FixtureRequest) -> dict:
    """The data-bridge isolation fixture (imported above under a private name)."""
    return request.getfixturevalue("_bridge_env_base")


NOW = "2026-12-01T10:00:00"
PERSON_VALUES = {
    "wages_ytd": 120_000.0,
    "federal_withholding_ytd": 18_000.0,
    "qualified_dividends_ytd": 4_000.0,
    "interest_ytd": 1_500.0,  # one of the 12 new per-person fields
}
BUCKET_ORDINARY_DIVS = 3_000.0  # legacy / PDF household bucket value


def _planner_a_ytd() -> YTDSnapshot:
    """Planner A ("Me"): per-person values, a household bucket value and manual marks."""
    ytd = YTDSnapshot(
        by_owner={"you": {k: v for k, v in PERSON_VALUES.items() if k != "interest_ytd"}},
        household_bucket={"ordinary_dividends_ytd": BUCKET_ORDINARY_DIVS},
    )
    return ytd.with_manual_values(
        owner="you",
        owned={"interest_ytd": PERSON_VALUES["interest_ytd"], "wages_ytd": 120_000.0},
        household={},
        as_of="2026-11-30",
    )


def _export_from_a(ytd: YTDSnapshot | None = None, ledger: dict | None = None) -> dict:
    """The arguments the Export view passes to build_bundle_v5 (data_bridge.py:1297)."""
    return build_bundle_v5(
        setup_scalars={"your_age": 61},
        snapshot=None,
        ledger=ledger or {"koinly": {}, "brokerage": {}},
        ytd=ytd or _planner_a_ytd(),
        grants=None,
        grants_owner=None,
        exporter="you",
        slot_captured_at=None,
        now=NOW,
        instance_id="a-instance-id-0001",
    )


def _form(snapshot: YTDSnapshot | None) -> dict[str, dict[str, float]]:
    """What Manual Entry prefills for each person (the ``_number`` read path)."""
    snap = snapshot or YTDSnapshot()
    if not snap.by_owner:
        snap = snap.attribute_unowned("you")
    return {
        owner: {f: shown(f, snap.owner_value(owner, f)) for f in PERSON_VALUES}
        for owner in ("you", "spouse")
    }


def _import_into_fresh_b(
    env: dict,
    *,
    operator: str,
    source: str | None,
    a_ytd: YTDSnapshot | None = None,
    ledger: dict | None = None,
):
    """Fresh empty planner B, upload A's file, optionally pick the source, Apply."""
    at = _app(owner=operator, fresh=True)
    _upload(at, _export_from_a(a_ytd, ledger))
    preselected = _widget(at.radio, "import_source").value
    if source is not None and source != preselected:
        _widget(at.radio, "import_source").set_value(source).run()
        assert not at.exception
    chosen = _widget(at.radio, "import_source").value
    ticked = {
        c.key.split("|")[0]: c.value for c in at.checkbox if c.key and "import_slot_" in c.key
    }
    _click_apply(at)
    at.run()
    return at, preselected, chosen, ticked


# --- step 1: the export -----------------------------------------------------


class TestExportCarriesPlannerAData:
    def test_slot_you_ytd_holds_person_values_marks_and_year(self) -> None:
        slot = _export_from_a()["slots"]["you"]["ytd"]
        for field, value in PERSON_VALUES.items():
            assert slot["values"][field] == value
        assert slot["tax_year"] == 2026
        assert set(slot["manual"]) == {"interest_ytd"}  # wages was unchanged: no mark

    def test_h4_household_bucket_never_travels(self) -> None:
        """H4 (partly confirmed): the bucket value is absent from the file by design."""
        slot = _export_from_a()["slots"]["you"]["ytd"]
        assert "ordinary_dividends_ytd" not in slot["values"]

    def test_unmarked_bucket_value_is_not_exported_even_when_it_has_a_manual_neighbour(
        self,
    ) -> None:
        """The bucket value here has no household mark (statement/sync origin)."""
        slot = _export_from_a()["slots"]["you"]["ytd"]
        assert slot["values"].get("ordinary_dividends_ytd") is None

    def test_marked_household_bucket_value_does_not_travel(self) -> None:
        """Codex 3/4: a hand-marked household bucket value stays local, as on development."""
        ytd = YTDSnapshot(by_owner={"you": {"wages_ytd": 1.0}}, household_bucket={})
        ytd = ytd.with_manual_values(
            owner="you",
            owned={},
            household={"ordinary_dividends_ytd": BUCKET_ORDINARY_DIVS, "interest_ytd": 700.0},
            as_of="2026-11-30",
        )
        slot = _export_from_a(ytd)["slots"]["you"]["ytd"]
        assert "ordinary_dividends_ytd" not in slot["values"]
        assert "interest_ytd" not in slot["values"]
        assert not slot.get("manual")


# --- the likely production shape: A's YTD came from PDFs/sync (household bucket only) ----


def _pdf_derived_ytd() -> YTDSnapshot:
    """A legacy snapshot as statement scans / sync leave it: every figure is household."""
    from engine.portfolio_sync.ytd import apply_brokerage_totals

    return apply_brokerage_totals(
        YTDSnapshot(),
        {
            "interest_ytd": 1_500.0,
            "tax_exempt_interest_ytd": 200.0,
            "ordinary_dividends_ytd": 3_000.0,
            "stcg_ytd": 400.0,
            "ltcg_ytd": 5_000.0,
        },
    )


def _manual_entry_labels(snapshot: YTDSnapshot, owner: str) -> dict[str, float]:
    """Render the real Manual Entry partial; return {label: displayed value} for *owner*."""
    from streamlit.testing.v1 import AppTest

    def _page(snap=None, who="you") -> None:
        import streamlit as st

        from models.household import Household
        from views.ytd_income._partials._manual_entry import render_manual_entry_partial

        st.session_state["instance_owner"] = who
        st.session_state.setdefault("ytd_snapshot", snap)
        render_manual_entry_partial(Household())

    at = AppTest.from_function(_page, kwargs={"snap": snapshot, "who": owner})
    at.run()
    assert not at.exception
    return {n.label: n.value for n in at.number_input}


class TestBucketOnlyYtdIsInvisibleInTheForm:
    """H3/H4: the figures live in the household bucket, which neither travels nor is shown."""

    def test_export_slot_carries_none_of_the_bucket(self) -> None:
        slot = _export_from_a(_pdf_derived_ytd())["slots"]["you"]["ytd"]
        assert not any(slot["values"].get(f) for f in PERSON_VALUES), slot["values"]
        for f in ("interest_ytd", "ordinary_dividends_ytd", "ltcg_ytd", "stcg_ytd"):
            assert f not in slot["values"]

    def test_planner_a_itself_shows_zero_in_the_form_while_totals_are_nonzero(self) -> None:
        """Even on A (before any export) Manual Entry boxes read 0: bucket figures are hidden."""
        ytd = _pdf_derived_ytd()
        assert ytd.interest_ytd == 1_500.0
        assert ytd.ltcg_ytd == 5_000.0
        shown_values = _manual_entry_labels(ytd, "you")
        assert shown_values["Interest YTD"] == 0
        assert shown_values["Long-Term Capital Gains YTD"] == 0

    def test_planner_a_itself_lists_statement_amounts_under_the_fields(self, monkeypatch) -> None:
        """The same planner now shows the statement amount (under the box), still 0 in the box."""
        import views.ytd_income._partials._manual_entry as mod

        ledger = _statement_ledger()
        ytd = _statement_derived_ytd(ledger)
        monkeypatch.setattr(mod, "load_ledger", lambda: ledger)
        captions = _manual_entry_captions(ytd, "you")
        assert "From statements: \\$5,000" in captions
        assert "From statements: \\$1,500" in captions
        assert any(c.startswith("Boxes show hand-entered figures only") for c in captions)


# --- statement-derived YTD: the ledger travels with an owner key ---------------

_BROKERAGE_ROW = {
    "broker": "synthbroker",
    "account_number": "ACCT-0001",
    "statement_period_end": "2026-11-30",
    "interest_taxable_ytd": 1_500.0,
    "interest_tax_exempt_ytd": 200.0,
    "dividends_taxable_ytd": 3_000.0,
    "stcg_net_ytd": 400.0,
    "ltcg_net_ytd": 5_000.0,
}
_KOINLY_SLOT = {"tax_year": 2026, "stcg": 100.0, "ltcg": 200.0, "income": 300.0, "interest": 50.0}


def _statement_ledger(owner: str = "you") -> dict:
    return {
        "brokerage": {owner: {"ACCT-0001": dict(_BROKERAGE_ROW)}},
        "koinly": {owner: {"2026": dict(_KOINLY_SLOT)}},
    }


def _statement_derived_ytd(ledger: dict) -> YTDSnapshot:
    from engine.pdf_ledger import apply_koinly_totals, derive_brokerage_totals
    from engine.portfolio_sync.ytd import apply_brokerage_totals

    ytd = apply_brokerage_totals(YTDSnapshot(), derive_brokerage_totals(ledger, tax_year=2026))
    apply_koinly_totals(ytd, ledger)
    return ytd


def _manual_entry_captions(snapshot: YTDSnapshot, owner: str) -> list[str]:
    from streamlit.testing.v1 import AppTest

    def _page(snap=None, who="you") -> None:
        import streamlit as st

        from models.household import Household
        from views.ytd_income._partials._manual_entry import render_manual_entry_partial

        st.session_state["instance_owner"] = who
        st.session_state.setdefault("ytd_snapshot", snap)
        render_manual_entry_partial(Household())

    at = AppTest.from_function(_page, kwargs={"snap": snapshot, "who": owner})
    at.run()
    assert not at.exception
    return [c.value for c in at.caption]


class TestStatementSplitByOwner:
    def test_split_attributes_ledger_rows_to_their_owner(self) -> None:
        from engine.pdf_ledger import statement_split_by_owner

        ledger = _statement_ledger("spouse")
        ytd = _statement_derived_ytd(ledger)
        split = statement_split_by_owner(ledger, ytd)
        assert split["ltcg_ytd"] == {"spouse": 5_000.0}
        assert split["crypto_income_ytd"] == {"spouse": 300.0}
        assert split["interest_ytd"] == {"spouse": 1_500.0}

    def test_unattributable_remainder_goes_to_household(self) -> None:
        from engine.pdf_ledger import statement_split_by_owner

        ledger = _statement_ledger("you")
        ytd = _statement_derived_ytd(ledger)
        ytd.set_household("ltcg_ytd", 6_000.0)  # 1,000 more from sync, no ledger row
        assert statement_split_by_owner(ledger, ytd)["ltcg_ytd"] == {
            "you": 5_000.0,
            "household": 1_000.0,
        }

    def test_parts_always_sum_to_the_bucket(self) -> None:
        from engine.pdf_ledger import statement_split_by_owner

        ledger = _statement_ledger("you")
        ytd = _statement_derived_ytd(ledger)
        for name, parts in statement_split_by_owner(ledger, ytd).items():
            assert sum(parts.values()) == pytest.approx(ytd.household_value(name)), name

    def test_qualified_dividends_scale_the_ordinary_share(self) -> None:
        from engine.pdf_ledger import statement_split_by_owner

        ledger = _statement_ledger("you")
        ytd = YTDSnapshot(qualified_dividends_ytd=1_000.0)
        from engine.pdf_ledger import derive_brokerage_totals
        from engine.portfolio_sync.ytd import apply_brokerage_totals

        apply_brokerage_totals(ytd, derive_brokerage_totals(ledger, tax_year=2026))
        split = statement_split_by_owner(ledger, ytd)
        assert split["ordinary_dividends_ytd"] == {"you": 2_000.0}

    def test_no_statements_no_split(self) -> None:
        from engine.pdf_ledger import statement_split_by_owner

        assert statement_split_by_owner({"koinly": {}, "brokerage": {}}, YTDSnapshot()) == {}


class TestSpouseImportOfStatementYtd:
    def test_preview_explains_where_the_figures_will_show(self, bridge_env: dict) -> None:
        at = _app(owner="you", fresh=True)
        _upload(
            at, _export_from_a(_statement_derived_ytd(_statement_ledger()), _statement_ledger())
        )
        body = "\n".join(m.value for m in at.markdown)
        assert "Year-to-date figures would change" not in body
        assert "This file's year-to-date figures come from 2 statement row(s)" in body
        assert "not in the hand-entry boxes" in body

    def test_senders_rows_show_under_spouse_after_a_mirrored_import(self, bridge_env: dict) -> None:
        operator, source = "you", "spouse"
        from engine.pdf_ledger import statement_split_by_owner

        ledger = _statement_ledger()
        a_ytd = _statement_derived_ytd(ledger)
        at, *_ = _import_into_fresh_b(
            bridge_env, operator=operator, source=source, a_ytd=a_ytd, ledger=ledger
        )
        snap = at.session_state["ytd_snapshot"]
        saved_ledger = bridge_env["saved"]["ledger"]
        assert set(saved_ledger["brokerage"]) == {"spouse"}
        split = statement_split_by_owner(saved_ledger, snap)
        assert split["ltcg_ytd"] == {"spouse": 5_000.0}
        assert split["crypto_ltcg_ytd"] == {"spouse": 200.0}

    def test_no_double_count_after_import(self, bridge_env: dict) -> None:
        """Totals are the statement totals, once: nothing was added to a person's boxes."""
        ledger = _statement_ledger()
        a_ytd = _statement_derived_ytd(ledger)
        assert (
            _export_from_a(a_ytd, ledger)["slots"]["you"]["ytd"]["values"].get("ltcg_ytd") is None
        )
        at, *_ = _import_into_fresh_b(
            bridge_env, operator="you", source="spouse", a_ytd=a_ytd, ledger=ledger
        )
        snap = at.session_state["ytd_snapshot"]
        assert snap.ltcg_ytd == a_ytd.ltcg_ytd == 5_000.0
        assert snap.interest_ytd == a_ytd.interest_ytd == 1_500.0
        assert snap.crypto_income_ytd == a_ytd.crypto_income_ytd == 300.0
        assert snap.owner_value("spouse", "ltcg_ytd") == 0.0
        assert snap.owner_value("you", "ltcg_ytd") == 0.0

    def test_manual_entry_captions_render_for_the_imported_data(self, monkeypatch) -> None:
        import views.ytd_income._partials._manual_entry as mod

        ledger = _statement_ledger("spouse")
        ytd = _statement_derived_ytd(ledger)
        ytd = ytd.attribute_unowned("you")
        monkeypatch.setattr(mod, "load_ledger", lambda: ledger)
        you_view = _manual_entry_captions(ytd, "you")
        assert "From statements: \\$5,000" not in you_view  # these rows are the spouse's
        spouse_view = _manual_entry_captions(ytd, "spouse")
        assert "From statements: \\$5,000" in spouse_view
        assert "From statements: \\$300" in spouse_view
        totals = next(c for c in you_view if c.startswith("Household totals"))
        assert "Long-term capital gains \\$5,000 (You \\$0 + Spouse \\$5,000)" in totals


def _manual_entry_app(snapshot: YTDSnapshot, ledger: dict, monkeypatch):
    """The Manual Entry partial with *ledger* standing in for the saved statement ledger."""
    from streamlit.testing.v1 import AppTest

    import views.ytd_income._partials._manual_entry as mod

    monkeypatch.setattr(mod, "load_ledger", lambda: ledger)

    def _page(snap=None) -> None:
        import streamlit as st

        from models.household import Household
        from views.ytd_income._partials._manual_entry import render_manual_entry_partial

        st.session_state["instance_owner"] = "you"
        st.session_state.setdefault("ytd_snapshot", snap)
        render_manual_entry_partial(Household())

    at = AppTest.from_function(_page, kwargs={"snap": snapshot})
    at.run()
    assert not at.exception
    return at


def _totals_caption(at) -> str:
    return next(c.value for c in at.caption if c.value.startswith("Household totals"))


class TestAttributionByAccountOwner:
    """Statement amounts belong to the ledger row's owner; only joint rows are Household."""

    def test_single_owner_statement_is_that_persons_not_household(self, monkeypatch) -> None:
        ledger = _statement_ledger("you")
        ytd = _statement_derived_ytd(ledger)
        at = _manual_entry_app(ytd, ledger, monkeypatch)
        totals = _totals_caption(at)
        assert "Long-term capital gains \\$5,000 (You \\$5,000 + Spouse \\$0)" in totals
        assert "Household" not in totals.removeprefix("Household totals")

    def test_joint_row_is_household(self, monkeypatch) -> None:
        ledger = _statement_ledger("household")
        ytd = _statement_derived_ytd(ledger)
        at = _manual_entry_app(ytd, ledger, monkeypatch)
        assert (
            "Long-term capital gains \\$5,000 (You \\$0 + Spouse \\$0 + Household \\$5,000)"
            in _totals_caption(at)
        )

    def test_totals_are_the_same_whoever_owns_the_rows(self, monkeypatch) -> None:
        figures = {}
        for owner in ("you", "spouse", "household"):
            ledger = _statement_ledger(owner)
            ytd = _statement_derived_ytd(ledger)
            before = (ytd.ltcg_ytd, ytd.interest_ytd, ytd.crypto_income_ytd)
            at = _manual_entry_app(ytd, ledger, monkeypatch)
            after = at.session_state["ytd_snapshot"]
            assert (after.ltcg_ytd, after.interest_ytd, after.crypto_income_ytd) == before
            figures[owner] = before
        assert len(set(figures.values())) == 1


class TestHouseholdWhoseNumbers:
    def test_household_option_exists_for_a_joint_filer(self, monkeypatch) -> None:
        at = _manual_entry_app(YTDSnapshot(), {"koinly": {}, "brokerage": {}}, monkeypatch)
        radio = next(r for r in at.radio if r.label == "Whose numbers?")
        assert list(radio.options) == ["You", "Spouse", "Household"]

    def test_household_view_has_no_inputs_and_no_save(self, monkeypatch) -> None:
        """Codex 1, 2, 6, 7, 9: nothing is editable under Household, so nothing can be saved."""
        ledger = _statement_ledger("household")
        ytd = _statement_derived_ytd(ledger)
        at = _manual_entry_app(ytd, ledger, monkeypatch)
        next(r for r in at.radio if r.label == "Whose numbers?").set_value("household").run()
        assert not at.exception
        # The event log's own "add" form is a separate feature; the YTD fields are inert.
        assert not [n for n in at.number_input if (n.key or "").startswith("ytd_w_")]
        assert not [t for t in at.text_input if (t.key or "").startswith("ytd_manual_note_")]
        assert not [d for d in at.date_input if (d.key or "").startswith("ytd_manual_as_of_")]
        assert not any(b.key in ("ytd_manual_save", "ytd_manual_discard") for b in at.button)
        rows = at.dataframe[0].value
        ltcg = rows[rows["Field"] == "Long-term capital gains"].iloc[0]
        assert ltcg["Joint statements"] == "$5,000"
        assert ltcg["Household"] == "$5,000"
        assert ltcg["Entered by hand"] == "$0"
        assert at.session_state["ytd_snapshot"].household_value("ltcg_ytd") == 5_000.0

    def test_household_view_shows_the_hand_entered_part(self, monkeypatch) -> None:
        ledger = _statement_ledger("household")
        ytd = _statement_derived_ytd(ledger)
        ytd.set_household("ltcg_ytd", 5_700.0)
        at = _manual_entry_app(ytd, ledger, monkeypatch)
        next(r for r in at.radio if r.label == "Whose numbers?").set_value("household").run()
        rows = at.dataframe[0].value
        ltcg = rows[rows["Field"] == "Long-term capital gains"].iloc[0]
        assert ltcg["Other (synced/earlier)"] == "$700"
        assert ltcg["Household"] == "$5,700"


class TestNoAutomaticHouseholdMoveOut:
    """r2 B1: a person's save never changes the household bucket; clearing is explicit."""

    def _marked_bucket(self) -> tuple[YTDSnapshot, dict]:
        ledger = _statement_ledger("you")  # interest 1,500 from statements
        ytd = _statement_derived_ytd(ledger).attribute_unowned("you")
        ytd = ytd.with_manual_values(
            owner="you", owned={}, household={"interest_ytd": 2_000.0}, as_of="2026-11-30"
        )  # bucket 2,000 = statement 1,500 + 500 marked manual
        return ytd, ledger

    def test_you_save_equal_to_the_bucket_changes_nothing_silently(self) -> None:
        from views.ytd_drafts import commit_drafts, household_entry_warnings

        ytd, _ = self._marked_bucket()
        drafts = {"you.interest_ytd": {"value": 2_000.0, "base": 0.0}}
        out = commit_drafts(ytd, drafts, {}, current_owner="you", today="2026-12-01")
        assert out.household_value("interest_ytd") == 2_000.0
        assert "household.interest_ytd" in out.manual_marks
        assert out.owner_value("you", "interest_ytd") == 2_000.0
        assert out.interest_ytd == 4_000.0  # both counted, as shown by the warning
        assert len(household_entry_warnings(out, drafts)) == 1

    def test_reentry_gives_the_warning_and_the_total_is_both(self) -> None:
        from views.ytd_drafts import commit_drafts, household_entry_warnings

        ytd = YTDSnapshot(by_owner={"you": {}}).with_manual_values(
            owner="you", owned={}, household={"interest_ytd": 500.0}, as_of="2026-11-30"
        )
        drafts = {"you.interest_ytd": {"value": 500.0, "base": 0.0}}
        out = commit_drafts(ytd, drafts, {}, current_owner="you", today="2026-12-01")
        assert out.interest_ytd == 1_000.0
        assert household_entry_warnings(out, drafts) == [
            "An earlier household entry of $500 for Interest is still counted in the total; "
            "it's listed under Whose numbers > Household."
        ]
        assert household_entry_warnings(out, drafts, joint=False) == [
            "An earlier household entry of $500 for Interest is still counted in the total."
        ]

    def test_reentering_a_value_equal_to_the_legacy_entry_warns_and_keeps_stored_values(
        self,
    ) -> None:
        from views.ytd_drafts import commit_drafts, household_entry_warnings

        ytd = YTDSnapshot(by_owner={"you": {}}).with_manual_values(
            owner="you", owned={}, household={"interest_ytd": 700.0}, as_of="2026-12-15"
        )
        drafts = {"you.interest_ytd": {"value": 700.0, "base": 0.0}}
        out = commit_drafts(ytd, drafts, {}, current_owner="you", today="2026-12-16")
        assert out.household_value("interest_ytd") == 700.0  # not moved or cleared
        assert "household.interest_ytd" in out.manual_marks
        assert out.owner_value("you", "interest_ytd") == 700.0

        assert len(household_entry_warnings(out, drafts)) == 1

    def test_household_view_has_no_action_buttons(self, monkeypatch) -> None:
        ledger = _statement_ledger("you")
        ytd = _statement_derived_ytd(ledger).attribute_unowned("you")
        ytd = ytd.with_manual_values(
            owner="you", owned={}, household={"interest_ytd": 2_000.0}, as_of="2026-11-30"
        )
        at = _manual_entry_app(ytd, ledger, monkeypatch)
        next(r for r in at.radio if r.label == "Whose numbers?").set_value("household").run()
        assert not at.exception
        assert not [b for b in at.button if (b.key or "").startswith("ytd_household_clear_")]
        assert not hasattr(YTDSnapshot, "clear_manual_household")

    def test_boxes_caption_shows_for_a_person_not_for_household(self, monkeypatch) -> None:
        ledger = _statement_ledger("you")
        ytd = _statement_derived_ytd(ledger).attribute_unowned("you")
        at = _manual_entry_app(ytd, ledger, monkeypatch)
        assert any(c.value.startswith("Boxes show hand-entered") for c in at.caption)
        next(r for r in at.radio if r.label == "Whose numbers?").set_value("household").run()
        assert not at.exception
        assert not any(c.value.startswith("Boxes show hand-entered") for c in at.caption)

    def test_unexplained_remainder_is_not_labelled_entered_by_hand(self, monkeypatch) -> None:
        ledger = _statement_ledger("household")
        ytd = _statement_derived_ytd(ledger)
        ytd.set_household("ltcg_ytd", 5_700.0)  # +700, no household mark
        at = _manual_entry_app(ytd, ledger, monkeypatch)
        next(r for r in at.radio if r.label == "Whose numbers?").set_value("household").run()
        rows = at.dataframe[0].value
        ltcg = rows[rows["Field"] == "Long-term capital gains"].iloc[0]
        assert ltcg["Other (synced/earlier)"] == "$700"
        assert ltcg["Entered by hand"] == "$0"


class TestNullLedgerNumbers:
    """r2 B3: a null or non-numeric ledger number counts as 0 and never crashes."""

    def _ledger(self) -> dict:
        row = dict(_BROKERAGE_ROW, interest_taxable_ytd=None, stcg_net_ytd="n/a")
        koinly = dict(_KOINLY_SLOT, ltcg=None, interest=None)
        return {"brokerage": {"you": {"ACCT-0001": row}}, "koinly": {"you": {"2026": koinly}}}

    def test_derive_paths_treat_null_as_zero(self) -> None:
        from engine.pdf_ledger import (
            derive_brokerage_totals,
            derive_koinly_interest,
            derive_koinly_totals,
            statement_amounts_by_owner,
        )

        ledger = self._ledger()
        totals = derive_brokerage_totals(ledger, tax_year=2026)
        assert totals["interest_ytd"] == 0.0
        assert totals["stcg_ytd"] == 0.0
        assert totals["ltcg_ytd"] == 5_000.0
        assert derive_koinly_totals(ledger, tax_year=2026)["ltcg"] == 0.0
        assert derive_koinly_interest(ledger, tax_year=2026) == 0.0
        amounts = statement_amounts_by_owner(ledger, YTDSnapshot())
        assert "interest_ytd" not in amounts

    def test_huge_numbers_and_null_records_never_raise(self) -> None:
        from engine.pdf_ledger import _num, count_rows_in_year, derive_brokerage_totals

        assert _num(10**400) == 0.0
        assert _num(float("inf")) == 0.0
        ledger = {"brokerage": {"you": {"NULL": None, "ACCT-0001": dict(_BROKERAGE_ROW)}}}
        assert derive_brokerage_totals(ledger, tax_year=2026)["ltcg_ytd"] == 5_000.0
        assert count_rows_in_year(ledger, "you", 2026) == 1

    def test_koinly_year_of_1e309_does_not_raise(self) -> None:
        from engine.pdf_ledger import count_rows_in_year

        slot = dict(_KOINLY_SLOT, tax_year=json.loads("1e309"))
        ledger = {"koinly": {"you": {"x": slot}}}
        assert count_rows_in_year(ledger, "you", 2026) == 1  # unreadable year is kept

    def test_manual_entry_renders_with_a_null_number(self, monkeypatch) -> None:
        at = _manual_entry_app(YTDSnapshot(), self._ledger(), monkeypatch)
        assert not at.exception
        assert "From statements: \\$5,000" in [c.value for c in at.caption]


class TestOrdinaryDividendsPerOwner:
    """r2 B2: each owner's own taxable minus their own qualified, floored at zero."""

    def test_qualified_under_you_zeroes_you_and_leaves_spouse(self) -> None:
        from engine.pdf_ledger import derive_brokerage_totals, statement_amounts_by_owner
        from engine.portfolio_sync.ytd import apply_brokerage_totals

        row = dict(_BROKERAGE_ROW, dividends_taxable_ytd=500.0)
        ledger = {
            "brokerage": {"you": {"A-1": dict(row)}, "spouse": {"A-2": dict(row)}},
            "koinly": {},
        }
        ytd = YTDSnapshot(by_owner={"you": {"qualified_dividends_ytd": 500.0}})
        apply_brokerage_totals(ytd, derive_brokerage_totals(ledger, tax_year=2026))
        assert ytd.household_value("ordinary_dividends_ytd") == 500.0
        parts = statement_amounts_by_owner(ledger, ytd)["ordinary_dividends_ytd"]
        assert parts == {"spouse": 500.0}  # You is zero and omitted
        assert sum(parts.values()) == ytd.household_value("ordinary_dividends_ytd")


class TestPreviewCountsOnlyYearRows:
    def test_rows_outside_the_local_tax_year_are_not_counted(self) -> None:
        from engine.pdf_ledger import count_rows_in_year

        old = dict(_BROKERAGE_ROW, statement_period_end="2025-11-30")
        ledger = {"brokerage": {"you": {"A": dict(_BROKERAGE_ROW), "B": old}}, "koinly": {}}
        assert count_rows_in_year(ledger, "you", 2026) == 1
        assert count_rows_in_year(ledger, "you", None) == 2


class TestMalformedLedgerRecords:
    """Codex 8: null or malformed nested ledger records are skipped, never a crash."""

    def _ledger(self) -> dict:
        return {
            "brokerage": {"you": {"BAD": None, "ACCT-0001": dict(_BROKERAGE_ROW), "ODD": 5}},
            "koinly": {"you": None, "spouse": {"2026": None}},
        }

    def test_statement_amounts_skip_null_records(self) -> None:
        from engine.pdf_ledger import statement_amounts_by_owner

        ytd = YTDSnapshot(interest_ytd=1_500.0)
        amounts = statement_amounts_by_owner(self._ledger(), ytd)
        assert amounts["interest_ytd"] == {"you": 1_500.0}

    def test_malformed_sections_do_not_crash(self) -> None:
        from engine.pdf_ledger import statement_amounts_by_owner

        assert statement_amounts_by_owner({"brokerage": None, "koinly": []}, YTDSnapshot()) == {}

    def test_manual_entry_renders_with_a_null_account_record(self, monkeypatch) -> None:
        at = _manual_entry_app(YTDSnapshot(interest_ytd=1_500.0), self._ledger(), monkeypatch)
        assert "From statements: \\$1,500" in [c.value for c in at.caption]


# --- step 2/3: import into a fresh B, then read what the form shows ----------


@pytest.mark.usefixtures("bridge_env")
class TestSpouseImportIntoFreshPlanner:
    def test_empty_planner_preselects_own(self, bridge_env: dict) -> None:
        """An empty planner preselects 'own' (bridge_direction.planner_is_empty)."""
        _, preselected, _, _ = _import_into_fresh_b(bridge_env, operator="you", source=None)
        assert preselected == "own"

    def test_i_default_own_lands_in_you_and_form_shows_it(self, bridge_env: dict) -> None:
        at, _, chosen, ticked = _import_into_fresh_b(bridge_env, operator="you", source=None)
        snap = at.session_state["ytd_snapshot"]
        assert chosen == "own"
        assert snap.by_owner["you"]["wages_ytd"] == 120_000.0, (ticked, snap.by_owner)
        assert _form(snap)["you"] == PERSON_VALUES

    def test_ii_spouse_source_lands_in_spouse_and_form_shows_it(self, bridge_env: dict) -> None:
        at, _, chosen, ticked = _import_into_fresh_b(bridge_env, operator="you", source="spouse")
        snap = at.session_state["ytd_snapshot"]
        assert chosen == "spouse"
        assert snap.by_owner.get("spouse", {}).get("wages_ytd") == 120_000.0, (
            ticked,
            snap.by_owner,
        )
        assert _form(snap)["spouse"] == PERSON_VALUES

    @pytest.mark.parametrize("source", [None, "spouse", "own"])
    def test_owner_scenario_planner_set_to_spouse(self, bridge_env: dict, source) -> None:
        """B's operator switched to Spouse (the owner's own steps), any source."""
        at, _, chosen, ticked = _import_into_fresh_b(bridge_env, operator="spouse", source=source)
        snap = at.session_state["ytd_snapshot"]
        form = _form(snap)
        shown_anywhere = any(v for person in form.values() for v in person.values())
        assert shown_anywhere, (
            f"source={chosen} ticked={ticked} by_owner={snap.by_owner} "
            f"saved={bridge_env['saved'].get('ytd')}"
        )

    def test_h1_year_gate_skips_other_year_only_when_b_holds_a_snapshot(
        self, bridge_env: dict
    ) -> None:
        """H1: the gate (bridge_import._foreign_ytd_year) needs a LOCAL snapshot to compare.

        A fresh B (no snapshot) imports any year; a B that already holds a snapshot of
        another year (e.g. the YTD page was visited: it overlays tax_year=base_year)
        skips the slot with a "not imported" notice.
        """
        import dataclasses

        a_2025 = dataclasses.replace(_planner_a_ytd(), tax_year=2025)
        at = _app(owner="you", fresh=True)
        _upload(at, _export_from_a(a_2025))
        _click_apply(at)
        assert at.session_state["ytd_snapshot"].by_owner["you"]["wages_ytd"] == 120_000.0

        bridge_env["ytd"] = YTDSnapshot(tax_year=2026)
        at = _app(owner="you", fresh=True)
        _upload(at, _export_from_a(a_2025))
        captions = " ".join(c.value for c in at.caption)
        assert "not imported" in captions

    def test_stored_snapshot_equals_session_snapshot(self, bridge_env: dict) -> None:
        """H5: the saved (store) YTD and the session YTD agree after Apply."""
        at, *_ = _import_into_fresh_b(bridge_env, operator="you", source="spouse")
        assert bridge_env["saved"]["ytd"].by_owner == at.session_state["ytd_snapshot"].by_owner
