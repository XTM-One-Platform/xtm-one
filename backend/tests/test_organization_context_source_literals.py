"""Every import source is accepted by the import, the filter options and the sync endpoints (#3928)."""

from __future__ import annotations

from typing import get_args

from app.api.v1 import organization_context as api
from app.services.organization_context_import import SECTION_SOURCES

ALL_SOURCES = {source for sources in SECTION_SOURCES.values() for source in sources}


def _options_source_values() -> set[str]:
    for route in api.router.routes:
        if getattr(route, "path", "").endswith("/import/options"):
            param = next(p for p in route.dependant.query_params if p.name == "source")
            return set(get_args(param.field_info.annotation))
    raise AssertionError("GET /import/options is not registered")


def test_import_request_accepts_every_source() -> None:
    assert not ALL_SOURCES - set(get_args(api.ImportRequest.model_fields["source"].annotation))


def test_import_options_accept_every_source() -> None:
    assert not ALL_SOURCES - _options_source_values()


def test_sync_request_accepts_every_source() -> None:
    assert not ALL_SOURCES - set(get_args(api.OrganizationSyncRequest.model_fields["source"].annotation))


def test_sentinelone_sync_request_validates() -> None:
    request = api.OrganizationSyncRequest.model_validate({"section": "assets", "source": "sentinelone"})
    assert request.source == "sentinelone"
