# SPDX-License-Identifier: Apache-2.0

"""#5173 slice 5: a connected scanner source counts as a measuring source, and a GHSA advisory fork is no asset."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.signals import signal_sources as sources
from app.services.ctem.validation import control_measurement as measurement
from app.services.organization import profile as oc


def test_a_connected_github_provider_is_a_measuring_source() -> None:
    keys = sources.measuring_source_keys({"github"}, sources.parse_excluded(SimpleNamespace(signal_sources=None)))
    assert "github:listener" in keys
    # The code scanning listener is off by default: it counts only once included.
    assert "github:listener:code_scanning" not in keys


def test_an_included_code_scanning_listener_counts() -> None:
    assert "github:listener:code_scanning" in sources.measuring_source_keys({"github"}, {})


def test_a_defender_sync_counts_and_threat_intelligence_does_not() -> None:
    keys = sources.measuring_source_keys({"defender", "opencti", "openaev", "cloudflare"}, {})
    assert keys == ["defender:sync"]


def test_an_excluded_source_does_not_count() -> None:
    excluded: dict[str, set[tuple[str, ...]]] = {
        "code_flaw": {("github", "listener")},
        "new_vulnerability": {("github", "listener")},
    }
    assert "github:listener" not in sources.measuring_source_keys({"github"}, excluded)


def test_no_connected_scanner_gives_no_source() -> None:
    assert sources.measuring_source_keys(set(), {}) == []


def test_the_never_measured_line_names_the_connected_sources() -> None:
    line = measurement.never_measured_line(10, ["github:listener", "defender:sync"])
    assert line.startswith(measurement.never_measured_line(10))
    assert measurement.CONNECTED_SCANNERS_LEAD in line
    assert "github:listener, defender:sync." in line
    assert measurement.never_measured_line(10, []) == measurement.never_measured_line(10)


def test_complete_ask_carries_the_sources_on_a_never_measured_card() -> None:
    ask: dict[str, Any] = {"question": "Q?", "context": "ctx", "options": []}
    out = measurement.complete_ask(ask, 10, never_measured=True, sources=["github:listener"])
    assert "github:listener" in str(out["context"]).splitlines()[1]


async def test_complete_gate_ask_reads_the_measuring_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    case = SimpleNamespace(
        id="c",
        trigger_path=measurement.CONTROL_DECAY,
        title=f"Measure 1 asset of repos {measurement.NEVER_MEASURED_TITLE_TAIL}",
        organization_id=None,
    )

    class _Db:
        async def get(self, _model: Any, _id: Any) -> Any:
            return case

    async def _days(_db: Any, _org: Any) -> int:
        return 10

    async def _sources(_db: Any) -> list[str]:
        return ["github:listener"]

    monkeypatch.setattr(measurement, "_max_age_days", _days)
    monkeypatch.setattr(sources, "measuring_sources", _sources)
    key = "ctem:validation:00000000-0000-0000-0000-000000000001"
    out = await measurement.complete_gate_ask(_Db(), key, {"question": "Q?", "context": "c"})  # type: ignore[arg-type]
    assert out is not None and "github:listener" in str(out["context"])


def test_a_ghsa_advisory_fork_is_recognised() -> None:
    assert gate.is_advisory_fork("acme/platform-ghsa-4f2x-9q7m-p3hc")
    assert gate.is_advisory_fork("platform-GHSA-4f2x-9q7m-p3hc")
    assert not gate.is_advisory_fork("acme/platform")
    assert not gate.is_advisory_fork("acme/ghsa-tools")
    assert not gate.is_advisory_fork("")


def _facts(repository: str) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="code_flaw",
        lens="inside",
        subject_kind="software",
        subject_ref="left-pad",
        source_provider="github",
        evidence={"repository": repository},
        repositories_left_out=(),
    )


def test_a_signal_of_a_ghsa_advisory_fork_is_discarded_never_raised() -> None:
    profile = oc.parse_profile({})
    decision = gate.decide(profile, _facts("acme/platform-ghsa-4f2x-9q7m-p3hc"), today=date(2026, 12, 12))
    assert decision.record["state"] == "discarded"
    assert decision.record["reason_code"] == gate.ADVISORY_FORK
    plain = gate.decide(profile, _facts("acme/platform"), today=date(2026, 12, 12))
    assert plain.record["reason_code"] != gate.ADVISORY_FORK
