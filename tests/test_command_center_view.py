"""AppTest smoke tests for views/setup/command_center.py — the sync trigger +
the per-field sourced-value governance gate.

Uses ``streamlit.testing.v1.AppTest.from_function`` (mirrors the pattern in
tests/test_optimizer_panel.py — the wrapped function must be fully
self-contained, all imports/object construction inside its body).

The Command Center's stores live in each test's in-memory document store, so
this test seeds them directly through the store modules — same isolation
approach as tests/test_app_data_sources.py.

Per-field governance-card tests for ``your_ira`` (accounts),
``stock_price_now``/``grants`` (options), and ``prior_year_magi.<year>``
(assumptions) live HERE again: the Task-4/5/7 relocation of these cards into
each field's owning partial has been reversed, so ``render_command_center``
is once again the sole renderer of every ``trust_*``/``manual_*``/
``confirm_*`` governance-card widget (see that module's docstring). The
owning partials (``tests/test_setup_accounts_partial.py``,
``tests/test_setup_options_partial.py``,
``tests/test_setup_assumptions_partial.py``) now carry a negative regression
test each, asserting their partial does NOT render these cards.
"""

from __future__ import annotations

from datetime import datetime
from unittest.mock import MagicMock, patch

from streamlit.testing.v1 import AppTest

from engine.data_sources.candidate_store import CandidateStore
from engine.data_sources.choices import ChoiceMap
from engine.data_sources.committed import load_committed
from engine.data_sources.resolver import GRANTS_KEY
from engine.data_sources.scan_ingest import ScanIngestResult
from engine.pdf_import import PdfImportResult
from engine.store import get_store
from engine.store.namespaces import COMMITTED
from models.sourced import Provenance, Source, SourcedValue
from views._shared import (
    MarketQuoteSyncSummary,
    PortfolioSyncSummary,
    ScanSyncSummary,
    SsSyncSummary,
    SyncEverythingResult,
)

_RECORDED_AT = datetime(2026, 7, 24, 12, 0, 0)


def test_command_center_no_pending_shows_reconciled_message() -> None:
    def _render_no_pending() -> None:
        import streamlit as st

        from models.household import Household
        from views.setup.command_center import render_command_center

        st.session_state["_pending_review"] = set()
        render_command_center(Household())

    at = AppTest.from_function(_render_no_pending)
    at.run()

    assert not at.exception
    assert len(at.success) == 1
    assert "reconciled" in at.success[0].value.lower()


def _canned_sync_everything_result() -> SyncEverythingResult:
    """A canned SyncEverythingResult with a distinguishable count per source."""
    scan_result = ScanIngestResult(
        brokerage_count=1,
        form_1040_count=1,
        koinly_count=0,
        skipped_count=0,
        unrecognized_count=0,
        magi_candidates_recorded=1,
        errors=[("bad.pdf", "unreadable")],
        raw=PdfImportResult(),
        pdf_cache={},
    )
    return SyncEverythingResult(
        portfolio=PortfolioSyncSummary(candidates_recorded=2, server_available=True, error=None),
        ss=SsSyncSummary(candidates_recorded=1, warnings=[]),
        scan=ScanSyncSummary(result=scan_result, error=None),
        market_quote=MarketQuoteSyncSummary(candidates_recorded=1, error=None),
    )


def _render_sync_everything() -> None:
    import streamlit as st

    from models.household import Household
    from views.setup.command_center import render_command_center

    # 3 pending fields, one contributed by each source (portfolio/SS/scan) --
    # exercises the EXISTING review-gate metric, not a reimplementation of it.
    st.session_state["_pending_review"] = {"your_ira", "your_ss_fra", "prior_year_magi.2023"}
    render_command_center(Household())


def test_sync_everything_button_invokes_handler_and_renders_summary() -> None:
    import views.setup.command_center as command_center_mod

    mock_sync = MagicMock(return_value=_canned_sync_everything_result())

    at = AppTest.from_function(_render_sync_everything)
    with patch.object(command_center_mod, "sync_everything", mock_sync):
        at.run()
        assert not at.exception

        at.button(key="sync_everything_btn").click().run()
        assert not at.exception

    mock_sync.assert_called_once()

    rendered = "\n".join(i.value for i in at.info)
    assert "portfolio: 2 candidates" in rendered
    assert "SS: 1 candidates" in rendered
    assert "scan: 3 files, 1 errors" in rendered
    assert "quote: 1 candidates" in rendered

    # Pending count reflects contributions from all three sources (existing
    # review-gate mechanism, untouched by this change).
    assert at.metric[0].value == "3"


