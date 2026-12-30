"""A person's hand entry can OVERRIDE their statement amount for a field.

Owner-approved fix: "Update from statements" pre-fills a person's boxes with
their statement amounts; on Save each taken-over field drops that person's
statement share from the total and counts the typed figure instead. Other
owners' rows and joint (household) rows still count. All figures are synthetic.
"""

from __future__ import annotations

import pytest

from engine.bridge_bundle import build_bundle_v5, mirror_bundle
from engine.bridge_import import LocalState, apply_import, plan_import
from engine.pdf_ledger import (
    apply_koinly_totals,
    derive_brokerage_totals,
    drop_duplicate_koinly,
    rederive_ordinary_dividends,
    settle_statement_overrides,
    statement_amounts_by_owner,
    take_over_statement_fields,
)
from engine.portfolio_sync.ytd import apply_brokerage_totals, ytd_from_dict, ytd_to_dict
from models.ytd_income import StatementOverride, YTDSnapshot
from tests.test_data_bridge_preview import bridge_env as _bridge_env_base  # noqa: F401
from views.ytd_drafts import commit_drafts, prefill_from_statements

AS_OF = "2026-11-30"


def _row(acct: str, ltcg: float = 0.0, *, end: str = AS_OF, divs: float = 0.0) -> dict:
    return {
        "broker": "synthbroker",
        "account_number": acct,
        "statement_period_end": end,
        "interest_taxable_ytd": 0.0,
        "interest_tax_exempt_ytd": 0.0,
        "dividends_taxable_ytd": divs,
        "stcg_net_ytd": 0.0,
        "ltcg_net_ytd": ltcg,
    }


def _koinly(ltcg: float, captured: str = AS_OF) -> dict:
    return {
        "tax_year": 2026,
        "stcg": 0.0,
        "ltcg": ltcg,
        "income": 0.0,
        "interest": 0.0,
        "captured_at": captured,
        "source": "koinly",
        "parser_version": "1",
        "provenance": {"pages": 1},
        "owner_key": None,
    }


def _ledger(spouse_ltcg: float = 200_000.0, *, spouse_end: str = AS_OF) -> dict:
    return {
        "brokerage": {
            "you": {"A-1": _row("A-1", 10_000.0)},
            "spouse": {"A-2": _row("A-2", spouse_ltcg, end=spouse_end)},
            "household": {"J-1": _row("J-1", 1_000.0)},
        },
        "koinly": {},
    }


def _land(ledger: dict, ytd: YTDSnapshot | None = None) -> YTDSnapshot:
    """What a statement scan leaves: the bucket holds every owner's rows."""
    snap = ytd or YTDSnapshot(by_owner={"you": {"wages_ytd": 100_000.0}, "spouse": {}})
    apply_brokerage_totals(snap, derive_brokerage_totals(ledger, tax_year=snap.tax_year))
    apply_koinly_totals(snap, ledger)
    return snap


def _override(ytd: YTDSnapshot, ledger: dict, owner: str, values: dict[str, float]) -> YTDSnapshot:
    """Save *values* for *owner* as taken-over fields (the Save path, minus Streamlit)."""
    prior = {f: ytd.owner_value(owner, f) for f in values}
    drafts = {f"{owner}.{f}": {"value": v, "base": 0.0} for f, v in values.items()}
    out = commit_drafts(ytd, drafts, {owner: {"as_of": AS_OF}}, current_owner=owner, today=AS_OF)
    take_over_statement_fields(out, ledger, owner, values, as_of=AS_OF, prior_hand=prior)
    return out


