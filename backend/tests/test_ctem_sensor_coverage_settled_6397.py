# SPDX-License-Identifier: Apache-2.0

"""#6397: the sensor-coverage pass never re-raises a device a person settled, nor an offline one.

- ``sensor_silent`` with the EDR record as the device's only dated source, past the threshold: handed to stale.
- ``no_sensor`` whose remaining device-reported sources are all past the threshold: handed to stale; a fresh
  sighting keeps the gap (no regression).
- A device whose latest case on any path closed ``not_relevant``, unseen since: ``closed_not_relevant``; a new
  sighting after the close raises again. A lifecycle tag or an EDR record excluded from its sync: ``retired``.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import case_rescope as rescope
from app.services.ctem.cases import sensor_coverage as coverage
from app.services.ctem.cases import sensor_pass
from tests.test_ctem_case_rescope_4181 import NOW, ORG, _Db

THRESHOLD = 30


def _days(n: float) -> Any:
    return NOW - timedelta(days=n)


def _signal(detail: str, device: str, **evidence: Any) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        trigger_path="blind_spot",
        dedupe_key=f"blind_spot:xtm_one:{detail}:{device}",
        subject_ref="laptop",
        evidence={"event": "sensor_coverage_gap", "detail": detail, **evidence},
        observed_at=NOW,
        decision={"outcome": "case"},
        state="case_opened",
        updated_at=None,
    )


def _decide(signal: Any, ctx: rescope.CoverageContext) -> rescope.Verdict:
    return rescope.decide_member(
        signal, records={}, sync_ids=set(), hosts={}, now=NOW, stale_days=THRESHOLD, coverage=ctx
    )


# ── fix 2: a sensor silent past the threshold, the EDR record the only dated source ──


def test_an_edr_only_device_silent_past_the_threshold_is_handed_to_stale() -> None:
    ctx = rescope.CoverageContext(
        sensor_seen={"asset:a1": _days(142)}, agents={}, device_seen={"asset:a1": (("defender", _days(142)),)}
    )
    verdict = _decide(_signal("sensor_silent", "asset:a1"), ctx)
    assert not verdict.holds and verdict.reason == rescope.HANDED_TO_STALE
    assert "no other source dates the device" in verdict.evidence and "142 days" in verdict.evidence


def test_an_edr_only_device_with_an_undated_other_source_is_handed_to_stale_too() -> None:
    ctx = rescope.CoverageContext(
        sensor_seen={"asset:a1": _days(142)},
        agents={},
        device_seen={"asset:a1": (("defender", _days(142)), ("opencrq", None))},
    )
    assert _decide(_signal("sensor_silent", "asset:a1"), ctx).reason == rescope.HANDED_TO_STALE


def test_a_device_whose_sources_were_not_read_keeps_still_stale() -> None:
    ctx = rescope.CoverageContext(sensor_seen={"asset:a1": _days(142)}, agents={})
    assert _decide(_signal("sensor_silent", "asset:a1"), ctx).reason == rescope.STILL_STALE


def test_a_fresher_other_source_keeps_the_silent_sensor_a_gap() -> None:
    ctx = rescope.CoverageContext(
        sensor_seen={"asset:a1": _days(142)},
        agents={},
        device_seen={"asset:a1": (("defender", _days(142)), ("intune", _days(2)))},
    )
    assert _decide(_signal("sensor_silent", "asset:a1"), ctx).reason == rescope.STILL_STALE


# ── fix 1: no_sensor through the premise check ─────────────────────────


def _no_sensor_ctx(*sources: tuple[str, Any]) -> rescope.CoverageContext:
    return rescope.CoverageContext(sensor_seen={}, agents={}, device_seen={"asset:a2": tuple(sources)})


def test_a_no_sensor_device_every_source_of_which_is_past_the_threshold_is_handed_to_stale() -> None:
    verdict = _decide(_signal("no_sensor", "asset:a2"), _no_sensor_ctx(("openaev", _days(140)), ("opencrq", _days(90))))
    assert not verdict.holds and verdict.reason == rescope.HANDED_TO_STALE
    assert "no EDR sensor" in verdict.evidence and "openaev: " in verdict.evidence


def test_a_live_device_with_no_edr_record_and_a_fresh_openaev_sighting_stays_no_sensor() -> None:
    # The no-regression test of #6397.
    ctx = _no_sensor_ctx(("openaev", _days(1)), ("opencrq", _days(90)))
    assert _decide(_signal("no_sensor", "asset:a2"), ctx).reason == rescope.STILL_UNCOVERED


def test_an_identity_provider_sign_in_alone_or_no_dated_source_keeps_the_gap() -> None:
    assert _decide(_signal("no_sensor", "asset:a2"), _no_sensor_ctx(("entra", _days(90)))).reason == (
        rescope.STILL_UNCOVERED
    )
    assert _decide(_signal("no_sensor", "asset:a2"), _no_sensor_ctx(("openaev", None))).reason == (
        rescope.STILL_UNCOVERED
    )
    assert _decide(_signal("no_sensor", "asset:a2"), rescope.CoverageContext(sensor_seen={}, agents={})).reason == (
        rescope.STILL_UNCOVERED
    )


async def test_recording_refuses_an_offline_no_sensor_device(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _ctx(_db: Any, _org: Any, _signals: Any) -> Any:
        return _no_sensor_ctx(("openaev", _days(140)), ("opencrq", _days(90)))

    monkeypatch.setattr(rescope, "_coverage_context", _ctx)
    refused = await rescope.refused_premises(
        _Db(),  # type: ignore[arg-type]
        ORG,
        [("blind_spot:xtm_one:no_sensor:asset:a2", {}, NOW)],
        now=NOW,
        stale_days=THRESHOLD,
    )
    assert refused["blind_spot:xtm_one:no_sensor:asset:a2"].startswith("handed_to_stale: device asset:a2")


# ── fixes 3 and 4: a device a person settled (pure) ─────────────────────


def _record(*, tags: list[str] | None = None, seen: float | None = 142) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        asset_id=uuid.uuid4(),
        name="mac-1",
        source="openaev",
        fields={"tags": tags} if tags else {},
        last_seen_at=_days(seen) if seen is not None else None,
    )


def test_a_device_closed_not_relevant_and_unseen_since_is_not_raised() -> None:
    why = coverage.settled_reason(
        _record(), "sensor_silent", closed_at=_days(1), freshest=_days(142), excluded_edr=False
    )
    assert why == "closed_not_relevant"


def test_a_sighting_after_the_close_raises_again() -> None:
    assert (
        coverage.settled_reason(_record(), "sensor_silent", closed_at=_days(10), freshest=_days(2), excluded_edr=False)
        is None
    )


def test_no_close_and_no_exclusion_settles_nothing() -> None:
    assert (
        coverage.settled_reason(_record(), "no_sensor", closed_at=None, freshest=_days(1), excluded_edr=False) is None
    )


def test_a_lifecycle_tag_or_an_excluded_edr_record_retires_the_device() -> None:
    assert (
        coverage.settled_reason(
            _record(tags=["Retired"]), "sensor_silent", closed_at=None, freshest=None, excluded_edr=False
        )
        == "retired"
    )
    assert (
        coverage.settled_reason(_record(), "no_sensor", closed_at=None, freshest=_days(1), excluded_edr=True)
        == "retired"
    )
    # An exclusion is about the EDR record: a silent sensor still on record is judged by the other rules.
    assert (
        coverage.settled_reason(_record(), "sensor_silent", closed_at=None, freshest=_days(1), excluded_edr=True)
        is None
    )


# ── the pass: settled and offline devices are counted, never recorded ──


async def test_the_pass_counts_settled_and_offline_devices_and_records_the_live_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.ctem.cases import case_publish, signal_admission, signal_record
    from app.services.ctem.signals import signal_sources as sources

    closed, offline, live = (
        SimpleNamespace(id=uuid.uuid4(), asset_id=uuid.uuid4(), name=n, source="openaev", fields={}, last_seen_at=s)
        for n, s in (("closed", _days(142)), ("offline", _days(140)), ("live", _days(1)))
    )
    pages = [[closed, offline, live]]
    recorded: list[Any] = []

    async def _true(*_a: Any, **_k: Any) -> bool:
        return True

    async def _devices(*_a: Any, **_k: Any) -> list[Any]:
        return pages.pop(0) if pages else []

    async def _empty(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    async def _settled(_db: Any, _org: Any, found: Any) -> dict[str, str]:
        return {coverage.device_key(closed): "closed_not_relevant"}

    async def _refused(_db: Any, _org: Any, items: Any, **_k: Any) -> dict[str, str]:
        keys = [key for key, _e, _o in items]
        assert f"blind_spot:xtm_one:no_sensor:{coverage.device_key(closed)}" not in keys
        return {f"blind_spot:xtm_one:no_sensor:{coverage.device_key(offline)}": "handed_to_stale: ..."}

    async def _record_signal(_db: Any, **kw: Any) -> tuple[Any, bool]:
        recorded.append(kw["signal"])
        return SimpleNamespace(), True

    async def _none(*_a: Any, **_k: Any) -> None:
        return None

    class _CommitDb:
        async def commit(self) -> None:
            return None

    monkeypatch.setattr(coverage, "_edr_present", _true)
    monkeypatch.setattr(coverage, "_read_devices", _devices)
    monkeypatch.setattr(coverage, "_sensor_seen", _empty)
    monkeypatch.setattr(coverage, "match_sensors", _empty)
    monkeypatch.setattr(coverage, "_settled", _settled)
    monkeypatch.setattr(rescope, "refused_premises", _refused)
    monkeypatch.setattr(signal_record, "record_signal", _record_signal)
    monkeypatch.setattr(signal_admission, "evaluate_after_record", _none)
    monkeypatch.setattr(case_publish, "publish_pending", _none)
    monkeypatch.setattr(sources, "is_excluded", lambda *_a: False)
    monkeypatch.setattr(sources, "excluded_for", _empty)
    out = await sensor_pass.evaluate(
        _CommitDb(),  # type: ignore[arg-type]
        organization_id=ORG,
        profile=None,
        stale_days=THRESHOLD,
        now=NOW,
    )
    assert [s.subject_ref for s in recorded] == ["live"]
    assert out["closed_not_relevant"] == 1 and out["no_sensor_offline"] == 1 and out["no_sensor"] == 1
    assert out["recorded"] == 1


class _Scripted:
    """Answers each ``execute`` with the next scripted row list (signals, freshest, syncs, records)."""

    def __init__(self, *answers: list[tuple[Any, ...]]) -> None:
        self.answers = list(answers)

    async def execute(self, *_a: Any, **_k: Any) -> Any:
        rows = self.answers.pop(0)
        return SimpleNamespace(all=lambda: rows)


def _edr_signal_row(record_id: uuid.UUID, external_id: str | None) -> tuple[Any, ...]:
    evidence: dict[str, Any] = {"source": "defender", "record_id": str(record_id)}
    if external_id is not None:
        evidence["external_id"] = external_id
    return ("mac-1", evidence, None, None, None)


async def test_an_edr_record_retires_the_device_only_when_its_own_id_was_excluded() -> None:
    record = _record()
    found: list[tuple[Any, str, dict[str, Any]]] = [(record, "no_sensor", {})]
    gone = uuid.uuid4()
    freshest = [(record.asset_id, _days(1))]
    own = _Scripted([_edr_signal_row(gone, "dev-42")], freshest, [("defender", ["dev-42"])], [])
    assert await coverage._settled(own, ORG, found) == {coverage.device_key(record): "retired"}  # type: ignore[arg-type]
    # Another id excluded on the same source, this record removed upstream: still a coverage gap.
    other = _Scripted([_edr_signal_row(gone, "dev-42")], freshest, [("defender", ["dev-7"])], [])
    assert await coverage._settled(other, ORG, found) == {}  # type: ignore[arg-type]
    # The same id excluded on another EDR source does not match either.
    elsewhere = _Scripted([_edr_signal_row(gone, "dev-42")], freshest, [("crowdstrike", ["dev-42"])], [])
    assert await coverage._settled(elsewhere, ORG, found) == {}  # type: ignore[arg-type]
    # A signal written before the external id was kept cannot prove an exclusion.
    legacy = _Scripted([_edr_signal_row(gone, None)], freshest)
    assert await coverage._settled(legacy, ORG, found) == {}  # type: ignore[arg-type]


async def test_an_unreadable_case_read_settles_nothing() -> None:
    class _Broken:
        async def execute(self, *_a: Any, **_k: Any) -> Any:
            raise RuntimeError("down")

    found: list[tuple[Any, str, dict[str, Any]]] = [(_record(), "no_sensor", {})]
    assert await coverage._settled(_Broken(), ORG, found) == {}  # type: ignore[arg-type]
