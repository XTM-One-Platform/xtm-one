"""#6223: a bounded append with an archive_key is accepted on a list already over its cap.

The PIR desk (#6170, step 7) bounds ``pirs.<pir>.hunt_groupings`` with
``keep_last_json`` 20, an ``archive_key`` and ``archive_evict``, without
``confirm_trim``. ``set_shared_state`` passed ``guard_trim=not confirm_trim``
whatever the archive, so on a list already holding 37 items the first bounded
append was refused ("would drop 18 ... while this call appends 1") and nothing
was written. With an archive every dropped item is copied whole before the
write, so the guard stands down; without one it still refuses.
"""

from __future__ import annotations

import copy
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

import app.services.shared_state as shared_state_service
from app.services.builtin_tools import build_shared_state_tools
from app.services.shared_state import apply_list_ops
from app.tools.base import ToolCall

_KEEP = 20
_STORED = 37


def _stored() -> dict[str, Any]:
    return {
        "pirs": {
            "p": {
                "hunt_groupings": [f"grouping-{n}" for n in range(_STORED)],
                "hunt_draft_ids": [f"draft-{n}" for n in range(_STORED)],
            }
        }
    }


def _install(monkeypatch) -> list[dict[str, Any]]:
    """A store holding one entry with 37 items under ``pirs.p``; writes go through apply_list_ops."""
    stored = _stored()
    calls: list[dict[str, Any]] = []

    async def _get(**kwargs):
        return {"key": kwargs["key"], "value": copy.deepcopy(stored), "notes": []}

    async def _upsert(**kwargs):
        calls.append(kwargs)
        if kwargs.get("archive"):
            return {"key": kwargs["key"], "value": {}, "notes": []}
        held = stored["pirs"]["p"]
        new, _ = apply_list_ops(
            copy.deepcopy(held),
            append=kwargs.get("append"),
            keep_last=kwargs.get("keep_last"),
            guard_trim=kwargs.get("guard_trim", False),
        )
        stored["pirs"]["p"] = new
        return {"key": kwargs["key"], "value": copy.deepcopy(stored), "notes": []}

    monkeypatch.setattr(shared_state_service, "get_state", _get)
    monkeypatch.setattr(shared_state_service, "upsert_state", _upsert)
    calls.append({"stored": stored})
    return calls


async def _set(**arguments):
    _, executor = build_shared_state_tools(SimpleNamespace(), str(uuid.uuid4()), str(uuid.uuid4()))
    return await executor.execute_tool(ToolCall(id=str(uuid.uuid4()), name="set_shared_state", arguments=arguments))


_BOUNDED = {
    "key": "opencti-pir-desk:state",
    "path": "pirs.p",
    "append_json": '{"hunt_groupings": ["grouping-new"], "hunt_draft_ids": ["draft-new"]}',
    "keep_last_json": f'{{"hunt_groupings": {_KEEP}, "hunt_draft_ids": {_KEEP}}}',
}


@pytest.mark.asyncio
async def test_a_bounded_append_with_an_archive_trims_a_list_of_37_and_archives_every_dropped_item(monkeypatch):
    calls = _install(monkeypatch)
    stored = calls.pop(0)["stored"]
    result = await _set(**_BOUNDED, archive_key="opencti-pir-desk:state:groupings-archive", archive_evict=True)
    assert not result.is_error, result.content
    assert "would drop" not in result.content
    archive, source = calls
    assert archive["archive"] is True and archive["key"].endswith("groupings-archive")
    assert archive["append"]["hunt_groupings"] == [f"grouping-{n}" for n in range(18)]
    assert archive["append"]["hunt_draft_ids"] == [f"draft-{n}" for n in range(18)]
    assert source["guard_trim"] is False
    assert source["expect_dropped"] == archive["append"]
    assert stored["pirs"]["p"]["hunt_groupings"] == [*(f"grouping-{n}" for n in range(18, _STORED)), "grouping-new"]
    assert len(stored["pirs"]["p"]["hunt_draft_ids"]) == _KEEP


@pytest.mark.asyncio
async def test_a_bounded_append_without_an_archive_still_refuses_and_writes_nothing(monkeypatch):
    calls = _install(monkeypatch)
    stored = calls.pop(0)["stored"]
    result = await _set(**_BOUNDED)
    assert "would drop 18" in result.content
    assert [c["guard_trim"] for c in calls] == [True]
    assert stored == _stored()


@pytest.mark.asyncio
async def test_confirm_trim_without_an_archive_still_lifts_the_guard(monkeypatch):
    calls = _install(monkeypatch)
    stored = calls.pop(0)["stored"]
    result = await _set(**_BOUNDED, confirm_trim=True)
    assert not result.is_error, result.content
    assert [c["guard_trim"] for c in calls] == [False]
    assert len(stored["pirs"]["p"]["hunt_groupings"]) == _KEEP