class TestOverrideDropsOnlyThatOwnersShare:
    def test_regression_spouse_ltcg_override_to_zero_leaves_magi(self) -> None:
        ledger = _ledger()
        ytd = _land(ledger)
        assert ytd.ltcg_ytd == 211_000.0
        before = ytd.magi_ytd
        out = _override(ytd, ledger, "spouse", {"ltcg_ytd": 0.0})
        assert out.ltcg_ytd == 11_000.0
        assert out.magi_ytd == pytest.approx(before - 200_000.0)

    def test_other_owner_and_joint_rows_still_count(self) -> None:
        ledger = _ledger()
        out = _override(_land(ledger), ledger, "spouse", {"ltcg_ytd": 500.0})
        assert out.ltcg_ytd == 10_000.0 + 1_000.0 + 500.0
        assert out.household_value("ltcg_ytd") == 211_000.0  # the bucket itself is untouched
        assert out.statement_overrides["spouse.ltcg_ytd"].statement_share == 200_000.0
        assert "you.ltcg_ytd" not in out.statement_overrides

    def test_plain_edit_without_takeover_stays_additive(self) -> None:
        ledger = _ledger()
        drafts = {"spouse.ltcg_ytd": {"value": 500.0, "base": 0.0}}
        out = commit_drafts(_land(ledger), drafts, {}, current_owner="spouse", today=AS_OF)
        assert out.ltcg_ytd == 211_500.0
        assert not out.statement_overrides

    def test_prefill_is_the_persons_counted_figure(self) -> None:
        ledger = _ledger()
        ytd = _land(ledger)
        ytd.set_owned("spouse", ltcg_ytd=50.0)
        prefill = prefill_from_statements(ytd, statement_amounts_by_owner(ledger, ytd), "spouse")
        assert prefill == {"spouse.ltcg_ytd": 200_050.0}


class TestRevert:
    def test_revert_clears_override_and_hand_value(self) -> None:
        ledger = _ledger()
        out = _override(_land(ledger), ledger, "spouse", {"ltcg_ytd": 0.0})
        out.set_owned("spouse", ltcg_ytd=300.0)
        out.clear_statement_override("spouse", "ltcg_ytd")
        assert not out.statement_overrides
        assert out.owner_value("spouse", "ltcg_ytd") == 0.0
        assert "spouse.ltcg_ytd" not in out.manual_marks
        assert out.ltcg_ytd == 211_000.0


class TestNewerStatementRetakes:
    def test_later_period_end_retakes_with_a_notice(self) -> None:
        ledger = _ledger()
        out = _override(_land(ledger), ledger, "spouse", {"ltcg_ytd": 0.0})
        newer = _ledger(3_000.0, spouse_end="2026-12-15")
        _land(newer, out)
        notices = settle_statement_overrides(out, newer)
        assert len(notices) == 1
        assert "Spouse" in notices[0]
        assert "2026-12-15" in notices[0]
        assert not out.statement_overrides
        assert out.owner_value("spouse", "ltcg_ytd") == 0.0
        assert out.ltcg_ytd == 14_000.0

    def test_same_day_statement_keeps_the_override(self) -> None:
        ledger = _ledger()
        out = _override(_land(ledger), ledger, "spouse", {"ltcg_ytd": 0.0})
        rescanned = _ledger(250_000.0)  # same period end, different figure
        _land(rescanned, out)
        assert settle_statement_overrides(out, rescanned) == []
        assert out.statement_overrides["spouse.ltcg_ytd"].statement_share == 250_000.0
        assert out.ltcg_ytd == 11_000.0

    def test_override_dated_after_an_older_as_of_entry(self) -> None:
        """An As-of earlier than the statement taken over never re-takes it at once."""
        ledger = _ledger()
        ytd = _land(ledger)
        take_over_statement_fields(ytd, ledger, "spouse", ["ltcg_ytd"], as_of="2026-10-01")
        assert ytd.statement_overrides["spouse.ltcg_ytd"].as_of == AS_OF
        assert settle_statement_overrides(ytd, ledger) == []


