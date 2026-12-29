# SPDX-License-Identifier: Apache-2.0

"""A deletion sent to OpenCTI is applied, confirmed by a read, and never removes someone else's object (#7292).

The OpenCTI of these tests splits every bundle with OpenCTI's own ``OpenCTIStix2Splitter`` before it applies it, and
merges two writers of one object as OpenCTI does (creators and references add up, the first author stays).
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from pycti.utils.opencti_stix2_splitter import OpenCTIStix2Splitter  # type: ignore[import-untyped]

from app.services import exposure_distribution as distribution
from app.services import exposure_findings_opencti_orphans as orphans
from app.services import exposure_findings_push as push
from app.services.inventory import outbound_opencti as cti
from app.services.inventory import outbound_opencti_deletions as deletions_of
from app.services.organization import profile as oc

ON = {cti.PUSH_FINDINGS_FILTER: True, distribution.SCOPE_FILTER: distribution.SCOPE_ALL}
CVE = "CVE-2024-1234"
WEB_HAS = "finding:web-01|CVE-2024-1234"
NGINX = {"vendor": "F5", "product": "nginx", "version": "1.25.3"}
WEB_USES = "uses:web-01|f5|nginx|1.25.3"
SEEN = datetime(2026, 12, 1, tzinfo=UTC)


def _split(objects: list[dict[str, Any]]) -> list[dict[str, Any]]:
    bundle = {"type": "bundle", "id": "bundle--1", "objects": objects}
    _count, dropped, out = OpenCTIStix2Splitter().split_bundle_with_expectations(json.dumps(bundle))
    assert dropped == []
    return [obj for part in out for obj in json.loads(part)["objects"]]


class OpenCTI:
    """What OpenCTI holds, the bundles waiting in its queue, and the user XTM One's token writes as."""

    def __init__(self) -> None:
        self.objects: dict[str, dict[str, Any]] = {}
        self.queue: list[tuple[str, dict[str, Any]]] = []
        self.refuses_deletions = False
        self.fail = ""
        self.queries: list[str] = []

    def write(self, obj: dict[str, Any], user: str) -> None:
        held = self.objects.setdefault(
            obj["id"], {**obj, "creators": [], "author": "", "sources": [], "internal": f"int-{len(self.objects)}"}
        )
        if user not in held["creators"]:
            held["creators"].append(user)
        if obj.get("created_by_ref") and not held["author"]:
            held["author"] = "XTM One" if obj["created_by_ref"] == cti.author_stix_id() else "Tenable"
        held["description"] = obj.get("description") or held.get("description")
        held["sources"] += [r["source_name"] for r in obj.get("external_references") or []]

    def work(self) -> None:
        """The workers ingest the queue, each bundle split first."""
        queue, self.queue = self.queue, []
        for user, bundle in queue:
            for obj in _split(bundle["objects"]):
                extension = (obj.get("extensions") or {}).get(cti.OPENCTI_EXTENSION) or {}
                if extension.get("opencti_operation") != "delete":
                    self.write(obj, user)
                elif not self.refuses_deletions:
                    self.objects.pop(obj["id"], None)
                    for key in [k for k, o in self.objects.items() if obj["id"] in (o.get("source_ref"),)]:
                        self.objects.pop(key)

    def _node(self, stix_id: str) -> dict[str, Any]:
        o = self.objects[stix_id]
        node: dict[str, Any] = {
            "id": o["internal"],
            "standard_id": stix_id,
            "name": o.get("name"),
            "description": o.get("description"),
            "creators": [{"id": u} for u in o["creators"]],
            "createdBy": {"name": o["author"]} if o["author"] else None,
            "externalReferences": {"edges": [{"node": {"source_name": s}} for s in o["sources"]]},
        }
        if o["type"] == "relationship":
            node |= {"relationship_type": o["relationship_type"], "is_inferred": o.get("is_inferred", False)}
            node |= {"from": {"standard_id": o["source_ref"]}, "to": {"standard_id": o["target_ref"]}}
        return node

    async def __call__(self, query: str, variables: Any = None) -> tuple[dict[str, Any], str | None]:
        self.queries.append(query)
        if self.fail and self.fail in query:
            return {}, "refused"
        if "registerConnector" in query:
            return {"registerConnector": {"id": "c-1"}}, None
        if "workAdd" in query:
            return {"workAdd": {"id": "w-1"}}, None
        if "stixBundlePush" in query:
            self.queue.append(("me", json.loads(variables["bundle"])))
            return {"stixBundlePush": True}, None
        if "globalCount" in query:
            systems = set(variables["filters"]["filters"][0]["values"])
            internal = {i: o["internal"] for i, o in self.objects.items()}
            uses = [o for o in self.objects.values() if o.get("relationship_type") == "uses"]
            total = sum(1 for o in uses if internal.get(o["source_ref"]) in systems)
            return {"stixCoreRelationships": {"pageInfo": {"globalCount": total}}}, None
        if "filters" not in (variables or {}):
            return {}, None
        asked = set(variables["filters"]["filters"][0]["values"])
        roots: dict[str, list[Any]] = {
            r: [] for r in ("systems", "stixCyberObservables", "stixCoreRelationships", "notes")
        }
        kinds = {"identity": "systems", "software": "stixCyberObservables", "note": "notes"}
        for stix_id, o in self.objects.items():
            if {stix_id, o["internal"]} & asked and o["type"] != "vulnerability":
                roots[kinds.get(o["type"], "stixCoreRelationships")].append({"node": self._node(stix_id)})
        return {"me": {"id": "me"}, **{k: {"edges": v} for k, v in roots.items()}}, None

    def has(self, asset: str = "web-01", cve: str = CVE) -> str:
        return cti.relationship_stix_id("has", cti.system_stix_id(asset), cti.vulnerability_stix_id(cve))


