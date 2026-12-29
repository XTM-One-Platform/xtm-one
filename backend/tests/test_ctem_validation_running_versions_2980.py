"""A conclusive exposure validation records the running version it read and clears "to validate" (#2980).

A loop agent that proves exposure with a read-only version check passes the
versions it read as ``running_versions``: they are kept on the validation entry,
named in its history event, served by the case read, and they clear the "no
running version reported" marker. Only conclusive exposure or remediation
evidence counts; the note is never parsed.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.services import ctem_cases_view as view_of
from app.services import ctem_version_match as version_match
from app.services.builtin_tools import ctem_cases as case_tools
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import validation_record

NOW = datetime(2026, 11, 29, 7, 0, tzinfo=UTC)
CHROME = [{"asset": "host-a", "product": "Chrome", "version": "156.0.8078.79"}]


class _Session:
    def __init__(self) -> None:
        self.added: list[object] = []

    def add(self, row: object) -> None:
        self.added.append(row)


def _case(state: str = "validating") -> CtemCase:
    return CtemCase(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        vertical="cyber",
        title="Patch Google Chrome",
        remediation_kind="patch",
        keys=["patch:google/chrome"],
        pinned_issues=[],
        state=state,
        state_since=NOW - timedelta(hours=1),
        severity="P1",
        tickets=[],
        validations=[],
        validation_plan=False,
        resolution_kind=None,
    )


def _blind_issue(outcomes: tuple[tuple[str, str], ...] = ()) -> SourceIssue:
    return SourceIssue(
        source="opencti",
        external_id="v1",
        name="CVE-2026-0001",
        cve="CVE-2026-0001",
        product="Chrome",
        vendor="Google",
        cvss=8.8,
        kev=True,
        assets=("host-a",),
        first_seen_at=NOW,
        version_outcomes=outcomes,
    )


def _row(case: CtemCase, issue: SourceIssue) -> dict:
    rows = [CtemCaseIssue(case_id=case.id, source="opencti", external_id=issue.external_id, open=True)]
    view = view_of.ViewerView(issues={issue.member_id: issue}, open_ids={issue.member_id})
    row = view_of.summary(case, rows, view)
    assert row is not None
    return row


async def _record(case: CtemCase, **kw) -> _Session:
    db = _Session()
    base = dict(provider="openaev", kind="validation", ref="sim-1", result="failed", now=NOW)
    await validation_record.record_validation(db, case, **{**base, **kw})  # type: ignore[arg-type]
    return db


@pytest.mark.asyncio
async def test_a_conclusive_exposure_check_with_running_versions_clears_to_validate() -> None:
    case = _case()
    assert _row(case, _blind_issue())["version_unverified_reason"] == version_match.UNVERIFIED_NOT_REPORTED
    db = await _record(case, evidence_type="exposure", conclusive=True, running_versions=CHROME)
    row = _row(case, _blind_issue())
    assert row["version_unverified"] is False and row["version_unverified_reason"] is None
    assert case.state == "remediating"
    assert case.validations[-1]["running_versions"] == CHROME
    # The history names the validation as the source of the version read.
    event = next(r for r in db.added if isinstance(r, CtemCaseEvent) and r.kind == "validation")
    assert event.evidence == "openaev:sim-1" and "host-a Chrome 156.0.8078.79" in (event.reason or "")
    running = version_match.with_validated_versions(None, case.validations)
    assert running is not None
    assert running["validated"][0]["version"] == "156.0.8078.79" and running["validated"][0]["ref"] == "sim-1"
    assert running["versions"] == [{"version": "156.0.8078.79", "asset_count": 1, "sources": ["validation"]}]
    match = version_match.version_match(running, product_label="Chrome", fixed_version="157.0", affected="< 157.0")
    assert not match["running"].startswith(version_match.UNKNOWN)


def test_validated_rows_keep_the_running_versions_shape_the_case_page_reads() -> None:
    """#3316: a validated-only answer has every row's ``sources`` list and the totals of ``for_case``."""
    validations = [
        {
            "provider": "openaev",
            "ref": "sim-1",
            "at": "2026-11-29T07:00:00+00:00",
            "evidence_type": "exposure",
            "conclusive": True,
            "running_versions": [*CHROME, {"asset": "host-b", "product": "Chrome", "version": "155.0.1"}],
        }
    ]
    running = version_match.with_validated_versions(None, validations)
    assert running is not None
    rows = running["versions"]
    assert len(rows) == 2
    for row in rows:
        assert isinstance(row["version"], str) and isinstance(row["asset_count"], int)
        assert row["sources"] == [version_match.VALIDATION_SOURCE]
        assert "source" not in row
    assert running["version_count"] == 2 and running["more_versions"] == 0
    assert running["asset_count"] == 2 and running["sources"] == ["validation"]