class TestDividends:
    def _divs_ledger(self) -> dict:
        return {
            "brokerage": {
                "you": {"A-1": _row("A-1", divs=1_000.0)},
                "spouse": {"A-2": _row("A-2", divs=3_000.0)},
            },
            "koinly": {},
        }

    def test_ordinary_override_after_qualified_rederive(self) -> None:
        ledger = self._divs_ledger()
        ytd = _land(ledger)
        ytd.set_owned("spouse", qualified_dividends_ytd=1_000.0)
        rederive_ordinary_dividends(ytd, ledger)
        assert ytd.ordinary_dividends_ytd == 3_000.0  # you 1,000 + spouse 2,000
        out = _override(ytd, ledger, "spouse", {"ordinary_dividends_ytd": 1_500.0})
        assert out.ordinary_dividends_ytd == 2_500.0
        out.set_owned("spouse", qualified_dividends_ytd=2_500.0)
        rederive_ordinary_dividends(out, ledger)
        settle_statement_overrides(out, ledger)
        assert out.statement_overrides["spouse.ordinary_dividends_ytd"].statement_share == 500.0
        assert out.ordinary_dividends_ytd == 2_500.0
        assert out.dividends_ytd == 5_000.0

    def test_dropped_share_never_drives_the_bucket_negative(self) -> None:
        ledger = self._divs_ledger()
        ytd = YTDSnapshot(by_owner={"you": {"qualified_dividends_ytd": 3_500.0}, "spouse": {}})
        _land(ledger, ytd)  # household rule: 4,000 - 3,500 = 500 in the bucket
        out = _override(ytd, ledger, "spouse", {"ordinary_dividends_ytd": 0.0})
        assert out.ordinary_dividends_ytd == 0.0


class TestKoinly:
    def test_koinly_override_keeps_the_other_owners_report(self) -> None:
        ledger = {
            "brokerage": {},
            "koinly": {"you": {"2026": _koinly(1_000.0)}, "spouse": {"2026": _koinly(4_000.0)}},
        }
        out = _override(_land(ledger), ledger, "spouse", {"crypto_ltcg_ytd": 250.0})
        assert out.crypto_ltcg_ytd == 1_250.0

    def test_duplicate_koinly_still_dropped_and_not_double_counted(self) -> None:
        same = _koinly(2_000.0)
        ledger = {"brokerage": {}, "koinly": {"you": {"2026": same}, "spouse": {"2026": same}}}
        deduped, notes = drop_duplicate_koinly(ledger, frozenset({"spouse"}), frozenset({"you"}))
        assert notes
        assert "spouse" not in deduped["koinly"]
        out = _override(_land(deduped), deduped, "spouse", {"crypto_ltcg_ytd": 100.0})
        assert out.crypto_ltcg_ytd == 2_100.0
        assert out.statement_overrides["spouse.crypto_ltcg_ytd"].statement_share == 0.0


class TestPersistence:
    def test_cache_round_trip(self) -> None:
        ledger = _ledger()
        out = _override(_land(ledger), ledger, "spouse", {"ltcg_ytd": 0.0})
        back = ytd_from_dict(ytd_to_dict(out))
        assert back.statement_overrides == {
            "spouse.ltcg_ytd": StatementOverride(as_of=AS_OF, statement_share=200_000.0)
        }
        assert back.ltcg_ytd == 11_000.0

    def test_malformed_override_is_dropped(self) -> None:
        data = ytd_to_dict(_land(_ledger()))
        data["statement_overrides"] = {"spouse.ltcg_ytd": {"as_of": "bad"}, "x": 1}
        assert ytd_from_dict(data).statement_overrides == {}

    def test_unknown_field_or_owner_is_refused(self) -> None:
        with pytest.raises(ValueError, match="malformed statement override key"):
            YTDSnapshot(
                by_owner={"you": {}},
                statement_overrides={"you.wages_ytd": StatementOverride(AS_OF, 1.0)},
            )


def _bundle(
    ytd: YTDSnapshot, ledger: dict, exporter: str = "you", now: str = "2026-12-01T10:00:00"
) -> dict:
    return build_bundle_v5(
        setup_scalars={},
        snapshot=None,
        ledger=ledger,
        ytd=ytd,
        grants=None,
        exporter=exporter,
        slot_captured_at=None,
        now=now,
    )


def _import(raw: dict, slot: str, local: LocalState | None = None):
    local = local or LocalState()
    plan = plan_import(raw, local, operator="you")
    return apply_import(raw, plan, local, selected=frozenset({slot}), operator="you")


def _you_ledger(ltcg: float = 200_000.0) -> dict:
    return {"brokerage": {"you": {"A-1": _row("A-1", ltcg)}}, "koinly": {}}


