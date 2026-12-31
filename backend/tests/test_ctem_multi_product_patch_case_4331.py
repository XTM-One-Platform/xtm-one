# SPDX-License-Identifier: Apache-2.0

"""#4331: a multi-product CVE patch case keeps one fix per affected product, sets apart members
running no affected product, and shows the age of the version read.

A Chromium CVE fixed in Microsoft Edge and Google Chrome opened from a signal naming Edge only kept
``{"Microsoft Edge": ...}``: Chrome devices below their fix read "Product not seen", the case could
never close on Chrome, and members running neither product counted in the asset total and the ticket.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.opencti import cve_reads
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.ctem.assets import case_versions as versions
from app.services.ctem.assets import inventory_rows, signal_facts
from app.services.ctem.cases import case_fixes, product_fix_repair, product_labels
from app.services.ctem.scoping import case_fix, fix_resolution
from app.services.ctem.ticketing import ticketing as ctem_ticketing

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
CVE = "CVE-2026-13579"
EDGE, CHROME = "Microsoft Edge", "Google Chrome"
EDGE_FIX, CHROME_FIX = "157.0.4341.57", "157.0.8103.50"
OPENCTI = {CVE: [{"product": EDGE, "fixed_version": EDGE_FIX}, {"product": CHROME, "fixed_version": CHROME_FIX}]}


def _signal(case_id: uuid.UUID, fixes: list[dict[str, str]] | None = None) -> SimpleNamespace:
    evidence: dict[str, Any] = {"cve": CVE}
    if fixes is not None:
        evidence["fixes"] = fixes
    return SimpleNamespace(
        id=uuid.uuid4(),
        case_id=case_id,
        trigger_path="new_vulnerability",
        subject_kind="vulnerability",
        subject_ref=CVE,
        subject_label=CVE,
        evidence=evidence,
        decision={"outcome": "case"},
    )


def _case(**kw: Any) -> CtemCase:
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        vertical="cyber",
        title=f"Patch {CVE} on {EDGE}",
        remediation_kind="patch",
        trigger_path="new_vulnerability",
        state="new",
        product_label=EDGE,
        fixed_version=EDGE_FIX,
        fixed_versions={EDGE: EDGE_FIX},
        created_at=NOW,
    )
    base.update(kw)
    return CtemCase(**base)


def test_opencti_remediating_software_is_read_per_cve_and_product() -> None:
    relations = [
        {"from": {"name": "Microsoft Edge", "version": EDGE_FIX}, "to": {"name": CVE.lower()}},
        {"from": {"name": f"Google Chrome {CHROME_FIX}", "version": ""}, "to": {"name": CVE}},
        {"from": {"name": "Google Chrome", "version": CHROME_FIX}, "to": {"name": CVE}},
        {"from": {"name": "No version", "version": ""}, "to": {"name": CVE}},
    ]
    assert cve_reads.product_fixes(relations) == OPENCTI


def test_acceptance_1_the_case_takes_every_product_opencti_fixes_and_reads_b_below_its_fix() -> None:
    case = _case()
    change = product_fix_repair.repaired_product_fixes(
        case, [_signal(case.id, [{"product": EDGE, "fixed_version": EDGE_FIX}])], OPENCTI
    )
    assert change is not None
    assert case.fixed_versions == {EDGE: EDGE_FIX, CHROME: CHROME_FIX}
    assert case.fixed_version is None
    # The label and the title name every product, so they agree with the map.
    assert case.product_label == f"{EDGE}, {CHROME}"
    assert case.title == f"Patch {CVE} on {EDGE}, {CHROME}"
    assert versions.patch_products(case) == [(CHROME, CHROME_FIX), (EDGE, EDGE_FIX)]
    # Each product is read against its own fix: a Chrome device below 157.0.8103.50 is below_fixed.
    chrome = versions.running_versions(
        [
            {
                "vendor": "Google",
                "product": "Chrome",
                "version": "156.0.7000.1",
                "asset_ids": ["mac-1"],
                "sources": ["intune"],
            }
        ],
        product_label=CHROME,
        fixed_version=CHROME_FIX,
        with_devices=True,
        platform_neutral=True,
    )
    assert chrome is not None and chrome["devices"]["mac-1"]["status"] == "below_fixed"
    merged = versions.merge_product_answers([(CHROME, CHROME_FIX, chrome), (EDGE, EDGE_FIX, None)], with_devices=True)
    assert merged is not None and merged["assets_below_fixed"] == 1


def test_a_joining_signal_naming_a_new_product_adds_its_fix() -> None:
    held = {EDGE: EDGE_FIX}
    offered = fix_resolution.with_product_fixes(
        case_fix.CaseFix(key="", kind="patch", title=""), {"fixes": [{"product": CHROME, "fixed_version": CHROME_FIX}]}
    ).fixed_versions
    merged = case_fixes.merged_product_fixes(held, offered)
    assert merged == {EDGE: EDGE_FIX, CHROME: CHROME_FIX}
    assert product_labels.products_label(merged, EDGE) == f"{EDGE}, {CHROME}"
    assert not case_fixes.shares_one_fix(merged)


def test_a_listed_label_is_never_replaced_by_one_of_its_products() -> None:
    case = _case(product_label=f"{EDGE}, {CHROME}", fixed_versions={EDGE: EDGE_FIX, CHROME: CHROME_FIX})
    assert not product_labels.replaces_label(case, CHROME)


def test_the_fix_map_stays_bounded() -> None:
    many = {
        CVE: [{"product": f"Product {i}", "fixed_version": f"{i}.0"} for i in range(signal_facts.MAX_FIXED_PLATFORMS)]
    }
    fixes = case_fixes.case_product_fixes({EDGE: EDGE_FIX}, [_signal(uuid.uuid4())], many)
    assert len(fixes) == signal_facts.MAX_FIXED_PLATFORMS
    assert EDGE in fixes  # the product the case holds is never dropped


def _row(name: str, **kw: Any) -> dict[str, Any]:
    return {"name": name, "issue_count": 1, "open_issue_count": 1, "kev": True, "max_cvss": 8.8, **kw}


def test_acceptance_2_a_member_running_neither_product_is_set_apart_and_out_of_the_counts() -> None:
    answer = {
        "version_source": "inventory",
        "assets": [
            _row("mac-1", asset_id="a1", in_inventory=True, product_read=True, status="below_fixed"),
            _row("pc-2", asset_id="a2", in_inventory=True, product_read=False),
            _row("pc-3", asset_id="a3", in_inventory=True, product_read=True, status="fixed"),
            _row("ghost", in_inventory=False, product_read=False),
        ],
        "asset_count": 4,
    }
    versions.exposed_first(answer)
    versions.set_apart_unaffected(answer)
    by_name = {a["name"]: a for a in answer["assets"]}
    assert by_name["pc-2"]["affected"] is False and by_name["pc-2"]["apart_reason"] == versions.APART_PRODUCT_NOT_SEEN
    # Not in the inventory: doubt counts as exposure.
    assert by_name["ghost"]["affected"] is True
    assert answer["not_affected_count"] == 1
    assert answer["exposed_count"] == 2  # mac-1 and ghost
    assert [a["name"] for a in answer["assets"]] == ["mac-1", "ghost", "pc-2", "pc-3"]
    # The ticket lists the same affected set: the device read below the fix, never the member set apart.
    devices = {"devices": {"a1": {"status": "below_fixed"}, "a3": {"status": "fixed"}}}
    assert versions.exposed_device_ids(devices) == ["a1"]
    draft = ctem_ticketing.draft_of(
        _case(severity="P1", sla_due_at=None),
        SimpleNamespace(priority_map={}, labels=[]),
        assets=(["mac-1"], 0),
        provider="jira",
    )
    assert f"{ctem_ticketing.ASSETS_SECTION_HEADING}\n\n- mac-1\n" in draft.description
    assert "pc-2" not in draft.description


def test_the_set_apart_note_is_written_once_per_change() -> None:
    assert product_fix_repair.set_apart_note(["pc-2", "PC-1"], None) == "PC-1, pc-2"
    assert product_fix_repair.set_apart_note(["pc-2", "PC-1"], "PC-1, pc-2") is None
    assert product_fix_repair.set_apart_note([], None) is None
    assert product_fix_repair.set_apart_note([], "pc-2") == "none"


def test_acceptance_3_a_row_shows_the_source_and_date_of_a_15_day_old_reading() -> None:
    old = NOW - timedelta(days=15)
    newer = NOW - timedelta(days=1)
    rows = [
        {
            "name": "mac-1",
            "display": "MAC-1",
            "asset_id": "a1",
            "vendor": "Google",
            "product": "Chrome",
            "version": "156.0.7000.1",
            "sources": ["intune"],
            "last_seen": old,
            "platform": None,
            "raw_product": None,
        },
    ]
    states = inventory_rows.patch_product_states(CHROME, CHROME_FIX, rows)
    assert states["mac-1"]["reading"] == {"sources": ["intune"], "synced_at": old.isoformat()}
    # Two sources disagree: the newest wins, the older one is named for the tooltip.
    rows.append({**rows[0], "version": CHROME_FIX, "sources": ["defender"], "last_seen": newer})
    states = inventory_rows.patch_product_states(CHROME, CHROME_FIX, rows)
    assert states["mac-1"]["reading"]["sources"] == ["defender"]
    assert states["mac-1"]["seen"]["status"] == "fixed"
    assert states["mac-1"]["older"] == [
        {"sources": ["intune"], "synced_at": old.isoformat(), "versions": ["156.0.7000.1"]}
    ]


@pytest.mark.asyncio
async def test_a_row_with_no_product_reading_shows_when_each_source_last_saw_the_asset() -> None:
    asset_id = uuid.uuid4()
    seen = NOW - timedelta(days=15)

    class _Db:
        def begin_nested(self) -> Any:
            class _Nested:
                async def __aenter__(self) -> None:
                    return None

                async def __aexit__(self, *_a: object) -> bool:
                    return False

            return _Nested()

        async def execute(self, _statement: object) -> Any:
            return SimpleNamespace(all=lambda: [(asset_id, "intune", seen), (asset_id, "defender", NOW)])

    rows = [
        {"name": "mac-1", "asset_id": str(asset_id)},
        {"name": "read", "asset_id": str(asset_id), "version_reading": {}},
    ]
    rows[1]["version_reading"] = {"sources": ["intune"], "synced_at": NOW.isoformat()}
    await versions.with_asset_last_seen(_Db(), rows)  # type: ignore[arg-type]
    assert rows[0]["asset_seen"] == [
        {"source": "defender", "seen_at": NOW.isoformat()},
        {"source": "intune", "seen_at": seen.isoformat()},
    ]
    assert "asset_seen" not in rows[1]


class _Session:
    """The pass's reads in order: the open patch cases, then their attached signals."""

    def __init__(self, cases: list[CtemCase], signals: list[SimpleNamespace]) -> None:
        self.cases, self.signals = cases, signals
        self.added: list[object] = []
        self.calls = 0

    def add(self, row: object) -> None:
        self.added.append(row)

    async def execute(self, _statement: object) -> Any:
        self.calls += 1
        rows = self.cases if self.calls % 2 == 1 else self.signals
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: list(rows)))

    def notes(self) -> list[CtemCaseEvent]:
        return [r for r in self.added if isinstance(r, CtemCaseEvent) and r.kind == "note"]


