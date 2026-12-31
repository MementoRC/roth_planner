"""The YTD snapshot is guarded at its accessor: a snapshot for another tax year
never reaches a consumer, a mismatch is exposed for one shared warning, and the
loader tells a legacy file with no year apart from one saying 2026 (#129)."""

from streamlit.testing.v1 import AppTest

from engine.portfolio_sync.ytd import ytd_from_dict
from engine.ytd_year import applicable_ytd, ytd_is_blank, ytd_year_mismatch
from models.household import Household
from models.ytd_income import YTDSnapshot


def test_mismatch_helpers_are_pure():
    hh = Household()
    stale = YTDSnapshot(tax_year=hh.base_year - 1, ltcg_ytd=1_000)
    current = YTDSnapshot(tax_year=hh.base_year, ltcg_ytd=1_000)

    assert ytd_year_mismatch(hh, stale) == hh.base_year - 1
    assert ytd_year_mismatch(hh, current) is None
    assert ytd_year_mismatch(hh, None) is None
    assert applicable_ytd(hh, stale) is None
    assert applicable_ytd(hh, current) is current


def test_blank_detection():
    assert ytd_is_blank(YTDSnapshot(tax_year=2020))
    assert not ytd_is_blank(YTDSnapshot(tax_year=2020, wages_ytd=1.0))


def test_loader_keeps_an_explicit_year():
    assert ytd_from_dict({"tax_year": 2026, "ltcg_ytd": 5.0}).tax_year == 2026


def test_loader_legacy_file_without_year_takes_the_saved_at_year():
    ytd = ytd_from_dict({"snapshot_date": "2024-06-30", "ltcg_ytd": 5.0})
    assert ytd.tax_year == 2024


def test_loader_legacy_file_without_year_or_date_stays_unknown():
    ytd = ytd_from_dict({"ltcg_ytd": 5.0})
    assert ytd.tax_year is None
    assert applicable_ytd(Household(), ytd) is ytd


def test_legacy_file_saved_in_a_past_year_is_dropped_through_the_loader():
    hh = Household()
    legacy = ytd_from_dict({"snapshot_date": f"{hh.base_year - 1}-12-01", "ltcg_ytd": 5.0})
    assert applicable_ytd(hh, legacy) is None


def _consumers_app() -> None:
    import streamlit as st

    from models.household import Household
    from models.ytd_income import YTDSnapshot
    from views import optimizer_panel, room_this_year
    from views.plan_source import scenario_ytd_and_nii
    from views.ytd_access import projection_ytd, raw_session_ytd, session_ytd

    hh = Household()
    stale = YTDSnapshot(tax_year=hh.base_year - 1, ltcg_ytd=50_000.0, wages_ytd=9_000.0)
    st.session_state["ytd_snapshot"] = stale
    st.session_state["apply_ytd_to_projection"] = True
    st.session_state["out"] = {
        "raw": raw_session_ytd() is stale,
        "session": session_ytd(hh),
        "projection": projection_ytd(hh),  # dashboard/comparator/sweet/aca/rmd/location
        "plan_source": scenario_ytd_and_nii(hh)[0],  # planner + income control
        "room": room_this_year._actuals(hh),  # room / headroom / this_year
        "optimizer": optimizer_panel._projection_ytd(hh),
    }
    st.session_state["matching"] = projection_ytd(Household(base_year=stale.tax_year)) is stale


def test_every_consumer_family_gets_none_for_a_mismatched_snapshot():
    at = AppTest.from_function(_consumers_app, default_timeout=60)
    at.run()
    assert not at.exception
    out = at.session_state["out"]
    assert out.pop("raw") is True  # the editing pages still see it
    assert all(v is None for v in out.values()), out
    assert at.session_state["matching"] is True


def _blank_relabel_app() -> None:
    import streamlit as st

    from models.household import Household
    from models.ytd_income import YTDSnapshot
    from views.ytd_income._partials._manual_entry import prepare_manual_snapshot

    hh = Household()
    st.session_state["amounts"] = prepare_manual_snapshot(
        hh, YTDSnapshot(tax_year=hh.base_year - 1, wages_ytd=9_000.0)
    )
    st.session_state["blank"] = prepare_manual_snapshot(hh, YTDSnapshot(tax_year=hh.base_year - 1))


def test_manual_entry_never_relabels_a_snapshot_that_holds_amounts():
    at = AppTest.from_function(_blank_relabel_app, default_timeout=60)
    at.run()
    assert not at.exception
    hh = Household()
    kept, mismatch = at.session_state["amounts"]
    assert kept.tax_year == hh.base_year - 1
    assert kept.wages_ytd == 9_000.0
    assert mismatch == hh.base_year - 1
    blank, blank_mismatch = at.session_state["blank"]
    assert blank.tax_year == hh.base_year
    assert blank_mismatch is None