class TestBundle:
    def _sender(self) -> tuple[YTDSnapshot, dict]:
        ledger = _you_ledger()
        ytd = YTDSnapshot(by_owner={"you": {"wages_ytd": 100_000.0}})
        _land(ledger, ytd)
        return _override(ytd, ledger, "you", {"ltcg_ytd": 0.0}), ledger

    def test_export_carries_the_override_in_the_slot(self) -> None:
        ytd, ledger = self._sender()
        slot = _bundle(ytd, ledger)["slots"]["you"]["ytd"]
        assert slot["statement_overrides"] == {
            "ltcg_ytd": {"as_of": AS_OF, "statement_share": 200_000.0, "prior_hand": 0.0}
        }

    def test_own_round_trip_applies_the_override(self) -> None:
        ytd, ledger = self._sender()
        result = _import(_bundle(ytd, ledger), "you")
        snap = result.ytd
        _land(result.ledger, snap)
        settle_statement_overrides(snap, result.ledger)
        assert "you.ltcg_ytd" in snap.statement_overrides
        assert snap.ltcg_ytd == 0.0

    def test_mirrored_import_applies_it_to_the_local_spouse(self) -> None:
        ytd, ledger = self._sender()
        result = _import(mirror_bundle(_bundle(ytd, ledger)), "spouse")
        snap = result.ytd
        assert set(result.ledger["brokerage"]) == {"spouse"}
        _land(result.ledger, snap)
        assert settle_statement_overrides(snap, result.ledger) == []
        assert snap.statement_overrides["spouse.ltcg_ytd"].statement_share == 200_000.0
        assert snap.ltcg_ytd == 0.0  # the stale ledger row is not resurrected

    def test_old_bundle_without_overrides_still_imports(self) -> None:
        ytd, ledger = self._sender()
        raw = _bundle(ytd, ledger)
        del raw["slots"]["you"]["ytd"]["statement_overrides"]
        result = _import(raw, "you")
        snap = result.ytd
        _land(result.ledger, snap)
        assert snap.statement_overrides == {}
        assert snap.ltcg_ytd == 200_000.0


def _button(at, key: str):
    return next(b for b in at.button if b.key == key)


def _spouse_view(monkeypatch, ytd: YTDSnapshot | None = None, ledger: dict | None = None):
    from tests.test_spouse_import_ytd_visible import _manual_entry_app

    ledger = ledger or _ledger()
    at = _manual_entry_app(ytd or _land(ledger), ledger, monkeypatch)
    next(r for r in at.radio if r.label == "Whose numbers?").set_value("spouse").run()
    assert not at.exception
    return at


def _override_spouse_ltcg_to_zero(at, prefilled: float = 200_000) -> None:
    _button(at, "ytd_update_from_statements_spouse").click().run()
    box = next(n for n in at.number_input if n.key == "ytd_w_spouse_ltcg_ytd")
    assert box.value == prefilled
    box.set_value(0).run()
    _button(at, "ytd_manual_save").click().run()
    assert not at.exception


class TestManualEntryView:
    def _spouse_view(self, monkeypatch):
        return _spouse_view(monkeypatch)

    def _override_spouse_ltcg_to_zero(self, at) -> None:
        _override_spouse_ltcg_to_zero(at)

    def test_update_then_save_overrides_the_statement(self, monkeypatch) -> None:
        at = self._spouse_view(monkeypatch)
        self._override_spouse_ltcg_to_zero(at)
        snap = at.session_state["ytd_snapshot"]
        assert snap.ltcg_ytd == 11_000.0
        assert "spouse.ltcg_ytd" in snap.statement_overrides
        captions = [c.value for c in at.caption]
        assert "From statements: \\$200,000 — overridden by your figure" in captions

    def test_revert_button_restores_the_statement(self, monkeypatch) -> None:
        at = self._spouse_view(monkeypatch)
        self._override_spouse_ltcg_to_zero(at)
        _button(at, "ytd_revert_spouse_ltcg_ytd").click().run()
        assert not at.exception
        snap = at.session_state["ytd_snapshot"]
        assert not snap.statement_overrides
        assert snap.ltcg_ytd == 211_000.0

    def test_unticking_a_takeover_discards_its_prefill(self, monkeypatch) -> None:
        at = self._spouse_view(monkeypatch)
        _button(at, "ytd_update_from_statements_spouse").click().run()
        tick = next(c for c in at.checkbox if c.key == "ytd_takeover_spouse_ltcg_ytd")
        assert tick.value is True
        tick.uncheck().run()
        _button(at, "ytd_manual_save").click().run()
        snap = at.session_state["ytd_snapshot"]
        assert not snap.statement_overrides
        assert snap.ltcg_ytd == 211_000.0  # no double count of the pre-filled figure


