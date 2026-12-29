"""The PIRs of the connected OpenCTI (#11589), split out of the removed platform draft (#5187).

The PIR list is read page after page, an unreadable OpenCTI is reported and
never fails the page, a save names each PIR it stores, and the lazy backfill
fills only the missing names.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

from app.services.organization import opencti_pirs as d
from app.services.organization import profile as oc


def test_the_pir_picker_lists_each_pir_once_by_name():
    rows = d.opencti_pirs(
        {
            "pirs": {
                "edges": [
                    {"node": {"id": "pir-1", "name": "Ransomware on energy"}},
                    {"node": {"id": "pir-1", "name": "dup"}},
                    {"node": {"id": "pir-2", "name": ""}},
                    {"node": {"id": ""}},
                ]
            }
        }
    )
    assert rows == [{"id": "pir-1", "name": "Ransomware on energy"}, {"id": "pir-2", "name": "pir-2"}]
    assert d.opencti_pirs({}) == []


async def test_the_pir_list_says_why_when_opencti_is_not_connected(monkeypatch):
    from app.services.ctem.core import product_credentials

    async def no_creds(db, user_id, provider):
        return None

    monkeypatch.setattr(product_credentials, "user_creds", no_creds)
    assert await d.list_pirs(SimpleNamespace(), user_id=uuid.uuid4()) == ([], "not_connected", "")


async def test_the_pir_list_gives_the_opencti_url_even_when_unreadable(monkeypatch):
    from app.integrations.providers.opencti import _common
    from app.services.ctem.core import product_credentials

    async def creds(db, user_id, provider):
        return "https://opencti.example/", {"Authorization": "Bearer x"}

    async def no_pirs(client, base_url, headers, query, variables=None):
        return {}, "PIRs are Enterprise Edition"

    monkeypatch.setattr(product_credentials, "user_creds", creds)
    monkeypatch.setattr(_common, "_graphql", no_pirs)
    assert await d.list_pirs(SimpleNamespace(), user_id=uuid.uuid4()) == ([], "unreadable", "https://opencti.example")


async def test_the_pir_read_follows_every_page_past_the_first_hundred(monkeypatch):
    """#11589: 250 PIRs are read in 3 pages, none left unnamed."""
    from app.integrations.providers.opencti import _common

    total = 250
    calls: list[dict] = []

    async def paged(client, base_url, headers, query, variables=None):
        calls.append(dict(variables or {}))
        start = int(variables.get("after") or 0)
        end = min(start + variables["first"], total)
        edges = [{"node": {"id": f"pir-{i}", "name": f"PIR {i}"}} for i in range(start, end)]
        return {"pirs": {"edges": edges, "pageInfo": {"hasNextPage": end < total, "endCursor": str(end)}}}, None

    monkeypatch.setattr(_common, "_graphql", paged)
    data, err = await d.read_all_pirs(None, "https://opencti.example", {})
    assert err is None
    rows = d.opencti_pirs(data)
    assert len(rows) == total and rows[-1] == {"id": "pir-249", "name": "PIR 249"}
    assert [c.get("after") for c in calls] == [None, "100", "200"]


async def test_a_failing_page_answers_the_error_never_a_partial_list(monkeypatch):
    from app.integrations.providers.opencti import _common

    async def second_fails(client, base_url, headers, query, variables=None):
        if variables.get("after"):
            return {}, "timeout"
        page = {"edges": [{"node": {"id": "pir-1", "name": "A"}}], "pageInfo": {"hasNextPage": True, "endCursor": "c1"}}
        return {"pirs": page}, None

    monkeypatch.setattr(_common, "_graphql", second_fails)
    assert await d.read_all_pirs(None, "u", {}) == ({}, "timeout")


def test_missing_names_fill_only_the_gaps_and_never_overwrite():
    rows = [{"id": "pir-1", "name": "Live one"}, {"id": "pir-2", "name": "Live two"}, {"id": "pir-3", "name": "pir-3"}]
    found = d.missing_pir_names(["pir-1", "pir-2", "pir-3", "pir-gone"], {"pir-1": "Saved name"}, rows)
    # pir-1 keeps its saved name, pir-3 has no real name, pir-gone keeps nothing new.
    assert found == {"pir-2": "Live two"}


async def test_every_save_names_the_pirs_it_stores(monkeypatch):
    async def live(db, *, user_id):
        return [{"id": "pir-1", "name": "Ransomware"}, {"id": "pir-2", "name": "Phishing"}], None, ""

    monkeypatch.setattr(d, "list_pirs", live)
    profile = oc.parse_profile({"pir_ids": ["pir-1", "pir-2", "pir-1"], "pir_names": {"pir-2": "Kept"}})
    named = await d.name_saved_pirs(SimpleNamespace(), user_id=uuid.uuid4(), profile=profile)
    assert named.pir_ids == ["pir-1", "pir-2"]
    assert named.pir_names == {"pir-1": "Ransomware", "pir-2": "Kept"}


async def test_a_failed_name_lookup_never_refuses_the_save(monkeypatch):
    async def down(db, *, user_id):
        raise RuntimeError("down")

    monkeypatch.setattr(d, "list_pirs", down)
    profile = oc.parse_profile({"pir_ids": ["pir-1"]})
    assert await d.name_saved_pirs(SimpleNamespace(), user_id=uuid.uuid4(), profile=profile) is profile


async def test_a_fully_named_profile_reads_nothing(monkeypatch):
    async def never(db, *, user_id):  # pragma: no cover - must never run
        raise AssertionError("OpenCTI read for nothing")

    monkeypatch.setattr(d, "list_pirs", never)
    profile = oc.parse_profile({"pir_ids": ["pir-1"], "pir_names": {"pir-1": "A"}})
    assert await d.name_saved_pirs(SimpleNamespace(), user_id=uuid.uuid4(), profile=profile) is profile


async def test_the_backfill_stores_missing_names_and_keeps_the_ids(monkeypatch):
    row_id = uuid.uuid4()
    row = SimpleNamespace(
        id=row_id, profile={"name": "Acme", "pir_ids": ["pir-1", "pir-2"], "pir_names": {"pir-2": "Old"}}
    )
    commits: list[bool] = []
    statements: list[object] = []

    async def current_version(db):
        return row

    async def execute(statement: object) -> None:
        statements.append(statement)

    async def commit():
        commits.append(True)

    monkeypatch.setattr(oc, "current_version", current_version)
    db: Any = SimpleNamespace(execute=execute, commit=commit)
    stored = await d.backfill_pir_names(db, [{"id": "pir-1", "name": "New"}, {"id": "pir-2", "name": "Renamed"}])
    assert stored == 1 and commits == [True] and len(statements) == 1
    values = {column.key: value for column, value in statements[0]._values.items()}  # type: ignore[attr-defined]
    assert values["profile"].value == {
        "name": "Acme",
        "pir_ids": ["pir-1", "pir-2"],
        "pir_names": {"pir-2": "Old", "pir-1": "New"},
    }
    # A name lookup is not a save: updated_at is written as itself, so its onupdate never fires.
    assert str(values["updated_at"]) == "organization_profiles.updated_at"
    assert "revision" not in values
    # Nothing missing: nothing written.
    assert await d.backfill_pir_names(db, [{"id": "pir-2", "name": "New"}]) == 0 and commits == [True]
