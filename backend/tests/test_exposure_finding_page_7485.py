# SPDX-License-Identifier: Apache-2.0

"""#7485: a finding opens at its source: the address each source sends, the device page, or no link."""

from __future__ import annotations

from typing import Any

import pytest

import app.integrations.providers  # noqa: F401 - every provider declares its signal sources
from app.integrations.providers.github import deliveries as github
from app.integrations.providers.openaev.deliveries import openaev_object_url
from app.integrations.signal_sources import DEVICE_PAGE, NO_PAGE, SENT_PAGE, signal_sources
from app.services import exposure_findings as ef
from app.services.ctem.sources.code_findings import defender_signal_fields
from app.services.exposure_finding_issues import fold
from app.services.exposure_finding_page import finding_page as page_of
from app.services.exposure_finding_page import sent_address
from app.services.inventory.source_catalog import inventory_source

AEV = "https://aev.example.com"
REPOSITORY = {"id": 7, "full_name": "acme/api", "name": "api", "html_url": "https://github.com/acme/api"}
ALERT = "https://github.com/acme/api/security/"


def finding_page(
    provider: str, external_id: str | None, link: str | None, keys: list[str], bases: dict[str, str] | None = None
) -> dict[str, str] | None:
    finding = {"source_provider": provider, "external_id": external_id, "source_link": link, "identity_keys": keys}
    return page_of(finding, bases or {})


def test_an_address_on_another_host_than_the_registered_platform_gives_no_link() -> None:
    bases = {"openaev": AEV}
    assert finding_page("openaev", "o-1", f"{AEV}/admin/assets/o-1", [], bases) is not None
    assert finding_page("openaev", "o-1", "https://other.example.net/admin/assets/o-1", [], bases) is None


def _page(provider: str, fields: dict[str, Any], path: str) -> dict[str, str] | None:
    row = ef.from_signal_fields(fields, asset_key="asset-1", trigger_path=path)
    assert row is not None
    return finding_page(provider, row.external_id, row.source_link, list(row.identity_keys))


@pytest.mark.parametrize(
    ("kind", "path"),
    [("asset", "/admin/assets/o-1"), ("finding", "/admin/findings/o-1")],
)
def test_an_openaev_signal_opens_the_page_of_its_own_object(kind: str, path: str) -> None:
    evidence = {"platform_url": openaev_object_url(AEV, kind, "o-1"), "assets": ["srv-1"]}
    fields = {"external_id": "o-1", "ref": "srv-1", "label": "srv-1", "evidence": evidence}
    assert _page("openaev", fields, "new_exposure") == {"url": f"{AEV}{path}", "opens": "record"}


def test_an_openaev_object_without_a_page_gives_no_link() -> None:
    assert openaev_object_url(AEV, "no_such_object", "o-1") == ""
    # A signal of an older build holds the address of the platform alone: its home is no finding.
    assert sent_address({"platform_url": AEV}) == sent_address({"platform_url": f"{AEV}/"}) == ""


def test_a_github_alert_opens_the_alert() -> None:
    code = github.code_scanning_signal(
        {
            "action": "created",
            "repository": REPOSITORY,
            "alert": {
                "number": 3,
                "html_url": f"{ALERT}code-scanning/3",
                "rule": {"id": "js/xss", "severity": "error"},
            },
        }
    )
    secret = github.secret_scanning_signal(
        {
            "action": "created",
            "repository": REPOSITORY,
            "alert": {"number": 4, "html_url": f"{ALERT}secret-scanning/4", "secret_type": "aws_key"},
        }
    )
    assert code is not None and secret is not None
    assert _page("github", code, "code_flaw") == {"url": f"{ALERT}code-scanning/3", "opens": "record"}
    assert _page("github", secret, "credential_leak") == {"url": f"{ALERT}secret-scanning/4", "opens": "record"}


@pytest.mark.parametrize(
    ("provider", "key", "url"),
    [
        ("github", "alert_url", f"{ALERT}dependabot/1"),
        ("github", "advisory_url", f"{ALERT}advisories/GHSA-aaaa-bbbb-cccc"),
        ("gitlab", "finding_url", "https://git.example.com/acme/api/-/security/vulnerabilities/5"),
        ("horizon3", "finding_url", "https://portal.horizon3ai.com/weaknesses/w-1"),
        ("wiz", "url", "https://app.wiz.io/issues/i-1"),
    ],
)
def test_each_source_that_sends_an_address_keeps_it(provider: str, key: str, url: str) -> None:
    assert sent_address({key: url}) == url
    assert finding_page(provider, "x-1", url, []) == {"url": url, "opens": "record"}


def test_a_defender_finding_opens_its_device_and_says_so() -> None:
    fields = defender_signal_fields(
        {
            "external_id": "m-1:CVE-2026-0001:acme/app",
            "cve_id": "CVE-2026-0001",
            "product": "app",
            "vendor": "acme",
            "device_id": "m-1",
            "device_name": "laptop-1",
        }
    )
    assert fields is not None
    assert _page("defender", fields, "new_vulnerability") == {
        "url": "https://security.microsoft.com/machines/v2/m-1",
        "opens": "device",
    }
    # The head of the key alone is never taken for a device id.
    assert finding_page("defender", "m-1:CVE-2026-0001:acme/app", None, ["laptop-1"]) is None


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "ftp://example.com/a",
        "https://user:secret@example.com/a",
        "/relative",
        "https://example.com/" + "a" * 1000,
        None,
        7,
    ],
)
def test_an_address_that_cannot_be_opened_gives_no_link(url: Any) -> None:
    assert sent_address({"finding_url": url}) == ""
    assert finding_page("github", "x-1", url if isinstance(url, str) else None, []) is None


def test_a_refused_address_leaves_the_next_one_and_a_source_with_none_has_no_link() -> None:
    assert (
        sent_address({"finding_url": "javascript:alert(1)", "url": "https://example.com/a"}) == "https://example.com/a"
    )
    assert finding_page("aikido", "123", None, ["acme/api"]) is None


def test_every_signal_source_declares_what_its_findings_open() -> None:
    declared = {provider: d.finding_page for provider, d in signal_sources().items()}
    assert {p for p, page in declared.items() if page not in (SENT_PAGE, DEVICE_PAGE, NO_PAGE)} == set()
    for provider in (p for p, page in declared.items() if page == DEVICE_PAGE):
        entry = inventory_source(provider)
        assert entry is not None and entry.portal_route, provider


def test_a_sighting_without_an_address_keeps_the_one_known_for_the_same_issue() -> None:
    def row(external_id: str, link: str) -> ef.FindingRow:
        return ef.FindingRow(
            asset_key="a", finding_key="k", kind="code_flaw", external_id=external_id, source_link=link
        )

    assert fold([row("1", "https://example.com/1"), row("1", "")]).source_link == "https://example.com/1"
    assert fold([row("1", "https://example.com/1"), row("1", "https://example.com/2")]).source_link.endswith("/2")
    # Never the address of another issue.
    assert fold([row("1", "https://example.com/1"), row("2", "")]).source_link == ""
