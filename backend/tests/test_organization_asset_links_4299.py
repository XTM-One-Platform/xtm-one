# SPDX-License-Identifier: Apache-2.0

"""The page of an asset source record in its product (#4299): one address per source, or none."""

from types import SimpleNamespace

import pytest

from app.services.inventory import asset_links as links
from app.services.inventory.asset_links import (
    has_source,
    module_bases,
    opencrq_tenant,
    record_url,
    safe_http_url,
    with_record_urls,
)

BASES = {"opencti": "https://cti.example/", "openaev": "https://aev.example"}


def test_opencti_record_opens_the_entity_resolver():
    assert record_url("opencti", "system--1", {}, BASES) == "https://cti.example/dashboard/id/system--1"


def test_openaev_record_opens_its_asset_page_and_the_legacy_key_reads_as_openaev():
    oid = "69ffa9e0-31a2-4bf2-a3c2-03e6349e123d"
    assert record_url("openaev", oid, {}, BASES) == f"https://aev.example/admin/assets/{oid}"
    assert record_url("openbas", oid, {}, BASES) == f"https://aev.example/admin/assets/{oid}"


CRQ_BASES = {**BASES, "opencrq": "https://crq.example/", "opencrq_tenant": "t-1"}


def test_opencrq_record_opens_its_supporting_asset_in_its_tenant_4659():
    oid = "01a1ffdc-6265-7e31-8e03-32546c6dfea1"
    assert record_url("opencrq", oid, {}, CRQ_BASES) == f"https://crq.example/t-1/assets/{oid}"
    assert record_url("opengrc", oid, {}, CRQ_BASES) == f"https://crq.example/t-1/assets/{oid}"
    # The record's url is the supporting asset's own address (a web application), never its OpenCRQ page.
    assert record_url("opencrq", oid, {"url": "https://shop.example"}, CRQ_BASES) == (
        f"https://crq.example/t-1/assets/{oid}"
    )
    assert record_url("opencrq", "a/b", {}, {**CRQ_BASES, "opencrq_tenant": "t/1"}) == (
        "https://crq.example/t%2F1/assets/a%2Fb"
    )


@pytest.mark.parametrize(
    "bases",
    [
        {**BASES, "opencrq": "https://crq.example"},  # no tenant known
        {**BASES, "opencrq": "https://crq.example", "opencrq_tenant": "  "},  # blank tenant
        {**BASES, "opencrq_tenant": "t-1"},  # no OpenCRQ registration
        {"opencrq": "ftp://crq.example", "opencrq_tenant": "t-1"},  # unsafe base
    ],
)
def test_opencrq_record_without_base_or_tenant_gives_none_4659(bases):
    assert record_url("opencrq", "sa-1", {"url": "https://shop.example"}, bases) is None


def test_has_source_reads_the_legacy_key():
    assert has_source([{"source": "OpenGRC"}], "opencrq")
    assert not has_source([{"source": "openaev"}], "opencrq")


def test_intune_and_defender_records_open_their_portal_device_page():
    assert record_url("intune", "d-1", {}, {}) == (
        "https://intune.microsoft.com/#view/Microsoft_Intune_Devices/DeviceSettingsMenuBlade/~/overview/mdmDeviceId/d-1"
    )
    assert record_url("defender", "abc123", {}, {}) == "https://security.microsoft.com/machines/v2/abc123"


def test_the_url_the_source_sent_wins_github_included():
    fields = {"url": "https://github.com/acme/api"}
    assert record_url("github", "github.com:repository:42", fields, {}) == "https://github.com/acme/api"
    assert record_url("opencti", "x", {"url": "https://cti.other/dashboard/id/x"}, BASES) == (
        "https://cti.other/dashboard/id/x"
    )


def test_the_id_is_quoted_never_a_path():
    assert record_url("opencti", "a/../b?c", {}, BASES) == "https://cti.example/dashboard/id/a%2F..%2Fb%3Fc"


