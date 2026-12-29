# SPDX-License-Identifier: Apache-2.0

"""#5986: an agent's "candidate, not confirmed" KEV signal naming a host is never read as proven.

An agent recorded a ``new_vulnerability`` signal through ``record_ctem_signals`` naming one host and a CISA
KEV CVE, with no running version (the text said "candidate, not confirmed"). The named host made the reach
resolved, KEV set ``proven``, confidence went high and an inferred primary asset gave a P1 with a 24h SLA.
Scoping then read the exposure as unproven, below the relevance bar, and the unreadable build went
straight to a ``ctem.mobilize`` patch card.

Now: an agent's tool row with no version fact goes ``to_validate`` (``version_not_verified``); a running
version in the range keeps the case. A P1 never comes from an inferred primary asset with nothing proven.
On a case whose scoping is unproven and below the bar, an unreadable fact is never mobilized and a
mobilize card is a conditional suggestion. The boot repair closes the open cases of the first shape.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.services.builtin_tools import ctem_signals as tools
from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.assets import stated_versions
from app.services.ctem.cases import evidence_waits
from app.services.ctem.decisions import gate_order as order
from app.services.ctem.repairs import scope_gate_backfill as backfill
from app.services.ctem.scoping import case_relevance
from app.services.ctem.scoping import scope_gate as gate
from app.services.organization import profile as oc
from tests.ctem_related import echo

TODAY = date(2026, 12, 16)
SERVERS = "Hyper-V servers"
HOST = "HV-DEV-01"
CVE = "CVE-2025-21333"
CASE_ID = "11111111-2222-3333-4444-555555555555"
MOBILIZE_KEY = f"ctem:f1:case-mobilize:{CASE_ID}"
T0 = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _no_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pa, "_platform_of_ref", lambda _ref: None)


def _profile() -> oc.OrganizationProfile:
    return oc.parse_profile(
        {
            "software": [{"product": "Windows Server"}],
            "assets_exposure": [{"name": HOST, "category": "host", "products": ["Windows Server"]}],
            "primary_assets": [{"name": SERVERS, "criticality": "critical"}],
            "prioritization_policy": {"min_primary_asset_criticality": "medium", "kev_always_in": True},
        }
    )


def _device(*versions: str) -> pa.Reacher:
    label = "windows server"
    reacher = pa.Reacher(
        name=HOST,
        keys={HOST.lower()},
        products={label: label},
        os_family="",
        versioned={label} if versions else set(),
        versions={label: set(versions)} if versions else {},
    )
    reacher.links.append((pa.Link(pa.primary_asset_key(SERVERS), "rule", ("used_by",)), "asset", HOST))
    return reacher


def _signal(*, recorded_via: str = "tool", **evidence: object) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref=CVE,
        source_provider="xtm_one",
        evidence={
            "hostnames": [HOST],
            "software": ["windows server"],
            "cve": CVE,
            "kev": True,
            "cvss": 7.8,
            "fixed_version": "10.0.20348.2322",
            "summary": "candidate: no OS build read by any source. Not confirmed.",
            **evidence,
        },
        cve_kev=True,
        recorded_via=recorded_via,
    )


def _decide(facts: gate.SignalFacts, *versions: str) -> gate.Decision:
    index = pa.PrimaryAssetIndex(loaded=True, reachers=[_device(*versions)])
    return gate.decide(_profile(), facts, primary_assets=index, today=TODAY)


# ── acceptance test 1: the agent's hypothesis is a candidate, never a case ──


def test_an_agent_kev_row_naming_a_host_with_no_version_is_to_validate() -> None:
    decision = _decide(_signal())
    assert decision.outcome == "to_validate"
    assert decision.record["reason_code"] == "version_not_verified"
    assert decision.record["reconcile"]["proven"] is False
    assert decision.record["reconcile"]["confidence"] != "high"
    assert decision.record["reconcile"]["version_basis"] == gate.NO_VERSION_BASIS
    assert decision.severity is None


# ── acceptance test 2: a running version in the range keeps the case ──


def test_a_running_version_in_the_range_keeps_the_kev_case() -> None:
    decision = _decide(_signal(running_version="10.0.20348.2000"))
    assert decision.outcome == "case"
    assert decision.record["reconcile"]["proven"] is True


def test_a_versioned_installed_row_keeps_the_kev_case() -> None:
    assert _decide(_signal(), "10.0.20348.2000").outcome == "case"


def test_a_listener_or_api_row_keeps_today_s_path() -> None:
    """A scanner or EDR finding is not an agent's hypothesis: the new rule reads tool rows only."""
    assert not gate.unversioned_tool_reach(_signal(recorded_via="listener"), gate.Resolution())
    assert _decide(_signal(recorded_via="api")).outcome == "case"


