# SPDX-License-Identifier: Apache-2.0

"""A benign TLS version drift never reaches a remediation gate (#4790).

A port seen with lowest TLS 1.3, then lowest TLS 1.2 (TLS 1.3 still accepted), opened a
``close_exposure`` case; the active check confirmed the host but found no weakness, and the loop
recorded ``failed`` + ``exposure``, moving the case to remediating and a ``ctem.remediation.decision``
gate. Now: a version drift is raised only below the accepted floor (TLS 1.2 by default), a check
that finds no weakness is written ``not_exposed`` with ``validation`` evidence (``failed`` is refused
with ``weakness`` false), and a passive crypto drift with no CVE is capped at P3 in the gate.
"""

from __future__ import annotations

import inspect
import uuid
from datetime import UTC, date, datetime
from typing import Any

import pytest

from app.models.ctem_case import CtemCase
from app.services.builtin_tools import ctem_cases as ctem_tools
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import validation_record
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.surface import surface_crypto as crypto
from app.services.ctem.surface.surface_crypto import TlsPosture
from app.services.organization import profile as oc
from tests.ctem_related import echo

NOW = datetime(2026, 12, 11, 6, 0, tzinfo=UTC)
TODAY = date(2026, 12, 11)


def _tls(*versions: str) -> TlsPosture:
    return TlsPosture(versions=tuple(versions))


# ── the floor on a protocol version drift ────────────────────────────────


def test_tls_1_3_then_tls_1_2_is_within_the_default_floor() -> None:
    assert crypto.regressions(_tls("TLS 1.3"), _tls("TLS 1.2", "TLS 1.3"), floor="TLS 1.2") == []


def test_tls_1_1_below_the_floor_is_still_raised() -> None:
    found = crypto.regressions(_tls("TLS 1.2", "TLS 1.3"), _tls("TLS 1.1", "TLS 1.2", "TLS 1.3"), floor="TLS 1.2")
    assert [c.change for c in found] == ["tls_version:TLS 1.1"]


def test_a_stricter_floor_raises_tls_1_2() -> None:
    found = crypto.regressions(_tls("TLS 1.3"), _tls("TLS 1.2", "TLS 1.3"), floor="TLS 1.3")
    assert [c.change for c in found] == ["tls_version:TLS 1.2"]


def test_the_floor_defaults_to_tls_1_2(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings

    assert crypto.tls_floor() == "TLS 1.2"
    monkeypatch.setattr(settings, "ctem_tls_min_version", "TLSv1.3", raising=False)
    assert crypto.tls_floor() == "TLS 1.3"
    monkeypatch.setattr(settings, "ctem_tls_min_version", "nonsense", raising=False)
    assert crypto.tls_floor() == crypto.DEFAULT_TLS_FLOOR
    assert crypto.regressions(_tls("TLS 1.3"), _tls("TLS 1.2", "TLS 1.3")) == []


def test_below_floor_reads_unknown_as_not_below() -> None:
    assert crypto.below_floor("TLS 1.1", "TLS 1.2") is True
    assert crypto.below_floor("TLS 1.2", "TLS 1.2") is False
    assert crypto.below_floor("", "TLS 1.2") is False


# ── the recording contract: confirmed, but no weakness ───────────────────


def _case(state: str = "validating") -> CtemCase:
    return CtemCase(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        vertical="cyber",
        title="443/tcp accepts TLS 1.2",
        remediation_kind="close_exposure",
        keys=["surface:crypto:443/tcp:tls_version:TLS 1.2"],
        pinned_issues=[],
        state=state,
        state_since=NOW,
        validations=[],
    )


class _Session:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)


async def _no_cancel(*_a: Any, **_k: Any) -> None:
    return None