def _finding(asset: str = "web-01", key: str = CVE, state: str = "open", **extra: Any) -> dict[str, Any]:
    return {
        "id": f"{asset}-{key}",
        "asset_key": asset,
        "finding_key": key,
        "identity_keys": [],
        "state": state,
        "kind": "vulnerability",
        "title": f"{key} on {asset}",
        "source_provider": "tenable",
        **extra,
    }


# --------------------------------------------------------------------------- the findings push, run whole


class Push:
    """The findings push of one organization against *octi*, with the store's *findings*."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, octi: OpenCTI) -> None:
        self.octi = octi
        self.findings: list[dict[str, Any]] = []
        self.assets: dict[str, list[dict[str, Any]]] = {"a1": [{"name": "web-01", "source": "manual"}]}
        self.ids: dict[str, str] = {}
        self.closed_page = 2
        self.closed_reads: list[Any] = []
        # The clean-up is another matter than most of these tests: done, unless a test starts it.
        self.last: dict[str, Any] = {"distribution": {"orphans": {"done": True}}}
        self.plan: Any = None

        async def gql_of(_db: Any, _user: str) -> OpenCTI:
            return octi

        async def assets_of(_db: Any, _org: Any) -> Any:
            return self.assets

        async def org(_db: Any) -> uuid.UUID:
            return uuid.UUID(int=1)

        async def settings(_db: Any) -> Any:
            return SimpleNamespace(id="instance")

        monkeypatch.setattr("app.services.organization.opencti.opencti_gql", gql_of)
        monkeypatch.setattr("app.services.inventory.outbound_opencrq._xtm_one_assets", assets_of)
        monkeypatch.setattr("app.api.v1.platform_settings_helpers.get_platform_settings", settings)
        monkeypatch.setattr(push, "_organization_id", org)
        monkeypatch.setattr(cti, "finding_pages", self._pages)
        monkeypatch.setattr(cti, "PUSH_RETRY_BACKOFF", 0.0)

    def _pages(
        self, _db: Any, _org: Any, _filters: Any = None, *, start: Any = None, states: Any = (), **_: Any
    ) -> Any:
        rows = [f for f in self.findings if (f["state"] in states if states else f["state"] == "open")]
        size = self.closed_page if states else 1000
        if states:
            self.closed_reads.append(start)

        async def fetch(cursor: Any) -> Any:
            at = cursor[1].int if cursor else 0
            following = (SEEN + timedelta(days=at), uuid.UUID(int=at + size)) if at + size < len(rows) else None
            return rows[at : at + size], following

        async def left(_cursor: Any) -> int:
            return 1

        return distribution.FindingPager(fetch, left, budget_seconds=60, start=start)

    async def run(self, *, apply: bool = True) -> Any:
        async def nothing() -> None:
            return None

        sync = SimpleNamespace(
            source="opencti",
            section="findings",
            direction="outbound",
            filters=ON,
            last_result=self.last,
            outbound_ids={},
        )
        db = SimpleNamespace(commit=nothing)
        plan, ids = await push._run_opencti(db, sync, dict(self.ids), user_id=uuid.UUID(int=2), apply=apply)  # type: ignore[arg-type]
        self.plan = plan
        stats = distribution.run_stats(sync, plan)
        assert stats is not None
        if apply:
            self.ids = ids
            self.last = {"distribution": distribution.distribution_block(stats, self.last["distribution"], SEEN)}
        return stats


@pytest.fixture
def octi() -> OpenCTI:
    return OpenCTI()


@pytest.fixture
def pushed(monkeypatch: pytest.MonkeyPatch, octi: OpenCTI) -> Push:
    return Push(monkeypatch, octi)


async def test_a_fixed_finding_loses_its_has_and_its_key_goes_once_a_read_confirms_it(pushed: Push) -> None:
    pushed.findings = [_finding(), _finding(key="check:1", kind="misconfiguration")]
    await pushed.run()
    pushed.octi.work()
    assert pushed.octi.has() in pushed.octi.objects and len(pushed.ids) == 3

    pushed.findings[0]["state"] = "fixed"
    stats = await pushed.run()
    assert (stats.withdrawn, dict(stats.deletions)) == (1, {"sent": 1})
    assert WEB_HAS in pushed.ids  # accepted is not applied
    pushed.octi.work()
    assert pushed.octi.has() not in pushed.octi.objects

    stats = await pushed.run()
    assert (stats.withdrawn, dict(stats.deletions)) == (0, {"confirmed": 1})
    assert WEB_HAS not in pushed.ids and not any(k.startswith("deletion:") for k in pushed.ids)
    assert "finding-note:web-01|check:1" in pushed.ids  # the open finding's Note is untouched
    assert cti.vulnerability_stix_id(CVE) in pushed.octi.objects  # shared, never deleted


async def test_a_deletion_accepted_and_not_applied_is_sent_again_then_named_as_refused(pushed: Push) -> None:
    pushed.findings = [_finding()]
    await pushed.run()
    pushed.octi.work()
    pushed.octi.refuses_deletions = True
    pushed.findings[0]["state"] = "fixed"
    counts = []
    for _ in range(deletions_of.DELETION_ATTEMPTS + 1):
        counts.append(await pushed.run())
        pushed.octi.work()
    assert [s.withdrawn for s in counts] == [1, 0, 0, 0]  # counted by the run that first sends it
    assert [s.deletions.get("refused", 0) for s in counts] == [0, 0, 0, 1]
    assert all(s.error == "" and s.deletions["sent"] == 1 for s in counts)
    view = distribution.destination_view(
        SimpleNamespace(id="s", source="opencti", last_result=pushed.last, last_run_at=SEEN, filters=ON)
    )
    assert view["deletions"] == {"refused": 1, "sent": 1}

    pushed.octi.refuses_deletions = False
    await pushed.run()
    pushed.octi.work()
    assert dict((await pushed.run()).deletions) == {"confirmed": 1}


async def test_a_deletion_whose_bundle_fails_is_not_counted_as_sent(pushed: Push) -> None:
    pushed.findings = [_finding()]
    await pushed.run()
    pushed.octi.work()
    pushed.findings[0]["state"] = "fixed"
    pushed.octi.fail = "stixBundlePush"
    stats = await pushed.run()
    assert stats.error and stats.withdrawn == 0 and not stats.deletions
    assert not any(k.startswith("deletion:") for k in pushed.ids)
    pushed.octi.fail = ""
    assert (await pushed.run()).withdrawn == 1


@pytest.mark.parametrize("applied_before_the_reopen", [True, False])
async def test_a_finding_reopened_while_its_deletion_waits_ends_with_its_has(
    pushed: Push, applied_before_the_reopen: bool
) -> None:
    pushed.findings = [_finding()]
    await pushed.run()
    pushed.octi.work()
    pushed.findings[0]["state"] = "fixed"
    await pushed.run()
    if applied_before_the_reopen:
        pushed.octi.work()
    pushed.findings[0]["state"] = "open"
    stats = await pushed.run()
    assert stats.pushed == 1  # sent again, after the deletion in OpenCTI's queue
    pushed.octi.work()
    assert pushed.octi.has() in pushed.octi.objects
    assert not any(k.startswith("deletion:") for k in pushed.ids)
    again = await pushed.run()
    assert (again.pushed, again.withdrawn) == (0, 0)


async def test_a_system_and_its_note_deleted_then_reopened_come_back_whole(pushed: Push) -> None:
    repo = _finding("acme/api", "js/xss", kind="code_flaw")
    cve = _finding("acme/api")
    pushed.findings = [repo, cve]
    await pushed.run()
    pushed.octi.work()
    before = set(pushed.octi.objects)
    repo["state"] = cve["state"] = "fixed"
    await pushed.run()
    assert (
        sum(k.startswith("deletion:") for k in pushed.ids) == 3
    )  # the System, its Note, and the has that goes with it
    repo["state"] = cve["state"] = "open"
    await pushed.run()
    pushed.octi.work()
    assert set(pushed.octi.objects) == before


async def test_a_has_a_connector_writes_too_is_kept_and_no_longer_tracked(pushed: Push) -> None:
    pushed.findings = [_finding()]
    await pushed.run()
    pushed.octi.work()
    pushed.octi.write({"id": pushed.octi.has(), "type": "relationship"}, "connector")
    pushed.findings[0]["state"] = "fixed"
    stats = await pushed.run()
    pushed.octi.work()
    assert pushed.octi.has() in pushed.octi.objects
    assert stats.withdrawn == 0 and dict(stats.deletions) == {"kept_shared": 1}
    assert WEB_HAS not in pushed.ids


async def test_a_has_whose_only_creator_is_someone_else_is_kept_under_our_mark(pushed: Push) -> None:
    """OpenCTI leaves a user of a ``no_creators`` group out of ``creators``: XTM One's mark, a connector's object."""
    pushed.findings = [_finding()]
    await pushed.run()
    pushed.octi.work()
    pushed.octi.objects[pushed.octi.has()]["creators"] = ["connector"]
    pushed.findings[0]["state"] = "fixed"
    stats = await pushed.run()
    pushed.octi.work()
    assert pushed.octi.has() in pushed.octi.objects and dict(stats.deletions) == {"kept_shared": 1}


async def test_a_has_that_was_there_before_the_first_push_is_kept_even_from_the_same_user(pushed: Push) -> None:
    system, cve = cti.system_stix_id("web-01"), cti.vulnerability_stix_id(CVE)
    pushed.octi.write(
        {
            "id": pushed.octi.has(),
            "type": "relationship",
            "relationship_type": "has",
            "source_ref": system,
            "target_ref": cve,
        },
        "me",
    )
    pushed.findings = [_finding()]
    await pushed.run()
    pushed.octi.work()
    # Merged, it carries XTM One's author and reference, and one creator: only the mark says who came first.
    assert pushed.octi.objects[pushed.octi.has()]["author"] == "XTM One"
    assert f"shared:{WEB_HAS}" in pushed.ids
    pushed.findings[0]["state"] = "fixed"
    await pushed.run()
    pushed.octi.work()
    assert pushed.octi.has() in pushed.octi.objects
    assert WEB_HAS not in pushed.ids and f"shared:{WEB_HAS}" in pushed.ids
    # Reopened and fixed again, or looked for by the clean-up: the mark still says it is not XTM One's to delete.
    for state in ("open", "fixed", "fixed"):
        pushed.findings[0]["state"] = state
        pushed.last = {"distribution": {}}
        await pushed.run()
        pushed.octi.work()
        assert pushed.octi.has() in pushed.octi.objects


async def test_nothing_is_withdrawn_when_the_owners_cannot_be_read(pushed: Push) -> None:
    pushed.findings = [_finding()]
    await pushed.run()
    pushed.octi.work()
    pushed.findings[0]["state"] = "fixed"
    pushed.octi.fail = "XtmOutboundOwners"
    stats = await pushed.run()
    assert stats.error and WEB_HAS in pushed.ids and pushed.octi.queue == []


async def test_a_preview_marks_and_sends_nothing(pushed: Push) -> None:
    pushed.findings = [_finding()]
    await pushed.run()
    pushed.octi.work()
    pushed.findings[0]["state"] = "fixed"
    before = dict(pushed.ids)
    stats = await pushed.run(apply=False)
    assert stats.withdrawn == 1 and pushed.ids == before and pushed.octi.queue == []


# --------------------------------------------------------------------------- what earlier versions left


async def _forgotten(pushed: Push, count: int) -> None:
    """*count* findings pushed, then closed, their keys lost as before #7292."""
    pushed.findings = [_finding(key=f"CVE-2024-{1000 + n}") for n in range(count)]
    await pushed.run()
    pushed.octi.work()
    for finding in pushed.findings:
        finding["state"] = "fixed"
    pushed.ids = {}
    pushed.last = {"distribution": {}}


