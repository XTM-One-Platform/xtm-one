# SPDX-License-Identifier: Apache-2.0

"""#6739 on PostgreSQL: an open case keeps a device until its source says it is gone, or the device is checked.

The world of #6685 and #6728. Every sighting goes through ``record_signal`` and the case it opens or joins through
``open_from_signal``, the gate's verdict given.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import delete, select

from app.integrations.providers.aikido import deliveries as aikido
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization_asset import OrganizationAsset, OrganizationAssetSoftware
from app.services.ctem.assets.settled_devices import named_devices
from app.services.ctem.cases import signal_record
from app.services.ctem.cases.case_unaffected_close import close_unaffected_patch_cases
from app.services.ctem.scoping import advisory_members
from app.services.ctem.signals import open_devices as opened
from app.services.ctem.signals import signal_listeners as listeners
from app.services.ctem.signals import signal_refused as refused
from app.services.ctem.signals import signals
from tests import test_ctem_member_devices_6728_postgres as members
from tests import test_ctem_settled_devices_6685_postgres as base

pytestmark = pytest.mark.integration

CVE, NOW = base.CVE, base.NOW
world = base.world
_sight = members._sight
FIX = {"fixes": [{"product": "agent", "fixed_version": "1.4.0"}]}
WHOLE: dict[str, Any] = {"source_external_id": "finding-1", "whole_device_list": True}


async def _case(world: Any) -> dict[str, list[str]]:
    """The devices each open signal of the one open case names, by signal."""
    async with world.sessions() as session:
        cases = (await session.execute(select(CtemCase))).scalars().all()
        assert len(cases) == 1 and cases[0].state not in members.CLOSED
        rows = await session.execute(
            select(CtemSignal)
            .join(CtemCaseIssue, CtemCaseIssue.external_id == CtemSignal.id.cast(CtemCaseIssue.external_id.type))
            .where(CtemCaseIssue.case_id == cases[0].id, CtemCaseIssue.open.is_(True))
        )
        return {str(s.id): list(s.evidence.get("assets") or []) for s in rows.scalars()}


async def _held(world: Any) -> list[str]:
    return sorted(name for names in (await _case(world)).values() for name in names)


async def _notes(world: Any) -> list[str]:
    async with world.sessions() as session:
        found = await session.execute(select(CtemCaseEvent.reason).where(CtemCaseEvent.kind == "note"))
        return [str(reason) for reason in found.scalars()]


# ── 1: a source that names one device per sighting ───────────────────────


async def test_the_open_case_keeps_both_devices(world: Any) -> None:
    first = await _sight(world, "srv-a")
    second = await _sight(world, "lap-b")
    assert second.id != first.id and second.case_id == first.case_id
    assert await _case(world) == {str(first.id): ["srv-a"], str(second.id): ["lap-b"]}
    count = await world.count(CtemSignal)
    for host, expected in (("srv-a", first), ("lap-b", second), ("LAP-B.corp.example", second), ("srv-a", first)):
        assert (await _sight(world, host)).id == expected.id
    assert await _held(world) == ["lap-b", "srv-a"]
    assert await world.count(CtemSignal) == count and await _notes(world) == []


async def test_each_new_device_has_one_signal(world: Any) -> None:
    ids = {host: (await _sight(world, host)).id for host in ("srv-a", "lap-b", "lap-c", "lap-d")}
    assert len(set(ids.values())) == 4
    for host in ("lap-d", "lap-b", "lap-c", "srv-a"):
        assert (await _sight(world, host)).id == ids[host]
    # A device beside known ones: it alone is new.
    fresh = await _sight(world, "lap-b", "not-in-inventory")
    assert fresh.id not in ids.values() and fresh.evidence["assets"] == ["not-in-inventory"]
    assert await _held(world) == ["lap-b", "lap-c", "lap-d", "not-in-inventory", "srv-a"]


async def test_a_shorter_list_or_none_takes_no_device(world: Any) -> None:
    row = await _sight(world, "srv-a", "lap-b", evidence={"running_version": "1.2.0", "fixed_version": "1.4.0"})
    for hosts in (("srv-a",), ()):
        again = await _sight(world, *hosts, evidence={"running_version": "1.4.0", "fixed_version": "1.4.0"})
        assert again.id == row.id and again.evidence["assets"] == ["srv-a", "lap-b"]
    # What runs on one of the two is not what runs on both.
    assert (await _sight(world, "lap-b")).evidence["running_version"] == "1.4.0"


async def test_a_claim_worded_differently_keeps_the_device(world: Any) -> None:
    """An agent that writes a new summary with another device: neither is lost."""

    async def claim(host: str, summary: str) -> CtemSignal:
        async with world.sessions() as session:
            row, _ = await signal_record.record_signal(
                session,
                organization_id=world.org,
                signal=signals.SignalInput(
                    trigger_path="new_vulnerability",
                    source_provider="manual",
                    subject_kind="vulnerability",
                    subject_ref=CVE,
                    evidence={"cve_id": CVE, "assets": [host], "summary": summary},
                ),
                recorded_via="tool",
                recorded_by="agent",
                now=NOW,
            )
            await base._confirm(session, row)
            from app.services.ctem.cases import case_open

            if row.case_id is None:
                await case_open.open_from_signal(session, row, now=NOW)
            await session.commit()
            found: CtemSignal = row
            return found

    first, second = await claim("srv-a", "Seen on the server."), await claim("lap-b", "Seen on the laptop.")
    assert first.id != second.id and await _held(world) == ["lap-b", "srv-a"]


async def test_names_are_compared_as_written_when_the_inventory_cannot_be_read(world: Any) -> None:
    first = await _sight(world, "srv-a")
    second = await _sight(world, "lap-b")
    world.unreadable = True
    assert (await _sight(world, "lap-b")).id == second.id and (await _sight(world, "srv-a")).id == first.id
    assert await _held(world) == ["lap-b", "srv-a"]


# ── 2: a source that sends its whole list ───────────────────────────────


async def test_a_whole_list_drops_the_device_it_no_longer_names(world: Any) -> None:
    row = await _sight(world, "srv-a", "lap-b", **WHOLE)
    async with world.sessions() as session:
        stored = await session.get(CtemSignal, row.id)
        assert stored is not None
        hop = {"asset": "LAP-B.corp.example", "source": "manual"}
        reconcile = {"assets": ["srv-a", "LAP-B.corp.example"], "unmatched_assets": [], "primary_assets": [hop]}
        stored.decision = {**stored.decision, "reconcile": reconcile, "scope": {"sources": [{"chain": [hop]}]}}
        await session.commit()
    again = await _sight(world, "srv-a", **WHOLE)
    assert again.id == row.id and again.evidence["assets"] == ["srv-a"]
    devices = named_devices(again.subject_kind, again.subject_ref, again.evidence, again.decision)
    assert devices.names == ("srv-a",)
    assert await _notes(world) == [
        f"OpenCTI no longer lists lap-b for {CVE}. This finding no longer counts it.",
    ]
    await _sight(world, "srv-a", **WHOLE)
    assert len(await _notes(world)) == 1


@pytest.mark.parametrize("later", [("srv-a", "LAP-B.corp.example"), ("lap-c", "lap-b", "srv-a")])
async def test_a_whole_list_that_drops_nothing_leaves_no_note(world: Any, later: tuple[str, ...]) -> None:
    row = await _sight(world, "srv-a", "lap-b", **WHOLE)
    again = await _sight(world, *later, **WHOLE)
    assert again.id == row.id and again.evidence["assets"] == list(later) and await _notes(world) == []


async def test_a_whole_list_drops_nothing_until_the_inventory_can_be_read(world: Any) -> None:
    await _sight(world, "srv-a", "lap-b", **WHOLE)
    world.unreadable = True
    assert (await _sight(world, "srv-a", "lap-c", **WHOLE)).evidence["assets"] == ["srv-a", "lap-b", "lap-c"]
    assert await _notes(world) == []
    world.unreadable = False
    assert (await _sight(world, "srv-a", "lap-c", **WHOLE)).evidence["assets"] == ["srv-a", "lap-c"]
    assert len(await _notes(world)) == 1


# ── 3: the case does not close while a device was never fixed ─────────────


async def _reads(world: Any, versions: dict[str, str]) -> None:
    """The inventory reads ``agent`` at these versions, by the start of the asset name."""
    async with world.sessions() as session:
        for name, version in versions.items():
            asset = await session.scalar(select(OrganizationAsset).where(OrganizationAsset.name_key.startswith(name)))
            assert asset is not None
            await session.execute(
                delete(OrganizationAssetSoftware).where(OrganizationAssetSoftware.asset_id == asset.id)
            )
            session.add(
                OrganizationAssetSoftware(
                    organization_id=world.org,
                    asset_id=asset.id,
                    vendor="acme",
                    vendor_key="acme",
                    product="agent",
                    product_key="agent",
                    version=version,
                    sources=["scanner"],
                    last_seen_at=NOW,
                )
            )
        await session.commit()


async def _close(world: Any) -> int:
    async with world.sessions() as session:
        closed: int = await close_unaffected_patch_cases(session, now=NOW)
        await session.commit()
        return closed


async def _matched(world: Any, host: str, **evidence: Any) -> CtemSignal:
    """A sighting on *host*, which the gate matches to the inventory when it first decides the signal."""
    row = await _sight(world, host, evidence={**FIX, **evidence})
    async with world.sessions() as session:
        stored = await session.get(CtemSignal, row.id)
        assert stored is not None
        if "reconcile" not in stored.decision:
            stored.decision = {**stored.decision, "reconcile": {"assets": [host], "unmatched_assets": []}}
            await session.commit()
    return row


async def test_the_case_closes_only_once_every_device_is_fixed(world: Any) -> None:
    """The source reads 1.2.0 on ``lap-c``, where the inventory does not see the product. The case read the devices of
    its one gate decision, ``srv-a``, so it closed on ``srv-a`` alone and ``lap-c`` was never fixed."""
    await _reads(world, {"srv-a": "1.4.0"})
    await _matched(world, "srv-a")
    await _matched(world, "lap-c", running_version="1.2.0")
    assert await _close(world) == 0
    assert await _held(world) == ["lap-c", "srv-a"]
    await _reads(world, {"lap-c": "1.4.0"})
    assert await _close(world) == 1


async def test_two_devices_the_inventory_lacks_stay_two_members(world: Any) -> None:
    """Two findings of one source on one flaw: folding them took the first device from the case."""
    for number, host in enumerate(("unknown-1", "unknown-2")):
        await _sight(world, host, source_external_id=f"finding-{number}")
    assert await _held(world) == ["unknown-1", "unknown-2"]


# ── the parts ───────────────────────────────────────────────────────────


def test_a_member_is_the_same_only_on_the_same_devices() -> None:
    def signal(*names: str, reconcile: dict[str, Any] | None = None) -> CtemSignal:
        return CtemSignal(
            subject_kind="vulnerability",
            subject_ref=CVE,
            evidence={"assets": list(names)},
            decision={"reconcile": reconcile} if reconcile is not None else {},
        )

    assert advisory_members.unmatched_devices(signal("A")) == advisory_members.unmatched_devices(signal("a")) == {"a"}
    # The inventory matched them: the identity compares the assets, whatever each source writes.
    assert (
        advisory_members.unmatched_devices(signal("lap-b", reconcile={"assets": ["LAP-B.corp.example"]})) == frozenset()
    )
    assert advisory_members.unmatched_devices(signal("x", reconcile={"assets": [], "unmatched_assets": ["x"]})) == {"x"}
    # A device id settles the device (#6688): the name it goes by never sets two of its signals apart.
    known = [signal("id-1", name, reconcile={"unmatched_assets": [name]}) for name in ("lap-b", "lap-b-old")]
    for row in known:
        row.source_provider, row.source_external_id = "crowdstrike", "id-1:finding"
        row.evidence = {**row.evidence, "cve_id": CVE}
    held = [(advisory_members.member_identity(row, {}), advisory_members.unmatched_devices(row)) for row in known]
    assert held[0] == held[1] == (("crowdstrike", (CVE,), ("device:id-1",)), frozenset())


def test_the_running_versions_of_a_sighting_of_some_devices_are_not_taken() -> None:
    fixes = [{"product": "agent", "fixed_version": "1.4.0", "running_versions": ["1.4.0"]}]
    merged = {"running_version": "1.4.0", "version_basis": "read", "fixed_version": "1.4.0", "fixes": fixes}
    kept = opened.keep_running_versions({"running_version": "1.2.0"}, merged)
    assert kept["running_version"] == "1.2.0" and kept["fixed_version"] == "1.4.0" and "version_basis" not in kept
    assert "running_versions" not in kept["fixes"][0]
    assert opened.keep_running_versions({"fixes": [1]}, merged)["fixes"] == [1]


def test_a_note_names_a_bounded_number_of_devices() -> None:
    text = opened.gone_text("openaev", CVE, [f"h{n}" for n in range(25)])
    assert text.startswith("OpenAEV no longer lists h0, ") and "h19 and 5 more for" in text and "counts them" in text


def test_the_replay_of_a_refused_signal_keeps_what_it_said_of_its_list() -> None:
    import json

    for whole in (True, False):
        signal = signals.SignalInput("new_vulnerability", "wiz", "vulnerability", CVE, whole_device_list=whole)
        entry = json.loads(refused._entry(uuid.uuid4(), signal, "listener", "system"))
        assert refused._input(entry["signal"]).whole_device_list is whole
    assert refused._input({}).whole_device_list is False


@pytest.mark.parametrize(("key", "several"), [("issue_id", False), ("issue_group_id", True)])
def test_a_delivery_of_a_group_of_issues_is_no_whole_list(key: str, several: bool) -> None:
    row = next(r for r in listeners.LISTENERS if r.provider == "aikido" and "scan" not in r.object_types)
    kind = row.object_types[0] if row.object_types else "open_source"
    body = {key: 7, "type": kind, "code_repo_name": "org/app", "affected_package": "lib"}
    fields = aikido.signal(row, {"event_type": "issue.open.created", "payload": body})
    assert fields is not None and fields["one_of_several"] is several