@pytest.mark.asyncio
async def test_a_benign_confirmation_resolves_the_case_not_exposed(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.cases import close_cancel

    monkeypatch.setattr(close_cancel, "cancel_on_close", _no_cancel)
    case = _case()
    await validation_record.record_validation(
        _Session(),  # type: ignore[arg-type]
        case,
        provider="openaev",
        kind="validation",
        ref="tls-pqc-check-1",
        result="not_exposed",
        evidence_type="validation",
        weakness=False,
        note="TLS 1.2 and TLS 1.3 accepted, TLS 1.3 negotiated with X25519MLKEM768: 0 weakness(es)",
        now=NOW,
    )
    entry = case.validations[-1]
    assert entry["result"] == "not_exposed" and entry["weakness"] is False
    assert case.state == "resolved" and case.resolution_kind == "not_exposed"


@pytest.mark.asyncio
async def test_failed_with_no_weakness_is_refused_naming_not_exposed() -> None:
    case = _case()
    with pytest.raises(rules.CaseRuleError, match="not_exposed"):
        await validation_record.record_validation(
            _Session(),  # type: ignore[arg-type]
            case,
            provider="openaev",
            kind="validation",
            ref="tls-pqc-check-1",
            result="failed",
            evidence_type="exposure",
            weakness=False,
            now=NOW,
        )
    assert case.validations == [] and case.state == "validating"


@pytest.mark.asyncio
async def test_a_confirmed_weakness_still_fails_into_remediation() -> None:
    case = _case()
    await validation_record.record_validation(
        _Session(),  # type: ignore[arg-type]
        case,
        provider="openaev",
        kind="validation",
        ref="tls-check-2",
        result="failed",
        evidence_type="exposure",
        weakness=True,
        now=NOW,
    )
    assert case.validations[-1]["weakness"] is True
    assert case.state == "remediating"


def test_the_tool_names_the_benign_path() -> None:
    source = inspect.getsource(ctem_tools)
    assert "Observation confirmed, no weakness: not_exposed + validation." in source
    assert '"weakness": {"type": "boolean"' in source
    assert "weakness" in inspect.signature(validation_record.record_validation).parameters


# ── the gate: a passive crypto drift is never P1 on criticality alone ────


def _profile() -> oc.OrganizationProfile:
    return oc.parse_profile(
        {
            "primary_assets": [{"name": "Customer SaaS", "criticality": "critical", "asset_names": ["DMZ"]}],
            "assets_exposure": [{"name": "tenant-7.example.com", "group": "DMZ", "internet_facing": "yes"}],
            "asset_groups": [{"name": "DMZ", "internet_facing": "yes"}],
        }
    )


def _decide(facts: gate.SignalFacts) -> gate.Decision:
    """The gate on *facts* with the same finding seen through a second lens."""
    return gate.decide(_profile(), facts, related=[echo(facts)], today=TODAY)


def _drift(**evidence: Any) -> gate.SignalFacts:
    base: dict[str, Any] = {
        "source": "attack_surface",
        "hostnames": ["tenant-7.example.com"],
        "port": "443/tcp",
        "crypto_change": "tls_version:TLS 1.1",
        "passive": True,
        "detail": "crypto:443/tcp:tls_version:TLS 1.1",
    }
    return gate.SignalFacts(
        trigger_path="new_exposure",
        lens="outside",
        subject_kind="asset",
        subject_ref="tenant-7.example.com",
        source_provider="attack_surface",
        evidence={**base, **evidence},
    )


def test_a_passive_crypto_drift_on_a_critical_asset_is_capped_at_p3() -> None:
    decision = _decide(_drift())
    assert decision.outcome == "case"
    assert decision.severity == "P3"
    assert decision.record["severity_capped_by"] == gate.CRYPTO_DRIFT_CAP
    assert decision.record["severity_uncapped"] == "P1"


def test_a_cve_bearing_or_quantum_drift_keeps_the_table() -> None:
    cve = _decide(_drift(cves=["CVE-2026-1234"]))
    assert cve.severity == "P1" and "severity_capped_by" not in cve.record
    pqc = _decide(_drift(quantum_vulnerable=True))
    assert pqc.severity == "P1" and "severity_capped_by" not in pqc.record
