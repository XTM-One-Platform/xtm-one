"""A one-word ``name`` match never makes a case asset, whatever the link source (#6328).

Seen on a production tenant: a Windows cumulative-update case listed a source-code repository.
The repository was reached through a primary-asset chain hop whose software was met by a
``name`` match on one word of a CVE-wide reference (``cc`` inside ``siemens desigo_cc 10.0``,
``rc`` inside ``cpe:2.3:h:siemens:simatic_ipc_rc-543a``), no version verified, on an
``opencrq`` link. The link source proves the asset reaches its primary asset, not that it runs
the software: such a hop stays possible exposure and is never a member's asset. A verified
version, or a manual / OpenCRQ link whose software was met by vendor and product, still is.
Read from the stored decision at each view build: the case built before the fix is cleaned on
its next read.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.services.ctem.assets.primary_assets import decision_assets, proven_hop
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.reporting import cases_view as view_of

NOW = datetime.now(UTC)
REPO = "acme/plc-cc-tools"


def _hop(
    asset: str,
    *,
    software: str = "cc",
    reference: str = "siemens desigo_cc 10.0",
    source: str = "opencrq",
    verified: bool = False,
    match: str = "name",
) -> dict[str, Any]:
    return {
        "primary_asset_key": "plant engineering",
        "software": software,
        "reference": reference,
        "version_verified": verified,
        "match": match,
        "asset": asset,
        "through": "Engineering repositories",
        "through_kind": "asset_group",
        "source": source,
    }


def _decision(hops: list[dict[str, Any]], named: list[str] | None = None) -> dict[str, Any]:
    return {
        "inputs": {"trigger_path": "new_vulnerability"},
        "reconcile": {"assets": list(named or []), "primary_assets": hops[:3]},
        "scope": {
            "sources": [
                {
                    "from": "primary_asset",
                    "name": "Plant engineering",
                    "criticality": "high",
                    "basis": "proven",
                    "chain": hops,
                    "chain_total": len(hops),
                }
            ]
        },
    }


def _windows_case() -> CtemCase:
    return CtemCase(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        vertical="cyber",
        title="Upgrade Microsoft Windows",
        remediation_kind="upgrade",
        product_label="Microsoft Windows",
        keys=["upgrade:microsoft/windows@latest"],
        pinned_issues=[],
        state="new",
        state_since=NOW,
        severity="P1",
    )


def _read(*issues: SourceIssue) -> dict[str, Any]:
    case = _windows_case()
    rows = [CtemCaseIssue(case_id=case.id, source=i.source, external_id=i.external_id, open=True) for i in issues]
    view = view_of.ViewerView(
        issues={i.member_id: i for i in issues},
        open_ids={i.member_id for i in issues},
        signals={i.member_id for i in issues if i.source == "signal"},
    )
    rendered = view_of.hydrate(case, rows, [], view)
    assert rendered is not None
    return rendered


def _signal(external_id: str, decision: dict[str, Any]) -> SourceIssue:
    return SourceIssue(
        source="signal", external_id=external_id, name="CVE-2026-0001", assets=tuple(decision_assets(decision))
    )


@pytest.mark.parametrize("source", ["opencrq", "manual", "rule"])
@pytest.mark.parametrize(
    ("software", "reference"),
    [("cc", "siemens desigo_cc 10.0"), ("rc", "cpe:2.3:h:siemens:simatic_ipc_rc-543a:-:*:*:*:*:*:*:*")],
)
def test_a_one_word_name_hop_is_no_asset_on_any_link_source(source: str, software: str, reference: str) -> None:
    hop = _hop(REPO, software=software, reference=reference, source=source)
    assert proven_hop(hop) is False
    assert decision_assets(_decision([hop])) == []


def test_the_repository_never_joins_the_windows_upgrade_case_assets() -> None:
    # The has delivery of an un-inventoried SKU on a CVE also linked to Windows reaches the repository by "cc" only.
    member = _signal("s-has-1", _decision([_hop(REPO)]))
    assert member.assets == ()
    assert REPO not in [a["name"] for a in _read(member).get("assets") or []]
    assert _read(member)["asset_count"] == 0


def test_a_verified_version_or_a_product_match_on_a_recorded_link_stays_an_asset() -> None:
    hops = [
        _hop("WKS-01", software="Microsoft Windows", reference="microsoft windows_11", verified=True),
        _hop("WKS-02", software="Microsoft Windows", reference="microsoft windows_11", match="vendor_product"),
        _hop("WKS-03", software="Microsoft Windows", reference="microsoft windows_11", source="manual", match="cpe"),
        _hop(REPO),
    ]
    assert decision_assets(_decision(hops)) == ["WKS-01", "WKS-02", "WKS-03"]
    assert proven_hop(_hop("X", verified=True, match="name")) is True


def test_a_host_the_evidence_names_stays_an_asset() -> None:
    assert decision_assets(_decision([_hop(REPO)], named=["SRV-01"])) == ["SRV-01"]
