# SPDX-License-Identifier: Apache-2.0

"""#4213: open CVE cases stored before #3949 / #3954 take the label and per-line fixes of their signals.

Both fixes corrected a case only when a new signal joined it. A KEV patch case opened before them
kept the outlier product of one ``has`` relation as its label and one collapsed fix
(``{"Node.js": "26.12.1"}``), so an asset fixed on 24.22.1 read below the fix and the case could
never close. The sweep's repair pass replays both rules over the signals already attached.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.ctem.assets import case_versions as versions
from app.services.ctem.cases import cve_case_repair

NOW = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
CVE = "CVE-2025-66666"
OUTLIER = "Acme Archive Viewer"
NODE_REFS = [f"cpe:2.3:a:nodejs:node.js:{v}:*:*:*:*:*:*:*" for v in ("22.1.0", "24.0.0", "26.0.0")]
LINES = ["22.23.4", "24.22.1", "26.12.1"]


def _listener_signal(case_id: uuid.UUID) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        case_id=case_id,
        trigger_path="new_vulnerability",
        subject_kind="vulnerability",
        subject_ref=CVE,
        subject_label=CVE,
        evidence={"cve": CVE, "kev": True, "software": [OUTLIER], "event": "relationship:has"},
        decision={"outcome": "case", "reconcile": {"products": ["Node.js"], "cve_software": NODE_REFS}},
    )


def _fixes_signal(case_id: uuid.UUID) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        case_id=case_id,
        trigger_path="new_vulnerability",
        subject_kind="vulnerability",
        subject_ref=CVE,
        subject_label=CVE,
        evidence={"cve": CVE, "fixes": [{"product": "Node.js", "fixed_version": v} for v in LINES]},
        decision={"outcome": "case"},
    )


def _case(**kw: Any) -> CtemCase:
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        vertical="cyber",
        title=f"Patch {CVE} on {OUTLIER}",
        remediation_kind="patch",
        trigger_path="new_vulnerability",
        state="new",
        product_label=OUTLIER,
        fixed_version="26.12.1",
        fixed_versions={"Node.js": "26.12.1"},
        created_at=NOW,
    )
    base.update(kw)
    return CtemCase(**base)


class _Session:
    """The repair's reads in order: the open CVE cases, then their attached signals."""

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


