# SPDX-License-Identifier: Apache-2.0

"""Outbound assets + software to OpenCTI (#1982 S3): the pure plan."""

from __future__ import annotations

from typing import Any

from app.services.inventory import outbound
from app.services.inventory import outbound_opencti as cti
from app.services.inventory import outbound_opencti_deletions as deletions_of
from app.services.organization import profile as oc


def _profile(*assets: dict[str, Any]) -> oc.OrganizationProfile:
    return oc.parse_profile({"name": "Acme", "assets_exposure": list(assets)})


WEB = {"name": "web-01", "category": "host", "criticality": "high", "environment": "production", "tags": ["dmz"]}
DB = {"name": "db-01", "category": "host", "criticality": "low", "tags": ["core"]}
NGINX = {"vendor": "F5", "product": "nginx", "version": "1.25.3", "cpe": "cpe:2.3:a:f5:nginx:1.25.3:*:*:*:*:*:*:*"}


def test_assets_can_sync_outbound_to_opencti() -> None:
    assert outbound.supports("assets", "opencti", outbound.OUTBOUND)
    assert outbound.directions("assets", "opencti")[1] == ""


def test_first_run_creates_systems_software_and_uses() -> None:
    plan = cti.plan_opencti_outbound(_profile(WEB, DB), {"web-01": [NGINX]}, {}, {})
    assert plan.platform == "opencti"
    assert [n for n, _ in plan.create] == ["web-01", "db-01"]
    body = plan.bodies["web-01"]
    assert body["name"] == "web-01"
    assert body["x_opencti_system_category"] == "host"
    assert body["x_opencti_criticality"] == "high"
    assert body["x_opencti_environment"] == "production"
    assert "x_opencti_internet_facing" not in body  # unknown is never written
    assert plan.software == [
        ("software:f5|nginx|1.25.3", {"name": "nginx", "vendor": "F5", "version": "1.25.3", "cpe": NGINX["cpe"]})
    ]
    assert plan.relations == [("uses:web-01|f5|nginx|1.25.3", "system:web-01", "software:f5|nginx|1.25.3")]
    summary = plan.summary()
    assert summary["installations_create"] == ["uses:web-01|f5|nginx|1.25.3"]


def test_second_run_is_idempotent() -> None:
    ids = {"system:web-01": "s1", "software:f5|nginx|1.25.3": "o1", "uses:web-01|f5|nginx|1.25.3": "r1"}
    current = {
        "s1": {
            "id": "s1",
            "name": "web-01",
            "x_opencti_system_category": "host",
            "x_opencti_criticality": "high",
            "x_opencti_environment": "production",
        },
        "o1": {"id": "o1"},
        "r1": {"id": "r1"},
    }
    plan = cti.plan_opencti_outbound(_profile(WEB), {"web-01": [NGINX]}, current, ids)
    assert not (plan.create or plan.update or plan.delete or plan.software or plan.relations)
    assert not (plan.relations_delete or plan.released)


def test_a_changed_asset_is_patched_on_the_attributes_it_states() -> None:
    ids = {"system:web-01": "s1"}
    current = {
        "s1": {"id": "s1", "name": "web-01", "x_opencti_system_category": "host", "x_opencti_criticality": "low"}
    }
    plan = cti.plan_opencti_outbound(_profile(WEB), {}, current, ids)
    assert plan.update == [("s1", "web-01", "high")]
    keys = {e["key"] for e in plan.patches["web-01"]}
    assert keys == {"x_opencti_criticality", "x_opencti_environment"}


def test_an_asset_leaving_the_filter_is_deleted_only_when_this_sync_created_it() -> None:
    ids = {"system:db-01": "s2", "uses:db-01|f5|nginx|1.25.3": "r2", "software:f5|nginx|1.25.3": "o1"}
    current = {"s2": {"id": "s2", "name": "db-01"}, "r2": {"id": "r2"}, "o1": {"id": "o1"}}
    plan = cti.plan_opencti_outbound(_profile(WEB, DB), {"db-01": [NGINX]}, current, ids, {"tags": ["dmz"]})
    assert plan.delete == [("system:db-01", "s2")]
    assert plan.relations_delete == []  # deleted with its System
    assert plan.released == ["software:f5|nginx|1.25.3"]  # the observable is never deleted
    assert [n for n, _ in plan.create] == ["web-01"]