def test_sync_everything_clears_suppress_snapshot_autoload_flag() -> None:
    """P4-1: Sync everything must clear the Reset-to-demo autoload-suppression flag.

    The only other code path that ever clears ``_suppress_snapshot_autoload``
    (``_apply_portfolio_snapshot`` in views/setup/_state.py) has no live
    caller, so without this the flag -- and the autosave-to-.user_defaults.json
    calls in parameters.py/option_exercise.py that are gated on it -- stay
    silently disabled for the rest of the session after any Reset-to-demo.
    """
    import views.setup.command_center as command_center_mod

    mock_sync = MagicMock(return_value=_canned_sync_everything_result())

    at = AppTest.from_function(_render_sync_everything)
    with patch.object(command_center_mod, "sync_everything", mock_sync):
        at.run()
        at.session_state["_suppress_snapshot_autoload"] = True

        at.button(key="sync_everything_btn").click().run()
        assert not at.exception

    assert "_suppress_snapshot_autoload" not in at.session_state


# --- Per-field governance-card tests (Task-4/5/7 reversal) ------------------
#
# Restored here from tests/test_setup_accounts_partial.py,
# tests/test_setup_options_partial.py, and tests/test_setup_assumptions_partial.py
# (each of which now carries a negative regression test instead, asserting
# its partial does NOT render these cards).


def _render_command_center_with_pending(pending: set[str]) -> None:
    import streamlit as st

    from models.household import Household
    from views.setup.command_center import render_command_center

    st.session_state["_pending_review"] = pending
    render_command_center(Household())


def _seed_pending_your_ira() -> None:
    """Committed your_ira=1.6M/UNKNOWN + a FINEXTRACT_LIVE your_ira=2.0M candidate."""
    committed_json = {
        "your_ira": SourcedValue(1_600_000.0, Provenance(Source.UNKNOWN, _RECORDED_AT)).to_json()
    }
    get_store().put(COMMITTED, committed_json)

    store = CandidateStore()
    store.record_candidate(
        "your_ira", 2_000_000.0, Provenance(Source.FINEXTRACT_LIVE, _RECORDED_AT, "live sync")
    )
    store.save()
    ChoiceMap().save()


def test_command_center_renders_and_shows_pending_candidate() -> None:
    _seed_pending_your_ira()

    at = AppTest.from_function(
        _render_command_center_with_pending, kwargs={"pending": {"your_ira"}}
    )
    at.run()

    assert not at.exception
    rendered_text = "\n".join(m.value for m in at.markdown) + "\n".join(c.value for c in at.caption)
    assert "2,000,000" in rendered_text  # the FINEXTRACT_LIVE candidate value
    assert "1,600,000" in rendered_text  # the currently-committed value


def test_confirm_button_commits_chosen_source_and_syncs_session() -> None:
    _seed_pending_your_ira()

    at = AppTest.from_function(
        _render_command_center_with_pending, kwargs={"pending": {"your_ira"}}
    )
    at.run()
    assert not at.exception

    at.button(key="confirm_your_ira").click().run()

    assert not at.exception
    assert at.session_state["your_ira"] == 2_000_000.0

    committed_json = load_committed()
    assert committed_json is not None
    assert committed_json["your_ira"]["value"] == 2_000_000.0
    assert committed_json["your_ira"]["source"] == "FINEXTRACT_LIVE"

    choices = ChoiceMap.load()
    choice = choices.get("your_ira")
    assert choice is not None
    assert choice.source == Source.FINEXTRACT_LIVE


