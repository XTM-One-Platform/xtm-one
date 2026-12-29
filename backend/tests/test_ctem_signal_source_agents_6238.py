# SPDX-License-Identifier: Apache-2.0

"""#6238: an agent's signal is stored under the integration it read, else xtm_one; API and webhook sources unchanged.

The values are the free-text sources CTEM fleet agents wrote on a production tenant before the fix. Pure.
"""

from __future__ import annotations

import pytest

from app.services.ctem.cases import case_side_findings as side
from app.services.ctem.repairs import signal_source_repair as repair
from app.services.ctem.signals import signals

AGENT_WRITTEN = [
    ("threat relevance analyst run 07d90532-d4", "xtm_one"),
    ("threat relevance analyst via opencti read", "opencti"),
    ("threat relevance analyst, microsoft defender read", "defender"),
    ("organization inventory (microsoft defender vulnerability management)", "defender"),
    ("organization software inventory", "xtm_one"),
    ("ctem-case", "xtm_one"),
    ("inventory", "xtm_one"),
    ("ceo office e2e test", "xtm_one"),
    ("Microsoft Intune", "intune"),
    ("microsoft defender vulnerability management", "defender"),
    ("CVE-2026-122202", "xtm_one"),
]


@pytest.mark.parametrize(("written", "stored"), AGENT_WRITTEN)
def test_an_agent_source_is_the_integration_read_else_xtm_one(written: str, stored: str) -> None:
    source, kept = signals.agent_source(written)
    assert source == stored
    assert source in signals.signal_source_keys()
    if source != written.lower():
        assert kept == " ".join(written.split()).lower()


@pytest.mark.parametrize("key", ["defender", "opencti", "shodan+censys", "manual", "xtm_one"])
def test_an_agent_naming_a_key_keeps_it_with_nothing_added(key: str) -> None:
    assert signals.agent_source(key) == (key, None)


def test_an_agent_signal_keeps_its_old_dedupe_key_and_moves_the_text_to_evidence() -> None:
    inp = signals.SignalInput(
        trigger_path="relevant_threat",
        source_provider="threat relevance analyst run 07d90532-d4",
        subject_kind="threat",
        subject_ref="intrusion-set--1",
    )
    before = signals.normalize(inp).dedupe_key
    out = signals.normalize(signals.agent_signal(inp))
    assert out.source_provider == "xtm_one"
    assert out.dedupe_key == before
    assert out.evidence[signals.SOURCE_WRITTEN_EVIDENCE] == "threat relevance analyst run 07d90532-d4"


@pytest.mark.parametrize("written", ["Acme Scanner", "my-siem-webhook", "ceo office e2e test", "opencti_feed"])
def test_an_api_or_webhook_free_text_source_is_stored_as_before(written: str) -> None:
    out = signals.normalize(signals.SignalInput("surface_drift", written, "asset", "host-1"))
    assert out.source_provider == written.lower()
    assert signals.SOURCE_WRITTEN_EVIDENCE not in out.evidence
    assert out.dedupe_key == "surface_drift:asset:host-1"


def test_a_side_finding_is_stored_under_the_source_it_read() -> None:
    control = side.SideFinding("lapt-1", "asset", "control_decay", "ctem-control-reading", {"source_read": "defender"})
    default = side.SideFinding("10.0.0.1", "asset", "new_exposure")
    intune = side.SideFinding("lapt-2", "asset", "control_decay", "Microsoft Intune")
    assert side.signal_source(control) == "defender"
    assert side.signal_source(default) == "xtm_one"
    assert side.signal_source(intune) == "intune"


def test_a_side_finding_keeps_the_dedupe_key_it_had() -> None:
    finding = side.SideFinding("10.0.0.1", "asset", "new_exposure")
    out = signals.normalize(side.signal_input(finding, case_id=None))
    assert out.source_provider == "xtm_one"
    assert out.dedupe_key == "new_exposure:asset:10.0.0.1"
    assert out.evidence[signals.SOURCE_WRITTEN_EVIDENCE] == "ctem-case"


@pytest.mark.parametrize(
    ("stored", "key"),
    [("microsoft intun", "intune"), ("Microsoft Intune", "intune"), ("microsoft intune", "intune")],
)
def test_the_source_filter_lists_one_intune(stored: str, key: str) -> None:
    assert signals.stored_provider_keys(stored) == [key]


def test_the_source_filter_keeps_a_free_text_source_as_written() -> None:
    assert signals.stored_provider_keys("acme scanner") == ["acme scanner"]
    assert signals.stored_provider_keys("opencti_feed") == ["opencti_feed"]


@pytest.mark.parametrize(
    ("stored", "evidence", "after"),
    [
        ("threat relevance analyst run 07d90532-d4", {}, "xtm_one"),
        ("organization inventory (microsoft defend", {}, "defender"),
        ("microsoft intun", {}, "intune"),
        ("ctem-control-reading", {"source_read": "defender"}, "defender"),
        ("ctem-case", {}, "xtm_one"),
    ],
)
def test_the_repair_moves_an_agent_source_to_its_key(stored: str, evidence: dict, after: str) -> None:
    assert repair.repaired_source(stored, evidence) == (after, stored)


@pytest.mark.parametrize("stored", ["defender", "shodan+censys", "xtm_one", "manual"])
def test_the_repair_leaves_a_key_alone(stored: str) -> None:
    assert repair.repaired_source(stored, {}) is None
