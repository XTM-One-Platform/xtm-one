# SPDX-License-Identifier: Apache-2.0

"""#5173 acceptance, end to end on a real database: scanner findings reach the findings destinations.

A Dependabot delivery with a CVE and one keyed on a GitHub advisory only, and a Defender TVM read, land in the
findings layer under the provider keys ``github`` and ``defender`` whatever the reader calls them; the OpenCTI
findings push with Sources GitHub + Defender sends a Vulnerability with its ``has`` from the System; the OpenCRQ
findings push sends every finding, the advisory with no CVE as a weakness naming its GHSA id; and a connected
GitHub code-security source passes the Loop's measuring-source check.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.integrations.providers.github import deliveries as github
from app.models.exposure_finding import ExposureFinding
from app.models.oauth_default import OAuthDefault
from app.models.organization import Organization
from app.services import exposure_distribution_opencrq as crq
from app.services import exposure_findings as ef
from app.services import exposure_findings_push as push
from app.services.ctem.signals import signal_listeners as listeners
from app.services.ctem.signals import signal_sources as sources
from app.services.ctem.sources import code_findings as ccf
from app.services.inventory import outbound_opencti as cti

pytestmark = pytest.mark.integration

REPO = {"id": 4242, "name": "api", "full_name": "acme/api", "private": True, "owner": {"login": "acme"}}
CVE_ALERT = {
    "number": 7,
    "html_url": "https://github.com/acme/api/security/dependabot/7",
    "dependency": {"package": {"name": "jinja2", "ecosystem": "pip"}, "manifest_path": "requirements.txt"},
    "security_advisory": {"ghsa_id": "GHSA-aaaa-bbbb-cccc", "cve_id": "CVE-2026-1111", "severity": "high"},
    "security_vulnerability": {"severity": "high", "first_patched_version": {"identifier": "3.1.5"}},
}
GHSA_ALERT = {
    "number": 8,
    "html_url": "https://github.com/acme/api/security/dependabot/8",
    "dependency": {"package": {"name": "lodash", "ecosystem": "npm"}, "manifest_path": "package-lock.json"},
    "security_advisory": {"ghsa_id": "GHSA-jfh8-c2jp-5v3q", "cve_id": None, "severity": "medium"},
    "security_vulnerability": {"severity": "medium"},
}
DEFENDER_FINDING = {
    "external_id": "dev-1:CVE-2026-2222",
    "cve_id": "CVE-2026-2222",
    "device_id": "dev-1",
    "device_name": "LAPTOP-7",
    "product": "openssl",
    "version": "3.0.1",
    "severity": "high",
}
#: The XTM One assets both pushes match the findings on: the repository and the device.
ASSETS: dict[str, list[dict[str, Any]]] = {
    "a-repo": [{"name": "acme/api", "external_id": "acme/api", "source": "github"}],
    "a-host": [{"name": "LAPTOP-7", "hostname": "laptop-7", "device_id": "dev-1", "source": "defender"}],
}
SOURCES = {cti.PUSH_FINDINGS_FILTER: True, "findings": True, "finding_providers": ["GitHub", "Defender"]}


def _delivery(alert: dict[str, Any]) -> dict[str, Any]:
    row = next(r for r in listeners.LISTENERS if r.provider == "github" and r.trigger_path == "code_flaw")
    fields = github.dependabot_signal(row, {"action": "created", "alert": alert, "repository": REPO})
    assert fields is not None
    return fields


async def _layer(db: Any, org_id: uuid.UUID) -> None:
    """The two deliveries through the listener's own layer write, then a Defender read through the sync's."""
    for alert in (CVE_ALERT, GHSA_ALERT):
        kept = await listeners._keep_finding(
            db, org_id, "GitHub", "listener", "code_flaw", _delivery(alert), "gh-int", used=False, replay=False
        )
        assert kept
    rows, _keys = ef.rows_of_read(
        {"LAPTOP-7": [DEFENDER_FINDING]}, ccf.defender_signal_fields, trigger_path=ccf.DEFENDER_TVM.trigger_path
    )
    done = await ef.record(
        db,
        organization_id=org_id,
        provider="microsoft_defender_tvm",
        source_kind="sync",
        integration_id="mde-int",
        rows=rows,
    )
    assert (done.written, done.errors) == (1, 0)
    await db.commit()


async def test_scanner_findings_reach_opencti_and_opencrq_and_the_loop_counts_github() -> None:
    from tests.scratch_database import ALL_TABLES, scratch_database

    async with (
        scratch_database("scanner5173", tables=ALL_TABLES, extensions=("vector",)) as scratch,
        scratch.sessions() as db,
    ):
        org = Organization(id=uuid.uuid4(), name="Org", role="primary")
        db.add(org)
        await db.commit()
        await _layer(db, org.id)

        # The layer holds one row per finding under the provider keys, whatever the reader wrote.
        stored = (await db.execute(ExposureFinding.__table__.select())).mappings().all()
        assert sorted((r["source_provider"], r["finding_key"]) for r in stored) == [
            ("defender", "CVE-2026-2222"),
            ("github", "CVE-2026-1111"),
            ("github", "code:GHSA-jfh8-c2jp-5v3q/lodash@package-lock.json"),
        ]
        assert await ef.open_by_provider(db, org.id) == {"github": 2, "defender": 1}

        # #5533: no cap on the read. Pages of one row still read all three to the end, and a read with no time
        # left counts what it left for the next run (the run then withdraws nothing).
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(cti, "FINDINGS_PAGE", 1)
            mp.setattr(crq, "PAGE_SIZE", 1)
            paged, left = await cti._open_vulnerabilities(db, org.id, SOURCES)
            assert left == 0 and len(paged) == 3
            cut, left = await cti._open_vulnerabilities(db, org.id, SOURCES, budget_seconds=0)
            assert (len(cut), left) == (1, 2)
            crq_paged, crq_left = await crq.read_findings(db, org.id, SOURCES)
            assert crq_left == 0 and len(crq_paged) == 3
            crq_cut, crq_left = await crq.read_findings(db, org.id, SOURCES, budget_seconds=0)
            assert (len(crq_cut), crq_left) == (1, 2)

        # OpenCTI: Sources GitHub + Defender read all three; each CVE is a Vulnerability with its has.
        read, waiting = await cti._open_vulnerabilities(db, org.id, SOURCES)
        assert waiting == 0 and len(read) == 3
        plan = push.plan_opencti_findings_only(read, ASSETS, {}, {}, SOURCES)
        ids: dict[str, str] = {}
        upserts, deletions, _ = cti.build_bundle_objects(plan, ids, {})
        assert deletions == []
        vulnerabilities = {o["name"] for o in upserts if o["type"] == "vulnerability"}
        assert vulnerabilities == {"CVE-2026-1111", "CVE-2026-2222"}
        has = [o for o in upserts if o["type"] == "relationship" and o["relationship_type"] == "has"]
        assert {o["source_ref"] for o in has} == {cti.system_stix_id("acme/api"), cti.system_stix_id("LAPTOP-7")}
        assert [o for o in upserts if o["type"] == "note"]  # the advisory with no CVE, a Note on its System

        # A Sources choice of one provider leaves the other out.
        defender_only, _ = await cti._open_vulnerabilities(db, org.id, {**SOURCES, "finding_providers": ["defender"]})
        assert {f["source_provider"] for f in defender_only} == {"defender"}

        # OpenCRQ: every finding pushed; the GHSA-only advisory as a weakness naming its id.
        rows, waiting = await crq.read_findings(db, org.id, SOURCES)
        assert waiting == 0 and len(rows) == 3
        index = crq.asset_key_index(ASSETS)
        evidence = crq.plan_evidence(
            rows, index, {"a-repo": "", "a-host": ""}, {}, inputs=frozenset({crq.WEAKNESS_INPUT})
        )
        assert len(evidence.push) == 3 and evidence.skipped == {}
        weaknesses = [b["weakness"] for _, _, b in evidence.push if b.get("weakness")]
        assert len(weaknesses) == 1 and "GHSA-jfh8-c2jp-5v3q" in weaknesses[0]
        # An OpenCRQ that takes no weakness says why the advisory stayed home.
        no_weakness = crq.plan_evidence(rows, index, {"a-repo": "", "a-host": ""}, {})
        assert len(no_weakness.push) == 2 and no_weakness.skipped == {"ghsa_no_cve": 1}

        # The Loop: a connected GitHub code-security source is a measuring source.
        assert await sources.measuring_sources(db) == []
        db.add(OAuthDefault(provider="github", client_id_enc="x", client_secret_enc="x"))
        await db.commit()
        assert "github:listener" in await sources.measuring_sources(db)