# --- review of dc0c45de -------------------------------------------------------


def _with_spouse_hand(hand: float) -> YTDSnapshot:
    ytd = _land(_ledger())
    ytd.set_owned("spouse", ltcg_ytd=hand)
    return ytd


def _set_ledger(monkeypatch, ledger: dict) -> None:
    import views.ytd_income._partials._manual_entry as mod

    monkeypatch.setattr(mod, "load_ledger", lambda: ledger)


def _save_spouse_wages(at, wages: int = 40_000) -> None:
    next(n for n in at.number_input if n.key == "ytd_w_spouse_wages_ytd").set_value(wages).run()
    _button(at, "ytd_manual_save").click().run()
    assert not at.exception


class TestTakeBackKeepsTheHandAmount:
    def test_newer_statement_restores_the_prior_hand_figure(self, monkeypatch) -> None:
        at = _spouse_view(monkeypatch, _with_spouse_hand(300.0))
        _override_spouse_ltcg_to_zero(at, prefilled=200_300)
        snap = at.session_state["ytd_snapshot"]
        assert snap.ltcg_ytd == 11_000.0
        newer = _ledger(3_000.0, spouse_end="2026-12-31")
        _land(newer, snap)  # what a statement scan writes ...
        notices = settle_statement_overrides(snap, newer)  # ... then settles
        assert snap.owner_value("spouse", "ltcg_ytd") == 300.0
        assert snap.ltcg_ytd == 10_000.0 + 1_000.0 + 3_000.0 + 300.0
        assert len(notices) == 1
        assert "replaced by the statement" in notices[0]

    def test_revert_restores_the_prior_hand_figure(self, monkeypatch) -> None:
        at = _spouse_view(monkeypatch, _with_spouse_hand(300.0))
        _override_spouse_ltcg_to_zero(at, prefilled=200_300)
        _button(at, "ytd_revert_spouse_ltcg_ytd").click().run()
        snap = at.session_state["ytd_snapshot"]
        assert snap.owner_value("spouse", "ltcg_ytd") == 300.0
        assert snap.ltcg_ytd == 211_300.0


class TestLedgerChangedWithoutRederive:
    """The dropped share is the spouse's part of the BUCKET, not of the live ledger."""

    def test_statement_removed_from_the_ledger_is_not_double_counted(self, monkeypatch) -> None:
        at = _spouse_view(monkeypatch)
        _override_spouse_ltcg_to_zero(at)
        removed = _ledger()
        del removed["brokerage"]["spouse"]
        _set_ledger(monkeypatch, removed)
        _save_spouse_wages(at)  # Save with an existing override and no new takeover
        snap = at.session_state["ytd_snapshot"]
        assert snap.household_value("ltcg_ytd") == 211_000.0  # bucket not re-derived
        assert snap.ltcg_ytd == 11_000.0

    def test_statement_added_to_the_ledger_is_not_dropped_early(self, monkeypatch) -> None:
        at = _spouse_view(monkeypatch)
        _override_spouse_ltcg_to_zero(at)
        added = _ledger()
        added["brokerage"]["spouse"]["A-3"] = _row("A-3", 50_000.0)
        _set_ledger(monkeypatch, added)
        _save_spouse_wages(at)
        snap = at.session_state["ytd_snapshot"]
        assert snap.ltcg_ytd == 11_000.0
        assert snap.statement_overrides["spouse.ltcg_ytd"].statement_share == 200_000.0

    def test_save_with_existing_override_and_no_new_takeover(self, monkeypatch) -> None:
        at = _spouse_view(monkeypatch)
        _override_spouse_ltcg_to_zero(at)
        _save_spouse_wages(at)
        snap = at.session_state["ytd_snapshot"]
        assert snap.owner_value("spouse", "wages_ytd") == 40_000.0
        assert snap.statement_overrides["spouse.ltcg_ytd"].statement_share == 200_000.0
        assert snap.ltcg_ytd == 11_000.0

    def test_cache_load_after_the_ledger_changed(self, monkeypatch) -> None:
        from tests.test_spouse_import_ytd_visible import _manual_entry_app

        ledger = _ledger()
        saved = ytd_to_dict(_override(_land(ledger), ledger, "spouse", {"ltcg_ytd": 0.0}))
        added = _ledger()
        added["brokerage"]["spouse"]["A-3"] = _row("A-3", 50_000.0)
        at = _manual_entry_app(ytd_from_dict(saved), added, monkeypatch)
        assert at.session_state["ytd_snapshot"].ltcg_ytd == 11_000.0

    def test_negative_ltcg_share_is_dropped_as_a_negative(self, monkeypatch) -> None:
        ledger = _ledger(-5_000.0)
        ytd = _override(_land(ledger), ledger, "spouse", {"ltcg_ytd": 0.0})
        assert ytd.ltcg_ytd == 11_000.0
        removed = _ledger(-5_000.0)
        del removed["brokerage"]["spouse"]
        at = _spouse_view(monkeypatch, ytd, removed)
        assert at.session_state["ytd_snapshot"].ltcg_ytd == 11_000.0


