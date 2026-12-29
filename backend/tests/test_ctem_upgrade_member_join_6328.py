# SPDX-License-Identifier: Apache-2.0

"""#6328: an asset reached by a one-word name hop alone never refuses a join, and doubt keeps the member."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_signal import CtemSignal
from app.services.ctem.scoping import case_join

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
CVE = "CVE-2026-1001"
REPO = "acme/plc-cc-tools"
WORKSTATION = "WS-001"
NAME_HOP = {
    "asset": REPO,
    "software": "cc",
    "reference": "siemens desigo_cc 10.0",
    "match": "name",
    "version_verified": False,
    "source": "opencrq",
}


def _signal(org: uuid.UUID, n: int, decision: dict[str, Any]) -> CtemSignal:
    seen = NOW - timedelta(days=n)
    return CtemSignal(
        id=uuid.uuid4(),
        organization_id=org,
        trigger_path="new_vulnerability",
        lens="inside",
        source_provider="opencti",
        subject_kind="vulnerability",
        subject_ref=CVE,
        dedupe_key=f"new_vulnerability:opencti:{CVE}|{n}-{uuid.uuid4().hex[:6]}",
        evidence={"cve": CVE, "kev": True, "stix_type": "relationship:has"},
        state="case_opened",
        decision=decision,
        recorded_via="listener",
        recorded_by="system",
        first_seen_at=seen,
        last_seen_at=seen,
        observed_at=seen,
        seen_count=1,
    )


def _repository_signal(org: uuid.UUID, n: int = 2) -> CtemSignal:
    # Joined before #6329: the name hop was then read as proven.
    return _signal(org, n, {"outcome": "case", "reconcile": {"assets": [], "primary_assets": [dict(NAME_HOP)]}})


def _workstation_signal(org: uuid.UUID, n: int = 1) -> CtemSignal:
    return _signal(org, n, {"outcome": "case", "reconcile": {"assets": [WORKSTATION]}})


def test_a_name_hop_alone_never_refuses_the_join() -> None:
    org = uuid.uuid4()
    signal = _repository_signal(org)
    assert case_join.signal_member_assets(signal) == []
    assert case_join.runs_none_of(signal, [WORKSTATION]) is False, "the join never refuses on a name hop alone"
    assert case_join.runs_none_of(_workstation_signal(org), ["ws-001"]) is False
    assert case_join.runs_none_of(signal, []) is False, "no running asset read: doubt keeps"
