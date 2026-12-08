# SPDX-License-Identifier: Apache-2.0

"""The page of an asset source record in its product (#4299): one address per source, or none."""

from types import SimpleNamespace

import pytest

from app.services.organization_asset_links import module_bases, record_url, safe_http_url, with_record_urls

BASES = {"opencti": "https://cti.example/", "openaev": "https://aev.example"}


def test_opencti_record_opens_the_entity_resolver():
    assert record_url("opencti", "system--1", {}, BASES) == "https://cti.example/dashboard/id/system--1"


def test_openaev_record_opens_its_asset_page_and_the_legacy_key_reads_as_openaev():
    oid = "69ffa9e0-31a2-4bf2-a3c2-03e6349e123d"
    assert record_url("openaev", oid, {}, BASES) == f"https://aev.example/admin/assets/{oid}"
    assert record_url("openbas", oid, {}, BASES) == f"https://aev.example/admin/assets/{oid}"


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
