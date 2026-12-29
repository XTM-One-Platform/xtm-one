"""The compact rows of ``list_ctem_signals`` on PostgreSQL (#4225).

``list_signals(bulk=True)`` reads the short decision, the routing facts and the
first software in SQL: the rows stay short whatever the gate stored, the facts
equal ``routing_facts`` on the full evidence, and neither JSON column is loaded.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import event

from app.models.ctem_signal import CtemSignal
from app.services import ctem_signals as signals
from tests.test_ctem_signals_postgres import _database, _org

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 25, 10, 0, tzinfo=UTC)
NAMES = [f"Vendor Product {i} (1.{i})" for i in range(300)]
HEAVY_KEYS = ("inputs", "primary_assets", "software_refs", "cve_software", "threat_software")


def _signal(org: uuid.UUID, ref: str, evidence: dict[str, Any], decision: dict[str, Any] | None) -> CtemSignal:
    return CtemSignal(
        id=uuid.uuid4(),
        organization_id=org,
        trigger_path="new_vulnerability",
        lens="inside",
        source_provider="opencti",
        subject_kind="vulnerability",
        subject_ref=ref,
        subject_label=f"{ref} on a product",
        observed_at=NOW,
        first_seen_at=NOW,
        last_seen_at=NOW,
        seen_count=1,
        evidence=evidence,
        dedupe_key=ref,
        state="to_validate",
        decision=decision,
        recorded_via="listener",
        recorded_by="system",
    )


def _heavy(params: dict[str, Any]) -> dict[str, Any]:
    """A decision as the gate stores it for a CVE of 300 products."""
    return {
        "inputs": {"evidence": {"note": "x" * 4000}},
        "reconcile": {
            "software_refs": NAMES,
            "cve_software": NAMES,
            "threat_software": [],
            "cve_lookup": "read",
            "threat_lookup": "not_applicable",
            "primary_assets": [{"primary_asset": f"Asset {i}", "via": "v" * 300} for i in range(10)],
        },
        "scope": None,
        "outcome": "to_validate",
        "reason_code": "version_not_verified",
        "reason_params": params,
        "decided_at": NOW.isoformat(),
        "incomplete": False,
    }


async def _pages(rows: list[tuple[str, dict[str, Any], dict[str, Any] | None]]) -> tuple[Any, Any, list[str]]:
    """The full page and the bulk page over the same rows, and the SQL the bulk read sent."""
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session, "A")
            session.add_all([_signal(org, ref, evidence, decision) for ref, evidence, decision in rows])
            await session.commit()
        async with sessions() as session:
            page, total, counts = await signals.list_signals(session, organization_id=org, recorded_by=None)
            full = ([signals.to_dict(row) for row in page], total, counts)
        sent: list[str] = []
        async with sessions() as session:
            engine = session.get_bind()
            event.listen(engine, "before_cursor_execute", lambda _c, _cur, sql, *_a: sent.append(sql))
            bulk = await signals.list_signals(session, organization_id=org, recorded_by=None, bulk=True)
        return full, bulk, sent


@pytest.mark.parametrize("params", [{"count": 3}, {"hosts": NAMES, "note": "n" * 9000}])
async def test_a_heavy_decision_gives_a_short_row(params: dict[str, Any]) -> None:
    full, bulk, sent = await _pages([("CVE-2026-1", {"cisa_kev": True}, _heavy(params))])
    assert bulk[1:] == full[1:]
    (row,) = bulk[0]
    assert tuple(row) == signals.COMPACT_SIGNAL_KEYS
    text = json.dumps(row)
    assert len(text) < 1000 < len(json.dumps(full[0][0]))
    assert not [key for key in HEAVY_KEYS if f'"{key}"' in text]
    decision = row["decision"]
    assert (decision["reason_code"], decision["outcome"]) == ("version_not_verified", "to_validate")
    assert decision["decided_at"] == NOW.isoformat() and decision["incomplete"] is False
    assert decision["reconcile"] == {"cve_lookup": "read", "threat_lookup": "not_applicable"}
    assert set(decision["reason_params"]) == set(params)
    assert decision.get("reason_params_cut", False) is (params != {"count": 3})
    # The CVE's software is in the decision alone: the row names the first and says there are 300.
    assert row["software"] == {"first": NAMES[0], "names": 300}
    # The page read never selects either JSON column whole.
    selected = sent[-1].split("FROM")[0]
    assert "ctem_signals.decision," not in selected and "ctem_signals.evidence," not in selected
    # The full read keeps the whole record.
    assert full[0][0]["decision"]["reconcile"]["software_refs"] == NAMES


async def test_the_facts_equal_routing_facts_on_the_full_evidence() -> None:
    evidences: list[dict[str, Any]] = [
        {},
        {"cisa_kev": True, "epss_score": 0.5},
        {"cisa_kev": "true", "epss_score": "0.93"},
        {"cisa_kev": "false", "epss_score": True},
        {"cisa_kev": 1, "epss_score": False},
        {"cisa_kev": None, "epss_score": None, "software": None, "pir": None, "stix_type": None},
        {"epss_score": "high", "stix_type": "sighting"},
        {"epss_score": "", "software": "nginx", "pir": [{"pir_id": "p"}]},
        {"epss_score": 0.49, "software": ["nginx", "curl"], "pir": []},
        {"epss_score": [0.9], "software": [], "pir": {}, "stix_type": ["sighting"]},
        {"software": {"name": "nginx"}, "pir": "yes"},
        {"kev": True, "epss": 0.9},
        {"kev": "true", "epss": {"score": 0.7}},
        {"kev": False, "cisa_kev": True, "epss": None, "epss_score": 0.6},
        {"kev": False, "epss": 0.1},
    ]
    full, bulk, _sent = await _pages([(f"CVE-2026-{i}", evidence, None) for i, evidence in enumerate(evidences)])
    expected = {row["id"]: signals.routing_facts(row["evidence"]) for row in full[0]}
    assert len(expected) == len(evidences)
    assert {row["id"]: row["facts"] for row in bulk[0]} == expected
    # The values themselves (#7278): a row and routing_facts wrong together would still be equal.
    read = {row["subject_label"]: (row["facts"]["kev"], row["facts"]["epss_high"]) for row in bulk[0]}
    last = len(evidences) - 1
    assert [read[f"CVE-2026-{i} on a product"] for i in (0, 1, 2, 3)] == [
        (False, False),
        (True, True),
        (True, True),
        (False, False),
    ]
    assert [read[f"CVE-2026-{i} on a product"] for i in range(last - 3, last + 1)] == [
        (True, True),
        (True, True),
        (True, True),
        (False, False),
    ]
    assert [row["id"] for row in bulk[0]] == [row["id"] for row in full[0]]
    assert all(row["decision"] is None for row in bulk[0])


async def test_a_row_says_kev_when_the_decision_does() -> None:
    """The gate knows a CVE as exploited from OpenCTI or OpenCRQ too: the row follows it (#7278)."""
    decisions: list[tuple[dict[str, Any] | None, bool]] = [
        ({"reconcile": {"exploited_in_wild": True}}, True),
        ({"reconcile": {"exploited_in_wild": False}}, False),
        ({"reconcile": {"exploited_in_wild": "true"}}, False),
        ({"reconcile": []}, False),
        ({}, False),
        (None, False),
    ]
    _full, bulk, _sent = await _pages([(f"CVE-2026-{i}", {}, decision) for i, (decision, _) in enumerate(decisions)])
    read = {row["subject_label"]: row["facts"]["kev"] for row in bulk[0]}
    assert read == {f"CVE-2026-{i} on a product": kev for i, (_, kev) in enumerate(decisions)}


async def test_a_reference_list_that_is_not_a_list_names_nothing() -> None:
    """An older or foreign decision never breaks the page."""
    decisions: list[dict[str, Any]] = [
        {"outcome": "watchlist"},
        {"reconcile": {"software_refs": "nginx"}},
        {"reconcile": []},
    ]
    _full, bulk, _sent = await _pages([(f"CVE-2026-{i}", {}, decision) for i, decision in enumerate(decisions)])
    assert [row["software"] for row in bulk[0]] == [None, None, None]
