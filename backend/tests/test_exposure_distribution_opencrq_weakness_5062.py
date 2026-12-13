# SPDX-License-Identifier: Apache-2.0

"""#5062 slice 3b: a finding with no CVE goes to OpenCRQ as a weakness when its manifest takes one (opencrq#762)."""

from __future__ import annotations

from types import MappingProxyType
from typing import Any

import pytest

from app.integrations.providers.opencrq.procedure_manifest import parse_manifest
from app.services import exposure_distribution_opencrq as ev
from app.services import organization_context_opencrq_outbound as out

SA = "0193a8f2-0000-7000-8000-000000000001"
REPO_KEY = "github.com:repository:42"
ASSETS: dict[str, list[dict[str, Any]]] = {
    "a-repo": [{"name": "acme/api", "category": "source_code", "cloud_resource_id": REPO_KEY, "source": "github"}],
}


def finding(fid: str, key: str, **extra: Any) -> dict[str, Any]:
    return {
        "id": fid,
        "source_provider": "github",
        "asset_key": REPO_KEY,
        "finding_key": key,
        "state": "open",
        "severity": "medium",
        "last_seen_at": "2026-12-10T10:00:00+00:00",
        "identity_keys": [],
        **extra,
    }


_PUSH_INPUT: dict[str, Any] = {
    "type": "object",
    "properties": {"assets": {"type": "array", "items": {"type": "object", "properties": {"sameAs": {}}}}},
}


def _manifest(with_weakness: bool) -> Any:
    props: dict[str, Any] = {"source": {"type": "string"}, "cveId": {"type": "string"}}
    if with_weakness:
        props["weakness"] = {"type": "string"}
    evidence_input = {
        "type": "object",
        "properties": {"findings": {"type": "array", "items": {"type": "object", "properties": props}}},
    }
    return parse_manifest(
        {
            "formatVersion": 1,
            "procedures": [
                {"path": ev.EVIDENCE_PROCEDURE, "type": "mutation", "input": evidence_input},
                {"path": ev.EVIDENCE_WITHDRAW_PROCEDURE, "type": "mutation", "input": None},
                # #5186: the asset push is served only with sameAs in its input.
                {"path": out.PUSH_PROCEDURE, "type": "mutation", "input": _PUSH_INPUT},
                {"path": out.WITHDRAW_PROCEDURE, "type": "mutation", "input": None},
            ],
        }
    )


def test_the_manifest_says_whether_opencrq_takes_a_weakness() -> None:
    assert ev.WEAKNESS_INPUT in ev.evidence_inputs(_manifest(True))
    assert ev.WEAKNESS_INPUT not in ev.evidence_inputs(_manifest(False))
    assert ev.evidence_inputs(None) == frozenset()
    assert ev.evidence_inputs(type("M", (), {"procedures": MappingProxyType({})})()) == frozenset()


def test_a_code_flaw_is_pushed_as_a_weakness_and_a_cve_keeps_its_cve() -> None:
    findings = [
        finding("f1", "code:js/sql-injection@src/db.ts", title="SQL injection"),
        finding("f2", "check:tenable-1234"),
        finding("f3", "CVE-2026-1001"),
    ]
    plan = ev.plan_evidence(
        findings, ev.asset_key_index(ASSETS), {"a-repo": SA}, {}, inputs=frozenset({ev.WEAKNESS_INPUT})
    )
    bodies = {b["externalId"]: b for _, _, b in plan.push}
    assert plan.skipped == {}
    assert bodies["f1"]["weakness"] == "github: js/sql-injection@src/db.ts" and "cveId" not in bodies["f1"]
    assert bodies["f2"]["weakness"] == "github: tenable-1234"
    assert bodies["f3"]["cveId"] == "CVE-2026-1001" and "weakness" not in bodies["f3"]
    sample = plan.summary()["sample"]
    assert [(s["cve"], s["weakness"]) for s in sample] == [
        (None, "github: js/sql-injection@src/db.ts"),
        (None, "github: tenable-1234"),
        ("CVE-2026-1001", None),
    ]


def test_an_opencrq_without_weakness_still_counts_the_non_cve_finding_as_no_cve() -> None:
    plan = ev.plan_evidence(
        [finding("f1", "code:js/sql-injection")], ev.asset_key_index(ASSETS), {"a-repo": SA}, {}, inputs=frozenset()
    )
    assert plan.push == [] and plan.skipped == {"no_cve": 1}


def test_the_weakness_falls_back_to_the_title_and_is_capped() -> None:
    assert (
        ev.weakness_of({"finding_key": "", "title": "Open S3 bucket", "source_provider": "Wiz"})
        == "wiz: Open S3 bucket"
    )
    assert ev.weakness_of({"finding_key": "", "title": ""}) == ""
    assert len(ev.weakness_of({"finding_key": "code:" + "x" * 900})) == ev.WEAKNESS_MAX


@pytest.mark.asyncio
async def test_served_features_reads_the_weakness_from_the_manifest(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.integrations.providers.opencrq import procedure_manifest as pm

    for with_weakness in (True, False):

        async def read(_base: str, _headers: Any, _w: bool = with_weakness) -> Any:
            return _manifest(_w)

        monkeypatch.setattr(pm, "read_manifest", read)
        inputs = frozenset({ev.WEAKNESS_INPUT}) if with_weakness else frozenset()
        assert await out.served_features("https://crq.example", {}) == (True, True, inputs)
        assert await out._served("https://crq.example", {}) == (True, True)