def _seed_pending_stock_price_now() -> None:
    """Committed stock_price_now=100/UNKNOWN + a FINEXTRACT_LIVE=250 candidate."""
    committed_json = {
        "stock_price_now": SourcedValue(100.0, Provenance(Source.UNKNOWN, _RECORDED_AT)).to_json()
    }
    get_store().put(COMMITTED, committed_json)

    store = CandidateStore()
    store.record_candidate(
        "stock_price_now", 250.0, Provenance(Source.FINEXTRACT_LIVE, _RECORDED_AT, "live sync")
    )
    store.save()
    ChoiceMap().save()


def test_command_center_shows_pending_stock_price_now_candidate() -> None:
    _seed_pending_stock_price_now()

    at = AppTest.from_function(
        _render_command_center_with_pending, kwargs={"pending": {"stock_price_now"}}
    )
    at.run()

    assert not at.exception
    rendered_text = "\n".join(m.value for m in at.markdown) + "\n".join(c.value for c in at.caption)
    assert "250" in rendered_text  # the FINEXTRACT_LIVE candidate value
    assert "100" in rendered_text  # the currently-committed value


def test_command_center_confirm_stock_price_now_syncs_the_aliased_session_key() -> None:
    """Bug 2 regression: the Household attr is stock_price_now, but the Setup
    number_input widget reads/writes session_state["stock_price"] (alias). The
    confirm handler must write the SAME aliased key, or the next
    reconcile_manual_edits sees session_state.stock_price still stale and
    reverts the confirm.
    """
    _seed_pending_stock_price_now()

    at = AppTest.from_function(
        _render_command_center_with_pending, kwargs={"pending": {"stock_price_now"}}
    )
    at.run()
    assert not at.exception

    at.button(key="confirm_stock_price_now").click().run()

    assert not at.exception
    assert at.session_state["stock_price"] == 250.0
    assert "stock_price_now" not in at.session_state

    committed_json = load_committed()
    assert committed_json is not None
    assert committed_json["stock_price_now"]["value"] == 250.0
    assert committed_json["stock_price_now"]["source"] == "FINEXTRACT_LIVE"


def _seed_pending_grants() -> None:
    """Committed 1 grant/UNKNOWN + a BUNDLE 2-grant candidate list (FinExtract no
    longer supplies grants, so a stored FINEXTRACT_LIVE one is retired on load)."""
    import dataclasses

    from models.grants import StockGrant

    committed_grant = StockGrant(year=2020, strike=124.0, shares=100, expiry_year=2030)
    committed_json = {
        GRANTS_KEY: {
            "data": [dataclasses.asdict(committed_grant)],
            "prov": [Provenance(Source.UNKNOWN, _RECORDED_AT).to_json()],
        }
    }
    get_store().put(COMMITTED, committed_json)

    candidate_grants = [
        StockGrant(year=2019, strike=98.0, shares=200, expiry_year=2029),
        StockGrant(year=2021, strike=163.0, shares=150, expiry_year=2031),
    ]
    store = CandidateStore()
    store.record_candidate(
        GRANTS_KEY,
        candidate_grants,
        Provenance(Source.BUNDLE, _RECORDED_AT, "bundle import"),
    )
    store.save()
    ChoiceMap().save()


def test_command_center_shows_pending_grants_candidate() -> None:
    _seed_pending_grants()

    at = AppTest.from_function(
        _render_command_center_with_pending, kwargs={"pending": {GRANTS_KEY}}
    )
    at.run()

    assert not at.exception
    rendered_text = "\n".join(m.value for m in at.markdown) + "\n".join(c.value for c in at.caption)
    assert "2 grants" in rendered_text  # the BUNDLE candidate value
    assert "1 grants" in rendered_text  # the currently-committed value


def test_command_center_confirm_grants_commits_candidate_list() -> None:
    _seed_pending_grants()

    at = AppTest.from_function(
        _render_command_center_with_pending, kwargs={"pending": {GRANTS_KEY}}
    )
    at.run()
    assert not at.exception

    at.button(key="confirm_grants").click().run()

    assert not at.exception
    committed_json = load_committed()
    assert committed_json is not None
    assert len(committed_json[GRANTS_KEY]["data"]) == 2
    assert {g["year"] for g in committed_json[GRANTS_KEY]["data"]} == {2019, 2021}

    choices = ChoiceMap.load()
    choice = choices.get(GRANTS_KEY)
    assert choice is not None
    assert choice.source == Source.BUNDLE


