# SPDX-License-Identifier: Apache-2.0

"""Outbound organization syncs: the XTM One list is the master (#1134 S3)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.openaev import inventory_reads
from app.services.inventory import outbound, outbound_openaev, outbound_opencrq_primary_assets
from app.services.inventory import platform_import as imp
from app.services.inventory import sync as osync
from app.services.organization import profile as oc

OK: dict[str, Any] = {"frequency": "daily", "hour": 6, "minute": 0, "weekday": 0, "timezone": "UTC"}


def _profile(*pa_rows: dict[str, Any]) -> oc.OrganizationProfile:
    return oc.parse_profile({"name": "Acme", "primary_assets": list(pa_rows)})


def test_every_import_pairing_names_its_directions_and_inbound_is_always_offered():
    for section, sources in imp.SECTION_SOURCES.items():
        for source in sources:
            supported, reason = outbound.directions(section, source)
            assert outbound.INBOUND in supported
            assert (outbound.OUTBOUND in supported) == (reason == ""), (section, source)
    # #5263: OpenCRQ is the bidirectional primary-asset source.
    assert outbound.supports("primary_assets", "opencrq", outbound.OUTBOUND)
    assert outbound.directions("primary_assets", "opencrq") == ((outbound.INBOUND, outbound.OUTBOUND), "")


def test_validate_refuses_outbound_where_the_platform_cannot_be_written():
    osync.validate(section="primary_assets", source="opencrq", direction="inbound", **OK)
    # #5263: primary assets push to OpenCRQ as PRIMARY assets.
    osync.validate(section="primary_assets", source="opencrq", direction="outbound", **OK)
    with pytest.raises(osync.SyncRefusedError, match="cannot be outbound"):
        osync.validate(section="software", source="openaev", direction="outbound", **OK)
    # #2435: pirs is no longer a sync section at all.
    with pytest.raises(osync.SyncRefusedError, match="section must be one of"):
        osync.validate(section="pirs", source="opencti", direction="outbound", **OK)
    # #1982 S3: assets to OpenCTI are outbound too.
    osync.validate(section="assets", source="opencti", direction="outbound", **OK)
    with pytest.raises(osync.SyncRefusedError, match="cannot be outbound"):
        osync.validate(section="all", source="", direction="outbound", **OK)
    with pytest.raises(osync.SyncRefusedError, match="inbound or outbound"):
        osync.validate(section="primary_assets", source="opencrq", direction="both", **OK)


def test_define_keeps_the_stored_direction_when_omitted_and_a_new_direction_forgets_the_created_rows():
    inbound = SimpleNamespace(direction="inbound", outbound_ids={})
    # A save that omits the direction (a PUT from an older client) keeps the stored one.
    osync.define(inbound, owner_id=uuid.uuid4(), section="primary_assets", source="opencrq")
    assert inbound.direction == "inbound" and inbound.outbound_ids == {}
    # #5263: a stored outbound OpenCRQ primary-asset sync keeps its created rows; saved inbound, it forgets them.
    sync = SimpleNamespace(direction="outbound", outbound_ids={"crm": "a1"})
    osync.define(sync, owner_id=uuid.uuid4(), section="primary_assets", source="opencrq")
    assert sync.direction == "outbound" and sync.outbound_ids == {"crm": "a1"}
    osync.define(sync, owner_id=uuid.uuid4(), section="primary_assets", source="opencrq", direction="inbound")
    assert sync.direction == "inbound" and sync.outbound_ids == {}
    new = SimpleNamespace()
    osync.define(new, owner_id=uuid.uuid4(), section="primary_assets", source="opencrq")
    assert new.direction == "inbound" and new.outbound_ids == {}


def _needs(level: str) -> dict[str, str]:
    return dict.fromkeys(("availability", "integrity", "confidentiality", "traceability"), level)


def test_plan_writes_primary_assets_and_touches_only_what_the_sync_created():
    """#5263: typed primary assets become OpenCRQ PRIMARY assets; OpenCRQ's own rows are never written."""
    profile = _profile(
        {"name": "CRM", "criticality": "critical", "business_service": "Sales"},
        {"name": "Vault", "criticality": "high"},
        {"name": "Billing", "criticality": "medium", "source": "opencrq", "external_id": "theirs-billing"},
    )
    primary = [
        {"id": "made-crm", "name": "CRM", "businessFunction": "Sales", **_needs("high")},
        {"id": "made-old", "name": "Old", **_needs("high")},
        {"id": "theirs-billing", "name": "Billing", **_needs("medium")},
        {"id": "theirs", "name": "Payroll", **_needs("very_high")},
    ]
    plan = outbound_opencrq_primary_assets.plan_primary_assets(profile, primary, {"crm": "made-crm", "old": "made-old"})
    assert plan.platform == "opencrq"
    assert plan.create == [("Vault", "high")]
    assert plan.bodies["Vault"] == {"name": "Vault", "businessFunction": None, **_needs("high")}
    assert plan.update == [("made-crm", "CRM", "very_high")]
    assert plan.bodies["CRM"] == {"name": "CRM", "businessFunction": "Sales", **_needs("very_high")}
    # Removing a typed row deletes only the OpenCRQ primary asset this sync created.
    assert plan.delete == [("old", "made-old")]
    # OpenCRQ's own primary assets (its row and any other) are never touched.
    assert plan.skipped == ["Billing"]
    assert all("theirs" not in str(x) for x in (plan.create, plan.update, plan.delete))


