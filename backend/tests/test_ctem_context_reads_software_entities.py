# SPDX-License-Identifier: Apache-2.0

"""#1495: the posture's context state counts the Software entities as the organization's software.

A synced inventory (Intune, Defender, OpenAEV, SBOM) fills the software field
of the context with no profile row typed, so the CTEM posture no longer reads
it as missing. #3164: the state is read by ``context_missing_fields``, which
answers what ``missing_fields(software_profile(...))`` answered without
building the profile (asset records, software matcher entries).
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, cast

from app.api.v1 import ctem_metrics
from app.services import organizations
from app.services.inventory import sync as inventory_sync
from app.services.organization import pirs as organization_pirs
from app.services.organization import profile as oc

ORG = uuid.uuid4()


class _Result:
    def __init__(self, row):
        self._row = row

    def first(self):
        return self._row


class _FakeDb:
    """Answers the one Software existence read of ``context_missing_fields``."""

    def __init__(self, has_software: bool):
        self.has_software = has_software
        self.reads = 0

    async def execute(self, _statement):
        self.reads += 1
        return _Result((uuid.uuid4(),) if self.has_software else None)


def _patch_profile(monkeypatch, raw: dict | None, organization_id=ORG):
    async def _current_version(_db, _org=None):
        if raw is None:
            return None
        return SimpleNamespace(organization_id=organization_id, profile=raw)

    async def _overlay(_db, profile):
        return profile

    monkeypatch.setattr(oc, "current_version", _current_version)
    monkeypatch.setattr(organization_pirs, "overlay_profile", _overlay)


async def test_synced_software_fills_the_context_field(monkeypatch):
    _patch_profile(monkeypatch, {"name": "Acme", "software": []})
    out = await ctem_metrics._with_context(_FakeDb(has_software=True), {"stages": []})
    assert "software" not in out["context"]["missing_fields"]


async def test_typed_software_fills_the_field_without_a_store_read(monkeypatch):
    _patch_profile(monkeypatch, {"name": "Acme", "software": [{"product": "Edge", "vendor": "Microsoft"}]})
    db = _FakeDb(has_software=False)
    missing = await oc.context_missing_fields(db)
    assert "software" not in missing
    assert db.reads == 0


async def test_no_software_at_all_is_still_missing(monkeypatch):
    _patch_profile(monkeypatch, {"name": "Acme", "software": []})
    out = await ctem_metrics._with_context(_FakeDb(has_software=False), {"stages": []})
    assert "software" in out["context"]["missing_fields"]


def _patch_primary(monkeypatch):
    async def _primary(_db):
        return ORG

    monkeypatch.setattr(organizations, "primary_organization_id", _primary)


async def test_settings_never_saved_counts_the_software_of_the_inventory(monkeypatch):
    """#6843: an asset or software sync saves no profile, so what it filled is not reported missing."""
    _patch_profile(monkeypatch, None)
    _patch_primary(monkeypatch)
    payload = {"stages": [{"key": "validation", "score": 80}]}
    out = await ctem_metrics._with_context(_FakeDb(has_software=True), payload)
    assert out["context"]["state"] == "partial"
    assert "software" not in out["context"]["missing_fields"]
    assert out["context"]["gaps"] == ["primary_assets"]
    assert out["stages"][0]["qualitative_score"] == 56, "half of what Validation reads is there"


async def test_nothing_saved_and_nothing_synced_reads_missing(monkeypatch):
    _patch_profile(monkeypatch, None)
    _patch_primary(monkeypatch)
    out = await ctem_metrics._with_context(_FakeDb(has_software=False), {"stages": []})
    assert out["context"]["state"] == "missing"
    assert out["context"]["inventory_fed"] is False


async def test_an_unreadable_context_is_unknown_never_missing(monkeypatch):
    async def _fails(_db, _org=None):
        raise RuntimeError("connection lost")

    monkeypatch.setattr(oc, "current_version", _fails)
    out = await ctem_metrics._with_context(_FakeDb(has_software=True), {"stages": [{"key": "scoping", "score": 80}]})
    assert out["context"]["state"] == "unknown"
    assert out["context"]["gaps"] == []


async def test_the_sources_are_read_only_while_no_software_is_there(monkeypatch):
    """#3164: a filled inventory costs no extra read; an empty one says whether a source feeds it."""
    _patch_profile(monkeypatch, {"name": "Acme", "software": []})
    reads = []

    async def _fed(_db):
        reads.append(1)
        return True

    monkeypatch.setattr(inventory_sync, "inventory_fed", _fed)
    filled = await ctem_metrics._with_context(_FakeDb(has_software=True), {"stages": []})
    assert reads == [] and filled["context"]["inventory_fed"] is True
    empty = await ctem_metrics._with_context(_FakeDb(has_software=False), {"stages": []})
    assert reads == [1] and empty["context"]["inventory_fed"] is True


async def test_only_a_running_inbound_inventory_sync_feeds_it():
    statements = []

    class _Db:
        async def execute(self, statement):
            statements.append(str(statement.compile(compile_kwargs={"literal_binds": True})))
            return _Result(None)

    assert await inventory_sync.inventory_fed(cast(Any, _Db())) is False
    where = statements[0].split("WHERE", 1)[1]
    assert "section IN ('assets', 'software')" in where
    assert "direction = 'inbound'" in where
    assert "enabled IS true" in where
    assert "paused_reason = ''" in where


async def test_same_missing_fields_as_the_built_profile_plus_the_software(monkeypatch: Any) -> None:
    """The read answers missing_fields of the built profile (#3164), plus the software the posture reads (#5929)."""
    raw = {"name": "Acme", "sector": "Finance", "regions": ["FR"], "software": []}
    _patch_profile(monkeypatch, raw)
    missing = await oc.context_missing_fields(_FakeDb(has_software=False))
    assert "software" not in oc.missing_fields(oc.parse_profile(raw))
    assert [path for path in missing if path != "software"] == oc.missing_fields(oc.parse_profile(raw))
    assert "software" in missing
    held = await oc.context_missing_fields(cast(Any, _FakeDb(has_software=True)))
    assert held == oc.missing_fields(oc.parse_profile(raw))
