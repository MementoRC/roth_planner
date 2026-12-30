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
    drafts = {f"{owner}.{f}": {"value": v, "base": 0.0} for f, v in values.items()}
    out = commit_drafts(ytd, drafts, {owner: {"as_of": AS_OF}}, current_owner=owner, today=AS_OF)
    take_over_statement_fields(out, ledger, owner, values, as_of=AS_OF)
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


def _bundle(ytd: YTDSnapshot, ledger: dict) -> dict:
    return build_bundle_v5(
        setup_scalars={},
        snapshot=None,
        ledger=ledger,
        ytd=ytd,
        grants=None,
        exporter="you",
        slot_captured_at=None,
        now="2026-12-01T10:00:00",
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
            "ltcg_ytd": {"as_of": AS_OF, "statement_share": 200_000.0}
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


class TestManualEntryView:
    def _spouse_view(self, monkeypatch):
        from tests.test_spouse_import_ytd_visible import _manual_entry_app

        ledger = _ledger()
        at = _manual_entry_app(_land(ledger), ledger, monkeypatch)
        next(r for r in at.radio if r.label == "Whose numbers?").set_value("spouse").run()
        assert not at.exception
        return at

    def _override_spouse_ltcg_to_zero(self, at) -> None:
        _button(at, "ytd_update_from_statements_spouse").click().run()
        box = next(n for n in at.number_input if n.key == "ytd_w_spouse_ltcg_ytd")
        assert box.value == 200_000
        box.set_value(0).run()
        _button(at, "ytd_manual_save").click().run()
        assert not at.exception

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