def test_plan_skips_a_row_a_platform_holds_and_a_name_opencrq_owns():
    profile = _profile(
        {"name": "Mail", "criticality": "high", "sources": ["manual", "opencrq"]},
        {"name": "Other", "criticality": "low", "source": "openaev", "external_id": "x"},
        {"name": "payroll", "criticality": "low"},
    )
    primary = [{"id": "p1", "name": "Payroll", **_needs("low")}]
    plan = outbound_opencrq_primary_assets.plan_primary_assets(profile, primary, {})
    # A merged row with an OpenCRQ record, another platform's row, and a typed row whose name an OpenCRQ
    # primary asset already carries (the identity merge is by name): none is pushed, nothing duplicated.
    assert plan.skipped == ["Mail", "Other", "payroll"]
    assert plan.create == [] and plan.update == [] and plan.delete == []


def test_inbound_after_outbound_never_duplicates_and_outbound_never_echoes() -> None:
    """#5263: the primary asset the push created reads back as the same row; a second push changes nothing."""
    from app.services.inventory import opencrq_primary_assets as ocrq

    profile = _profile({"name": "Vault", "criticality": "high"})
    pushed = [{"id": "made-vault", "name": "Vault", "businessFunction": None, **_needs("high")}]
    again = outbound_opencrq_primary_assets.plan_primary_assets(profile, pushed, {"vault": "made-vault"})
    assert again.create == [] and again.update == [] and again.delete == [] and again.skipped == []
    inbound = ocrq.plan_sync(profile, pushed)
    assert inbound.pulled == [] and [r.name for r in inbound.profile.primary_assets] == ["Vault"]


def test_plan_filters_select_the_rows_pushed_and_a_row_leaving_them_is_withdrawn() -> None:
    profile = _profile({"name": "CRM", "criticality": "critical"}, {"name": "Wiki", "criticality": "low"})
    primary = [{"id": "made-wiki", "name": "Wiki", **_needs("low")}]
    plan = outbound_opencrq_primary_assets.plan_primary_assets(
        profile, primary, {"wiki": "made-wiki"}, {"criticality": ["critical"]}
    )
    assert plan.create == [("CRM", "very_high")]
    assert plan.delete == [("wiki", "made-wiki")] and plan.delete_names == {"wiki": "Wiki"}


@pytest.mark.asyncio
async def test_an_outbound_run_records_the_created_rows_and_audits(monkeypatch):
    calls: dict = {"audit": []}

    async def take(_id):
        return True

    async def release(_id):
        return None

    async def run_outbound(_db, sync, *, user_id, apply):
        assert apply
        return outbound.OutboundPlan(create=[("CRM", "very_high")]), {"crm": "new-id"}

    async def log_audit(_db, **kwargs):
        calls["audit"].append(kwargs)

    from app.services import audit

    monkeypatch.setattr(osync, "_take_lock", take)
    monkeypatch.setattr(osync, "_release_lock", release)
    monkeypatch.setattr(outbound, "run_outbound", run_outbound)
    monkeypatch.setattr(audit, "log_audit", log_audit)

    owner = SimpleNamespace(id=uuid.uuid4(), email="admin@example.com", is_active=True, is_admin=True)

    class _Db:
        async def get(self, _model, _id):
            return owner

    sync = SimpleNamespace(
        id=uuid.uuid4(),
        section="primary_assets",
        source="opencrq",
        direction="outbound",
        outbound_ids={},
        filters={},
        owner_user_id=owner.id,
        paused_reason="",
        last_run_at=None,
        last_result=None,
    )
    result = await osync.run_sync(_Db(), sync, trigger="schedule")
    assert (result["direction"], result["added"], result["error"]) == ("outbound", 1, None)
    assert sync.outbound_ids == {"crm": "new-id"}
    assert calls["audit"][0]["summary"].startswith("Outbound organization sync of primary_assets to opencrq")


