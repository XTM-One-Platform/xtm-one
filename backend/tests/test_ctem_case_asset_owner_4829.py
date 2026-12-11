# SPDX-License-Identifier: Apache-2.0

"""A CTEM case's inventory asset rows carry the inventory owner (#4829).

The owner-notice decision named a laptop user "not known in the inventory" although
the inventory held the device's owner: the mobilize run drafted the recipients from an
earlier case note that had dropped one owner, and ``get_ctem_case`` rows carried no
``owner``. The rows now carry ``owner`` (``None`` when empty) and ``primary_user`` when
a source reports it, read at answer time; the threat-response persona resolves the
recipients from those rows, never from a note.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any, cast

import pytest

from app.agents import builtin_agents as ba
from app.services import ctem_case_assets as case_assets

_PERSONA = Path(ba.__file__).parent / "seed_data" / "agent_persona" / "ctem-threat-response-orchestrator.md"

LAPTOP_A, LAPTOP_B, LAPTOP_C, LAPTOP_D = (uuid.uuid4() for _ in range(4))


class _Result(list[Any]):
    def all(self) -> list[Any]:
        return list(self)


class _Nested:
    async def __aenter__(self) -> _Nested:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _Db:
    """Answers the owner read with ``(asset_id, owner, primary_user)`` rows."""

    def __init__(self, found: list[tuple[uuid.UUID, str | None, str | None]]):
        self.found = found
        self.reads = 0

    def begin_nested(self) -> _Nested:
        return _Nested()

    async def execute(self, _statement: Any) -> _Result:
        self.reads += 1
        return _Result(self.found)


class _Broken(_Db):
    async def execute(self, _statement: Any) -> _Result:
        raise RuntimeError("store down")


def _row(asset_id: uuid.UUID, name: str) -> dict[str, Any]:
    return {"name": name, "asset_id": str(asset_id), "id_space": case_assets.ID_SPACE, "provenance": "issue"}


def _notice_recipients(rows: list[dict[str, Any]], note: str) -> list[str]:
    """The recipients the persona's rule builds: from the rows' owner, never from *note*."""
    del note  # an earlier note is never the source of a recipient
    out: list[str] = []
    for row in rows:
        if not row.get("asset_id"):
            out.append(f"the user of {row['name']} (not known in the inventory)")
        elif row.get("owner"):
            out.append(str(row["owner"]))
        else:
            out.append(f"the user of {row['name']} (no owner recorded)")
    return out


@pytest.mark.asyncio
async def test_three_inventory_devices_with_an_owner_all_return_it() -> None:
    rows = [_row(LAPTOP_A, "laptop-a"), _row(LAPTOP_B, "laptop-b"), _row(LAPTOP_C, "laptop-c")]
    db = _Db(
        [
            (LAPTOP_A, "alice@example.com", None),
            (LAPTOP_B, "bob@example.com", "bob"),
            (LAPTOP_C, "carol@example.com", ""),
        ]
    )
    await case_assets.enrich_owners(cast(Any, db), rows)
    assert [r["owner"] for r in rows] == ["alice@example.com", "bob@example.com", "carol@example.com"]
    assert rows[1]["primary_user"] == "bob"
    # A source that reports no primary user adds no key.
    assert "primary_user" not in rows[0] and "primary_user" not in rows[2]
    assert db.reads == 1


@pytest.mark.asyncio
async def test_an_empty_owner_is_null_and_reads_no_owner_recorded() -> None:
    rows = [_row(LAPTOP_D, "laptop-d"), _row(LAPTOP_A, "laptop-a")]
    await case_assets.enrich_owners(cast(Any, _Db([(LAPTOP_D, "  ", None), (LAPTOP_A, None, None)])), rows)
    assert rows[0]["owner"] is None and rows[1]["owner"] is None
    recipients = _notice_recipients(rows, note="")
    assert recipients == ["the user of laptop-d (no owner recorded)", "the user of laptop-a (no owner recorded)"]
    assert not any("not known in the inventory" in r for r in recipients)


@pytest.mark.asyncio
async def test_rows_outside_the_inventory_and_a_broken_store_are_left_as_they_are() -> None:
    ghost: dict[str, Any] = {"name": "ghost-1", "provenance": "issue"}
    module: dict[str, Any] = {"name": "x", "asset_id": "not-a-uuid"}
    db = _Db([])
    await case_assets.enrich_owners(cast(Any, db), [ghost, module])
    assert "owner" not in ghost and "owner" not in module and db.reads == 0

    row = _row(LAPTOP_A, "laptop-a")
    await case_assets.enrich_owners(cast(Any, _Broken([])), [row])
    assert "owner" not in row


@pytest.mark.asyncio
async def test_the_owner_notice_names_all_three_owners_when_the_earlier_note_omits_one() -> None:
    rows = [_row(LAPTOP_A, "laptop-a"), _row(LAPTOP_B, "laptop-b"), _row(LAPTOP_C, "laptop-c")]
    db = _Db(
        [
            (LAPTOP_A, "alice@example.com", None),
            (LAPTOP_B, "bob@example.com", None),
            (LAPTOP_C, "carol@example.com", None),
        ]
    )
    await case_assets.enrich_owners(cast(Any, db), rows)
    note = "Scoping: laptop-a owned by alice@example.com, laptop-b owned by bob@example.com, laptop-c affected."
    assert _notice_recipients(rows, note) == ["alice@example.com", "bob@example.com", "carol@example.com"]


def test_the_case_read_tool_enriches_the_owners() -> None:
    from app.services.builtin_tools import ctem_cases as tool

    source = Path(tool.__file__).read_text(encoding="utf-8")
    assert 'case_assets.enrich_owners(db, rendered.get("assets"))' in source


def test_the_persona_resolves_the_recipients_from_the_case_rows_never_from_a_note() -> None:
    text = _PERSONA.read_text(encoding="utf-8")
    step = text[text.index("5. **Mobilization.**") : text.index("6. **Re-test.**")]
    assert "resolved per device from the `owner` of the case's asset rows in `get_ctem_case`" in step
    assert "never from an earlier note" in step
    assert '"not known in the inventory" only for a device absent from the inventory' in step
    assert '"no owner recorded" only when its `owner` is empty' in step