async def test_the_has_of_findings_closed_before_are_found_again_and_removed_once(pushed: Push) -> None:
    await _forgotten(pushed, 5)
    kept = pushed.octi.has(cve="CVE-2024-1001")
    pushed.octi.write({"id": kept, "type": "relationship"}, "connector")
    wanted = _finding(key="CVE-2024-1002", source_provider="defender")
    pushed.findings.append(wanted)  # another source still lists that one open
    stats = await pushed.run()
    assert stats.orphans == {"cursor": "", "done": True, "found": 3, "left": 1}
    assert len(pushed.closed_reads) == 1
    pushed.octi.work()
    left = {o for o, held in pushed.octi.objects.items() if held.get("relationship_type") == "has"}
    assert left == {kept, pushed.octi.has(cve="CVE-2024-1002")}
    await pushed.run()
    assert len(pushed.closed_reads) == 1  # done: never read again
    assert pushed.last["distribution"]["orphans"]["done"] is True


async def test_the_clean_up_stops_at_its_budget_and_goes_on_at_the_next_run(
    pushed: Push, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(orphans, "ORPHAN_BUDGET_SECONDS", 0.0)  # one page a run
    await _forgotten(pushed, 5)
    found = []
    for _ in range(3):
        found.append((await pushed.run()).orphans["found"])
        pushed.octi.work()
    assert found == [2, 4, 5] and pushed.last["distribution"]["orphans"]["done"] is True
    assert pushed.closed_reads[0] is None and pushed.closed_reads[1] is not None
    assert not [o for o in pushed.octi.objects.values() if o.get("relationship_type") == "has"]


async def test_the_clean_up_waits_for_a_whole_read_and_survives_an_error(pushed: Push) -> None:
    await _forgotten(pushed, 1)
    pushed.octi.fail = "XtmOutboundOwners"
    stats = await pushed.run()
    assert stats.orphans["done"] is False and pushed.octi.has(cve="CVE-2024-1000") in pushed.octi.objects
    pushed.octi.fail = ""
    pushed.last["distribution"]["resume_cursor"] = f"{SEEN.isoformat()}|{uuid.UUID(int=0)}"
    await pushed.run()
    assert len(pushed.closed_reads) == 1  # a read that starts mid-way knows too little to remove anything
    await pushed.run()
    pushed.octi.work()
    assert pushed.octi.has(cve="CVE-2024-1000") not in pushed.octi.objects


async def test_a_note_and_a_system_lost_by_an_older_opencti_are_found_again(pushed: Push) -> None:
    pushed.findings = [_finding("acme/api", "js/xss", kind="code_flaw")]
    await pushed.run()
    pushed.octi.work()
    pushed.findings[0]["state"] = "fixed"
    pushed.ids, pushed.last = {}, {"distribution": {}}
    assert (await pushed.run()).orphans["found"] == 2
    pushed.octi.work()
    assert {o["type"] for o in pushed.octi.objects.values()} == {"identity"}  # XTM One's author identity alone
    assert set(pushed.octi.objects) == {cti.author_stix_id()}


def test_a_candidate_covers_every_name_of_its_asset_and_nothing_still_wanted() -> None:
    assets = {"a1": [{"name": "web-01", "source": "manual"}, {"name": "WEB 01.corp", "source": "manual"}]}
    out = orphans.candidates([_finding(state="fixed")], assets, {}, set())
    assert set(out) == {WEB_HAS, "finding:web 01.corp|CVE-2024-1234"}
    assert WEB_HAS not in orphans.candidates([_finding(state="fixed")], assets, {}, {WEB_HAS})
    assert WEB_HAS not in orphans.candidates([_finding(state="fixed")], assets, {WEB_HAS: "x"}, set())
    assert orphans.candidates([_finding(kind="secret")], assets, {}, set()) == {}


# --------------------------------------------------------------------------- the inventory push


def _inventory(*names: str) -> oc.OrganizationProfile:
    return oc.parse_profile({"name": "Acme", "assets_exposure": [{"name": n, "category": "host"} for n in names]})


async def _push_inventory(
    octi: OpenCTI, ids: dict[str, str], profile: Any, installed: dict[str, Any]
) -> tuple[Any, dict[str, str]]:
    """One run of the inventory push, the reads of the asset store aside."""
    current, err = await cti._read_current(octi, sorted(set(ids.values())), False) if ids else ({}, None)
    assert err is None
    plan, err = await cti.plan_owned(
        octi, lambda: cti.plan_opencti_outbound(profile, installed, current, ids, taxonomy=False), ids, current
    )
    assert err is None
    plan.deletions_confirmed = deletions_of.forget_gone(ids, current)
    assert await cti.mark_shared(octi, plan, ids, current) is None
    return plan, await cti._apply(octi, plan, ids, connector="c-1", current=current)


async def test_an_uninstalled_software_loses_its_uses_and_a_connectors_one_stays(octi: OpenCTI) -> None:
    profile, installed = _inventory("web-01", "db-01"), {"web-01": [NGINX], "db-01": [NGINX]}
    _, ids = await _push_inventory(octi, {}, profile, installed)
    octi.work()
    octi.write({"id": ids["uses:db-01|f5|nginx|1.25.3"], "type": "relationship"}, "connector")
    uses = {k: ids[k] for k in ids if k.startswith("uses:")}
    plan, ids = await _push_inventory(octi, ids, profile, {})
    octi.work()
    assert plan.deletions() == {"sent": 1, "kept_shared": 1}
    assert uses[WEB_USES] not in octi.objects and uses["uses:db-01|f5|nginx|1.25.3"] in octi.objects
    plan, ids = await _push_inventory(octi, ids, profile, {})
    assert plan.deletions() == {"confirmed": 1} and sorted(ids) == ["system:db-01", "system:web-01"]


async def test_a_system_a_connector_writes_too_is_kept_without_our_relationships(octi: OpenCTI) -> None:
    _, ids = await _push_inventory(octi, {}, _inventory("web-01"), {"web-01": [NGINX]})
    octi.work()
    octi.write({"id": ids["system:web-01"], "type": "identity"}, "connector")
    system, uses = ids["system:web-01"], ids[WEB_USES]
    plan, ids = await _push_inventory(octi, ids, _inventory(), {})
    octi.work()
    assert plan.delete == [] and plan.shared == ["system:web-01"]
    assert system in octi.objects and uses not in octi.objects


async def test_a_system_whose_relationship_a_connector_writes_is_not_deleted_under_it(octi: OpenCTI) -> None:
    _, ids = await _push_inventory(octi, {}, _inventory("web-01"), {"web-01": [NGINX]})
    octi.work()
    octi.write({"id": ids[WEB_USES], "type": "relationship"}, "connector")
    held = {ids["system:web-01"], ids[WEB_USES]}
    plan, ids = await _push_inventory(octi, ids, _inventory(), {})
    octi.work()
    assert held <= set(octi.objects) and sorted(plan.shared) == ["system:web-01", WEB_USES]


async def test_the_uses_nobody_can_attribute_are_counted(octi: OpenCTI) -> None:
    _, ids = await _push_inventory(octi, {}, _inventory("web-01"), {"web-01": [NGINX]})
    octi.work()
    system = octi.objects[ids["system:web-01"]]["internal"]
    assert await deletions_of.untracked_uses(octi, [system], 1) == 0
    assert await deletions_of.untracked_uses(octi, [system], 0) == 1
    octi.fail = "XtmOutboundUses"
    assert await deletions_of.untracked_uses(octi, [system], 0) is None


# --------------------------------------------------------------------------- the bundle and the marks


def test_every_deletion_passes_opencti_splitter_alone_and_together() -> None:
    system, other = cti.system_stix_id("old"), cti.system_stix_id("web-01")
    relations = [
        cti.delete_object(
            cti.relationship_stix_id(kind, other, target),
            {"relationship_type": kind, "from": {"standard_id": other}, "to": {"standard_id": target}},
        )
        for kind, target in (("has", cti.vulnerability_stix_id(CVE)), ("uses", cti.software_stix_id({"name": "a"})))
    ]
    everything = [*relations, cti.delete_object(cti.note_stix_id("web-01", "x")), cti.delete_object(system)]
    for objects in (*([o] for o in everything), everything):
        assert {o["id"] for o in _split(objects)} == {o["id"] for o in objects}


def test_a_relationship_read_without_its_named_ends_is_sent_with_their_internal_ids() -> None:
    obj = cti.delete_object("relationship--1", {"from": None, "fromId": "int-1", "toId": "int-2"}, "uses")
    assert (obj["relationship_type"], obj["source_ref"], obj["target_ref"]) == ("uses", "int-1", "int-2")
    assert [o["id"] for o in _split([obj])] == ["relationship--1"]


@pytest.mark.parametrize(
    ("change", "ours"),
    [
        ({}, True),
        ({"creators": [{"id": "former-owner"}]}, False),
        ({"creators": [{"id": "me"}, {"id": "connector"}]}, False),
        ({"createdBy": {"name": "Tenable"}}, False),
        ({"externalReferences": {"edges": [{"node": {"source_name": "tenable"}}]}}, False),
        ({"is_inferred": True}, False),
        ({"createdBy": None, "creators": [{"id": "someone"}]}, False),
        ({"createdBy": None, "creators": [{"id": "me"}]}, True),
    ],
)
def test_one_trace_of_someone_else_is_enough_to_keep_an_object(change: dict[str, Any], ours: bool) -> None:
    node = {
        "relationship_type": "has",
        "creators": [{"id": "me"}],
        "createdBy": {"name": "XTM One"},
        "externalReferences": {"edges": [{"node": {"source_name": "xtm-one"}}]},
        **change,
    }
    assert deletions_of.ours_alone(node, "me") is ours


def test_the_marks_leave_with_their_key() -> None:
    ids = {"finding:a|X": "r1", "finding:b|Y": "r2", "shared:finding:b|Y": "r2"}
    attempts: dict[str, int] = {}
    assert deletions_of.mark_sent(ids, ["finding:a|X", "finding:gone|Z"], attempts) == 1
    assert deletions_of.mark_sent(ids, ["finding:a|X"], attempts) == 1
    assert ids["deletion:2|finding:a|X"] == "r1" and deletions_of.deletion_attempts(ids) == {"finding:a|X": 2}
    assert deletions_of.forget_gone(ids, {"r2"}) == 1
    assert ids == {"finding:b|Y": "r2", "shared:finding:b|Y": "r2"}
    assert deletions_of.forget_gone(ids, set()) == 0 and ids == {}