def _ai_profile(*rows: dict) -> oc.OrganizationProfile:
    return oc.parse_profile({"name": "Acme", "assets_exposure": [{"category": "ai_target", **r} for r in rows]})


def test_ai_target_assets_can_sync_outbound_to_openaev_and_endpoints_stay_out():
    """#1501: an AI system is an asset; its outbound sync writes OpenAEV AI targets only."""
    osync.validate(section="assets", source="openaev", direction="outbound", **OK)
    with pytest.raises(osync.SyncRefusedError, match="section must be one of"):
        osync.validate(section="ai_systems", source="openaev", direction="outbound", **OK)  # #1844: no alias
    profile = oc.parse_profile({"name": "Acme", "assets_exposure": [{"name": "laptop-1", "category": "host"}]})
    plan = outbound_openaev.plan_ai_target_outbound(profile, [], {})
    assert plan.create == [] and plan.platform == "openaev"


def test_ai_target_plan_creates_updates_deletes_only_its_own_and_skips_openaev_rows():
    profile = _ai_profile(
        {"name": "Copilot", "criticality": "high", "ai_target_provider": "xtm_one", "ai_target_model": "m1"},
        {"name": "Chatbot", "criticality": "low"},
        {"name": "Theirs", "source": "openaev", "external_id": "t9"},
    )
    targets = [
        {
            "asset_id": "made-copilot",
            "asset_name": "Copilot",
            "asset_criticality": "LOW",
            "ai_target_provider": "XTM_ONE",
            "ai_target_model": "m1",
            "ai_target_modality": "TEXT",
            "ai_target_system_prompt": "keep me",
            "ai_target_token": "secret",
            "asset_tags": ["tag-1"],
        },
        {"asset_id": "made-old", "asset_name": "Old"},
        {"asset_id": "t9", "asset_name": "Theirs"},
    ]
    plan = outbound_openaev.plan_ai_target_outbound(profile, targets, {"copilot": "made-copilot", "old": "made-old"})
    assert plan.create == [("Chatbot", "LOW")]
    assert plan.bodies["Chatbot"]["ai_target_provider"] == outbound_openaev.DEFAULT_AI_TARGET_PROVIDER.upper()
    assert plan.update == [("made-copilot", "Copilot", "HIGH")]
    # A PUT replaces every field: what XTM One does not own is sent back as OpenAEV holds it.
    body = plan.bodies["Copilot"]
    assert (body["ai_target_system_prompt"], body["ai_target_token"], body["asset_tags"]) == (
        "keep me",
        "secret",
        ["tag-1"],
    )
    assert plan.delete == [("old", "made-old")]
    assert plan.skipped == ["Theirs"]
    assert all("t9" not in str(x) for x in (plan.create, plan.update, plan.delete))
    assert plan.summary()["update"] == [{"openaev_asset_id": "made-copilot", "name": "Copilot", "criticality": "HIGH"}]


def test_ai_target_in_step_is_not_updated():
    profile = _ai_profile({"name": "Copilot", "criticality": "high", "ai_target_provider": "anthropic"})
    targets = [
        {
            "asset_id": "a1",
            "asset_name": "Copilot",
            "asset_criticality": "HIGH",
            "ai_target_provider": "ANTHROPIC",
            "ai_target_modality": "TEXT",
        }
    ]
    plan = outbound_openaev.plan_ai_target_outbound(profile, targets, {"copilot": "a1"})
    assert plan.create == [] and plan.update == [] and plan.delete == []