def _receiver_import(env: dict, raw: dict, local_ytd: YTDSnapshot, local_ledger: dict):
    import copy

    from tests.test_data_bridge_preview import _app, _click_apply, _upload, _widget

    env["ledger"] = copy.deepcopy(local_ledger)
    env["ytd"] = copy.deepcopy(local_ytd)
    at = _app(owner="you", seed={"ytd_snapshot": copy.deepcopy(local_ytd)})
    _upload(at, raw)
    source = _widget(at.radio, "import_source")
    if source.value != "spouse":
        source.set_value("spouse").run()
    _click_apply(at)
    at.run()
    assert not at.exception
    return at.session_state["ytd_snapshot"]


@pytest.fixture(name="bridge_env")
def _bridge_env(request: pytest.FixtureRequest) -> dict:
    """The data-bridge isolation fixture (imported above under a private name)."""
    return request.getfixturevalue("_bridge_env_base")


class TestBundleImportRefreshesShares:
    def test_unchanged_ledger_and_stale_share(self, bridge_env: dict) -> None:
        sender_ledger = _you_ledger()
        sender = YTDSnapshot(
            by_owner={"you": {"ltcg_ytd": 0.0}},
            household_bucket={"ltcg_ytd": 200_000.0},
            statement_overrides={"you.ltcg_ytd": StatementOverride(AS_OF, 150_000.0)},
        )
        raw = _bundle(sender, sender_ledger)
        first = _receiver_import(bridge_env, raw, _land(_ledger()), _ledger())
        # Re-import the same file: the ledger is unchanged, so no section is re-derived.
        snap = _receiver_import(bridge_env, raw, first, bridge_env["saved"]["ledger"])
        assert snap.statement_overrides["spouse.ltcg_ytd"].statement_share == 200_000.0
        assert snap.ltcg_ytd == 11_000.0

    def test_koinly_duplicate_drop_with_a_crypto_override(self, bridge_env: dict) -> None:
        report = _koinly(2_000.0)
        local_ledger = {"brokerage": {}, "koinly": {"you": {"2026": dict(report)}}}
        sender_ledger = {"brokerage": {}, "koinly": {"you": {"2026": dict(report)}}}
        sender = YTDSnapshot(
            by_owner={"you": {"crypto_ltcg_ytd": 100.0}},
            household_bucket={"crypto_ltcg_ytd": 2_000.0},
            statement_overrides={"you.crypto_ltcg_ytd": StatementOverride(AS_OF, 2_000.0)},
        )
        snap = _receiver_import(
            bridge_env, _bundle(sender, sender_ledger), _land(local_ledger), local_ledger
        )
        assert snap.crypto_ltcg_ytd == 2_100.0
        assert snap.statement_overrides["spouse.crypto_ltcg_ytd"].statement_share == 0.0


# --- Codex r1 on PR #164 ------------------------------------------------------


def _stcg_row(acct: str, stcg: float, *, broker: str = "synthbroker") -> dict:
    return dict(_row(acct), stcg_net_ytd=stcg, broker=broker, account_type="taxable")


