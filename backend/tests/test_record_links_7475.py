# SPDX-License-Identifier: Apache-2.0

"""The page of a record in the platform it came from (#7475, #7485): one resolver, or no link."""

from typing import Any, Self

import pytest

from app.services.inventory import record_links as links
from app.services.inventory.record_links import RecordLink, address_of_source, record_link

BASES = {"opencti": "https://cti.example/", "openaev": "https://aev.example"}


@pytest.mark.parametrize(
    ("kind", "path"),
    [
        ("simulation", "simulations"),
        ("atomic_test", "atomic_testings"),
        ("scenario", "scenarios"),
        ("finding", "findings"),
    ],
)
def test_an_openaev_record_opens_its_own_page_with_and_without_a_tenant(kind: str, path: str) -> None:
    assert record_link("openaev", kind, "r-1", BASES) == RecordLink(f"https://aev.example/admin/{path}/r-1", "record")
    scoped = {**BASES, "openaev_tenant": "t-1"}
    assert record_link("openaev", kind, "r-1", scoped) == RecordLink(
        f"https://aev.example/t-1/admin/{path}/r-1", "record"
    )


def test_an_openaev_asset_is_a_device_not_the_record() -> None:
    assert record_link("openaev", "asset", "a-1", BASES) == RecordLink("https://aev.example/admin/assets/a-1", "device")


@pytest.mark.parametrize("record_id", ["", "a/../b", "a b", "a?b", "x" * 301])
def test_an_id_that_is_not_one_of_openaev_gives_no_link(record_id: str) -> None:
    assert record_link("openaev", "simulation", record_id, BASES) is None


def test_no_link_without_an_address_or_a_known_kind() -> None:
    assert record_link("openaev", "simulation", "r-1", {}) is None
    assert record_link("openaev", "report", "r-1", BASES) is None
    assert record_link("somewhere", "alert", "r-1", BASES) is None
    assert record_link("github", "alert", "42", {}) is None


def test_defender_opens_the_device_and_never_guesses_an_alert() -> None:
    assert record_link("defender", "device", "abc", {}) == RecordLink(
        "https://security.microsoft.com/machines/v2/abc", "device"
    )
    assert record_link("defender", "alert", "abc", {}) is None


def test_opencti_opens_any_record() -> None:
    assert record_link("opencti", "report", "report--1", BASES) == RecordLink(
        "https://cti.example/dashboard/id/report--1", "record"
    )


def test_the_address_the_source_sent_wins_and_an_unsafe_one_is_never_used() -> None:
    sent = "https://github.com/acme/api/security/dependabot/4"
    assert record_link("github", "alert", "4", {}, sent_url=sent) == RecordLink(sent, "record")
    for unsafe in ("javascript:alert(1)", "https://user:secret@github.com/a", "ftp://github.com/a"):
        assert record_link("github", "alert", "4", {}, sent_url=unsafe) is None


@pytest.mark.parametrize(
    ("source", "sent"),
    [
        ("github", "https://github.acme.example/acme/api/security/dependabot/4"),
        ("gitlab", "https://git.acme.example/acme/api/-/security/vulnerabilities/4"),
        ("horizon3", "https://portal.horizon3.example/weakness/4"),
    ],
)
def test_a_source_with_no_registered_address_keeps_the_one_it_sent(source: str, sent: str) -> None:
    assert record_link(source, "finding", "4", BASES, sent_url=sent) == RecordLink(sent, "record")


def test_a_module_address_on_another_host_gives_way_to_its_own_route() -> None:
    own = "https://aev.example/t-1/admin/findings/f-1"
    assert record_link("openaev", "finding", "f-1", BASES, sent_url=own) == RecordLink(own, "record")
    other = "https://other.example/admin/findings/f-1"
    assert record_link("openaev", "finding", "f-1", BASES, sent_url=other) == RecordLink(
        "https://aev.example/admin/findings/f-1", "record"
    )
    assert record_link("openaev", "report", "f-1", BASES, sent_url=other) is None


@pytest.mark.parametrize(
    ("source", "url", "kept"),
    [
        ("github", "https://github.com/acme/api", True),
        ("github", "https://github.com.evil.example/acme", False),
        ("github", "https://evil.example/github.com", False),
        ("github", "javascript:alert(1)", False),
        ("github", "https://user:secret@github.com/acme", False),
        ("defender", "https://security.microsoft.com/alerts/a-1", True),
        ("openaev", "https://aev.example/admin/simulations/1", True),
        ("openaev", "https://other.example/admin/simulations/1", False),
        ("unknown", "https://github.com/acme/api", False),
    ],
)
def test_an_address_an_agent_gives_must_be_on_a_host_of_its_source(source: str, url: str, kept: bool) -> None:
    assert address_of_source(source, url, BASES) == (url if kept else None)


class _Rows:
    def __init__(self, value: str | None) -> None:
        self.value = value

    def scalars(self) -> Self:
        return self

    def first(self) -> str | None:
        return self.value


class _Db:
    def __init__(self, integration_id: str | None) -> None:
        self.integration_id = integration_id

    async def execute(self, _query: object) -> _Rows:
        return _Rows(self.integration_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("integration_id", "tenant", "expected"),
    [("i-1", " t-1 ", {"openaev_tenant": "t-1"}), ("i-1", "", {}), (None, "t-1", {})],
)
async def test_the_bases_carry_the_tenant_the_integration_names(
    monkeypatch: pytest.MonkeyPatch, integration_id: str | None, tenant: str, expected: dict[str, str]
) -> None:
    async def bases(_db: object) -> dict[str, str]:
        return dict(BASES)

    async def config(_db: object, _integration_id: str, key: str) -> str:
        assert key == "tenant_id"
        return tenant

    monkeypatch.setattr(links, "module_bases", bases)
    monkeypatch.setattr("app.services.integration_tools._get_extra_config_value", config)
    db: Any = _Db(integration_id)
    assert await links.link_bases(db) == {**BASES, **expected}
