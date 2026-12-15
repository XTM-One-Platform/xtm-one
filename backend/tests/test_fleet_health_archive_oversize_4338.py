"""#4338: an archive the platform already bounds is no ``oversize_state`` finding.

A built-in desk rolls its history list into an ``archive_key`` entry. Fleet
health judged that archive against the soft limit (32,768) while the platform
bounds it at the hard limit (65,536) and by the archive purge, so the finding
was permanent and the fleet could not clear it. Now an archive is reported
only over the hard limit, an archive's own retention (``keep_last`` /
``max_chars``) bounds every roll into it, and the Detection desk declares one
under the soft limit.
"""

from __future__ import annotations

import uuid
from pathlib import Path

import app.services.shared_state as shared_state_service
import pytest
from app.agents import openaev_detection_desk as desk
from app.services import fleet_health_signals as signals
from app.services.shared_state import (ARCHIVE_STAMP, archive_size_bound,
                                       fit_archive, value_size)
from tests.test_shared_state_list_ops import COMPANY_AGENT, _Session, _state

SOFT = 32_768
HARD = 65_536


@pytest.fixture
def limits(monkeypatch):
    monkeypatch.setattr(shared_state_service.settings, "shared_state_value_soft_limit_chars", SOFT)
    monkeypatch.setattr(shared_state_service.settings, "shared_state_value_hard_limit_chars", HARD)
    monkeypatch.setattr(shared_state_service.settings, "shared_state_list_max_items", 0)


def _history(start: int, count: int, width: int = 600) -> list[dict]:
    return [{"n": i, "gap": "x" * width} for i in range(start, start + count)]


# ── the finding ───────────────────────────────────────────────────────────


def test_an_archive_between_the_soft_and_the_hard_limit_is_no_finding():
    rows = [("desk:state:history-archive", 40_000, False), ("desk:other-archive", 50_000, True)]
    assert signals.oversize_state_keys(rows, {"desk:state:history-archive"}, hard=HARD) == []


def test_an_archive_over_the_hard_limit_is_still_a_finding():
    rows = [("desk:state:history-archive", HARD + 1, False), ("stamped", HARD + 10, True)]
    assert signals.oversize_state_keys(rows, {"desk:state:history-archive"}, hard=HARD) == [
        "desk:state:history-archive",
        "stamped",
    ]


def test_a_plain_entry_over_the_soft_limit_is_still_a_finding():
    rows = [("desk:state", 40_000, False)]
    assert signals.oversize_state_keys(rows, {"desk:state:history-archive"}, hard=HARD) == ["desk:state"]


def test_the_archive_keys_are_read_from_the_retention_policies():
    policies = [{"keep_last": 50, "archive_key": "a"}, {"max_chars": 10}, None, {"archive_key": 3}]
    assert signals.archive_keys(policies) == {"a"}


def test_the_hint_no_longer_sends_an_archive_to_keep_last_json():
    advice = signals.FINDING_ADVICE["oversize_state"]
    assert "archive key" in advice and "own retention" in advice


# ── the archive's own bound ───────────────────────────────────────────────


def test_an_archive_bound_is_its_max_chars_when_lower_than_the_hard_limit(limits):
    assert archive_size_bound(None) == HARD
    assert archive_size_bound({"max_chars": 24_000}) == 24_000
    assert archive_size_bound({"max_chars": 100_000}) == HARD


def test_fit_archive_keeps_an_archive_under_its_own_max_chars(limits):
    value = {"history": [{**item, ARCHIVE_STAMP: "2026-12-01T00:00:00+00:00"} for item in _history(0, 50)]}
    value["history"] += _history(100, 3)
    dropped = fit_archive(value, {"history": 3}, {"max_chars": 24_000})
    assert dropped > 0 and value_size(value) <= 24_000
    assert [r["n"] for r in value["history"][-3:]] == [100, 101, 102]


def test_fit_archive_honours_the_archive_keep_last(limits):
    value = {"history": _history(0, 30, width=10)}
    fit_archive(value, {"history": 5}, {"keep_last": 10})
    assert [r["n"] for r in value["history"]] == list(range(20, 30))


@pytest.mark.asyncio
async def test_repeated_roll_overs_never_refuse_a_write_and_stay_under_the_bound(monkeypatch, limits):
    archive = _state({})
    archive.key = desk.STATE_ARCHIVE_KEY
    archive.retention = dict(desk.STATE_ARCHIVE_RETENTION)
    for roll in range(40):
        source = _state({"history": _history(roll * 100, 50)})
        source.retention = {"keep_last": 50, "archive_key": desk.STATE_ARCHIVE_KEY}
        queue = [_Session(source), _Session(archive)]
        monkeypatch.setattr("app.core.database.async_session", lambda queue=queue: queue.pop(0))
        out = await shared_state_service.upsert_state(
            user_id=str(uuid.uuid4()),
            key=desk.STATE_KEY,
            append={"history": _history(roll * 100 + 50, 2)},
            writer=COMPANY_AGENT,
            is_company_managed=True,
        )
        assert out["rolled_to"] == desk.STATE_ARCHIVE_KEY
        assert value_size(archive.value) <= desk.STATE_ARCHIVE_RETENTION["max_chars"] < SOFT
    assert archive.value["history"][-1]["n"] == 39 * 100 + 1


# ── the seeded Detection desk ─────────────────────────────────────────────


def test_the_detection_desk_archive_bound_is_under_the_soft_limit():
    assert desk.STATE_ARCHIVE_KEY.startswith(desk.STATE_KEY)
    assert 0 < desk.STATE_ARCHIVE_RETENTION["max_chars"] < SOFT
    assert desk.STATE_ARCHIVE_TERMINAL


def test_the_detection_desk_persona_names_its_archive_and_its_bound():
    text = (Path(desk.__file__).parent / "seed_data" / "agent_persona" / f"{desk.ORCHESTRATOR}.md").read_text(
        encoding="utf-8"
    )
    assert f"`{desk.STATE_ARCHIVE_KEY}`" in text
    assert f"max_chars {desk.STATE_ARCHIVE_RETENTION['max_chars']}" in text
    assert f'"{desk.STATE_ARCHIVE_TERMINAL}"' in text
