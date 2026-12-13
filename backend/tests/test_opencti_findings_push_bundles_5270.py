# SPDX-License-Identifier: Apache-2.0

"""The OpenCTI findings push in small, self-contained bundles, retried and counted per bundle (#5270).

On ctem.one every 5,000-object bundle timed out after the 30 s read timeout, the whole run counted as rejected
and the card sent the administrator to the Base URL and token.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import exposure_distribution as distribution
from app.services.inventory import outbound_opencti as cti
from app.services.organization import profile as oc

ON = {cti.PUSH_FINDINGS_FILTER: True}
TIMEOUT = (
    "Error: OpenCTI request timed out while trying to execute GraphQL operation 'XtmStixBundlePush'. "
    "The service may be slow or overloaded."
)


def _hosts(n: int) -> list[dict[str, Any]]:
    return [{"name": f"host-{i:03d}", "category": "host", "criticality": "high"} for i in range(n)]


def _finding(asset: str, key: str, source: str = "aikido") -> dict[str, Any]:
    return {
        "asset_key": asset,
        "finding_key": key,
        "identity_keys": [],
        "state": "open",
        "kind": "vulnerability",
        "title": f"{key} on {asset}",
        "source_provider": source,
        "source_link": "https://example.test/finding",
    }


def _plan(findings: list[dict[str, Any]], hosts: int) -> tuple[Any, dict[str, str]]:
    ids: dict[str, str] = {}
    profile = oc.parse_profile({"name": "Acme", "assets_exposure": _hosts(hosts)})
    plan = cti.plan_opencti_outbound(profile, {}, {}, ids, ON)
    selected = cti.selected_asset_names(profile, ON)
    return cti.plan_opencti_findings(plan, findings, selected, {}, ids, ON), ids


def _many(hosts: int, per_host: int) -> list[dict[str, Any]]:
    return [
        _finding(f"host-{h:03d}", f"CVE-2024-{1000 + c}", "defender" if c % 2 else "aikido")
        for h in range(hosts)
        for c in range(per_host)
    ]


def _refs(obj: dict[str, Any]) -> list[str]:
    refs = [obj.get("created_by_ref"), obj.get("source_ref"), obj.get("target_ref"), *(obj.get("object_refs") or [])]
    return [str(r) for r in refs if r]


def test_bundles_are_small_and_self_contained() -> None:
    plan, ids = _plan(_many(40, 20), hosts=40)
    upserts, _, _ = cti.build_bundle_objects(plan, ids, {})
    every = {o["id"] for o in upserts}
    out = cti.bundles(upserts)
    assert len(out) > 1
    seen: set[str] = set()
    for bundle in out:
        objects = bundle["objects"]
        assert len(objects) <= cti.BUNDLE_SIZE
        assert len(json.dumps(bundle).encode()) <= cti.BUNDLE_MAX_BYTES + 2048
        held = {o["id"] for o in objects}
        assert len(held) == len(objects)  # no object twice in one bundle
        for obj in objects:
            # Every reference to an object of the run is resolved inside the bundle.
            assert all(r in held for r in _refs(obj) if r in every)
        seen |= held
    assert seen == every  # nothing dropped


def test_a_has_travels_with_its_system_and_vulnerability() -> None:
    plan, ids = _plan([_finding("host-000", "CVE-2024-1234")], hosts=1)
    upserts, _, _ = cti.build_bundle_objects(plan, ids, {})
    (bundle,) = cti.bundles(upserts, size=3)  # a unit over the cap is sent whole, alone
    objects = bundle["objects"]
    (has,) = [o for o in objects if o["type"] == "relationship"]
    held = {o["id"] for o in objects}
    assert has["source_ref"] in held and has["target_ref"] in held and has["created_by_ref"] in held
    assert has["source_ref"] == cti.system_stix_id("host-000")
    assert any(o["type"] == "vulnerability" for o in objects)


def test_the_byte_cap_cuts_before_the_count_cap() -> None:
    plan, ids = _plan(_many(10, 10), hosts=10)
    upserts, _, _ = cti.build_bundle_objects(plan, ids, {})
    small = cti.bundles(upserts, size=10_000, max_bytes=20_000)
    assert len(small) > 1
    assert all(len(json.dumps(b["objects"]).encode()) <= 20_000 + 8_000 for b in small)


def test_bundle_ids_are_deterministic() -> None:
    plan, ids = _plan(_many(5, 5), hosts=5)
    upserts, _, _ = cti.build_bundle_objects(plan, dict(ids), {})
    assert cti.bundles(upserts) == cti.bundles(upserts)


class _Gql:
    """Answers workAdd; fails the bundle pushes listed in *fail* (by call number), *times* each."""

    def __init__(self, fail: set[int] | None = None, error: str = TIMEOUT, times: int = 2) -> None:
        self.calls: list[str] = []
        self.pushes = 0
        self.fail = fail or set()
        self.error = error
        self.times = times
        self.failed: dict[int, int] = {}
        self.order: dict[str, int] = {}

    async def __call__(self, query: str, variables: dict[str, Any] | None = None) -> tuple[dict[str, Any], str | None]:
        self.calls.append(query)
        if "workAdd" in query:
            return {"workAdd": {"id": "work_1"}}, None
        bundle = json.loads((variables or {})["bundle"])
        number = self._number(bundle["id"])
        if number in self.fail and self.failed.get(number, 0) < self.times:
            self.failed[number] = self.failed.get(number, 0) + 1
            return {}, self.error
        return {"stixBundlePush": True}, None

    def _number(self, bundle_id: str) -> int:
        return self.order.setdefault(bundle_id, len(self.order))


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cti, "PUSH_RETRY_BACKOFF", 0.0)


async def test_a_timeout_is_retried_once_and_then_succeeds() -> None:
    plan, ids = _plan(_many(2, 2), hosts=2)
    gql = _Gql(fail={0}, times=1)
    ids = await cti._apply(gql, plan, ids, connector="c-1")
    assert sum("stixBundlePush" in q for q in gql.calls) == plan.bundles_total + 1
    assert not plan.error and plan.bundles_failed == 0 and plan.findings_failed == 0


async def test_a_refusal_that_is_no_timeout_is_not_retried() -> None:
    plan, ids = _plan(_many(2, 2), hosts=2)
    gql = _Gql(fail={0}, error="GraphQL error: You are not allowed to do this.", times=5)
    await cti._apply(gql, plan, ids, connector="c-1")
    assert sum("stixBundlePush" in q for q in gql.calls) == plan.bundles_total
    assert plan.error_kind == "other"


async def test_a_failed_bundle_never_stops_the_others_and_is_planned_again() -> None:
    findings = _many(40, 20)
    plan, ids = _plan(findings, hosts=40)
    gql = _Gql(fail={1})
    ids = await cti._apply(gql, plan, ids, connector="c-1")
    assert plan.bundles_total > 2 and plan.bundles_failed == 1
    assert sum("stixBundlePush" in q for q in gql.calls) == plan.bundles_total + 1  # the others all sent
    assert 0 < plan.findings_failed < len(plan.findings)
    assert plan.error_kind == "timeout"
    assert plan.error.startswith(f"OpenCTI: 1 of {plan.bundles_total} bundles failed.")
    assert [e["bundle"] for e in plan.bundle_errors] and "timed out" in plan.bundle_errors[0]["error"]
    # The keys of the lost findings were not kept as sent: the next run plans exactly them again.
    profile = oc.parse_profile({"name": "Acme", "assets_exposure": _hosts(40)})
    current = {v: {"id": v, "standard_id": v} for v in ids.values()}
    again = cti.plan_opencti_outbound(profile, {}, current, dict(ids), ON)
    selected = cti.selected_asset_names(profile, ON)
    again = cti.plan_opencti_findings(again, findings, selected, current, ids, ON)
    assert len(again.findings) == plan.findings_failed


async def test_the_destination_counts_only_the_findings_of_failed_bundles_as_rejected() -> None:
    plan, ids = _plan(_many(40, 20), hosts=40)
    await cti._apply(_Gql(fail={0}), plan, ids, connector="c-1")
    stats = distribution._opencti_stats(plan, ON)
    assert stats is not None
    assert stats.rejected == plan.findings_failed
    assert stats.pushed == len(plan.findings) - plan.findings_failed > 0
    assert stats.error_kind == "timeout" and stats.bundles_failed == 1
    assert stats.volume["objects"] > 0 and stats.volume["bytes"] > 0
    assert stats.volume["by_source"] == {"aikido": 400, "defender": 400}
    block = distribution.distribution_block(stats, None, datetime.now(UTC))
    view = distribution.destination_view(
        SimpleNamespace(id="s", source="opencti", last_result={"distribution": block}, last_run_at=None, filters=ON)
    )
    assert view["error_kind"] == "timeout"
    assert view["bundles_total"] == plan.bundles_total and view["bundles_failed"] == 1
    assert set(view["bundle_errors"][0]) == {"bundle", "error", "at"}


def test_a_failure_before_any_bundle_rejects_the_whole_plan() -> None:
    plan, _ = _plan(_many(2, 2), hosts=2)
    plan.error = "OpenCTI: Error: Could not connect to OpenCTI while trying to execute GraphQL operation 'Me'."
    stats = distribution._opencti_stats(plan, ON)
    assert stats is not None and stats.pushed == 0 and stats.rejected == len(plan.findings)
    assert stats.error_kind == "connection"


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (TIMEOUT, "timeout"),
        (
            "Error: OpenCTI server error (503) while trying to x. The service may be temporarily unavailable.",
            "overload",
        ),
        ("Error: OpenCTI authentication failed — the token may be expired or revoked.", "auth"),
        ("GraphQL error: You must be logged in to do this. (AUTH_REQUIRED)", "auth"),
        ("Error: Could not connect to OpenCTI while trying to x — the service may be unreachable.", "connection"),
        ("GraphQL error: Invalid bundle", "other"),
        ("", ""),
    ],
)
def test_error_kinds(error: str, kind: str) -> None:
    assert cti.error_kind(error) == kind


def test_a_bundle_push_gets_a_longer_timeout_than_a_read() -> None:
    from app.services.organization import opencti as organization_opencti

    assert organization_opencti.PUSH_TIMEOUT > organization_opencti.READ_TIMEOUT
