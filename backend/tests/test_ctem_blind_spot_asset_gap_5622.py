# SPDX-License-Identifier: Apache-2.0

"""#5622: the stale threshold applies to agent-recorded ``blind_spot:asset:<host>`` gaps.

- The host resolves to its canonical inventory asset by name key; the #4803 comparison decides it (sensor date:
  the EDR record, else the freshest device-reported source): under ``stale_after_days`` ``silent_everywhere``,
  past it ``handed_to_stale``; a device-reported source fresher than the sensor keeps the gap.
- An identity provider's sign-in is not the device reporting: it never counts as a sighting.
- An unknown host, or a name several devices share, keeps today's behaviour (recorded, held).
- Recording refuses such a gap with the reason; an open case of this shape closes ``not_relevant``.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import case_rescope as rescope
from tests.test_ctem_case_rescope_4181 import NOW, ORG, _Db, world
from tests.test_ctem_case_rescope_blind_spot_4216 import _gap_case, _run, no_case_data

__all__ = ["no_case_data", "world"]  # fixtures this module requests

THRESHOLD = 30
KEY = "blind_spot:asset:laptop-1"


def _days(n: float) -> Any:
    return NOW - timedelta(days=n)


def _ctx(edr: float, mdm: float, *, idp: float | None = None, assets: int = 1) -> rescope.CoverageContext:
    seen: list[tuple[str, Any]] = [("defender", _days(edr)), ("intune", _days(mdm))]
    if idp is not None:
        seen.append(("entra", _days(idp)))
    keys = tuple(f"asset:a{n}" for n in range(1, assets + 1))
    return rescope.CoverageContext(
        sensor_seen={}, agents={}, device_seen={"asset:a1": tuple(seen)}, host_assets={"laptop-1": keys}
    )


def _signal(days: float = 1) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        trigger_path="blind_spot",
        dedupe_key=KEY,
        subject_ref="laptop-1",
        evidence={"summary": "EDR and device management last seen weeks ago"},
        observed_at=_days(days),
        decision={"outcome": "case"},
        state="case_opened",
        updated_at=None,
    )


def _decide(signal: Any, coverage: rescope.CoverageContext | None) -> rescope.Verdict:
    return rescope.decide_member(
        signal, records={}, sync_ids=set(), hosts={}, now=NOW, stale_days=THRESHOLD, coverage=coverage
    )


# ── the member rule (pure) ──────────────────────────────────────────────


def test_every_source_22_days_ago_under_the_threshold_is_silent_everywhere() -> None:
    signal = _signal()
    verdict = _decide(signal, _ctx(22, 22))
    assert not verdict.holds and verdict.reason == rescope.SILENT_EVERYWHERE
    assert verdict.reason in rescope.SOURCE_EVIDENCE
    assert verdict.evidence.startswith("asset laptop-1: sensor defender last seen ")
    assert "intune: " in verdict.evidence and "(22 days)" in verdict.evidence
    assert f"signal {signal.id}" in verdict.evidence


def test_every_source_35_days_ago_is_handed_to_stale() -> None:
    verdict = _decide(_signal(), _ctx(35, 35))
    assert not verdict.holds and verdict.reason == rescope.HANDED_TO_STALE
    assert "past the 30-day threshold" in verdict.evidence


def test_edr_silent_but_device_management_seen_yesterday_is_a_real_gap() -> None:
    verdict = _decide(_signal(), _ctx(22, 1))
    assert verdict.holds and verdict.reason == rescope.STILL_UNCOVERED


def test_an_identity_sign_in_is_not_the_device_reporting() -> None:
    # A token refreshed server-side yesterday: the device is still silent everywhere it reports itself.
    verdict = _decide(_signal(), _ctx(22, 22, idp=1))
    assert verdict.reason == rescope.SILENT_EVERYWHERE
    assert "entra" not in verdict.evidence


def test_an_unknown_host_or_a_shared_name_keeps_the_gap() -> None:
    unknown = rescope.CoverageContext(sensor_seen={}, agents={})
    assert _decide(_signal(), unknown) == rescope.Verdict(True, rescope.NO_RULE)
    assert _decide(_signal(), _ctx(22, 22, assets=2)) == rescope.Verdict(True, rescope.NO_RULE)
    assert _decide(_signal(), None).reason == rescope.NOT_READABLE


def test_a_cve_tail_still_names_the_host() -> None:
    signal = _signal()
    signal.dedupe_key = f"{KEY}:cve-2026-1234"
    assert _decide(signal, _ctx(22, 22)).reason == rescope.SILENT_EVERYWHERE


# ── recording ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(("days", "reason"), [(22, "silent_everywhere"), (35, "handed_to_stale")])
async def test_recording_refuses_with_the_verdict(monkeypatch: pytest.MonkeyPatch, days: int, reason: str) -> None:
    async def _coverage(_db: Any, _org: Any, _signals: Any) -> Any:
        return _ctx(days, days)

    monkeypatch.setattr(rescope, "_coverage_context", _coverage)
    refused = await rescope.refused_premises(_Db(), ORG, [(KEY, {}, _days(1))], now=NOW, stale_days=THRESHOLD)  # type: ignore[arg-type]
    assert list(refused) == [KEY] and refused[KEY].startswith(f"{reason}: asset laptop-1: sensor defender")


async def test_recording_a_real_gap_or_an_unknown_host_refuses_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    state: dict[str, Any] = {"ctx": _ctx(22, 1)}

    async def _coverage(_db: Any, _org: Any, _signals: Any) -> Any:
        return state["ctx"]

    monkeypatch.setattr(rescope, "_coverage_context", _coverage)
    items: list[tuple[str, dict[str, Any], Any]] = [(KEY, {}, _days(1))]
    assert await rescope.refused_premises(_Db(), ORG, items, now=NOW, stale_days=THRESHOLD) == {}  # type: ignore[arg-type]
    state["ctx"] = rescope.CoverageContext(sensor_seen={}, agents={})
    assert await rescope.refused_premises(_Db(), ORG, items, now=NOW, stale_days=THRESHOLD) == {}  # type: ignore[arg-type]


async def test_record_signal_raises_for_a_host_named_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.cases import signal_record
    from app.services.ctem.signals import signals as ctem_signals

    async def _coverage(_db: Any, _org: Any, _signals: Any) -> Any:
        return _ctx(22, 22)

    async def _profile(_db: Any, _org: Any) -> Any:
        return 7, SimpleNamespace(attack_surface=SimpleNamespace(stale_after_days=THRESHOLD))

    from app.services.organization import profile as org_context

    monkeypatch.setattr(org_context, "current_profile", _profile)
    monkeypatch.setattr(rescope, "_coverage_context", _coverage)
    db = _Db()
    if not hasattr(db, "begin_nested"):

        class _Nested:
            async def __aenter__(self) -> None:
                return None

            async def __aexit__(self, *_a: Any) -> bool:
                return False

        db.begin_nested = lambda: _Nested()  # type: ignore[attr-defined]
    with pytest.raises(ctem_signals.SignalError, match="silent_everywhere"):
        await signal_record.record_signal(
            db,  # type: ignore[arg-type]
            organization_id=ORG,
            signal=ctem_signals.SignalInput(
                trigger_path="blind_spot",
                lens="inside",
                source_provider="xtm_one",
                subject_kind="asset",
                subject_ref="laptop-1",
                evidence={"summary": "EDR last seen 22 days ago"},
                dedupe_key=KEY,
            ),
            recorded_via="tool",
            recorded_by="agent",
            now=NOW,
        )


# ── the daily pass closes an open case of this shape ─────────────────────


async def test_the_daily_pass_closes_an_open_case_not_relevant(
    world: SimpleNamespace, no_case_data: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.ctem.cases import close_cancel

    async def _coverage(_db: Any, _org: Any, _signals: Any) -> Any:
        return _ctx(22, 22)

    async def _answer(_db: Any, _case: Any, *, now: Any, asked_before: Any = None) -> int:
        return 1

    async def _profile(_db: Any, _org: Any) -> Any:
        return SimpleNamespace(version=7), SimpleNamespace(attack_surface=SimpleNamespace(stale_after_days=THRESHOLD))

    from app.services.organization import profile as org_context

    monkeypatch.setattr(org_context, "current_profile", _profile)
    monkeypatch.setattr(rescope, "_coverage_context", _coverage)
    monkeypatch.setattr(close_cancel, "answer_open_evidence_requests", _answer)
    case = _gap_case(world, [_signal()])
    out = await _run(world, _Db(), trigger_paths=["blind_spot"], dry_run=False)
    assert out["closed"] == 1 and out["by_reason"] == {rescope.SILENT_EVERYWHERE: 1}
    assert case.state == "resolved" and case.resolution_kind == "not_relevant"