def test_version_facts() -> None:
    assert not stated_versions.has_version_fact({"fixed_version": "1.2"})
    assert stated_versions.has_version_fact({"running_version": "1.1"})
    assert stated_versions.has_version_fact({"installed_version": "1.1"})
    assert stated_versions.has_version_fact(
        {"fixes": [{"product": "x", "fixed_version": "2", "running_versions": ["1"]}]}
    )
    assert stated_versions.has_version_fact({"version_basis": "read"})
    assert not stated_versions.has_version_fact({"version_basis": "inferred"})
    assert not stated_versions.has_version_fact(None)


def test_the_signal_tool_says_a_hostname_needs_a_version() -> None:
    assert "running_version" in tools.EVIDENCE_DESCRIPTION
    assert "candidate to validate" in tools.EVIDENCE_DESCRIPTION


# ── acceptance test 3: an inferred primary asset with nothing proven is never P1 ──


def test_an_inferred_primary_asset_with_nothing_proven_is_never_p1() -> None:
    """Three lenses give high confidence with nothing proven: the inferred primary asset link caps it at P2."""
    base = _signal(recorded_via="api", kev=False, running_version="10.0.20348.2000")
    facts = gate.SignalFacts(**{**base.__dict__, "cve_kev": False})
    related = [echo(facts, f"r{i}", lens=lens) for i, lens in enumerate(("surface", "code"))]
    index = pa.PrimaryAssetIndex(loaded=True, reachers=[_device()])
    decision = gate.decide(_profile(), facts, related=related, primary_assets=index, today=TODAY)
    assert decision.outcome == "case"
    assert decision.record["reconcile"]["proven"] is False
    assert decision.record["scope"].get("primary_asset_basis") == "inferred"
    assert decision.severity != "P1"
    if decision.record.get("severity_uncapped") == "P1":
        assert decision.record["severity_capped_by"] == gate.INFERRED_BASIS_UNPROVEN_CAP


# ── acceptance test 4 and F1-F5: below the bar, no mobilization of an unknown ──


def _note(text: str, at: datetime) -> SimpleNamespace:
    return SimpleNamespace(kind="note", reason=text, at=at, evidence=None, from_value=None, to_value=None)


def _relevance(score: int, bar: int, at: datetime) -> SimpleNamespace:
    record = {"score": score, "bar": bar, "relevant": score >= bar}
    return SimpleNamespace(kind=case_relevance.RELEVANCE_KIND, reason=None, at=at, evidence=json.dumps(record))


def _history(verdict: str = "unproven", score: int = 30, bar: int = 50) -> list[SimpleNamespace]:
    return [
        _note(f"Verdict scoping: {verdict}. Build unknown everywhere.", T0),
        _relevance(score, bar, T0),
    ]


def test_the_unconfirmed_exposure_reads_the_newest_verdict_and_relevance() -> None:
    assert order.unconfirmed_exposure(_history()) == {"score": 30, "bar": 50}
    assert order.unconfirmed_exposure(_history(score=60)) is None
    assert order.unconfirmed_exposure(_history(verdict="proven affected")) is None
    later = [*_history(), _note("Verdict scoping: proven affected.", T0 + timedelta(hours=1))]
    assert order.unconfirmed_exposure(later) is None
    assert order.unconfirmed_exposure([]) is None


def _case() -> SimpleNamespace:
    return SimpleNamespace(id=CASE_ID, state="analyzing", status=None)


