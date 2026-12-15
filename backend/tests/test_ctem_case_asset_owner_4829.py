# SPDX-License-Identifier: Apache-2.0

"""A CTEM case's inventory asset rows carry the asset's people (#4829, #5583).

The owner-notice decision named a laptop user "not known in the inventory" although
the inventory held the device's owner: the mobilize run drafted the recipients from an
earlier case note that had dropped one owner, and ``get_ctem_case`` rows carried no
owner. The rows now carry ``asset_owner`` (``None`` when empty) and ``device_user`` when
a source reports it (#5583: the retired ``owner`` text split in two), read at answer
time, each with its inventory identity when one matches; the threat-response persona
resolves the recipients from those rows, never from a note.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any, cast

import pytest

from app.agents import builtin_agents as ba
from app.services import ctem_case_assets as case_assets

_PERSONA = Path(ba.__file__).parent / "seed_data" / "agent_persona" / "ctem-threat-response-orchestrator.md"

ORG = uuid.uuid4()
LAPTOP_A, LAPTOP_B, LAPTOP_C, LAPTOP_D = (uuid.uuid4() for _ in range(4))
IDENTITY = uuid.uuid4()


class _Result(list[Any]):
    def all(self) -> list[Any]:
        return list(self)


class _Nested:
    async def __aenter__(self) -> _Nested:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _Db:
    """Answers the people read with ``(asset_id, org, asset_owner, device_user)`` rows, then the identity read."""

    def __init__(
        self,
        found: list[tuple[uuid.UUID, str | None, str | None]],
        identities: list[tuple[uuid.UUID, str, str, dict[str, Any]]] | None = None,
    ):
        self.found = [(a, ORG, o, u) for a, o, u in found]
        self.identities = identities or []
        self.reads = 0

    def begin_nested(self) -> _Nested:
        return _Nested()

    async def execute(self, _statement: Any) -> _Result:
        self.reads += 1
        return _Result(self.found if self.reads == 1 else self.identities)


class _Broken(_Db):
    async def execute(self, _statement: Any) -> _Result:
        raise RuntimeError("store down")


def _row(asset_id: uuid.UUID, name: str) -> dict[str, Any]:
    return {"name": name, "asset_id": str(asset_id), "id_space": case_assets.ID_SPACE, "provenance": "issue"}


def _notice_recipients(rows: list[dict[str, Any]], note: str) -> list[str]:
    """The recipients the persona's rule builds: the device user, else the asset owner, never *note*."""
    del note  # an earlier note is never the source of a recipient
    out: list[str] = []
    for row in rows:
        if not row.get("asset_id"):
            out.append(f"the user of {row['name']} (not known in the inventory)")
        elif row.get("device_user") or row.get("asset_owner"):
            out.append(str(row.get("device_user") or row["asset_owner"]))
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
    assert [r["asset_owner"] for r in rows] == ["alice@example.com", "bob@example.com", "carol@example.com"]
    assert rows[1]["device_user"] == "bob"
    # A source that reports no device user adds no key.
    assert "device_user" not in rows[0] and "device_user" not in rows[2]
    # The retired text is never written back.
    assert all("owner" not in r and "primary_user" not in r for r in rows)


@pytest.mark.asyncio
async def test_a_person_matching_an_inventory_identity_is_linked() -> None:
    rows = [_row(LAPTOP_A, "laptop-a")]
    identity_fields = {"category": {"value": "identity"}, "status": {"value": "active"}}
    db = _Db(
        [(LAPTOP_A, "IT Ops", "Alice Martin")],
        identities=[(IDENTITY, "Alice Martin", "alice martin", identity_fields)],
    )
    await case_assets.enrich_owners(cast(Any, db), rows)
    assert rows[0]["device_user"] == "Alice Martin"
    assert rows[0]["device_user_identity"]["id"] == str(IDENTITY)
    assert rows[0]["device_user_identity"]["status"] == "active"
    # Free text with no identity of that name stays text alone.
    assert rows[0]["asset_owner"] == "IT Ops" and "asset_owner_identity" not in rows[0]


@pytest.mark.asyncio
async def test_an_empty_owner_is_null_and_reads_no_owner_recorded() -> None:
    rows = [_row(LAPTOP_D, "laptop-d"), _row(LAPTOP_A, "laptop-a")]
    await case_assets.enrich_owners(cast(Any, _Db([(LAPTOP_D, "  ", None), (LAPTOP_A, None, None)])), rows)
    assert rows[0]["asset_owner"] is None and rows[1]["asset_owner"] is None
    recipients = _notice_recipients(rows, note="")
    assert recipients == ["the user of laptop-d (no owner recorded)", "the user of laptop-a (no owner recorded)"]
    assert not any("not known in the inventory" in r for r in recipients)


@pytest.mark.asyncio
async def test_rows_outside_the_inventory_and_a_broken_store_are_left_as_they_are() -> None:
    ghost: dict[str, Any] = {"name": "ghost-1", "provenance": "issue"}
    module: dict[str, Any] = {"name": "x", "asset_id": "not-a-uuid"}
    db = _Db([])
    await case_assets.enrich_owners(cast(Any, db), [ghost, module])
    assert "asset_owner" not in ghost and "asset_owner" not in module and db.reads == 0

    row = _row(LAPTOP_A, "laptop-a")
    await case_assets.enrich_owners(cast(Any, _Broken([])), [row])
    assert "asset_owner" not in row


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
    assert "from the `device_user`, else the `asset_owner`, of the case's asset rows in `get_ctem_case`" in step
    assert "never from an earlier note" in step
    assert '"not known in the inventory" only for a device absent from the inventory' in step
    assert '"no owner recorded" only when both are empty' in step
    assert "the CTEM owner alone routes the case" in step