def test_an_uninstalled_software_drops_only_its_relationship() -> None:
    ids = {"system:web-01": "s1", "software:f5|nginx|1.25.3": "o1", "uses:web-01|f5|nginx|1.25.3": "r1"}
    current = {"s1": {"id": "s1", "name": "web-01"}, "o1": {"id": "o1"}, "r1": {"id": "r1"}}
    plan = cti.plan_opencti_outbound(_profile(WEB), {}, current, ids, taxonomy=False)
    assert plan.delete == []
    assert plan.relations_delete == [("uses:web-01|f5|nginx|1.25.3", "r1")]
    assert plan.released == ["software:f5|nginx|1.25.3"]


def test_opencti_rows_are_never_pushed_back_and_a_vanished_object_is_created_again() -> None:
    own = {**WEB, "source": "opencti", "external_id": "x"}
    plan = cti.plan_opencti_outbound(_profile(own, DB), {}, {}, {"system:db-01": "gone"})
    assert plan.skipped == ["web-01"]
    assert [n for n, _ in plan.create] == ["db-01"]
    assert plan.delete == []


def test_without_the_system_taxonomy_only_the_name_is_written() -> None:
    plan = cti.plan_opencti_outbound(_profile(WEB), {}, {}, {}, taxonomy=False)
    assert plan.bodies["web-01"] == {"name": "web-01", "description": cti.SYSTEM_DESCRIPTION}


def test_software_body_drops_an_unknown_version() -> None:
    assert cti.software_body({"product": "curl", "version": "unknown"}) == {"name": "curl"}


def test_selected_asset_names_follow_the_filters() -> None:
    # Only these assets' installations are read and pushed.
    own = {**DB, "name": "cti-01", "source": "opencti", "external_id": "x"}
    profile = _profile(WEB, DB, own)
    assert cti.selected_asset_names(profile, {"tags": ["dmz"]}) == {"web-01": "web-01"}
    assert cti.selected_asset_names(profile, {}) == {"web-01": "web-01", "db-01": "db-01"}


def test_there_is_no_installation_cap_any_more() -> None:
    # #3923: above 5,000 installations a run used to write nothing; the cap is gone.
    assert not hasattr(cti, "MAX_INSTALLATIONS")


def test_more_than_5000_installations_are_all_planned() -> None:
    assets = [{"name": f"host-{i:04d}", "category": "host"} for i in range(1200)]
    installed = {
        a["name"]: [{"vendor": "acme", "product": f"tool{j}", "version": "1"} for j in range(5)] for a in assets
    }
    plan = cti.plan_opencti_outbound(_profile(*assets), installed, {}, {})
    assert not plan.error
    assert len(plan.create) == 1200
    assert len(plan.relations) == 6000  # every installation becomes a "uses" relationship
    assert len(plan.software) == 5  # one observable per distinct software


# --------------------------------------------------------------------------- #4648: the bundle writer


def test_stix_ids_are_the_ones_opencti_derives() -> None:
    # Reference values: pycti Identity.generate_id("web-01", "System"), Software via stix2's SCO rule.
    import uuid as _uuid

    from stix2.canonicalization.Canonicalize import canonicalize

    ns = _uuid.UUID("00abedb4-aa42-466c-9c01-fed23315a9b7")
    expected = _uuid.uuid5(ns, canonicalize({"name": "web-01", "identity_class": "system"}, utf8=False))
    assert cti.system_stix_id("Web-01 ") == f"identity--{expected}"
    soft = {"name": "NGINX", "vendor": "F5", "version": "1.25.3"}
    expected_soft = _uuid.uuid5(ns, canonicalize({"name": "nginx", "vendor": "F5", "version": "1.25.3"}, utf8=False))
    assert cti.software_stix_id(soft) == f"software--{expected_soft}"
    assert cti.connector_id("i-1") == cti.connector_id("i-1") != cti.connector_id("i-2")


