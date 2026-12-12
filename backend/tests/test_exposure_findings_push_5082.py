# SPDX-License-Identifier: Apache-2.0

"""#5082: the findings push is its own sync per module; one OpenCTI System per merged XTM One asset."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from app.services import exposure_destinations as dest
from app.services import exposure_distribution as dist
from app.services import exposure_findings_push as push
from app.services import organization_context_opencti_outbound as cti
from app.services import organization_context_outbound as outbound
from app.services.organization_context import parse_profile

ON = {"push_findings": True}


def _sync(section: str, source: str = "opencti", filters: dict[str, Any] | None = None) -> Any:
    return SimpleNamespace(direction="outbound", source=source, section=section, filters=filters or {})


def test_only_a_findings_sync_is_a_destination() -> None:
    assert dist.is_destination(_sync("findings", "opencti", ON))
    assert dist.is_destination(_sync("findings", "opencrq", {"findings": True}))
    assert dist.is_destination(_sync("findings", "openaev", {"findings": True}))
    # An inventory sync with the legacy flag is no destination any more: the card never touches it.
    assert not dist.is_destination(_sync("assets", "opencti", ON))
    assert not dist.is_destination(_sync("assets", "opencrq", {"findings": True}))
    assert dest.SECTION == outbound.FINDINGS_SECTION


def test_the_findings_section_is_outbound_only_to_the_three_modules() -> None:
    for source in ("opencti", "opencrq", "openaev"):
        assert outbound.supports("findings", source, outbound.OUTBOUND)
        assert not outbound.supports("findings", source, outbound.INBOUND)
    assert not outbound.supports("findings", "tenable", outbound.OUTBOUND)


def _assets() -> dict[str, list[dict[str, Any]]]:
    return {
        "a-sandy": [
            {"name": "MacBook-Pro-de-Sandy", "source": "intune", "hostname": "MacBook-Pro-de-Sandy"},
            {"name": "MacBook Pro de Sandy", "source": "crowdstrike", "device_id": "dev-sandy"},
        ],
        "a-yacine": [
            {"name": "MacBook Pro de Yacine", "source": "opencti"},
            {"name": "MacBook-Pro-de-Yacine", "source": "intune", "hostname": "MacBook-Pro-de-Yacine"},
        ],
    }


def test_one_system_per_merged_asset_with_the_other_names_as_aliases() -> None:
    systems = cti.canonical_systems(_assets())
    # No OpenCTI record: the lowest folded name wins, the other is an alias.
    assert systems["a-sandy"].name == "MacBook Pro de Sandy"
    assert systems["a-sandy"].aliases == ("MacBook-Pro-de-Sandy",)
    assert not systems["a-sandy"].from_opencti
    # An OpenCTI record: its System is reused, never a second one.
    assert systems["a-yacine"].name == "MacBook Pro de Yacine"
    assert systems["a-yacine"].from_opencti


def test_the_inventory_writes_one_system_for_two_records_of_one_asset() -> None:
    profile = parse_profile(
        {
            "assets_exposure": [
                {"name": "MacBook-Pro-de-Sandy", "source": "intune"},
                {"name": "MacBook Pro de Sandy", "source": "crowdstrike"},
            ]
        }
    )
    names = cti.name_index(cti.canonical_systems(_assets()))
    plan = cti.plan_opencti_outbound(profile, {}, {}, {}, {}, taxonomy=False, names=names)
    assert [n for n, _ in plan.create] == ["MacBook Pro de Sandy"]
    assert plan.bodies["MacBook Pro de Sandy"]["x_opencti_aliases"] == ["MacBook-Pro-de-Sandy"]


def test_a_duplicate_system_an_earlier_run_created_is_left_in_opencti() -> None:
    profile = parse_profile({"assets_exposure": [{"name": "MacBook-Pro-de-Sandy", "source": "intune"}]})
    names = cti.name_index(cti.canonical_systems(_assets()))
    old = cti.system_stix_id("MacBook-Pro-de-Sandy")
    ids = {cti.system_key("MacBook-Pro-de-Sandy"): old}
    plan = cti.plan_opencti_outbound(profile, {}, {old: {"name": "MacBook-Pro-de-Sandy"}}, ids, {}, names=names)
    assert plan.delete == []  # no deletion on an OpenCTI without an operator's decision
    assert cti.system_key("MacBook-Pro-de-Sandy") in plan.released


def test_the_findings_plan_sends_findings_and_their_system_only() -> None:
    findings = [
        {"id": "f1", "asset_key": "MacBook-Pro-de-Sandy", "finding_key": "CVE-2024-1234", "kind": "vulnerability"},
        {"id": "f2", "asset_key": "dev-sandy", "finding_key": "TNB-99", "kind": "misconfiguration"},
    ]
    plan = push.plan_opencti_findings_only(findings, _assets(), {}, {}, ON)
    assert plan.software == [] and plan.relations == [] and plan.create == []
    kinds = sorted(k.split(":", 1)[0] for k, _p, _f in plan.findings)
    assert kinds == ["finding", "finding-note"]
    # Both findings sit on the one System of the merged asset, the inventory's standard id.
    assert [n for _k, n in plan.finding_systems] == ["MacBook Pro de Sandy"]
    upserts, _deletions, _forget = cti.build_bundle_objects(plan, {}, {})
    systems = [o for o in upserts if o["type"] == "identity" and o.get("identity_class") == "system"]
    assert [s["id"] for s in systems] == [cti.system_stix_id("MacBook Pro de Sandy")]
    assert not any(o["type"] == "software" for o in upserts)


def test_withdrawing_a_finding_never_deletes_the_system_of_a_merged_asset() -> None:
    key = f"{cti.FINDING_SYSTEM_PREFIX}macbook pro de sandy"
    sid = cti.system_stix_id("MacBook Pro de Sandy")
    plan = push.plan_opencti_findings_only([], _assets(), {sid: {"id": sid}}, {key: sid}, ON)
    assert plan.finding_systems_delete == []
    assert key in plan.released


def _migration() -> Any:
    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "s5082findpush1_findings_push_own_sync.py"
    spec = importlib.util.spec_from_file_location("s5082findpush1", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_migration_moves_the_flag_filters_and_finding_keys_only() -> None:
    mig = _migration()
    filters = {"criticality": ["high"], "push_findings": True, "finding_cases_only": True, "markings": ["m"]}
    ids = {"system:web": "identity--1", "finding:web|CVE-2024-1": "relationship--2", "uses:web|x": "relationship--3"}
    inventory, findings, kept, moved = mig.split("opencti", filters, ids)
    assert inventory == {"criticality": ["high"]}
    assert findings == {"push_findings": True, "finding_cases_only": True, "markings": ["m"]}
    assert kept == {"system:web": "identity--1", "uses:web|x": "relationship--3"}
    assert moved == {"finding:web|CVE-2024-1": "relationship--2"}
    assert mig.split("opencrq", {"criticality": ["high"]}, {"a1": "s1"}) is None


def test_the_migration_carries_the_provider_filter_the_old_flag_read_verbatim() -> None:
    # #5082 retest: the OpenCTI findings push read finding_providers [defender, github] before the split too
    # (the same finding_filter); the migration neither widens nor narrows it.
    mig = _migration()
    filters = {"push_findings": True, "finding_kinds": ["vulnerability"], "finding_providers": ["defender", "github"]}
    _inventory, findings, _kept, _moved = mig.split("opencti", filters, {})
    assert findings["finding_providers"] == ["defender", "github"]
    assert findings["finding_kinds"] == ["vulnerability"]


def test_the_opencrq_finding_asset_carries_the_category_opencrq_requires() -> None:
    # #5082 retest: upsertPushedAssets requires categoryId (an enum); the minimal body dropped it and OpenCRQ
    # answered invalid_value on a source_code repository.
    rows = [
        {
            "name": "OpenCTI-Platform/opencti",
            "source": "github",
            "category": "source_code",
            "subcategory": "code_repository",
            "owner": "Platform team",
            "criticality": "high",
            "tags": ["oss"],
            "url": "https://github.com/OpenCTI-Platform/opencti",
        }
    ]
    body = push.minimal_asset_body("a-repo", rows)
    assert body == {
        "sourceAssetId": "a-repo",
        "name": "OpenCTI-Platform/opencti",
        "categoryId": "source_code",
        "subcategoryId": "code_repository",
    }


def test_the_opencrq_finding_asset_keeps_its_identity_properties_and_a_default_category() -> None:
    rows = [{"name": "web-01", "source": "intune", "hostname": "web-01", "ip": ["10.0.0.1"]}]
    body = push.minimal_asset_body("a-web", rows)
    assert body is not None
    assert body["categoryId"] == "generic_asset"
    assert "subcategoryId" not in body
    assert body["properties"] == {"hostname": "web-01", "ipAddresses": ["10.0.0.1"]}
    assert push.minimal_asset_body("a-crq", [{"name": "x", "source": "opencrq"}]) is None


def test_the_opencrq_finding_asset_names_its_connector_records() -> None:
    """#5186: the findings push joins the OpenAEV asset OpenCRQ holds, as the inventory push does."""
    rows = [{"name": "kibana.acme.io", "category": "web_application", "source": "openaev", "external_id": "aev-1"}]
    body = push.minimal_asset_body("a-web", rows)
    assert body is not None
    assert body["sameAs"] == [{"source": "openaev", "sourceAssetId": "aev-1"}]


def test_an_outbound_refusal_keeps_the_field_it_names() -> None:
    from app.services import organization_context_sync as sync_mod

    assert push.ERROR_CAP >= 2000
    assert sync_mod.OUTBOUND_ERROR_CAP >= push.ERROR_CAP
