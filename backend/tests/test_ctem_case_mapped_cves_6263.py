"""The CVE a vendor advisory id maps to is recorded on its case and read like a signal's CVE (#6263).

A scanner that names its finding by its own advisory id (``AIKIDO-...``, ``GHSA-...``) opens a case
with no CVE; the analyst maps the advisory to a CVE OpenCTI knows. Before #6263 nothing could put
that CVE on the case, so its header showed no CVSS, KEV or EPSS. Now ``update_ctem_case`` ``cves``
and the analyst's ``relevance.mapped_cves`` record it as a ``cve_record`` event, the case read adds
it to ``cve_ids`` and the advisory-only signal is enriched from OpenCTI with it; a one-time repair
records the mappings open cases already hold.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.services.builtin_tools.ctem_cases import _cve_rollups
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import case_fold, cve_mappings, mapped_cves, relevance_record
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import cases_source as source
from app.services.ctem.repairs import mapped_cve_repair as repair_of
from app.services.ctem.reporting import cases_view as view_of
from app.services.ctem.scoping import case_relevance
from app.services.ctem.scoping.scope_gate import case_cve_ids

NOW = datetime.now(UTC).replace(microsecond=0)
CVE = "CVE-2026-23128"
ADVISORY = "AIKIDO-2026-231228"
VULNS = [
    {
        "id": "v1",
        "name": CVE,
        "x_opencti_cvss_base_score": 9.8,
        "x_opencti_epss_score": 0.42,
        "x_opencti_cisa_kev": True,
    }
]
MAPPING = {"cve": CVE.lower(), "basis": "alias on the advisory page", "source": "aikido advisory"}


def _case(state: str = "scoping") -> CtemCase:
    return CtemCase(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        vertical="cyber",
        title="Patch the dependency",
        remediation_kind="patch",
        keys=["patch:dep"],
        pinned_issues=[],
        state=state,
        state_since=NOW,
    )


def _db() -> tuple[Any, list[Any]]:
    added: list[Any] = []
    return cast("Any", SimpleNamespace(add=added.append)), added


# --- The write path ----------------------------------------------------------------


def test_an_advisory_id_names_no_cve_by_itself() -> None:
    assert case_cve_ids("pkg", "critical flaw in pkg", {"cve_id": ADVISORY}) == []


def test_mappings_take_cve_ids_only_with_a_basis() -> None:
    assert cve_mappings.cve_mappings([MAPPING, {**MAPPING, "basis": "again"}]) == [
        {"cve": CVE, "basis": "alias on the advisory page", "source": "aikido advisory"}
    ]
    with pytest.raises(rules.CaseRuleError, match="never the advisory id"):
        cve_mappings.cve_mappings([{"cve": ADVISORY, "basis": "scanner id"}])
    with pytest.raises(rules.CaseRuleError, match="never the advisory id"):
        cve_mappings.cve_mappings([{"cve": "GHSA-abcd-efgh-ijkl", "basis": "x"}])
    with pytest.raises(rules.CaseRuleError, match="needs a basis"):
        cve_mappings.cve_mappings([{"cve": CVE}])
    with pytest.raises(rules.CaseRuleError, match="must be a list"):
        cve_mappings.cve_mappings({"cve": CVE})


def test_a_mapping_is_recorded_once_and_read_back() -> None:
    case = _case()
    db, added = _db()
    mappings = cve_mappings.cve_mappings([MAPPING])
    assert mapped_cves.record_mapped_cves(db, case, mappings, actor="agent-1", history=[], now=NOW) == [CVE]
    (event,) = added
    assert event.kind == case_relevance.CVE_RECORD_KIND and event.to_value == CVE
    assert case_relevance.recorded_cves(added) == {"cve_ids": [CVE], "kev_cve_ids": []}
    assert mapped_cves.mapped_cves(event.evidence) == [CVE]
    # A retry, or the repair after the tool, writes nothing more.
    assert mapped_cves.record_mapped_cves(db, case, mappings, actor="agent-1", history=added, now=NOW) == []
    assert len(added) == 1


def test_a_rekey_record_maps_no_advisory() -> None:
    db, added = _db()
    case_fold.note_rekeyed_cves(db, _case(), [CVE], set(), NOW)
    assert mapped_cves.mapped_cves(added[0].evidence) == []
    assert case_relevance.recorded_cves(added)["cve_ids"] == [CVE]


def test_the_analyst_mapping_is_part_of_the_relevance_record() -> None:
    record = relevance_record.relevance_record({"score": 70, "bar": 50, "mapped_cves": [MAPPING]})
    assert record["mapped_cves"] == [{"cve": CVE, "basis": "alias on the advisory page", "source": "aikido advisory"}]
    assert "mapped_cves" not in relevance_record.relevance_record({"score": 70, "bar": 50, "mapped_cves": []})
    with pytest.raises(rules.CaseRuleError, match=r"relevance\.mapped_cves"):
        relevance_record.relevance_record({"score": 70, "bar": 50, "mapped_cves": [{"cve": ADVISORY, "basis": "x"}]})


def test_the_fix_an_advisory_names_is_folded_into_a_patch_case() -> None:
    case = _case()
    case.fixed_versions = {}
    case.fixed_version = None
    db, added = _db()
    mappings = cve_mappings.cve_mappings([{**MAPPING, "product": "acme-lib", "fixed_version": "26.15.1"}])
    assert mappings[0]["product"] == "acme-lib" and mappings[0]["fixed_version"] == "26.15.1"
    assert mapped_cves.record_mapped_fixes(db, case, mappings, actor="agent-1", now=NOW) is True
    assert case.fixed_versions == {"acme-lib": "26.15.1"} and case.fixed_version == "26.15.1"
    assert added[0].kind == "note" and "26.15.1" in added[0].to_value
    # The same fix again changes nothing; an upgrade case is never touched here.
    assert mapped_cves.record_mapped_fixes(db, case, mappings, actor="agent-1", now=NOW) is False
    upgrade = _case()
    upgrade.remediation_kind = "upgrade"
    assert mapped_cves.record_mapped_fixes(db, upgrade, mappings, actor="agent-1", now=NOW) is False
    assert len(added) == 1


def test_a_fix_needs_both_its_product_and_its_version() -> None:
    with pytest.raises(rules.CaseRuleError, match="go together"):
        cve_mappings.cve_mappings([{**MAPPING, "fixed_version": "26.15.1"}])
    assert "product" not in cve_mappings.cve_mappings([MAPPING])[0]


# --- The read --------------------------------------------------------------------------


class _EventsDb:
    def __init__(self, rows: list[tuple[str, str]]) -> None:
        self.rows = rows
        self.queries: list[str] = []

    async def execute(self, query: Any) -> Any:
        self.queries.append(str(query))
        return SimpleNamespace(all=lambda: list(self.rows))


async def test_the_case_mapping_gives_an_advisory_only_signal_its_cves() -> None:
    signal_id = str(uuid.uuid4())
    other = str(uuid.uuid4())
    mapped = json.dumps({"cve_ids": [CVE], "kev_cve_ids": [], "mapped": [{"cve": CVE, "basis": "b", "source": ""}]})
    rekey = json.dumps({"cve_ids": ["CVE-2026-1111"], "kev_cve_ids": []})
    db = _EventsDb([(signal_id, mapped), (signal_id, rekey), (other, mapped)])
    assert await source._mapped_case_cves(cast("Any", db), [signal_id]) == {signal_id: [CVE]}
    assert await source._mapped_case_cves(cast("Any", db), []) == {}
    assert len(db.queries) == 1


async def test_an_unreadable_mapping_leaves_the_facts_unknown() -> None:
    class _Failing:
        async def execute(self, _query: Any) -> Any:
            raise RuntimeError("database gone")

    assert await source._mapped_case_cves(cast("Any", _Failing()), ["s1"]) == {}


def test_the_mapped_cve_is_enriched_from_opencti_and_rolled_up() -> None:
    member = SourceIssue(source="signal", external_id="s1", name="pkg", assets=("repo",), first_seen_at=NOW)
    (enriched,) = source.enrich_signal_issues([member], {member.member_id: [CVE]}, VULNS)
    assert (enriched.cve, enriched.kev, enriched.cvss, enriched.epss) == (CVE, True, 9.8, 0.42)
    case = _case()
    rows = [CtemCaseIssue(case_id=case.id, source="signal", external_id="s1", open=True)]
    view = view_of.ViewerView(issues={enriched.member_id: enriched}, open_ids={enriched.member_id})
    row = view_of.summary(case, rows, view)
    assert row is not None
    assert (row["max_cvss"], row["max_epss"], row["kev_count"]) == (9.8, 0.42, 1)
    rollups = _cve_rollups(
        {"recorded_cves": {"cve_ids": [CVE], "kev_cve_ids": []}},
        [{"open": True, "cve": CVE, "kev": True, "cvss": 9.8, "epss": 0.42}],
    )
    assert rollups["cve_ids"] == [CVE] and rollups["lead_cve"] == CVE


def test_without_a_mapping_the_case_reads_as_before() -> None:
    rollups = _cve_rollups({"recorded_cves": {"cve_ids": [], "kev_cve_ids": []}}, [])
    assert rollups == {"cve_ids": [], "kev_cve_ids": [], "lead_cve": None}


# --- The repair --------------------------------------------------------------------------


class _RepairDb:
    def __init__(self, case: CtemCase, history: list[Any]) -> None:
        self.case = case
        self.history = history
        self.calls = 0

    async def execute(self, _query: Any) -> Any:
        self.calls += 1
        if self.calls == 1:
            return SimpleNamespace(scalars=lambda: [self.case.id])
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: list(self.history)))

    async def get(self, _model: Any, _id: Any) -> Any:
        return self.case

    def add(self, row: Any) -> None:
        self.history.append(row)


def _relevance_event(case: CtemCase, record: dict[str, Any]) -> CtemCaseEvent:
    return CtemCaseEvent(
        case_id=case.id, actor="agent", kind=case_relevance.RELEVANCE_KIND, at=NOW, evidence=json.dumps(record, sort_keys=True)
    )


async def test_the_repair_records_the_analyst_mapping_once() -> None:
    case = _case()
    record = relevance_record.relevance_record({"score": 70, "bar": 50, "mapped_cves": [MAPPING]})
    db = _RepairDb(case, [_relevance_event(case, record)])
    first = await repair_of.repair(cast("Any", db), now=NOW)
    assert first == {"cases": 1, "recorded": 1, "cves": 1, "verticals": ["cyber"]}
    assert case_relevance.recorded_cves(db.history)["cve_ids"] == [CVE]
    db.calls = 0
    second = await repair_of.repair(cast("Any", db), now=NOW)
    assert second == {"cases": 1, "recorded": 0, "cves": 0, "verticals": []}
    assert sum(1 for e in db.history if e.kind == case_relevance.CVE_RECORD_KIND) == 1


def test_the_repair_reads_only_an_explicit_mapping() -> None:
    assert repair_of.relevance_mappings(json.dumps({"name_match_cves": [{"cve": CVE, "confidence": 40}]})) == []
    assert repair_of.relevance_mappings("not json") == []
    assert repair_of.relevance_mappings(json.dumps({"mapped_cves": [{"cve": ADVISORY, "basis": "x"}]})) == []
    assert repair_of.relevance_mappings(json.dumps({"mapped_cves": [MAPPING]}))[0]["cve"] == CVE