def _seed_pending_prior_year_magi_2024() -> None:
    """Committed 2024 MAGI=$200k/UNKNOWN + a Source.PDF $290k candidate."""
    committed_json = {
        "prior_year_magi": {
            "data": {"2024": 200_000.0},
            "prov": {"2024": Provenance(Source.UNKNOWN, _RECORDED_AT).to_json()},
        }
    }
    get_store().put(COMMITTED, committed_json)

    store = CandidateStore()
    store.record_candidate(
        "prior_year_magi.2024",
        290_000.0,
        Provenance(Source.PDF, _RECORDED_AT, "Form 1040 PDF"),
    )
    store.save()
    ChoiceMap().save()


def test_command_center_shows_pending_prior_year_magi_candidate() -> None:
    _seed_pending_prior_year_magi_2024()

    at = AppTest.from_function(
        _render_command_center_with_pending, kwargs={"pending": {"prior_year_magi.2024"}}
    )
    at.run()

    assert not at.exception
    rendered_text = "\n".join(m.value for m in at.markdown) + "\n".join(c.value for c in at.caption)
    assert "290,000" in rendered_text  # the Source.PDF candidate value
    assert "200,000" in rendered_text  # the currently-committed value


def test_command_center_confirm_prior_year_magi_syncs_session_state() -> None:
    """Confirming prior_year_magi.2024 must update BOTH the on-disk committed
    JSON and st.session_state["prior_year_magi"] (int-keyed dict), and clear
    the field from _pending_review — same shape ``_apply_confirm_to_session``
    already guarantees for the other governed fields.
    """
    _seed_pending_prior_year_magi_2024()

    at = AppTest.from_function(
        _render_command_center_with_pending, kwargs={"pending": {"prior_year_magi.2024"}}
    )
    at.run()
    assert not at.exception

    at.button(key="confirm_prior_year_magi.2024").click().run()

    assert not at.exception
    assert at.session_state["prior_year_magi"][2024] == 290_000.0
    assert "prior_year_magi.2024" not in at.session_state["_pending_review"]

    committed_json = load_committed()
    assert committed_json is not None
    assert committed_json["prior_year_magi"]["data"]["2024"] == 290_000.0
    assert committed_json["prior_year_magi"]["prov"]["2024"]["source"] == "PDF"


def test_command_center_identity_unset_auto_defaults_to_you_and_enables_sync() -> None:
    """Replaces the old gate-blocks-sync test: a genuinely unset instance no
    longer shows a blocking gate -- it auto-defaults to "you", persists that
    to disk without any user interaction, and enables Sync immediately. The
    always-visible correction control (inside a collapsed expander) still
    renders a single radio, so ``len(at.radio) == 1`` remains true but for a
    different reason than before.
    """
    import engine.instance_identity as instance_identity_mod

    def _render() -> None:
        import streamlit as st

        from models.household import Household
        from views.setup.command_center import render_command_center

        st.session_state["_pending_review"] = set()
        render_command_center(Household())

    at = AppTest.from_function(_render)
    at.run()

    assert not at.exception
    assert len(at.radio) == 1
    sync_button = next(b for b in at.button if b.key == "sync_everything_btn")
    assert sync_button.disabled is False
    assert at.session_state["instance_owner"] == "you"
    assert instance_identity_mod.load_instance_owner() == "you"


def test_command_center_identity_set_shows_correction_control_and_enables_sync(monkeypatch) -> None:
    """Non-vacuous by construction: identity is set on DISK (via
    ``save_instance_owner``), never in ``session_state`` directly, so
    ``render_command_center``'s ``st.session_state.get("instance_owner") or
    load_instance_owner()`` line MUST fall through to the ``load_instance_owner``
    call to resolve it. ``load_instance_owner`` is wrapped in a spy (not
    stubbed -- it still returns the real "you") so ``spy.assert_called()``
    can only pass if that exact line actually executed. ``assert_called()``
    (not ``assert_called_once()``) is deliberate: the property being proven
    is that the identity-check line executed at all, not today's
    exactly-once call pattern -- a future memoized or double-read refactor
    should not break this assertion spuriously.

    Unlike the old one-shot gate, the correction control is ALWAYS visible
    once identity is set, so this asserts a radio DOES appear (not that it
    is hidden) -- the radio's presence is no longer a signal that identity is
    unset.
    """
    import views.setup.command_center as command_center_mod
    from engine.instance_identity import save_instance_owner

    save_instance_owner("you")
    spy = MagicMock(wraps=command_center_mod.load_instance_owner)
    monkeypatch.setattr(command_center_mod, "load_instance_owner", spy)

    def _render() -> None:
        import streamlit as st

        from models.household import Household
        from views.setup.command_center import render_command_center

        st.session_state["_pending_review"] = set()
        render_command_center(Household())

    at = AppTest.from_function(_render)
    at.run()

    assert not at.exception
    assert len(at.radio) == 1
    sync_button = next(b for b in at.button if b.key == "sync_everything_btn")
    assert sync_button.disabled is False
    spy.assert_called()


