# SPDX-License-Identifier: Apache-2.0

"""A Jira ticket link opens the Jira site, never the OAuth API gateway (#3924)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.security import decrypt_json, encrypt_value
from app.integrations.providers.jira import _common as jira
from app.integrations.providers.jira import ticketing as jira_tk
from app.services.ctem.cases import ticket_record
from app.services.ctem.ticketing import ticketing as tk

CLOUD = "11111111-2222-3333-4444-555555555555"
SITE = "https://acme.atlassian.net"
GATEWAY = f"https://api.atlassian.com/ex/jira/{CLOUD}"
NOW = datetime(2026, 12, 5, 18, 0, tzinfo=UTC)


def _integration(extra: dict[str, Any] | None) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(), provider="jira", extra_config_enc=encrypt_value(json.dumps(extra)) if extra else None
    )


def test_site_url_reads_the_stored_site_then_the_accessible_site_of_the_cloud_id():
    assert jira.site_url_of({"site_url": SITE + "/"}) == SITE
    sites = [{"id": "other", "url": "https://other.atlassian.net"}, {"id": CLOUD, "url": SITE}]
    assert jira.site_url_of({"cloud_id": CLOUD, "sites": sites}) == SITE
    assert jira.site_url_of({"cloud_id": CLOUD}) == ""
    assert jira.site_url_of(None) == ""


def test_browse_url_is_built_on_the_site_and_empty_without_one():
    assert jira.browse_url(SITE, "ITS-503") == f"{SITE}/browse/ITS-503"
    assert jira.browse_url("", "ITS-503") == ""
    assert jira.browse_url(SITE, "") == ""


def test_a_gateway_browse_link_is_rewritten_on_the_site_or_dropped():
    stored = f"{GATEWAY}/browse/ITS-503"
    assert jira.gateway_browse_parts(stored) == (CLOUD, "ITS-503")
    assert jira.person_browse_url(stored, SITE) == f"{SITE}/browse/ITS-503"
    assert jira.person_browse_url(stored, "") is None
    # Any other link (the site itself, ServiceNow) is served as stored.
    assert jira.gateway_browse_parts(f"{SITE}/browse/ITS-503") is None
    assert jira.person_browse_url(f"{SITE}/browse/ITS-503", "") == f"{SITE}/browse/ITS-503"
    assert jira.person_browse_url(None, SITE) is None


def test_the_adapter_links_the_site_while_rest_calls_keep_the_gateway():
    adapter = jira_tk.JiraAdapter(GATEWAY, {}, "ITS", site_url=SITE)
    assert adapter._browse("ITS-503") == f"{SITE}/browse/ITS-503"
    remote = adapter._remote({"key": "ITS-503", "fields": {"status": {"name": "To Do"}}})
    assert remote.url == f"{SITE}/browse/ITS-503"
    assert "api.atlassian.com" not in remote.url
    assert adapter.base == GATEWAY
    # No site known: the key, no link.
    assert jira_tk.JiraAdapter(GATEWAY, {}, "ITS")._browse("ITS-503") == ""


@pytest.mark.asyncio
async def test_jira_site_url_resolves_once_and_caches_it_on_the_integration(monkeypatch):
    calls: list[tuple[str, str]] = []

    async def fetch(token: str, cloud_id: str) -> str:
        calls.append((token, cloud_id))
        return SITE

    integration = _integration({"cloud_id": CLOUD})
    kept: list[tuple[Any, str]] = []

    async def store(integration_id: Any, site: str) -> None:
        # The write goes through a session of its own, never the caller's (#3930).
        kept.append((integration_id, site))
        extra = decrypt_json(integration.extra_config_enc)
        integration.extra_config_enc = encrypt_value(json.dumps({**extra, "site_url": site}))

    monkeypatch.setattr(jira, "fetch_site_url", fetch)
    monkeypatch.setattr(jira_tk, "_store_jira_site_url", store)
    assert await jira_tk.jira_site_url(integration) == ""  # no token: no network read
    assert await jira_tk.jira_site_url(integration, access_token="tok") == SITE
    assert calls == [("tok", CLOUD)]
    assert kept == [(integration.id, SITE)]
    stored = decrypt_json(integration.extra_config_enc)
    assert stored["site_url"] == SITE and stored["cloud_id"] == CLOUD
    assert await jira_tk.jira_site_url(integration, access_token="tok") == SITE
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_jira_site_url_without_an_answer_stores_nothing(monkeypatch):
    async def fetch(token: str, cloud_id: str) -> str:
        return ""

    async def store(integration_id: Any, site: str) -> None:
        raise AssertionError("nothing is stored without a site")

    monkeypatch.setattr(jira, "fetch_site_url", fetch)
    monkeypatch.setattr(jira_tk, "_store_jira_site_url", store)
    integration = _integration({"cloud_id": CLOUD})
    before = integration.extra_config_enc
    assert await jira_tk.jira_site_url(integration, access_token="tok") == ""
    assert integration.extra_config_enc == before


def test_the_read_routes_read_the_stored_site_and_never_write():
    integration = _integration({"cloud_id": CLOUD, "sites": [{"id": CLOUD, "url": SITE}]})
    before = integration.extra_config_enc
    assert jira_tk.stored_jira_site_url(integration) == SITE
    assert jira_tk.stored_jira_site_url(_integration({"cloud_id": CLOUD})) == ""
    assert integration.extra_config_enc == before


class _Session:
    def __init__(self, integrations: dict[str, Any]):
        self.integrations = integrations

    async def get(self, _model: Any, ident: uuid.UUID) -> Any:
        return self.integrations.get(str(ident))


@pytest.mark.asyncio
async def test_stored_gateway_links_are_served_on_the_site_without_touching_the_case():
    known = _integration({"cloud_id": CLOUD, "sites": [{"id": CLOUD, "url": SITE}]})
    unknown = _integration({"cloud_id": CLOUD})
    stored = {"integration": str(known.id), "key": "ITS-503", "url": f"{GATEWAY}/browse/ITS-503", "status": "open"}
    orphan = {"integration": str(unknown.id), "key": "ITS-9", "url": f"{GATEWAY}/browse/ITS-9", "status": "open"}
    servicenow = {"integration": "sn", "key": "INC1", "url": "https://acme.service-now.com/x", "status": "open"}
    rows = [{"tickets": [stored, orphan, servicenow]}, {"tickets": []}]
    await tk.person_ticket_links(_Session({str(known.id): known, str(unknown.id): unknown}), rows)
    served = rows[0]["tickets"]
    assert served[0]["url"] == f"{SITE}/browse/ITS-503"
    assert served[1]["url"] is None  # no site known: the key without a link
    assert served[2] is servicenow
    # The stored entries are never mutated by the read.
    assert stored["url"] == f"{GATEWAY}/browse/ITS-503"


class _Db:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, obj: Any) -> None:
        self.added.append(obj)


def test_a_sync_rewrites_a_stored_gateway_link_in_place_without_a_ticket_event():
    case = SimpleNamespace(id=uuid.uuid4(), state="remediating", tickets=[], validation_plan=None)
    db = _Db()
    ticket_record.record_ticket(db, case, integration="jira-1", key="ITS-503", url=f"{GATEWAY}/browse/ITS-503", now=NOW)
    events = len(db.added)
    ticket_record.record_ticket(db, case, integration="jira-1", key="ITS-503", url=f"{SITE}/browse/ITS-503", now=NOW)
    assert case.tickets[-1]["url"] == f"{SITE}/browse/ITS-503"
    assert len(case.tickets) == 1
    assert len(db.added) == events
    # A write with no url keeps the stored one.
    ticket_record.record_ticket(db, case, integration="jira-1", key="ITS-503", url=None, now=NOW)
    assert case.tickets[-1]["url"] == f"{SITE}/browse/ITS-503"