@pytest.fixture(autouse=True)
def no_cursor(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    written: list[tuple[str, str]] = []

    async def read(_vertical: str) -> None:
        return None

    async def write(vertical: str, value: str, _seconds: int) -> None:
        written.append((vertical, value))

    monkeypatch.setattr(cve_case_repair, "_cve_repair_cursor", read)
    monkeypatch.setattr(cve_case_repair, "_write_cve_repair_cursor", write)
    return written


def _row(version: str, asset: str) -> dict[str, Any]:
    return {
        "vendor": "Node.js",
        "product": "Node.js",
        "version": version,
        "asset_ids": [asset],
        "sources": ["defender"],
    }


@pytest.mark.asyncio
async def test_one_pass_relabels_the_case_and_keeps_one_fix_per_line() -> None:
    case = _case()
    db = _Session([case], [_listener_signal(case.id), _fixes_signal(case.id)])
    assert await cve_case_repair.repair_cve_cases(db, now=NOW) == 1  # type: ignore[arg-type]
    assert case.product_label == "Node.js"
    assert case.fixed_versions == {"Node.js": LINES}
    assert case.fixed_version is None
    assert case.title == f"Patch {CVE} on Node.js"
    [note] = db.notes()
    assert note.reason == cve_case_repair.CVE_REPAIR_REASON == "repair #4213"
    assert note.from_value is not None and OUTLIER in note.from_value and "26.12.1" in note.from_value
    assert note.to_value is not None and note.to_value.startswith("Node.js:") and "24.22.1" in note.to_value
    # The inventory re-test now reads each asset against its own line.
    assert versions.patch_products(case) == [("Node.js", LINES)]
    answer = versions.running_versions(
        [_row("24.22.1", "a"), _row("24.20.0", "b")],
        product_label="Node.js",
        fixed_version=None,
        fixed_lines=LINES,
        platform_neutral=True,
    )
    assert answer is not None
    status = {r["version"]: r["status"] for r in answer["versions"]}
    assert status == {"24.22.1": "fixed", "24.20.0": "below_fixed"}


@pytest.mark.asyncio
async def test_a_second_pass_changes_nothing_and_writes_no_note() -> None:
    case = _case()
    signals = [_listener_signal(case.id), _fixes_signal(case.id)]
    assert await cve_case_repair.repair_cve_cases(_Session([case], signals), now=NOW) == 1  # type: ignore[arg-type]
    again = _Session([case], signals)
    assert await cve_case_repair.repair_cve_cases(again, now=NOW) == 0  # type: ignore[arg-type]
    assert again.notes() == []
    assert case.product_label == "Node.js" and case.fixed_versions == {"Node.js": LINES}


@pytest.mark.asyncio
async def test_a_case_whose_label_is_in_its_fix_map_is_untouched() -> None:
    case = _case(product_label="Node.js", title=f"Patch {CVE}", fixed_versions={"Node.js": LINES}, fixed_version=None)
    db = _Session([case], [_listener_signal(case.id), _fixes_signal(case.id)])
    assert await cve_case_repair.repair_cve_cases(db, now=NOW) == 0  # type: ignore[arg-type]
    assert db.notes() == [] and case.title == f"Patch {CVE}"


def test_an_upgrade_case_is_never_repaired() -> None:
    case = _case(remediation_kind="upgrade", fixed_versions={})
    assert cve_case_repair.repaired_cve_case(case, [_listener_signal(case.id), _fixes_signal(case.id)]) is None
    assert case.product_label == OUTLIER and case.fixed_versions == {}


def test_a_case_without_a_signal_offering_fixes_keeps_its_label_off_the_fix_map() -> None:
    # The fix map names another product and no signal resolves Node.js: nothing to replace.
    case = _case(fixed_versions={OUTLIER: "2.0"}, fixed_version="2.0")
    assert cve_case_repair.repaired_cve_case(case, [_listener_signal(case.id)]) is None
    assert case.product_label == OUTLIER


@pytest.mark.asyncio
async def test_a_full_scan_marks_the_cursor_done_and_a_full_batch_keeps_its_place(
    no_cursor: list[tuple[str, str]],
) -> None:
    await cve_case_repair.repair_cve_cases(_Session([], []), now=NOW)  # type: ignore[arg-type]
    assert no_cursor[-1] == ("cyber", "done")
    first, second = _case(), _case()
    await cve_case_repair.repair_cve_cases(_Session([first, second], []), now=NOW, batch=2)  # type: ignore[arg-type]
    assert no_cursor[-1] == ("cyber", f"{second.created_at.isoformat()}|{second.id}")


@pytest.mark.asyncio
async def test_a_done_cursor_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def done(_vertical: str) -> str:
        return "done"

    monkeypatch.setattr(cve_case_repair, "_cve_repair_cursor", done)
    db = _Session([_case()], [])
    assert await cve_case_repair.repair_cve_cases(db, now=NOW) == 0  # type: ignore[arg-type]
    assert db.calls == 0


@pytest.mark.asyncio
async def test_the_repair_reads_open_cve_cases_oldest_first() -> None:
    from sqlalchemy.dialects import postgresql

    class _Capture(_Session):
        def __init__(self) -> None:
            super().__init__([], [])
            self.statements: list[Any] = []

        async def execute(self, statement: object) -> Any:
            self.statements.append(statement)
            return await super().execute(statement)

    db = _Capture()
    await cve_case_repair.repair_cve_cases(db, now=NOW)  # type: ignore[arg-type]
    sql = str(db.statements[0].compile(dialect=postgresql.dialect()))  # type: ignore[no-untyped-call]
    assert "ORDER BY ctem_cases.created_at, ctem_cases.id" in sql
    assert "ctem_cases.remediation_kind !=" in sql and "ctem_cases.trigger_path =" in sql