def test_command_center_does_not_reset_existing_spouse_identity() -> None:
    """An already-"spouse" instance must never be silently reset to "you" by
    the auto-default path -- that path only fires when owner is None."""
    import engine.instance_identity as instance_identity_mod

    instance_identity_mod.save_instance_owner("spouse")

    def _render() -> None:
        import streamlit as st

        from models.household import Household
        from views.setup.command_center import render_command_center

        st.session_state["_pending_review"] = set()
        render_command_center(Household())

    at = AppTest.from_function(_render)
    at.run()

    assert not at.exception
    assert instance_identity_mod.load_instance_owner() == "spouse"
    # NOT `at.session_state["instance_owner"]`: identity resolved from disk is
    # deliberately not back-filled into session_state (mirrors the existing
    # `st.session_state.get("instance_owner") or load_instance_owner()`
    # contract -- only the auto-default and Update paths ever write that key).


def test_command_center_update_control_changes_owner_and_persists() -> None:
    """Picking "Spouse" in the correction control and clicking Update must
    persist the change to disk, readable back via ``load_instance_owner()``."""
    import engine.instance_identity as instance_identity_mod

    instance_identity_mod.save_instance_owner("you")

    def _render() -> None:
        import streamlit as st

        from models.household import Household
        from views.setup.command_center import render_command_center

        st.session_state["_pending_review"] = set()
        render_command_center(Household())

    at = AppTest.from_function(_render)
    at.run()
    assert not at.exception

    at.radio(key="instance_owner_change_choice").set_value("Spouse")
    at.button(key="instance_owner_change_save").click().run()

    assert not at.exception
    assert instance_identity_mod.load_instance_owner() == "spouse"
    assert at.session_state["instance_owner"] == "spouse"


def test_command_center_corrupt_identity_is_not_auto_defaulted_or_overwritten(
    store, corrupt_row
) -> None:
    """A corrupt saved instance owner must NOT be auto-defaulted (that
    would either raise inside ``save_instance_owner`` or, if it somehow
    succeeded, destroy the only copy of whatever is stored) -- the render
    path must leave the row byte-identical and surface a visible error."""
    from engine.store import SINGLE_KEY
    from engine.store.namespaces import INSTANCE_OWNER
    from tests.conftest import CORRUPT_PAYLOAD

    corrupt_row(INSTANCE_OWNER)

    def _render() -> None:
        import streamlit as st

        from models.household import Household
        from views.setup.command_center import render_command_center

        st.session_state["_pending_review"] = set()
        render_command_center(Household())

    at = AppTest.from_function(_render)
    at.run()

    assert not at.exception
    assert store.backend.get(INSTANCE_OWNER, SINGLE_KEY).payload == CORRUPT_PAYLOAD
    assert any("unreadable" in e.value.lower() for e in at.error)
    sync_button = next(b for b in at.button if b.key == "sync_everything_btn")
    assert sync_button.disabled is True
    assert "instance_owner" not in at.session_state


