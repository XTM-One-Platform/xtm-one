# SPDX-License-Identifier: Apache-2.0

"""#2815: a signal a purge resync raises again reads exactly as the live one.

Purge, resync, replay, re-arm or "held" never appear in what a reader sees of a
signal: its subject, label, reason or any evidence string. Where it came from is
the machine field ``origin`` alone (with ``baseline_pass_at``), which the UI never
draws.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

import pytest

from app.integrations.providers.openaev import signal_resync as openaev_resync
from app.integrations.providers.opencti import signal_resync as opencti_resync
from app.services.ctem.signals import signal_listeners as listeners
from app.services.ctem.signals import signals as ctem_signals
from app.services.ctem.surface import attack_surface as surface

NOW = datetime(2026, 11, 28, 16, 0, tzinfo=UTC)
FORBIDDEN = re.compile(r"purge|resync|replay|re-?arm|\bheld\b", re.IGNORECASE)
#: Machine provenance keys: values may name the origin, never drawn on screen.
INTERNAL_KEYS = frozenset({"origin", "baseline_pass_at"})


class _Asset:
    def __init__(self, name: str) -> None:
        self.name = name
        self.external_id = ""


def _strings(value: Any, *, skip: frozenset[str] = frozenset()) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for k, v in value.items() if k not in skip for s in (k, *_strings(v))]
    if isinstance(value, list | tuple):
        return [s for v in value for s in _strings(v)]
    return []


def _assert_clean(*texts: str) -> None:
    for text in texts:
        assert not FORBIDDEN.search(text or ""), text


def _baseline(*signalled: str) -> surface.Baseline:
    return surface.Baseline(
        host="dev.corp.example", ports=("8080/tcp",), last_seen_at=NOW, signalled=signalled, ip="203.0.113.20"
    )


@pytest.mark.parametrize(
    ("mark", "declared"),
    [
        (surface.REARM_NEW_HOST, {}),
        (surface.rearm_mark("surface_drift:attack_surface:dev.corp.example:port:8080/tcp"), {}),
        (
            surface.rearm_mark("new_exposure:attack_surface:dev.corp.example:port:8080/tcp"),
            {"dev.corp.example": _Asset("dev.corp.example")},
        ),
    ],
)
def test_a_finding_raised_again_reads_as_a_normal_pass(mark: str, declared: dict[str, Any]) -> None:
    found = surface.held_findings(_baseline(mark), declared)
    assert len(found) == 1
    finding = found[0]
    _assert_clean(finding.reason, f"{finding.host}: {finding.reason}", *_strings(finding.evidence, skip=INTERNAL_KEYS))
    # The provenance is machine evidence only, so the audit keeps it.
    assert finding.evidence["origin"] == surface.REARM_ORIGIN
    assert finding.evidence["baseline_pass_at"] == NOW.isoformat()
    assert "re_raised" not in finding.evidence


def test_the_reason_is_the_one_a_normal_pass_words() -> None:
    drift = surface.held_findings(_baseline(surface.REARM_NEW_HOST), {})[0]
    assert drift.reason == surface.REARM_NEW_HOST_REASON
    port = surface.held_findings(
        _baseline(surface.rearm_mark("surface_drift:attack_surface:dev.corp.example:port:8080/tcp")), {}
    )[0]
    assert port.reason == "an undeclared host answers on 8080/tcp, not seen by the previous pass"
    # The dedupe key never depends on the reason text.
    assert port.dedupe_key == "surface_drift:attack_surface:dev.corp.example:port:8080/tcp"


@pytest.mark.parametrize(
    ("node", "pir_id"),
    [
        ({"entity_type": "Vulnerability", "name": "CVE-2026-0001"}, ""),
        ({"entity_type": "Intrusion-Set", "name": "APT0"}, ""),
        ({"entity_type": "Email-Addr", "value": "alice@corp.example"}, ""),
        ({"entity_type": "Intrusion-Set", "name": "APT0", "pirInformation": {"pir_score": 80}}, "pir-1"),
    ],
)
def test_an_opencti_replay_carries_no_resync_message(node: dict[str, Any], pir_id: str) -> None:
    payload = opencti_resync.delivery({"id": "i", "standard_id": "x--1", **node}, pir_id=pir_id)
    assert payload is not None
    assert "_opencti_event" not in payload
    found = listeners.match("opencti", "update", payload)
    assert found is not None
    fields = found[1]
    _assert_clean(fields["ref"], fields["label"] or "", *_strings(fields["evidence"]))
    assert "message" not in fields["evidence"]


def test_an_openaev_finding_replay_carries_no_resync_trigger_name() -> None:
    payload = openaev_resync.finding_delivery(
        {
            "finding_id": "f-1",
            "finding_type": "cve",
            "finding_value": "CVE-2026-0001",
            "finding_assets": [{"asset_id": "a-1", "asset_name": "host-1"}],
        },
        "https://aev.example/",
    )
    assert payload is not None
    _assert_clean(*_strings(payload))
    found = listeners.match("openaev", "finding_created", payload)
    assert found is not None
    fields = found[1]
    _assert_clean(fields["ref"], fields["label"] or "", *_strings(fields["evidence"]))


def test_no_silent_reason_names_the_purge() -> None:
    _assert_clean(*ctem_signals.SILENT_REASONS.values())


def test_the_intake_refusal_names_no_purge_and_says_when_to_retry() -> None:
    """#2820: an agent copies the refusal into a case note: neutral, with its code and delay."""
    refused = ctem_signals.SignalIntakePausedError()
    _assert_clean(str(refused), ctem_signals.INTAKE_PAUSED_DETAIL, refused.code)
    assert str(refused) == "Signal intake is busy; nothing was recorded. Retry in 60 seconds (code intake_busy)."
    assert refused.code == "intake_busy" and refused.retry_after == 60
    assert "administrator" not in str(refused).lower()
