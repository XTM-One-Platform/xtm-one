# SPDX-License-Identifier: Apache-2.0

"""#2821: a signal refused while intake is paused is kept and recorded once it reopens.

Pause, refuse a signal for a CVE on N assets, resume: the signal is recorded through the
same recorder and scope gate as a live delivery, so its case opens or joins. The CTEM
personas never tell an agent to file a retry work item no assignment takes.
"""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import intake_pause, refused_replay, signal_record
from app.services.ctem.core import redis_connection
from app.services.ctem.scheduling import signal_purge as purge
from app.services.ctem.signals import signal_refused as refused
from app.services.ctem.signals import signals as ctem_signals

ORG = uuid.UUID("00000000-0000-4000-8000-0000000000aa")
ADMIN = "00000000-0000-4000-8000-000000000001"
_PERSONAS = Path(__file__).resolve().parents[1] / "app" / "agents" / "seed_data" / "agent_persona"


class _Redis:
    """A Redis enough for the pause and the kept signals: strings and one hash."""

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    async def set(self, key: str, value: str, nx: bool = False, ex: int | None = None) -> bool:
        if nx and key in self.data:
            return False
        self.data[key] = value
        return True

    async def get(self, key: str) -> Any:
        return self.data.get(key)

    async def exists(self, key: str) -> int:
        return int(key in self.data)

    async def delete(self, key: str) -> int:
        return int(self.data.pop(key, None) is not None)

    async def expire(self, key: str, seconds: int) -> bool:
        return key in self.data

    async def hexists(self, key: str, field: str) -> bool:
        return field in self.data.get(key, {})

    async def hlen(self, key: str) -> int:
        return len(self.data.get(key, {}))

    async def hset(self, key: str, field: str, value: str) -> int:
        self.data.setdefault(key, {})[field] = value
        return 1

    async def hgetall(self, key: str) -> dict[str, str]:
        return dict(self.data.get(key, {}))

    async def hdel(self, key: str, field: str) -> int:
        return int(self.data.get(key, {}).pop(field, None) is not None)


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> _Redis:
    fake = _Redis()

    async def _client() -> _Redis:
        return fake

    monkeypatch.setattr(redis_connection, "connect", _client)
    monkeypatch.setitem(intake_pause.LOCAL, "paused", False)
    monkeypatch.setitem(intake_pause.LOCAL, "status", None)
    return fake


def _cve(assets: list[str]) -> ctem_signals.SignalInput:
    return ctem_signals.SignalInput(
        trigger_path="new_vulnerability",
        source_provider="opencti",
        subject_kind="vulnerability",
        subject_ref="CVE-2026-12345",
        source_external_id="vulnerability--1",
        evidence={"cve": "CVE-2026-12345", "assets": assets},
    )


async def _refuse(signal: ctem_signals.SignalInput, via: str = "tool") -> ctem_signals.SignalIntakePausedError:
    with pytest.raises(ctem_signals.SignalIntakePausedError) as caught:
        await signal_record.record_signal(
            None,  # type: ignore[arg-type]
            organization_id=ORG,
            signal=signal,
            recorded_via=via,
            recorded_by="agent-1",
        )
    return caught.value


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The replay's recordings, through the same recorder and scope gate as live intake."""
    seen: list[dict[str, Any]] = []

    async def _one(sessions: Any, entry: dict[str, Any]) -> None:
        signal = refused._input(entry["signal"])
        if await intake_pause.intake_paused():
            raise ctem_signals.SignalIntakePausedError()
        seen.append(
            {
                "org": entry["organization_id"],
                "by": entry["recorded_by"],
                "via": entry["recorded_via"],
                "signal": signal,
            }
        )

    monkeypatch.setattr(refused_replay, "_record_one", _one)
    return seen


async def test_a_refused_signal_is_kept_and_recorded_after_resume(
    redis: _Redis, recorded: list[dict[str, Any]]
) -> None:
    await purge.pause_intake()
    exc = await _refuse(_cve(["host-1", "host-2", "host-3"]))
    assert exc.kept is True and exc.code == "intake_busy"
    assert str(exc) == ctem_signals.INTAKE_KEPT_DETAIL and "do not retry" in str(exc)
    assert await refused.kept_count() == 1

    # Still paused: nothing is replayed, everything stays kept.
    assert await refused_replay.replay(sessions=object()) == {"recorded": 0, "dropped": 0, "left": 1}

    await purge.resume_intake()
    done = await refused_replay.replay(sessions=object())
    assert done == {"recorded": 1, "dropped": 0, "left": 0}
    assert await refused.kept_count() == 0
    [one] = recorded
    assert one["org"] == str(ORG) and one["by"] == "agent-1" and one["via"] == "tool"
    assert one["signal"].evidence == {"cve": "CVE-2026-12345", "assets": ["host-1", "host-2", "host-3"]}
    assert one["signal"].dedupe_key == "new_vulnerability:opencti:vulnerability--1"