@pytest.fixture
def pass_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_cursor(_vertical: str) -> None:
        return None

    async def keep(_vertical: str, _value: str, _seconds: int) -> None:
        return None

    async def opencti(_db: object, _cves: list[str]) -> dict[str, Any]:
        return OPENCTI

    async def no_set_apart(*_a: object, **_k: object) -> int:
        return 0

    monkeypatch.setattr(product_fix_repair, "_product_fix_cursor", no_cursor)
    monkeypatch.setattr(product_fix_repair, "_write_product_fix_cursor", keep)
    monkeypatch.setattr(product_fix_repair, "_opencti_product_fixes", opencti)
    monkeypatch.setattr(product_fix_repair, "_record_all_set_apart", no_set_apart)


@pytest.mark.asyncio
@pytest.mark.usefixtures("pass_reads")
async def test_acceptance_4_the_repair_pass_corrects_an_open_case_once_and_a_second_run_changes_nothing() -> None:
    case = _case()
    signals = [_signal(case.id, [{"product": EDGE, "fixed_version": EDGE_FIX}])]
    first = _Session([case], signals)
    assert await product_fix_repair.repair_product_fixes(first, now=NOW) == 1  # type: ignore[arg-type]
    [note] = first.notes()
    assert note.reason == product_fix_repair.PRODUCT_FIX_REASON
    assert note.to_value is not None and CHROME_FIX in note.to_value
    again = _Session([case], signals)
    assert await product_fix_repair.repair_product_fixes(again, now=NOW) == 0  # type: ignore[arg-type]
    assert again.notes() == []
    assert case.fixed_versions == {EDGE: EDGE_FIX, CHROME: CHROME_FIX}


def test_an_upgrade_case_is_never_read_by_the_pass() -> None:
    case = _case(remediation_kind="upgrade", fixed_versions={})
    assert product_fix_repair.repaired_product_fixes(case, [_signal(case.id)], OPENCTI) is None
    assert case.fixed_versions == {}