@pytest.mark.asyncio
async def test_an_ai_target_outbound_run_writes_openaev_and_records_ids(monkeypatch):
    from app.integrations.providers.openaev import _common as oaev
    from app.services.ctem.core import product_credentials

    calls: list[tuple[str, str]] = []

    async def creds(_db, _user, _provider):
        return "https://oaev", {}

    async def search(_base, _headers, path, _group, _text=""):
        assert path == "/api/ai_targets/search"
        return imp.ReadResult(rows=[{"asset_id": "gone-id", "asset_name": "Old"}], total=1)

    class _Resp:
        def json(self):
            return {"asset_id": "new-id"}

    async def api(_base, _headers, method, path, _action, **_kw):
        calls.append((method, path))
        return _Resp(), None

    async def current_version(_db):
        return SimpleNamespace(
            organization_id=None,
            profile={"name": "Acme", "assets_exposure": [{"name": "Bot", "category": "ai_target"}]},
        )

    monkeypatch.setattr(product_credentials, "user_creds", creds)
    monkeypatch.setattr(inventory_reads, "_openaev_search", search)
    monkeypatch.setattr(oaev, "_api", api)
    monkeypatch.setattr(oc, "current_version", current_version)
    sync = SimpleNamespace(section="assets", source="openaev", outbound_ids={"old": "gone-id"}, filters={})
    plan, ids = await outbound.run_outbound(None, sync, user_id=uuid.uuid4(), apply=True)
    assert plan.error == ""
    assert calls == [("post", "/api/ai_targets"), ("delete", "/api/ai_targets/gone-id")]
    assert ids == {"bot": "new-id"}


# ── #1982 S1: asset groups to OpenAEV, outbound filters ──────────────────────


def _group_profile() -> oc.OrganizationProfile:
    return oc.parse_profile(
        {
            "name": "Acme",
            "assets_exposure": [
                {"name": "web-1", "category": "host", "source": "openaev", "external_id": "oa-web-1", "group": "DMZ"},
                # A typed row of the same name as an OpenAEV record resolves to that record.
                {"name": "db-1", "category": "host", "group": "DMZ"},
                {"name": "db-1", "category": "host", "source": "openaev", "external_id": "oa-db-1"},
                # No OpenAEV counterpart: reported, never created as an endpoint.
                {"name": "laptop-9", "category": "host", "group": "DMZ"},
                {"name": "api-1", "category": "web_application", "source": "openaev", "external_id": "oa-api-1"},
            ],
            "asset_groups": [
                {"name": "DMZ", "description": "Exposed hosts", "tags": ["prod"]},
                {
                    "name": "Apps",
                    "tags": ["dev"],
                    "membership_rule": {"categories": ["web_application"]},
                },
                {"name": "Theirs", "source": "openaev", "external_id": "oa-g9"},
            ],
        }
    )


def test_asset_groups_can_sync_outbound_to_openaev():
    osync.validate(section="asset_groups", source="openaev", direction="outbound", **OK)
    supported, reason = outbound.directions("asset_groups", "openaev")
    assert outbound.OUTBOUND in supported and reason == ""


def test_asset_group_plan_creates_resolves_members_and_skips_openaev_groups():
    plan = outbound_openaev.plan_asset_group_outbound(_group_profile(), {}, {})
    assert [name for name, _ in plan.create] == ["DMZ", "Apps"]
    assert plan.members["DMZ"] == ["oa-db-1", "oa-web-1"]
    assert plan.members["Apps"] == ["oa-api-1"]  # joined by the membership rule
    assert plan.unlinked == ["DMZ: laptop-9"]
    assert plan.skipped == ["Theirs"]
    assert plan.bodies["DMZ"] == {
        "asset_group_tags": [],
        "asset_group_name": "DMZ",
        "asset_group_description": "Exposed hosts",
    }
    assert plan.summary()["unlinked_members"] == ["DMZ: laptop-9"]


def test_asset_group_plan_updates_with_openaev_fields_kept_and_is_idempotent():
    dmz = {
        "asset_group_id": "g1",
        "asset_group_name": "DMZ",
        "asset_group_description": "old text",
        "asset_group_tags": ["tag-1"],
        "asset_group_dynamic_filter": {"mode": "and", "filters": []},
        "asset_group_assets": ["oa-web-1"],
    }
    apps = {"asset_group_id": "g2", "asset_group_name": "Apps", "asset_group_assets": ["oa-api-1"]}
    plan = outbound_openaev.plan_asset_group_outbound(
        _group_profile(), {"g1": dmz, "g2": apps}, {"dmz": "g1", "apps": "g2"}
    )
    assert plan.create == []
    assert [(gid, name) for gid, name, _ in plan.update] == [("g1", "DMZ")]  # Apps is in step
    body = plan.bodies["DMZ"]
    # OpenAEV's PUT replaces every field: its tags and dynamic filter go back as read (#1702).
    assert body["asset_group_tags"] == ["tag-1"]
    assert body["asset_group_dynamic_filter"] == {"mode": "and", "filters": []}
    assert plan.members["DMZ"] == ["oa-db-1", "oa-web-1"]
    in_step = {**dmz, "asset_group_description": "Exposed hosts", "asset_group_assets": ["oa-web-1", "oa-db-1"]}
    again = outbound_openaev.plan_asset_group_outbound(
        _group_profile(), {"g1": in_step, "g2": apps}, {"dmz": "g1", "apps": "g2"}
    )
    assert again.create == [] and again.update == [] and again.delete == []