def _unreadable_request() -> dict[str, object]:
    return {
        "what": "the server's Windows build",
        "assets": HOST,
        "status": "open",
        "reader": "none",
        "sources": "EDR (not onboarded), inventory",
        "remediation": "install the latest cumulative update, proven by the build read",
    }


def test_an_unreadable_fact_on_a_below_bar_unproven_case_is_written() -> None:
    rows: list[object] = []
    db = SimpleNamespace(add=rows.append)
    evidence_waits.record_evidence_request(db, _case(), _unreadable_request(), history=_history())  # type: ignore[arg-type]
    assert "evidence_request" in {getattr(r, "kind", None) for r in rows}


def test_the_warning_states_the_fact_only_below_the_bar_and_unproven() -> None:
    warning = order.unconfirmed_warning(_history())
    assert warning is not None and "relevance is 30, below the bar of 50" in warning
    assert order.unconfirmed_warning(_history(score=70)) is None
    assert order.unconfirmed_warning(_history(verdict="proven affected")) is None


async def test_a_mobilize_card_on_an_unconfirmed_case_answers_the_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.scoping import case_history

    async def _events(_db: object, ids: list[object]) -> dict[object, list[SimpleNamespace]]:
        return {ids[0]: _history()}

    monkeypatch.setattr(case_history, "events_of", _events)
    card = {"question": "Install the latest update on the dev server?"}
    warnings = await order.unconfirmed_mobilize_warnings(object(), MOBILIZE_KEY, card)
    assert warnings == [order.unconfirmed_warning(_history())]
    assert await order.unconfirmed_mobilize_warnings(object(), f"ctem:f1:case-review:{CASE_ID}", card) == []


@pytest.mark.integration
async def test_an_unconfirmed_card_in_the_agent_words_is_stored_and_answers_its_warnings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#6474: wording and an unconfirmed exposure are said to the agent, the card is written as it wrote it."""
    from app.services import work_item as wi
    from tests import test_case_decision_fold_unowned_4424 as pg
    from tests.work_item_owner import owner_of

    monkeypatch.setattr(order, "unconfirmed_exposure", lambda _events: {"score": 30, "bar": 50})
    ask = {
        "question": "Install the browser update on the test laptops?",
        "context": "The BRP owner is ready since the vendor published the update.",
        "options": [
            {"key": "A", "label": "Install the update", "effect": "The laptops restart once."},
            {"key": "B", "label": "Wait for the next cycle", "effect": "The laptops keep the current build."},
        ],
        "recommendation": "A",
    }
    async with pg._database() as sessions:
        world = await pg._world(sessions, with_decision=False)
        created = await wi.create_work_item(
            user_id=str(world["user"].id),
            title="Install the browser update",
            correlation_key=MOBILIZE_KEY.replace(CASE_ID, str(world["case"])),
            owner_agent_id=owner_of(world["user"].id),
            needs_human=True,
            ask=ask,
            require_person_ask=True,
            writer=pg.WRITER,
        )
        said = " ".join(created["warnings"])
        assert "BRP" in said and "below the bar of 50" in said
        assert created["ask"]["recommendation"] == "A" and created["ask"]["question"] == ask["question"]


# ── acceptance test 5: the boot repair ──


def _decision(code: str, *, basis: str | None = None) -> SimpleNamespace:
    reconcile = {"score_lookup": gate.LOOKUP_READ}
    if basis:
        reconcile["version_basis"] = basis
    return SimpleNamespace(outcome="to_validate", record={"reason_code": code, "reconcile": reconcile})


def test_the_boot_repair_closes_a_case_of_the_unversioned_agent_shape_only() -> None:
    row = SimpleNamespace(id="s1")
    assert backfill.policy_closes([(row, _decision("version_not_verified", basis=gate.NO_VERSION_BASIS))])
    in_range = SimpleNamespace(outcome="case", record={"reason_code": "in_scope", "reconcile": {}})
    assert not backfill.policy_closes([(row, in_range)])
    assert backfill.UPGRADE_REPAIR_VERSION == "5986"
    assert backfill.UPGRADE_MARKER_KEY.endswith(":5986")
