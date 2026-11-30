# SPDX-License-Identifier: Apache-2.0

"""#3164: the fleet setup's software count equals len(software_profile(...).software) without the asset records."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

from app.services import organization_context as oc
from app.services import organization_software_store as software_store

ORG = uuid.uuid4()
TYPED = {"software": [{"product": "Edge", "vendor": "Microsoft"}, {"product": "Nginx", "vendor": "F5"}]}


def _row(raw: dict, organization_id=ORG):
    return SimpleNamespace(organization_id=organization_id, profile=raw)


async def test_no_saved_version_counts_zero():
    assert await oc.software_count(None, None) == 0


async def test_typed_rows_count_before_any_store_software(monkeypatch):
    async def _none(_db, _org):
        return []

    monkeypatch.setattr(software_store, "matcher_software", _none)
    assert await oc.software_count(None, _row(TYPED)) == 2


async def test_store_software_counts_as_software_profile_does(monkeypatch):
    store = [{"vendor": "Microsoft", "product": "Edge", "cpe": "", "versions": ["120"]}]

    async def _store(_db, _org):
        return store

    monkeypatch.setattr(software_store, "matcher_software", _store)
    typed = [{"vendor": e["vendor"], "product": e["product"], "cpe": "", "version": ""} for e in TYPED["software"]]
    expected = len(software_store.matcher_entries(store, typed))
    assert await oc.software_count(None, _row(TYPED)) == expected
