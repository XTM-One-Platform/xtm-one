"""The sources of the organization profile, and the purge of what one wrote (#1276).

Pure: the profile is built in memory, so the rules hold without a database:
a source is listed with a readable name and no kind (#5308), a purge removes
only the rows of its source (one sync's when named) and never a person's, no
row is ever handed to people (no release mode since #5308), and rows of other
sources with the same name are named and kept.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from app.services.inventory import sources as osources
from app.services.organization import profile as oc


def _profile() -> oc.OrganizationProfile:
    return oc.parse_profile(
        {
            "assets_exposure": [
                {"name": "web-01", "type": "server", "source": "openaev", "external_id": "a1", "sync_id": "s1"},
                {"name": "web-02", "type": "server", "source": "openaev", "external_id": "a2", "sync_id": "s2"},
                {"name": "web-01", "type": "server", "source": "intune", "external_id": "i1"},
                {"name": "laptop-7", "type": "workstation", "source": "manual"},
                {"name": "db-01", "type": "server", "source": "ciso-office", "external_id": "c1"},
            ],
            "primary_assets": [
                {"name": "Billing", "criticality": "critical", "source": "opencrq", "external_id": "j1"}
            ],
        }
    )


def test_display_names_never_show_a_raw_platform_slug_and_no_source_has_a_kind():
    # #5308: one sync model, no kind of source left in the module or its answer.
    assert not hasattr(osources, "kind_of") and not hasattr(osources, "KINDS")
    assert not hasattr(osources, "RELEASED_SOURCE")
    assert "kind" not in osources.SourceSummary(key="openaev", display_name="OpenAEV").as_dict()
    assert osources.display_name("opencrq") == "OpenCRQ"
    assert osources.display_name("intune") == "Microsoft Intune"
    # One name everywhere: the row, its menus and the sync edit dialog (IMPORT_SOURCE_NAMES).
    assert osources.display_name("defender") == "Microsoft Defender for Endpoint"
    assert osources.display_name("agent:CISO Office") == "CISO Office"
    assert osources.source_key("") == "manual"


def test_summarize_lists_each_source_once_with_rows_writer_and_syncs_platforms_first():
    sync = SimpleNamespace(id=uuid.uuid4(), source="openaev", section="assets")
    sources = osources.summarize(
        _profile(), [sync], scope="inventory", writers={"ciso-office": "CISO Office"}, connected=("opencti",)
    )
    keys = [s.key for s in sources]
    # #5308: by name, whoever writes the rows (no platform-first kind order).
    assert keys == ["ciso-office", "intune", "openaev", "opencrq", "opencti"]
    # #5261: the rows a person typed are no source of the table (each tab filters them by origin).
    assert "manual" not in keys
    assert sum(s.rows.get("assets_exposure", 0) for s in sources) == 4
    by_key = {s.key: s for s in sources}
    assert by_key["openaev"].rows == {"assets_exposure": 2} and by_key["openaev"].syncs == [str(sync.id)]
    assert by_key["opencti"].total == 0
    assert by_key["ciso-office"].written_by_agent == "CISO Office"
    # Primary assets are an Inventory source (Sam, 24 Nov 2026): OpenCRQ is listed with its rows there.
    assert by_key["opencrq"].rows == {"primary_assets": 1}
    business = osources.summarize(_profile(), [sync], scope="profile")
    assert "opencrq" not in {s.key for s in business}


def test_purge_of_one_sync_removes_only_its_rows_and_names_the_same_name_elsewhere():
    plan = osources.plan_rows(_profile(), source="openaev", mode="purge", sync_id="s1")
    assert plan.touched == {"assets_exposure": ["web-01"]}
    assert plan.kept_elsewhere["assets_exposure"] == ["web-01"]
    names = [(r.name, r.source) for r in plan.profile.assets_exposure]
    assert ("web-01", "openaev") not in names
    assert ("web-01", "intune") in names and ("web-02", "openaev") in names and ("laptop-7", "manual") in names


def test_a_sync_purge_stays_in_the_field_of_its_section() -> None:
    # Review on #1278: unstamped rows of the same platform in another field are not the sync's.
    profile = _profile()
    assert osources.sync_fields("assets") == ("assets_exposure",)
    assert osources.sync_fields("software") == ()
    assert osources.sync_fields("pirs") == () and osources.sync_fields("all") == ()
    plan = osources.plan_rows(
        profile, source="openaev", mode="purge", sync_id="s1", fields=osources.sync_fields("assets")
    )
    assert set(plan.touched) == {"assets_exposure"} and plan.profile is not None
    assert plan.profile.primary_assets == profile.primary_assets
    # A pirs sync writes no row field: its purge touches nothing.
    plan = osources.plan_rows(profile, source="opencti", mode="purge", sync_id="p1", fields=())
    assert plan.count == 0 and plan.profile is not None
    assert plan.profile.assets_exposure == profile.assets_exposure


def test_there_is_no_release_mode_a_synced_row_never_turns_manual():
    # #5308: the release mode left; asking for it is refused and no row is touched.
    with pytest.raises(osources.SourceRefusedError):
        osources.plan_rows(_profile(), source="ciso-office", mode="release")
    plan = osources.plan_rows(_profile(), source="ciso-office", mode="purge")
    assert "purged by admin@example.com: 1 assets_exposure" in osources.plan_basis(plan, who="admin@example.com")


def test_summarize_lists_no_hand_row_even_when_a_sync_or_connection_names_it():
    manual_sync = SimpleNamespace(id=uuid.uuid4(), source="manual", section="assets")
    sources = osources.summarize(_profile(), [manual_sync], scope="inventory", connected=("manual",))
    assert "manual" not in {s.key for s in sources}
    # The software is no profile list since #5261: the Sources table never counts it.
    assert "software" not in osources.SOURCED_FIELDS


def test_rows_entered_by_hand_are_never_purged():
    with pytest.raises(osources.SourceRefusedError):
        osources.plan_rows(_profile(), source="manual", mode="purge")
    with pytest.raises(osources.SourceRefusedError):
        osources.plan_rows(_profile(), source="openaev", mode="wipe")


def test_the_plan_answer_bounds_the_names_it_lists():
    plan = osources.plan_rows(_profile(), source="openaev", mode="purge")
    answer = plan.as_dict()
    assert answer["count"] == 2 and answer["counts"] == {"assets_exposure": 2}
    assert set(answer["rows"]["assets_exposure"]) == {"web-01", "web-02"}
