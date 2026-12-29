# SPDX-License-Identifier: Apache-2.0

"""#5820: an OpenCTI world vulnerability signal is a signal, never an exposure finding keyed on its CVE.

The OpenCTI ``vulnerability`` object, its ``has`` relationship and its sighting name a CVE and no asset: the listener
writes no exposure finding for them. A device or repository finding is still written on its asset. Rows an older build
wrote with their CVE as asset (no inventory asset) are left out of a case's findings and of the open counts.
"""

from __future__ import annotations

import uuid
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.providers.opencti import deliveries as opencti
from app.services import exposure_findings as ef
from app.services.ctem.signals import listener
from app.services.ctem.signals import signal_listeners as listeners
from tests.test_source_findings_5213 import ORG, _Db, _Result

CVE = "CVE-2026-4242"


def _row_of(provider: str, object_type: str) -> listener.Listener:
    return next(r for r in listeners.LISTENERS if r.provider == provider and object_type in r.object_types)


def _opencti_payload(data: dict[str, Any], event: str = "create") -> dict[str, Any]:
    return {"type": event, "data": data, "_opencti_event": {"message": f"creates a vulnerability `{CVE}`"}}


VULNERABILITY = {"type": "vulnerability", "id": "vulnerability--1", "name": CVE, "x_opencti_epss_score": 0.4}
HAS = {
    "type": "relationship",
    "relationship_type": "has",
    "id": "relationship--1",
    "source_ref": "software--1",
    "target_ref": "vulnerability--1",
    "target_value": CVE,
}
SIGHTING = {"type": "sighting", "id": "sighting--1", "sighting_of_ref": "vulnerability--1", "sighting_of_value": CVE}

ADDRESS = {"type": "email-addr", "id": "email-addr--1", "value": "actor@mail.example"}
ACCOUNT = {"type": "user-account", "id": "user-account--1", "account_login": "actor@mail.example"}

CASES = [
    pytest.param("vulnerability", VULNERABILITY, id="vulnerability"),
    pytest.param("relationship:has", HAS, id="relationship-has"),
    pytest.param("sighting", SIGHTING, id="sighting"),
    # #6863: an address or an account, mostly an attacker's, is no leaked secret of the organization.
    pytest.param("email-addr", ADDRESS, id="email-addr"),
    pytest.param("user-account", ACCOUNT, id="user-account"),
]


class _Recorded:
    """Stands in for ``exposure_findings.record`` and keeps what it was asked to write."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    async def __call__(self, _db: Any, **kwargs: Any) -> Any:
        self.rows.append(kwargs["rows"])
        return ef.RecordResult(written=1)


@pytest.mark.parametrize(("object_type", "data"), CASES)
async def test_an_opencti_signal_with_no_asset_writes_no_finding(
    object_type: str, data: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    row = _row_of("opencti", object_type)
    fields = opencti.signal(row, _opencti_payload(data))
    assert fields is not None, "the delivery still records its signal"
    assert listeners.finding_asset(fields, row.subject_kind) == ""
    recorded = _Recorded()
    monkeypatch.setattr(ef, "record", recorded)
    kept = await listeners._keep_finding(
        object(),
        ORG,
        "opencti",
        "listener",
        row.trigger_path,
        fields,
        "cti-int",
        used=True,
        replay=False,
        subject_kind=row.subject_kind,
    )
    assert kept is False and recorded.rows == []


def test_a_vulnerability_signal_that_names_its_asset_is_still_a_finding_on_that_asset() -> None:
    fields = {"ref": CVE, "evidence": {"cve_id": CVE, "assets": ["laptop-7"]}}
    assert listeners.finding_asset(fields, "vulnerability") == "laptop-7"
    assert listeners.finding_asset({"ref": CVE, "evidence": {"host": "web-1"}}, "vulnerability") == "web-1"
    leak = {"ref": "jdoe@corp.example", "evidence": {"assets": ["laptop-7"]}}
    assert listeners.finding_asset(leak, "identity") == "laptop-7"


def test_a_code_or_asset_subject_still_falls_back_to_its_ref() -> None:
    # The ref of a code flaw or an OpenAEV finding is its repository or host: still an asset.
    assert listeners.finding_asset({"ref": "acme/api", "evidence": {}}, "code") == "acme/api"
    assert listeners.finding_asset({"ref": "10.0.0.1", "evidence": {}}, "asset") == "10.0.0.1"


async def test_a_defender_device_finding_is_still_written_on_its_device(monkeypatch: pytest.MonkeyPatch) -> None:
    fields = {
        "external_id": "dev-1:CVE-2026-2222",
        "ref": "CVE-2026-2222",
        "label": "CVE-2026-2222 on LAPTOP-7",
        "evidence": {"cve_id": "CVE-2026-2222", "assets": ["LAPTOP-7"], "severity": "high"},
    }
    recorded = _Recorded()
    monkeypatch.setattr(ef, "record", recorded)
    kept = await listeners._keep_finding(
        object(),
        ORG,
        "defender",
        "listener",
        "new_vulnerability",
        fields,
        "mde-int",
        used=False,
        replay=False,
        subject_kind="vulnerability",
    )
    assert kept is True
    (written,) = recorded.rows
    assert list(written) == ["LAPTOP-7"]
    assert written["LAPTOP-7"][0].finding_key == "CVE-2026-2222"


async def test_a_case_lists_no_row_with_its_cve_as_asset() -> None:
    case_id = uuid.uuid4()
    db = _Db([_Result([("opencti", "ext-1")]), _Result([])])
    out = await ef.findings_of_case(cast(AsyncSession, db), ORG, case_id)
    assert out == {"findings": [], "total": 0}
    _signals_sql, findings_sql = db.sql
    assert "exposure_findings.asset_id IS NOT NULL" in findings_sql
    assert "upper(exposure_findings.asset_key) NOT LIKE 'CVE-" in findings_sql


@pytest.mark.parametrize("reader", ["open_by_provider", "intake_counts"], ids=["open-by-provider", "intake-counts"])
async def test_the_open_counts_leave_out_the_rows_with_their_cve_as_asset(reader: str) -> None:
    db = _Db([_Result([]), _Result([])])
    await getattr(ef, reader)(cast(AsyncSession, db), ORG)
    # #6248: intake_counts reads the counts kept on write, then the findings of its partial first day.
    sql = db.sql[-1]
    assert "exposure_findings.asset_id IS NOT NULL" in sql and "NOT LIKE 'CVE-%" in sql