def _ubs_ledger() -> dict:
    """You hold a UBS account (30,000 STCG incl. a phantom bargain element); spouse 5,000."""
    return {
        "brokerage": {
            "you": {"U-1": _stcg_row("U-1", 30_000.0, broker="ubs")},
            "spouse": {"S-1": _stcg_row("S-1", 5_000.0)},
        },
        "koinly": {},
    }


def _land_ubs_corrected(ledger: dict, ytd: YTDSnapshot, correction: float) -> None:
    """What _apply_ubs_correction does: correct the totals, land them, settle."""
    totals = derive_brokerage_totals(ledger, tax_year=ytd.tax_year)
    totals["stcg_ytd"] += correction
    apply_brokerage_totals(ytd, totals)
    settle_statement_overrides(ytd, ledger)


class TestGapIsNeverChargedToTheOtherOwner:
    def test_ubs_correction_is_not_charged_to_the_spouse(self) -> None:
        ledger = _ubs_ledger()
        ytd = YTDSnapshot(by_owner={"you": {}, "spouse": {}})
        _land_ubs_corrected(ledger, ytd, -24_000.0)
        assert ytd.stcg_ytd == 11_000.0
        out = _override(ytd, ledger, "spouse", {"stcg_ytd": 0.0})
        _land_ubs_corrected(ledger, out, -24_000.0)  # a later re-scan
        assert out.statement_overrides["spouse.stcg_ytd"].statement_share == 5_000.0
        assert out.stcg_ytd == 6_000.0  # never above the household figure

    def test_two_overriders_never_absorb_the_same_gap(self) -> None:
        ledger = _ubs_ledger()
        ytd = YTDSnapshot(by_owner={"you": {}, "spouse": {}})
        _land_ubs_corrected(ledger, ytd, -24_000.0)
        out = _override(ytd, ledger, "spouse", {"stcg_ytd": 0.0})
        out = _override(out, ledger, "you", {"stcg_ytd": 6_000.0})
        _land_ubs_corrected(ledger, out, -24_000.0)
        assert out.statement_overrides["you.stcg_ytd"].statement_share == 6_000.0
        assert out.statement_overrides["spouse.stcg_ytd"].statement_share == 5_000.0
        assert out.stcg_ytd == 6_000.0

    def test_unattributable_bucket_extra_stays_joint(self) -> None:
        ledger = _ledger()
        ytd = _land(ledger)
        ytd.set_household("ltcg_ytd", 211_500.0)  # 500 from somewhere with no ledger row
        out = _override(ytd, ledger, "spouse", {"ltcg_ytd": 0.0})
        assert out.statement_overrides["spouse.ltcg_ytd"].statement_share == 200_000.0
        assert out.ltcg_ytd == 11_500.0


class TestOrdinaryDividendsOneDefinition:
    def test_excess_qualified_in_one_slot_never_erases_joint_dividends(self, monkeypatch) -> None:
        import views.ytd_income._partials._sync_scan as scan

        monkeypatch.setattr(scan, "_load_ubs_orders_safe", lambda: [])
        ledger = {
            "brokerage": {
                "you": {"A-1": _row("A-1", divs=1_000.0)},
                "spouse": {"A-2": _row("A-2", divs=3_000.0)},
                "household": {"J-1": _row("J-1", divs=2_000.0)},
            },
            "koinly": {},
        }
        ytd = YTDSnapshot(by_owner={"you": {"qualified_dividends_ytd": 3_000.0}, "spouse": {}})
        scan._apply_ubs_correction(derive_brokerage_totals(ledger, tax_year=2026), ledger, ytd)
        assert ytd.household_value("ordinary_dividends_ytd") == 5_000.0  # you 0, joint, spouse
        out = _override(ytd, ledger, "spouse", {"ordinary_dividends_ytd": 500.0})
        scan._apply_ubs_correction(derive_brokerage_totals(ledger, tax_year=2026), ledger, out)
        assert out.ordinary_dividends_ytd == 2_500.0  # joint 2,000 + spouse's 500