def test_attribution_table_lists_statement_accounts_and_allows_owner_edit(monkeypatch) -> None:
    import views.setup.command_center as command_center_mod

    monkeypatch.setattr(
        command_center_mod,
        "load_statement_records",
        lambda: {
            "****-*123": type(
                "Rec", (), {"broker": "schwab", "account_type": "taxable", "owner_key": None}
            )()
        },
    )

    def _render() -> None:
        import streamlit as st

        from models.household import Household
        from views.setup.command_center import render_command_center

        st.session_state["_pending_review"] = set()
        st.session_state["instance_owner"] = "you"
        render_command_center(Household())

    at = AppTest.from_function(_render)
    at.run()

    assert not at.exception
    assert any("****-*123" in c.value for c in at.caption) or any(
        "****-*123" in m.value for m in at.markdown
    )


def test_attribution_clear_actually_clears_and_does_not_resave(monkeypatch) -> None:
    """Regression for Defect 1 (Task 7 follow-up): Streamlit only honours a
    keyed widget's ``index=`` kwarg on its FIRST creation -- on every later
    rerun the persisted ``session_state[key]`` value wins. Without popping
    that key on Clear, the selectbox keeps showing the just-deleted override
    on the next render, ``choice != resolved`` fires again, and the override
    gets silently re-saved -- Clear becomes a no-op. This test genuinely
    exercises the interaction (``.click()`` + rerun), not a static render.
    """
    import views.setup.command_center as command_center_mod
    from engine.account_attribution import load_account_overrides, save_account_override

    monkeypatch.setattr(
        command_center_mod,
        "load_statement_records",
        lambda: {
            "****-*123": type(
                "Rec", (), {"broker": "schwab", "account_type": "taxable", "owner_key": None}
            )()
        },
    )
    # Seed an existing override so `resolved` starts overridden and Clear renders.
    save_account_override("schwab", "****-*123", "spouse")

    save_spy = MagicMock(wraps=command_center_mod.save_account_override)
    monkeypatch.setattr(command_center_mod, "save_account_override", save_spy)

    def _render() -> None:
        import streamlit as st

        from models.household import Household
        from views.setup.command_center import render_command_center

        st.session_state["_pending_review"] = set()
        st.session_state["instance_owner"] = "you"
        render_command_center(Household())

    at = AppTest.from_function(_render)
    at.run()
    assert not at.exception

    at.button(key="attribution_clear_****-*123").click().run()
    assert not at.exception

    # The override is actually gone on disk.
    assert ("schwab", "****-*123") not in load_account_overrides()
    # Clear must NOT re-save the override it just deleted.
    save_spy.assert_not_called()
    # The selectbox now shows the instance-owner fallback, not the stale
    # overridden value that would have re-triggered a save.
    owner_box = next(w for w in at.selectbox if w.key == "attribution_owner_****-*123")
    assert owner_box.value == "you"


def test_attribution_save_corrupt_store_shows_error_not_exception(monkeypatch) -> None:
    """Regression for Defect 2 (save path): CorruptAccountAttributionError
    must degrade to a visible st.error, not crash the whole Command Center
    render -- mirrors this module's existing CorruptInstanceOwnerError and
    CorruptCommittedCacheError handling idiom."""
    import views.setup.command_center as command_center_mod
    from engine.account_attribution import CorruptAccountAttributionError

    monkeypatch.setattr(
        command_center_mod,
        "load_statement_records",
        lambda: {
            "****-*123": type(
                "Rec", (), {"broker": "schwab", "account_type": "taxable", "owner_key": None}
            )()
        },
    )
    monkeypatch.setattr(
        command_center_mod,
        "save_account_override",
        MagicMock(
            side_effect=CorruptAccountAttributionError(
                ".account_attribution.json", ValueError("bad json")
            )
        ),
    )

    def _render() -> None:
        import streamlit as st

        from models.household import Household
        from views.setup.command_center import render_command_center

        st.session_state["_pending_review"] = set()
        st.session_state["instance_owner"] = "you"
        render_command_center(Household())

    at = AppTest.from_function(_render)
    at.run()
    assert not at.exception

    at.selectbox(key="attribution_owner_****-*123").select("spouse").run()

    assert not at.exception
    assert any("account attribution store" in e.value.lower() for e in at.error)