async def test_the_same_change_refused_twice_is_kept_once_its_latest_sighting_winning(
    redis: _Redis, recorded: list[dict[str, Any]]
) -> None:
    await purge.pause_intake()
    await _refuse(_cve(["host-1"]))
    await _refuse(_cve(["host-1", "host-2"]))
    assert await refused.kept_count() == 1
    await purge.resume_intake()
    await refused_replay.replay(sessions=object())
    assert [r["signal"].evidence["assets"] for r in recorded] == [["host-1", "host-2"]]


async def test_the_store_is_bounded(redis: _Redis, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(refused, "MAX_KEPT", 1)
    await purge.pause_intake()
    assert (await _refuse(_cve(["a"]))).kept is True
    other = ctem_signals.SignalInput(
        trigger_path="new_exposure", source_provider="manual", subject_kind="asset", subject_ref="b.example"
    )
    full = await _refuse(other)
    # Not kept: the caller is told to retry, as before #2821.
    assert full.kept is False and str(full) == ctem_signals.INTAKE_PAUSED_DETAIL


async def test_a_store_down_falls_back_to_the_retryable_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(intake_pause.LOCAL, "paused", True)

    async def _down() -> Any:
        raise ConnectionError("no redis")

    monkeypatch.setattr(redis_connection, "connect", _down)
    exc = await _refuse(_cve(["a"]))
    assert exc.kept is False and str(exc) == ctem_signals.INTAKE_PAUSED_DETAIL


async def test_a_kept_signal_the_replay_refuses_is_dropped_not_retried_forever(
    redis: _Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    await purge.pause_intake()
    await _refuse(_cve(["a"]))
    await purge.resume_intake()

    async def _bad(sessions: Any, entry: dict[str, Any]) -> None:
        raise ctem_signals.SignalError("the source is switched off")

    monkeypatch.setattr(refused_replay, "_record_one", _bad)
    assert await refused_replay.replay(sessions=object()) == {"recorded": 0, "dropped": 1, "left": 0}
    assert await refused.kept_count() == 0


@pytest.mark.parametrize("failure", [RuntimeError("lock timeout"), ConnectionError("database gone")])
async def test_a_transient_replay_failure_keeps_the_signal_for_the_next_replay(
    redis: _Redis, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    """#2849: only a deterministic refusal drops a kept signal; a transient failure keeps it, counted left."""
    await purge.pause_intake()
    await _refuse(_cve(["a"]))
    await purge.resume_intake()

    async def _transient(sessions: Any, entry: dict[str, Any]) -> None:
        raise failure

    monkeypatch.setattr(refused_replay, "_record_one", _transient)
    assert await refused_replay.replay(sessions=object()) == {"recorded": 0, "dropped": 0, "left": 1}
    assert await refused.kept_count() == 1

    async def _ok(sessions: Any, entry: dict[str, Any]) -> None:
        return None

    monkeypatch.setattr(refused_replay, "_record_one", _ok)
    assert await refused_replay.replay(sessions=object()) == {"recorded": 1, "dropped": 0, "left": 0}
    assert await refused.kept_count() == 0


async def test_a_malformed_kept_entry_is_dropped(redis: _Redis) -> None:
    """#2849: an entry that cannot be read back is refused for good, never retried."""
    await purge.resume_intake()
    client = await redis_connection.connect()
    await client.hset(refused.KEY, "org:tool:k", "{not json")
    assert await refused_replay.replay(sessions=object()) == {"recorded": 0, "dropped": 1, "left": 0}
    assert await refused.kept_count() == 0


async def test_the_purge_replays_right_after_the_delete_step(
    redis: _Redis, monkeypatch: pytest.MonkeyPatch, recorded: list[dict[str, Any]]
) -> None:
    order: list[str] = []

    async def _cases(sessions: Any, actor_id: Any, *, progress: Any, **_kw: Any) -> int:
        # A source pushes during the delete step: refused and kept.
        exc = await _refuse(_cve(["host-1"]), via="listener")
        order.append(f"refused kept={exc.kept}")
        return 0

    async def _signals(sessions: Any, *, progress: Any) -> int:
        return 0

    async def _raised(db: Any) -> dict[str, int]:
        return {}

    async def _noop(*_a: Any, **_k: Any) -> None:
        return None

    async def _resync(**_kw: Any) -> dict[str, Any]:
        order.append(f"resync recorded_before={len(recorded)}")
        return {}

    async def _reraise(_sessions: Any) -> int:
        return 0

    from app.services.ctem.scheduling import signal_resync as ctem_signal_resync

    monkeypatch.setattr(purge, "purge_cases", _cases)
    monkeypatch.setattr(purge, "purge_signals", _signals)
    monkeypatch.setattr(purge, "clear_raised_state", _raised)
    monkeypatch.setattr(purge, "_audit", _noop)
    monkeypatch.setattr(purge, "_announce", _noop)
    monkeypatch.setattr(ctem_signal_resync, "reraise_held", _reraise)

    async def _snapshot(_sessions: Any) -> dict[str, int]:
        return {"kept": 0, "not_kept": 0}

    monkeypatch.setattr(purge, "snapshot_manual", _snapshot)

    async def _no_hand_made_cases(_sessions: Any) -> dict[str, Any]:
        return {"manual_cases_kept": 0, "manual_case_signals_kept": 0, "kept_case_ids": []}

    monkeypatch.setattr(purge, "keep_manual_cases", _no_hand_made_cases)

    class _Session:
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *exc: Any) -> None:
            return None

        async def commit(self) -> None:
            return None

    assert await purge._take_job() is True
    status = purge.new_status("j2821", SimpleNamespace(id=uuid.UUID(ADMIN)), resync=True)
    done = await purge.run_job(status, uuid.UUID(ADMIN), sessions=_Session, resync=_resync)
    assert done["state"] == "done", done["error"]
    # Recorded before the resync starts, and the resume step reads done during the resync.
    assert order == ["refused kept=True", "resync recorded_before=1"]
    assert done["steps"]["resume"] == {
        "state": "done",
        "counts": {"replayed": 1, "dropped": 0, "progress": {"done": 1, "total": 1}},
    }
    assert await refused.kept_count() == 0


def test_the_background_passes_replay_first() -> None:
    from app.services.ctem.scheduling import background_passes as passes

    assert passes.PASSES[0][0] == "refused-signal replay"


def test_a_kept_entry_round_trips_through_json() -> None:
    clean = ctem_signals.normalize(_cve(["a"]))
    entry = json.loads(refused._entry(ORG, clean, "api", "user-1"))
    assert refused._input(entry["signal"]) == clean


@pytest.mark.parametrize("name", ["ctem-threat-response-orchestrator.md", "ctem-vuln-prioritization-orchestrator.md"])
def test_no_ctem_persona_tells_an_agent_to_file_a_retry_item(name: str) -> None:
    text = (_PERSONAS / name).read_text(encoding="utf-8")
    assert "retry item" not in text
    assert "Never file a work item to retry a signal" in text
    assert "When `record_ctem_signal` answers `kept`" in text
    assert "call it at most once more after the delay it names" in text


def test_every_work_item_key_the_ctem_personas_name_for_an_agent_inbox_has_a_seeded_consumer() -> None:
    """A `ctem:f<N>:...:` item a CTEM persona tells its agent to file for itself has a work_item assignment."""
    from app.agents.builtin_agents import BUILTIN_ASSIGNMENTS

    prefixes = {
        str((a.get("trigger_config") or {}).get("correlation_prefix") or "")
        for a in BUILTIN_ASSIGNMENTS
        if a.get("trigger_type") == "work_item"
    } - {""}
    owned_by_you = re.compile(r"keyed `(ctem:f\d+:[a-z-]+:)` followed by the case id, owned by you")
    for path in sorted(_PERSONAS.glob("ctem-*.md")):
        for key in owned_by_you.findall(path.read_text(encoding="utf-8")):
            if key.endswith(":case:"):
                continue  # the case loop item is the loop itself, run by the case event.
            assert any(key.startswith(p) or p.startswith(key) for p in prefixes), f"{path.name}: {key} has no consumer"
