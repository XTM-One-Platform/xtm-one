# SPDX-License-Identifier: Apache-2.0

"""One reader for the KEV and EPSS of a signal (#7278): the scope gate, the routing facts, the
settled relevance, the case reads and the exposure findings agree whatever name the source writes."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents.builtin_agents import CTEM_F2_ASSIGNMENTS
from app.services import exposure_findings
from app.services.ctem.cases import device_patch_folds
from app.services.ctem.core import evidence_scores
from app.services.ctem.risks.new_facts import signal_facts
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.signals import signals as ctem_signals
from app.services.integration_event_filters import payload_filter_reason

CVE = "CVE-2026-33825"


def _signal(evidence: dict[str, Any], exploited: Any = None, **extra: Any) -> Any:
    decision = None if exploited is None else {"reconcile": {"exploited_in_wild": exploited}}
    base = {
        "id": uuid.uuid4(),
        "trigger_path": "new_vulnerability",
        "lens": "inside",
        "source_provider": "microsoft_defender",
        "subject_kind": "asset",
        "state": "to_validate",
        "case_id": None,
        "evidence": evidence,
        "decision": decision,
    }
    return SimpleNamespace(**(base | extra))


def _finding(evidence: dict[str, Any]) -> exposure_findings.FindingRow:
    row = exposure_findings.from_signal_fields(
        {"external_id": "f-1", "ref": "PC-1", "evidence": {"cve": CVE, **evidence}},
        trigger_path="new_vulnerability",
        asset_key="PC-1",
    )
    assert row is not None
    return row


@pytest.mark.parametrize("key", evidence_scores.KEV_KEYS)
@pytest.mark.parametrize(
    ("value", "expected"),
    [(True, True), ("true", True), (" TRUE ", True), (False, False), ("false", False), (1, False)],
)
def test_every_reader_agrees_on_kev(key: str, value: Any, expected: bool) -> None:
    evidence = {key: value}
    facts = gate.SignalFacts("new_vulnerability", "inside", "asset", "PC-1", evidence=evidence)
    assert gate.signal_scores(facts)["kev"] is expected
    assert ctem_signals.routing_facts(evidence)["kev"] is expected
    assert signal_facts(evidence, None)["kev"] is expected


@pytest.mark.parametrize("evidence", [{"kev": False, "cisa_kev": True}, {"kev": True, "cisa_kev": False}])
def test_one_yes_is_enough_whatever_the_other_key_says(evidence: dict[str, Any]) -> None:
    assert ctem_signals.routing_facts(evidence)["kev"] is True
    assert signal_facts(evidence, None)["kev"] is True
    assert _finding(evidence).kev is True


@pytest.mark.parametrize("key", evidence_scores.EPSS_KEYS)
@pytest.mark.parametrize(
    ("value", "high"),
    [(0.9, True), ("0.93", True), (0.5, True), ({"score": 0.7}, True), (0.1, False), (0, False), (True, False)],
)
def test_epss_high_follows_the_gate_reader(key: str, value: Any, high: bool) -> None:
    assert ctem_signals.routing_facts({key: value})["epss_high"] is high


@pytest.mark.parametrize("value", [None, "", "high", [0.9], True, float("nan"), "nan", {"score": True}, {}])
def test_what_is_no_number_is_no_score(value: Any) -> None:
    assert evidence_scores.score({"epss": value}, evidence_scores.EPSS_KEYS) is None
    # The next key is read when the first holds no number.
    assert evidence_scores.score({"epss": value, "epss_score": 0.6}, evidence_scores.EPSS_KEYS) == 0.6


@pytest.mark.parametrize("evidence", [None, [], "kev", 3])
def test_evidence_that_is_not_an_object_says_nothing(evidence: Any) -> None:
    assert evidence_scores.known_exploited(evidence) is False
    assert evidence_scores.score(evidence, evidence_scores.CVSS_KEYS) is None


def test_a_finding_keeps_unknown_apart_from_no_and_reads_an_epss_of_zero() -> None:
    assert _finding({}).kev is None
    assert _finding({"kev": None, "cisa_kev": "unknown"}).kev is None
    assert _finding({"kev": None, "cisa_kev": False}).kev is False
    assert _finding({"kev": "yes"}).kev is True
    assert _finding({"epss": 0, "epss_score": 0.9}).epss == 0.0
    assert _finding({"cvss": 0}).cvss is None and _finding({"cvss_base_score": 7.8}).cvss == 7.8


def test_the_decision_says_exploited_when_the_evidence_does_not() -> None:
    row = _signal({}, exploited=True)
    triaged = ctem_signals.signal_event_data(row, triaged=True, previous_verdict="watchlist")
    assert triaged["facts"]["kev"] is True
    # A first sighting says what the source delivered.
    assert ctem_signals.signal_event_data(row)["facts"]["kev"] is False
    for exploited in (False, None, "true", 1):
        changed = _signal({}, exploited=exploited)
        assert ctem_signals.signal_event_data(changed, triaged=True)["facts"]["kev"] is False
    # The evidence alone is enough.
    assert ctem_signals.signal_event_data(_signal({"kev": True}, exploited=False), triaged=True)["facts"]["kev"] is True


@pytest.mark.parametrize("decision", [None, [], {"reconcile": []}, {"reconcile": None}])
def test_a_decision_of_another_shape_says_nothing(decision: Any) -> None:
    row = _signal({}, decision=decision)
    assert ctem_signals.signal_event_data(row, triaged=True)["facts"]["kev"] is False


def _starts(row: Any) -> bool:
    """Whether "New KEV or EPSS jump" starts on the first sighting of *row*."""
    config = next(a for a in CTEM_F2_ASSIGNMENTS if a["name"] == "New KEV or EPSS jump")["trigger_config"]
    assert config["event"] == "ctem_signal.recorded"
    return payload_filter_reason(ctem_signals.signal_event_data(row), config["filter"]) is None


@pytest.mark.parametrize(
    ("provider", "path"),
    [
        ("microsoft_defender", "new_vulnerability"),
        ("horizon3", "proven_exploitable"),
        ("github", "code_flaw"),
        ("opencti", "code_flaw"),
    ],
)
def test_the_built_in_run_does_not_start_for_the_sources_now_read(provider: str, path: str) -> None:
    evidence = {"kev": True, "epss": 0.9}
    row = _signal(evidence, exploited=True, source_provider=provider, trigger_path=path)
    assert ctem_signals.signal_event_data(row)["facts"]["kev"] is True
    assert not _starts(row)


def test_the_built_in_run_starts_on_what_opencti_delivers_only() -> None:
    assert _starts(_signal({"cisa_kev": True}, source_provider="opencti"))
    # A sighting of a CVE the gate knows as exploited: the delivery holds no flag, so no extra run.
    assert not _starts(_signal({"stix_type": "sighting"}, exploited=True, source_provider="opencti"))


async def test_a_device_read_takes_the_flag_written_as_text() -> None:
    case_id = uuid.uuid4()
    rows = [(case_id, {"cve": CVE, "cisa_kev": "true"}, "PC-1", "PC-1")]

    class _Db:
        async def execute(self, _statement: Any) -> Any:
            return SimpleNamespace(all=lambda: rows)

    _related, _fixes, kev = await device_patch_folds.device_related_reads(
        _Db(),  # type: ignore[arg-type]
        [SimpleNamespace(id=case_id, keys=[])],  # type: ignore[list-item]
    )
    assert kev == {CVE}