class TestEditMovesTheOverrideCutoff:
    def test_editing_an_override_moves_its_as_of(self, monkeypatch) -> None:
        from datetime import date

        at = _spouse_view(monkeypatch)
        as_of = next(d for d in at.date_input if d.key == "ytd_manual_as_of_spouse")
        as_of.set_value(date(2026, 12, 1)).run()
        _override_spouse_ltcg_to_zero(at)
        snap = at.session_state["ytd_snapshot"]
        assert snap.statement_overrides["spouse.ltcg_ytd"].as_of == "2026-12-01"
        next(d for d in at.date_input if d.key == "ytd_manual_as_of_spouse").set_value(
            date(2026, 12, 20)
        ).run()
        next(n for n in at.number_input if n.key == "ytd_w_spouse_ltcg_ytd").set_value(100).run()
        _button(at, "ytd_manual_save").click().run()
        snap = at.session_state["ytd_snapshot"]
        assert snap.statement_overrides["spouse.ltcg_ytd"].as_of == "2026-12-20"
        between = _ledger(3_000.0, spouse_end="2026-12-10")
        _land(between, snap)
        assert settle_statement_overrides(snap, between) == []
        assert snap.ltcg_ytd == 11_100.0


class TestOverrideOnlySlots:
    def _you_with_spouse_override(self) -> tuple[YTDSnapshot, dict]:
        ledger = _ledger()
        ytd = YTDSnapshot(by_owner={"you": {"wages_ytd": 100_000.0}})
        _land(ledger, ytd)
        take_over_statement_fields(ytd, ledger, "spouse", ["ltcg_ytd"], as_of=AS_OF)
        assert "spouse" not in ytd.by_owner  # nothing typed for the spouse
        return ytd, ledger

    def test_export_carries_a_non_exporters_override_only_slot(self) -> None:
        ytd, ledger = self._you_with_spouse_override()
        slot = _bundle(ytd, ledger)["slots"]["spouse"]["ytd"]
        assert "ltcg_ytd" in slot["statement_overrides"]
        assert slot["values"]["ltcg_ytd"] == 0.0

    def test_import_applies_an_override_only_slot(self) -> None:
        ytd, ledger = self._you_with_spouse_override()
        result = _import(_bundle(ytd, ledger), "spouse")
        assert "spouse.ltcg_ytd" in result.ytd.statement_overrides


class TestNewerLocalOverrideSurvives:
    def test_older_bundle_with_the_same_hand_amount_keeps_the_override(self) -> None:
        ledger = _ledger()
        local = _land(ledger)
        local.set_owned("spouse", ltcg_ytd=0.0)
        take_over_statement_fields(local, ledger, "spouse", ["ltcg_ytd"], as_of="2026-12-20")
        sender = YTDSnapshot(by_owner={"spouse": {"ltcg_ytd": 0.0}})
        raw = _bundle(sender, {"brokerage": {}, "koinly": {}}, "spouse", "2026-12-01T10:00:00")
        result = _import(raw, "spouse", LocalState(ytd=local, ledger=ledger))
        assert result.ytd.statement_overrides["spouse.ltcg_ytd"].as_of == "2026-12-20"


class TestParserRejectsAnOrphanOverride:
    def test_override_without_a_value_is_ignored(self) -> None:
        from engine.bridge_bundle import parse_v5

        ytd, ledger = TestBundle()._sender()
        raw = _bundle(ytd, ledger)
        del raw["slots"]["you"]["ytd"]["values"]["ltcg_ytd"]
        parsed = parse_v5(raw)
        assert parsed.slots["you"].ytd.statement_overrides == {}
        assert any("statement override" in w for w in parsed.warnings)


class TestPrefillKeepsCents:
    def test_untouched_prefill_leaves_the_total_exactly_unchanged(self, monkeypatch) -> None:
        ledger = _ledger(200_000.40)
        at = _spouse_view(monkeypatch, _land(ledger), ledger)
        before = at.session_state["ytd_snapshot"].ltcg_ytd
        _button(at, "ytd_update_from_statements_spouse").click().run()
        _button(at, "ytd_manual_save").click().run()
        snap = at.session_state["ytd_snapshot"]
        assert "spouse.ltcg_ytd" in snap.statement_overrides
        assert snap.ltcg_ytd == pytest.approx(before, abs=0.001)