def test_a_group_leaving_the_filter_is_deleted_only_when_this_sync_created_it():
    apps = {"asset_group_id": "g2", "asset_group_name": "Apps", "asset_group_assets": ["oa-api-1"]}
    plan = outbound_openaev.plan_asset_group_outbound(
        _group_profile(), {"g2": apps}, {"apps": "g2"}, {"tags": ["prod"]}
    )
    assert [name for name, _ in plan.create] == ["DMZ"]
    assert plan.delete == [("apps", "g2")]
    # A group the sync did not create is never deleted, filter or not.
    other = outbound_openaev.plan_asset_group_outbound(_group_profile(), {}, {}, {"tags": ["nothing"]})
    assert other.create == [] and other.delete == []


def test_outbound_row_matches_reads_the_import_filter_keys_on_the_row():
    row = oc.AssetEntry(name="Web-1", category="host", criticality="high", environment="production", tags=["Prod"])
    assert outbound.outbound_row_matches(row, {})
    assert outbound.outbound_row_matches(row, {"tags": ["prod"], "criticality": ["HIGH", "very_high"]})
    assert not outbound.outbound_row_matches(row, {"category": ["web_application"]})
    assert not outbound.outbound_row_matches(row, {"environment": "staging"})
    assert outbound.outbound_row_matches(row, {"search": "web"})
    assert not outbound.outbound_row_matches(row, {"search": "db"})
    # A key the row's kind does not carry selects every row: a group has no category.
    group = oc.AssetGroupEntry(name="DMZ")
    assert outbound.outbound_row_matches(group, {"category": ["host"]})


def test_ai_target_plan_honours_the_outbound_filter():
    profile = _ai_profile({"name": "Copilot", "tags": ["prod"]}, {"name": "Lab bot", "tags": ["lab"]})
    plan = outbound_openaev.plan_ai_target_outbound(
        profile, [{"asset_id": "made-lab", "asset_name": "Lab bot"}], {"lab bot": "made-lab"}, {"tags": ["prod"]}
    )
    assert [name for name, _ in plan.create] == ["Copilot"]
    assert plan.delete == [("lab bot", "made-lab")]


@pytest.mark.asyncio
async def test_an_asset_group_outbound_run_reads_before_writing_and_records_ids(monkeypatch):
    from app.integrations.providers.openaev import _common as oaev
    from app.services.ctem.core import product_credentials

    calls: list[tuple[str, str, Any]] = []

    async def creds(_db, _user, _provider):
        return "https://oaev", {}

    class _Resp:
        def __init__(self, status: int, body: Any):
            self.status_code, self._body = status, body

        def json(self):
            return self._body

    async def api(_base, _headers, method, path, _action, **kw):
        calls.append((method, path, kw.get("json")))
        if method == "get" and path.endswith("/gone"):
            return None, "OpenAEV read asset group failed: HTTP 404 Not Found"
        if method == "get":
            return _Resp(200, {"asset_group_id": "old", "asset_group_name": "Old"}), None
        return _Resp(200, {"asset_group_id": "new-g"}), None

    async def current_version(_db):
        return SimpleNamespace(
            organization_id=None,
            profile={
                "name": "Acme",
                "assets_exposure": [
                    {"name": "web-1", "category": "host", "source": "openaev", "external_id": "oa-1", "group": "DMZ"}
                ],
                "asset_groups": [{"name": "DMZ"}],
            },
        )

    monkeypatch.setattr(product_credentials, "user_creds", creds)
    monkeypatch.setattr(oaev, "_api", api)
    monkeypatch.setattr(oc, "current_version", current_version)
    sync = SimpleNamespace(
        section="asset_groups", source="openaev", outbound_ids={"old": "old", "vanished": "gone"}, filters={}
    )
    plan, ids = await outbound.run_outbound(None, sync, user_id=uuid.uuid4(), apply=True)
    assert plan.error == ""
    assert [(m, p) for m, p, _ in calls] == [
        ("get", "/api/asset_groups/old"),
        ("get", "/api/asset_groups/gone"),
        ("post", "/api/asset_groups"),
        ("put", "/api/asset_groups/new-g/assets"),
        ("delete", "/api/asset_groups/old"),
    ]
    assert calls[3][2] == {"asset_group_assets": ["oa-1"]}
    assert ids == {"dmz": "new-g"}