def test_first_run_is_one_bundle_of_systems_software_and_uses() -> None:
    plan = cti.plan_opencti_outbound(_profile(WEB, DB), {"web-01": [NGINX]}, {}, {})
    ids: dict[str, str] = {}
    upserts, deletions, forget = cti.build_bundle_objects(plan, ids, {})
    assert deletions == [] and forget == {}
    types = [o["type"] for o in upserts]
    assert types == ["identity", "identity", "software", "identity", "relationship"]
    assert upserts[3]["id"] == cti.author_stix_id() == upserts[4]["created_by_ref"]
    web = upserts[0]
    assert web["identity_class"] == "system" and web["x_opencti_criticality"] == "high"
    uses = upserts[4]
    assert uses["relationship_type"] == "uses"
    assert uses["source_ref"] == cti.system_stix_id("web-01") == ids["system:web-01"]
    assert uses["target_ref"] == upserts[2]["id"] == ids["software:f5|nginx|1.25.3"]
    assert ids["uses:web-01|f5|nginx|1.25.3"] == uses["id"]
    bundle = cti.bundles(upserts)[0]
    assert bundle["type"] == "bundle" and bundle["id"].startswith("bundle--")
    assert cti.bundles(upserts) == cti.bundles(upserts)  # deterministic


def test_deletions_are_bundle_delete_operations_on_the_standard_id() -> None:
    sid = cti.system_stix_id("db-01")
    ids = {"system:db-01": "internal-s2", "uses:db-01|f5|nginx|1.25.3": "r2", "software:f5|nginx|1.25.3": "o1"}
    current = {
        "internal-s2": {"id": "internal-s2", "standard_id": sid, "name": "db-01"},
        "r2": {"id": "r2"},
        "o1": {"id": "o1"},
    }
    plan = cti.plan_opencti_outbound(_profile(WEB, DB), {}, current, ids, {"tags": ["dmz"]})
    upserts, deletions, forget = cti.build_bundle_objects(plan, ids, current)
    assert [o["id"] for o in deletions] == [sid]
    ext = deletions[0]["extensions"][cti.OPENCTI_EXTENSION]
    assert ext["opencti_operation"] == "delete"
    # Kept until a later read finds the object gone (#7292): accepted is not applied.
    assert "system:db-01" in ids and "uses:db-01|f5|nginx|1.25.3" in ids
    assert sorted(forget[sid]) == ["system:db-01", "uses:db-01|f5|nginx|1.25.3"]
    assert "software:f5|nginx|1.25.3" not in ids  # released, never deleted
    assert [o["name"] for o in upserts] == ["web-01"]


def test_an_internal_id_of_an_earlier_run_becomes_its_standard_id() -> None:
    ids = {"system:web-01": "s1"}
    current = {"s1": {"id": "s1", "standard_id": "identity--x"}, "identity--x": {"id": "s1"}}
    cti._to_stix_ids(ids, current)
    assert ids == {"system:web-01": "identity--x"}


class _Gql:
    def __init__(self, fail: str = "") -> None:
        self.calls: list[tuple[str, dict[str, Any] | None]] = []
        self.fail = fail

    async def __call__(self, query: str, variables: dict[str, Any] | None = None) -> tuple[dict[str, Any], str | None]:
        self.calls.append((query, variables))
        if self.fail and self.fail in query:
            return {}, 'Cannot query field "stixBundlePush" on type "Mutation".'
        if "workAdd" in query:
            return {"workAdd": {"id": "work_1"}}, None
        if "registerConnector" in query:
            return {"registerConnector": {"id": variables["input"]["id"]}}, None  # type: ignore[index]
        return {"stixBundlePush": True}, None