@pytest.mark.parametrize(
    ("source", "external_id", "fields", "bases"),
    [
        ("opencti", "x", {}, {}),  # module not registered
        ("openaev", "", {}, BASES),  # no id
        ("csv", "row-1", {}, BASES),  # a source with no product page
        ("tanium", "42", {}, BASES),  # an API-only product: no verified page
        ("github", "github.com:repository:42", {"url": "javascript:alert(1)"}, {}),  # unsafe stored URL
        ("opencti", "x", {}, {"opencti": "ftp://cti.example"}),  # unsafe base
        ("opencti", "x", {}, {"opencti": "https://user:pw@cti.example"}),  # userinfo in the base
    ],
)
def test_no_reliable_address_gives_none(source, external_id, fields, bases):
    assert record_url(source, external_id, fields, bases) is None


def test_safe_http_url_refuses_control_characters_and_relative_paths():
    assert safe_http_url("https://a.example/x\n") == "https://a.example/x"
    assert safe_http_url("https://a.example/\x00x") is None
    assert safe_http_url("/dashboard/id/x") is None
    assert safe_http_url(None) is None


def test_with_record_urls_sets_url_on_every_record():
    records = [
        {"source": "opencti", "external_id": "s1", "fields": {}},
        {"source": "manual", "external_id": "row-1", "fields": {}},
    ]
    out = with_record_urls(records, BASES)
    assert [r["url"] for r in out] == ["https://cti.example/dashboard/id/s1", None]
    assert out[0]["external_id"] == "s1"


class _Db:
    def __init__(self, rows):
        self._rows = rows

    async def execute(self, _statement):
        return SimpleNamespace(all=lambda: self._rows)


async def test_module_bases_prefers_the_canonical_registration():
    db = _Db([("openbas", "https://old-aev.example"), ("openaev", "https://aev.example"), ("opencti", "nope")])
    assert await module_bases(db) == {"openaev": "https://aev.example"}  # type: ignore[arg-type]


async def test_module_bases_reads_a_legacy_registration_alone():
    db = _Db([("openbas", "https://old-aev.example")])
    assert await module_bases(db) == {"openaev": "https://old-aev.example"}  # type: ignore[arg-type]


async def test_module_bases_reads_opencrq_and_prefers_it_over_opengrc():
    db = _Db([("opengrc", "https://old-crq.example"), ("opencrq", "https://crq.example")])
    assert await module_bases(db) == {"opencrq": "https://crq.example"}  # type: ignore[arg-type]


class _SyncDb:
    def __init__(self, filters):
        self._filters = filters

    async def execute(self, _statement):
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: self._filters))


async def test_opencrq_tenant_is_the_one_the_syncs_name():
    db = _SyncDb([{"tenant_id": "t-1"}, {"tenant_id": "t-1", "search": "x"}])
    assert await opencrq_tenant(db, "u") == "t-1"  # type: ignore[arg-type]


async def test_opencrq_tenant_is_none_when_the_syncs_name_several():
    db = _SyncDb([{"tenant_id": "t-1"}, {"tenant_id": "t-2"}])
    assert await opencrq_tenant(db, "u") == ""  # type: ignore[arg-type]


async def test_opencrq_tenant_falls_back_to_the_sole_tenant_of_the_connection(monkeypatch):
    from app.integrations.providers.opencrq import _common
    from app.services.inventory import opencrq_primary_assets as organization_context_opencrq

    async def connection(_db, _user):
        return "https://crq.example", {}

    async def resolve(_base, _headers, _tenant):
        return "t-9", None

    monkeypatch.setattr(organization_context_opencrq, "_opencrq_connection", connection)
    monkeypatch.setattr(_common, "_resolve_tenant", resolve)
    assert await links.opencrq_tenant(_SyncDb([{}]), "u") == "t-9"  # type: ignore[arg-type]


async def test_opencrq_tenant_never_raises(monkeypatch):
    from app.services.inventory import opencrq_primary_assets as organization_context_opencrq

    async def boom(_db, _user):
        raise RuntimeError("down")

    monkeypatch.setattr(organization_context_opencrq, "_opencrq_connection", boom)
    assert await links.opencrq_tenant(_SyncDb([]), "u") == ""  # type: ignore[arg-type]