def test_attribution_expander_is_scoped_to_statement_accounts(monkeypatch) -> None:
    """#604: the expander lists statement-PDF accounts only, so its label and
    caption must say so rather than imply it covers every account."""
    import views.setup.command_center as command_center_mod

    monkeypatch.setattr(
        command_center_mod,
        "load_statement_records",
        lambda: {
            "****-*123": type(
                "Rec", (), {"broker": "schwab", "account_type": "taxable", "owner_key": None}
            )()
        },
    )

    def _render() -> None:
        import streamlit as st

        from models.household import Household
        from views.setup.command_center import render_command_center

        st.session_state["_pending_review"] = set()
        st.session_state["instance_owner"] = "you"
        render_command_center(Household())

    at = AppTest.from_function(_render)
    at.run()
    assert not at.exception

    assert [e.label for e in at.expander if "attribution" in e.label] == [
        "Statement account attribution (1 accounts)"
    ]
    assert any("imported from statement PDFs" in c.value for c in at.caption)


def test_attribution_delete_corrupt_store_shows_error_not_exception(monkeypatch) -> None:
    """Regression for Defect 2 (delete/Clear path): same as the save-path
    test above, but for delete_account_override raising on Clear."""
    import views.setup.command_center as command_center_mod
    from engine.account_attribution import CorruptAccountAttributionError, save_account_override

    monkeypatch.setattr(
        command_center_mod,
        "load_statement_records",
        lambda: {
            "****-*123": type(
                "Rec", (), {"broker": "schwab", "account_type": "taxable", "owner_key": None}
            )()
        },
    )
    # An override must exist so the Clear button renders at all.
    save_account_override("schwab", "****-*123", "spouse")
    monkeypatch.setattr(
        command_center_mod,
        "delete_account_override",
        MagicMock(
            side_effect=CorruptAccountAttributionError(
                ".account_attribution.json", ValueError("bad json")
            )
        ),
    )

    def _render() -> None:
        import streamlit as st

        from models.household import Household
        from views.setup.command_center import render_command_center

        st.session_state["_pending_review"] = set()
        st.session_state["instance_owner"] = "you"
        render_command_center(Household())

    at = AppTest.from_function(_render)
    at.run()
    assert not at.exception

    at.button(key="attribution_clear_****-*123").click().run()

    assert not at.exception
    assert any("account attribution store" in e.value.lower() for e in at.error)


class TestEnsureDefaultInstanceOwner:
    """ensure_default_instance_owner: quiet only when saving is disabled."""

    @staticmethod
    def _patch(monkeypatch, *, disabled: bool, save_error: Exception | None = None):
        import types

        import views.setup.command_center as command_center_mod

        state: dict = {}
        monkeypatch.setattr(command_center_mod, "st", types.SimpleNamespace(session_state=state))
        monkeypatch.setattr(command_center_mod, "saving_disabled", lambda: disabled)
        if save_error is not None:
            monkeypatch.setattr(
                command_center_mod, "save_instance_owner", MagicMock(side_effect=save_error)
            )
        return command_center_mod, state

    def test_refused_save_while_saving_disabled_leaves_owner_unset(self, monkeypatch) -> None:
        from engine.store import StoreUnavailableError

        mod, state = self._patch(
            monkeypatch,
            disabled=True,
            save_error=StoreUnavailableError("x", "saving is disabled: importing .x.json failed"),
        )
        mod.ensure_default_instance_owner()
        assert "instance_owner" not in state

    def test_other_unavailable_error_propagates(self, monkeypatch) -> None:
        import pytest

        from engine.store import StoreUnavailableError

        mod, state = self._patch(
            monkeypatch, disabled=False, save_error=StoreUnavailableError("x", "database is locked")
        )
        with pytest.raises(StoreUnavailableError, match="database is locked"):
            mod.ensure_default_instance_owner()
        assert "instance_owner" not in state

    def test_corrupt_identity_leaves_owner_unset(self, monkeypatch, corrupt_row) -> None:
        from engine.store.namespaces import INSTANCE_OWNER

        corrupt_row(INSTANCE_OWNER)
        mod, state = self._patch(monkeypatch, disabled=False)
        mod.ensure_default_instance_owner()
        assert "instance_owner" not in state

    def test_unset_owner_defaults_to_you(self, monkeypatch) -> None:
        mod, state = self._patch(monkeypatch, disabled=False)
        mod.ensure_default_instance_owner()
        assert state["instance_owner"] == "you"