def test_an_inventory_answer_with_versions_is_kept_as_is() -> None:
    inventory = {
        "versions": [{"version": "157.0", "asset_count": 3, "sources": ["intune"]}],
        "asset_count": 3,
        "version_count": 1,
        "more_versions": 0,
        "sources": ["intune"],
    }
    validations = [
        {
            "provider": "openaev",
            "ref": "sim-1",
            "at": "x",
            "evidence_type": "exposure",
            "conclusive": True,
            "running_versions": CHROME,
        }
    ]
    running = version_match.with_validated_versions(inventory, validations)
    assert running is not None
    assert running["versions"] == inventory["versions"] and running["sources"] == ["intune"]
    assert running["validated"][0]["version"] == "156.0.8078.79"


@pytest.mark.asyncio
async def test_without_running_versions_the_marker_stays_and_the_note_is_not_parsed() -> None:
    case = _case()
    await _record(case, evidence_type="exposure", conclusive=True, note="Chrome=156.0.x STATUS=VULNERABLE")
    assert "running_versions" not in case.validations[-1]
    assert _row(case, _blind_issue())["version_unverified_reason"] == version_match.UNVERIFIED_NOT_REPORTED
    assert case_tools._NOTE_VERSION.search("Chrome=156.0.x STATUS=VULNERABLE FIX=157.0.x")
    assert case_tools.NOTE_NOT_PARSED.startswith("note not parsed")


@pytest.mark.parametrize("kind", ["close_exposure", "config", "restore_control", None])
def test_a_case_that_checks_no_version_gets_no_note_hint(kind: str | None) -> None:
    """#4704: an IP address or a scanner version in the note of an exposure case is no version hint."""
    note = "Nmap 7.94 TCP connect on 10.0.0.5: 80/443 open"
    assert case_tools._NOTE_VERSION.search(note)
    assert case_tools.note_not_parsed_hint(kind, note) is None


@pytest.mark.parametrize("kind", ["upgrade", "patch"])
def test_a_versioned_case_keeps_the_note_hint(kind: str) -> None:
    assert case_tools.note_not_parsed_hint(kind, "runs 2.4.1") == case_tools.NOTE_NOT_PARSED
    assert case_tools.note_not_parsed_hint(kind, "no version read") is None
    assert case_tools.note_not_parsed_hint(kind, None) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kw"),
    [
        {"evidence_type": "exposure", "conclusive": False},
        {"evidence_type": "validation", "conclusive": True},
        {"evidence_type": "exposure"},
    ],
)
async def test_only_conclusive_exposure_or_remediation_evidence_verifies(kw: dict) -> None:
    case = _case()
    await _record(case, running_versions=CHROME, **kw)
    assert case.validations[-1]["running_versions"] == CHROME
    assert _row(case, _blind_issue())["version_unverified_reason"] == version_match.UNVERIFIED_NOT_REPORTED


@pytest.mark.asyncio
async def test_an_opencti_outcome_unknown_for_the_version_brings_the_marker_back() -> None:
    case = _case()
    await _record(case, evidence_type="exposure", conclusive=True, running_versions=CHROME)
    issue = _blind_issue((("156.0.8078.79", "unknown"),))
    reason = _row(case, issue)["version_unverified_reason"]
    assert reason == f"{version_match.UNVERIFIED_NOT_KNOWN} 156.0.8078.79"


def test_running_version_rows_drop_versionless_rows_dedupe_and_cap() -> None:
    raw = [
        {"asset": " host-a ", "product": "Chrome", "version": "156.0"},
        {"asset": "HOST-A", "product": "chrome", "version": "156.0"},
        {"asset": "host-b", "product": "Chrome"},
        "not a row",
        *({"asset": f"h{i}", "version": "1.0"} for i in range(40)),
    ]
    rows = validation_record.running_version_rows(raw)
    assert rows[0] == {"asset": "host-a", "product": "Chrome", "version": "156.0"}
    assert len(rows) == validation_record.MAX_VALIDATION_RUNNING_VERSIONS


def test_the_tool_schema_takes_running_versions_optionally() -> None:
    defs, _ = case_tools.build_ctem_case_tools(user_id=str(uuid.uuid4()), agent_id="a")
    tool = next(d for d in defs if d.name == "record_ctem_case_validation")
    props = tool.input_schema["properties"]
    assert props["running_versions"]["type"] == "array" and "version" in props["running_versions"]["description"]
    assert "running_versions" not in tool.input_schema["required"]