async def test_apply_opens_one_work_and_pushes_bundles_without_knowledge_mutations() -> None:
    import json

    plan = cti.plan_opencti_outbound(_profile(WEB), {"web-01": [NGINX]}, {}, {})
    gql = _Gql()
    ids = await cti._apply(gql, plan, {}, connector="c-1")
    queries = [q for q, _ in gql.calls]
    assert len(queries) == 2 and "workAdd" in queries[0] and "stixBundlePush" in queries[1]
    for forbidden in ("systemAdd", "stixCyberObservableAdd", "stixCoreRelationshipAdd", "fieldPatch", "delete }"):
        assert not any(forbidden in q for q in queries)
    variables = gql.calls[1][1] or {}
    assert variables["connectorId"] == "c-1" and variables["work_id"] == "work_1"
    assert len(json.loads(variables["bundle"])["objects"]) == 4  # the System, its Software, the uses and its author
    assert not plan.error and ids["system:web-01"].startswith("identity--")


def _deleting_plan() -> tuple[Any, dict[str, str], dict[str, dict[str, Any]]]:
    sid = cti.system_stix_id("db-01")
    ids = {"system:db-01": sid, "uses:db-01|f5|nginx|1.25.3": "relationship--r2"}
    current = {sid: {"id": "s2", "standard_id": sid, "name": "db-01"}, "relationship--r2": {"id": "r2"}}
    plan = cti.plan_opencti_outbound(_profile(WEB, DB), {}, current, ids, {"tags": ["dmz"]})
    assert plan.delete
    return plan, ids, current


async def test_a_failed_delete_push_keeps_the_ids_for_the_next_run() -> None:
    for fail in ("stixBundlePush", "workAdd"):
        plan, ids, current = _deleting_plan()
        ids = await cti._apply(_Gql(fail=fail), plan, ids, connector="c-1", current=current)
        assert plan.error
        assert "system:db-01" in ids and "uses:db-01|f5|nginx|1.25.3" in ids
        again = cti.plan_opencti_outbound(_profile(WEB, DB), {}, current, ids, {"tags": ["dmz"]})
        assert [key for key, _ in again.delete] == ["system:db-01"]


async def test_an_accepted_delete_push_keeps_the_ids_until_a_read_confirms_it_7292() -> None:
    plan, ids, current = _deleting_plan()
    ids = await cti._apply(_Gql(), plan, ids, connector="c-1", current=current)
    assert not plan.error and plan.deletions() == {"sent": 2}
    assert "system:db-01" in ids and "uses:db-01|f5|nginx|1.25.3" in ids
    assert deletions_of.forget_gone(ids, {ids["system:web-01"]}) == 2
    assert sorted(ids) == ["system:web-01"]


async def test_an_opencti_without_the_bundle_queue_answers_not_supported() -> None:
    connector, err = await cti._register(_Gql(fail="registerConnector"), "c-1")
    assert connector == "c-1" and err == cti.NOT_SUPPORTED
    plan = cti.plan_opencti_outbound(_profile(WEB), {}, {}, {})
    await cti._apply(_Gql(fail="stixBundlePush"), plan, {}, connector="c-1")
    assert cti.NOT_SUPPORTED in plan.error


class _Rows:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[Any, ...]]:
        return self._rows


class _BatchedDb:
    """Answers each installations query with 5 rows per asset name it filters on."""

    def __init__(self) -> None:
        self.queries = 0

    async def execute(self, query: Any) -> _Rows:
        self.queries += 1
        names: list[str] = []
        for clause in query.whereclause.clauses:
            right = getattr(clause, "right", None)
            value = getattr(right, "value", None)
            if isinstance(value, (list, tuple)):
                names = list(value)
        return _Rows([(n, "acme", f"tool{j}", "1", None) for n in names for j in range(5)])


async def test_installations_are_read_in_batches_whatever_the_estate_size() -> None:
    import uuid

    selected = {f"host-{i:04d}": f"host-{i:04d}" for i in range(1200)}
    db = _BatchedDb()
    installed, count = await cti._installations(db, uuid.uuid4(), selected)  # type: ignore[arg-type]
    assert count == 6000 and len(installed) == 1200
    assert db.queries == -(-1200 // cti.INSTALLATION_NAME_BATCH)  # 3 queries of at most 500 names
