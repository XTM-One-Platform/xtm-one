# SPDX-License-Identifier: Apache-2.0

"""#7468: a signal source says what it really produces, each item with the signals of this source alone."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.integrations.signal_sources import signal_sources as declared_sources
from app.services import exposure_distribution_opencrq as crq
from app.services import exposure_findings as ef
from app.services.ctem.repairs import finding_kind_correction as correction
from app.services.ctem.signals import signals
from app.services.ctem.signals.source_paths import PATH_DESCRIPTIONS, PATH_SOURCES
from app.services.ctem.sources import added_sources as added
from app.services.ctem.sources import produced_items as items

AT = "2026-12-30T06:00:00+00:00"

#: The assessment table of the issue: what each source shows, signals then inventory.
EXPECTED: dict[str, tuple[set[str], set[str]]] = {
    "opencti": ({"vulnerability", "threat", "leaked_account", "third_party_event"}, {"assets"}),
    "openaev": ({"attack_path", "exposure", "stale_asset", "failed_control"}, {"assets", "software", "cryptography"}),
    "opencrq": ({"outdated_evidence", "coverage_gap"}, {"assets"}),
    "xtm_one": ({"stale_asset", "coverage_gap"}, set()),
    "securityscorecard": ({"third_party_event"}, set()),
    "shodan": ({"exposure", "stale_asset"}, set()),
    "censys": ({"exposure", "stale_asset"}, set()),
    "gti": ({"exposure", "stale_asset"}, set()),
    "attackiq": ({"attack_path", "failed_control"}, set()),
    "picus": ({"attack_path", "failed_control"}, set()),
    "horizon3": ({"attack_path", "vulnerability", "secret"}, set()),
    "wiz": ({"vulnerability", "misconfiguration", "exposure", "secret"}, {"assets", "software", "cryptography"}),
    "prisma_cloud": ({"vulnerability", "misconfiguration", "exposure", "secret"}, {"assets"}),
    "entra": ({"risky_account"}, {"assets"}),
    "okta": ({"risky_account"}, {"assets"}),
    "cloudflare": ({"misconfiguration"}, {"cryptography"}),
    "aikido": ({"code_flaw", "secret"}, set()),
    "crowdstrike": ({"vulnerability"}, {"assets", "cryptography"}),
    "defender": ({"vulnerability"}, {"assets", "software"}),
    "github": ({"vulnerability", "code_flaw", "secret"}, {"assets", "software"}),
    "gitlab": ({"code_flaw"}, {"assets", "software"}),
    "qualys": ({"vulnerability"}, {"assets"}),
    "rapid7": ({"vulnerability"}, {"assets"}),
    "runzero": ({"exposure"}, {"assets", "software"}),
    "sentinelone": ({"vulnerability"}, {"assets", "software"}),
    "snyk": ({"code_flaw"}, {"assets", "software"}),
    "tenable": ({"vulnerability"}, {"assets", "software"}),
}


def _row(number: int, last: str | None = AT, agents: int = 0) -> dict[str, Any]:
    return {"signals_30d": number, "agents_30d": agents, "last_signal_at": last}


@pytest.mark.parametrize("provider", sorted(EXPECTED))
def test_each_source_reads_as_the_assessment_states(provider: str) -> None:
    signal_items, inventory = EXPECTED[provider]
    found = set(items.provider_items(provider))
    assert found - set(items.INVENTORY_ITEMS) == signal_items
    assert found & set(items.INVENTORY_ITEMS) == inventory


def test_every_registered_source_says_what_it_produces() -> None:
    """A source added to the catalog is added to the table above, so its words are decided, never defaulted."""
    assert added.catalog_providers() == set(EXPECTED)
    assert all(row["produces"] for row in added.catalog())


def test_every_path_and_declaration_names_a_known_item() -> None:
    assert set(items.PATH_ITEMS) == set(PATH_DESCRIPTIONS)
    assert set(items.PATH_ITEMS.values()) <= set(items.SIGNAL_ITEMS)
    for path, sources in PATH_SOURCES.items():
        by_provider: dict[str, set[str]] = {}
        for s in sources:
            assert not s.produces or s.produces in items.SIGNAL_ITEMS, (path, s.key)
            by_provider.setdefault(s.provider, set()).add(s.produces)
        assert all(len(words) == 1 for words in by_provider.values()), path


def test_the_items_of_opencti_add_up_to_its_signals() -> None:
    activity = {
        "new_vulnerability": _row(40),
        "relevant_threat": _row(3425, "2026-12-31T06:00:00+00:00"),
        "third_party_event": _row(9),
        # A path it no longer declares: its signals are not dropped from the sum.
        "new_exposure": _row(2),
    }
    paths = items.provider_paths("opencti")
    rows = items.signal_rows("opencti", paths=paths, used={"relevant_threat"}, activity=activity)
    by_item = {r["item"]: r for r in rows}
    assert by_item["threat"]["signals_30d"] == 3425 and by_item["threat"]["on"] is True
    assert by_item["vulnerability"]["signals_30d"] == 40 and by_item["vulnerability"]["on"] is False
    assert by_item["leaked_account"]["signals_30d"] == 0
    assert sum(r["signals_30d"] for r in rows) == sum(r["signals_30d"] for r in activity.values())


def test_a_count_not_read_is_none_never_zero() -> None:
    rows = items.signal_rows("opencti", paths=items.provider_paths("opencti"), used=(), activity=None)
    assert rows and all(r["signals_30d"] is None and r["last_signal_at"] is None for r in rows)
    listed = [
        {"name": n, "provider": "p", "integration_id": n, "signals_30d": c}
        for n, c in (("a", 0), ("b", None), ("c", 3))
    ]
    assert [r["name"] for r in added.sort_rows(listed, "signals:desc")] == ["c", "a", "b"]


def test_two_integrations_of_one_provider_keep_their_own_counts_per_path() -> None:
    activity = {
        "relevant_threat": {("opencti", "a"): _row(5), ("opencti", "b"): _row(7)},
        "new_vulnerability": {("opencti", "a"): _row(1)},
    }
    out = added.per_source_activity([("opencti", "a"), ("opencti", "b")], activity)
    assert {p: r["signals_30d"] for p, r in out[("opencti", "a")].items()} == {
        "relevant_threat": 5,
        "new_vulnerability": 1,
    }
    assert {p: r["signals_30d"] for p, r in out[("opencti", "b")].items()} == {"relevant_threat": 7}


def test_a_custom_webhook_produces_the_item_of_its_path() -> None:
    rows = items.signal_rows("webhook", paths={"stale_asset"}, used={"stale_asset"}, activity={})
    assert [(r["item"], r["on"]) for r in rows] == [("stale_asset", True)]
    assert items.inventory_items("webhook") == []


def test_an_inventory_item_is_on_when_a_sync_feeds_it() -> None:
    feeds = items.feeds_of(
        [("github", "assets", {"skip_dependencies": "true"}), ("snyk", "assets", {}), ("openaev", "software", None)]
    )
    assert feeds.assets == {"github", "snyk"} and feeds.software == {"snyk", "openaev"}
    assert items.inventory_rows("github", used=(), feeds=feeds) == [
        {"item": "assets", "on": True},
        {"item": "software", "on": False},
    ]
    cloudflare = items.inventory_rows("cloudflare", used={"new_vulnerability"}, feeds=feeds)
    assert cloudflare == [{"item": "cryptography", "on": True}]


async def test_one_grouped_read_counts_per_path() -> None:
    at = datetime(2026, 12, 30, 6, tzinfo=UTC)
    statements: list[Any] = []

    class _Db:
        async def execute(self, stmt: Any) -> Any:
            statements.append(stmt)
            return SimpleNamespace(
                all=lambda: [("opencti", "i", "relevant_threat", 4, at, 1), (None, "", "x", 1, at, 0)]
            )

    out = await signals.activity_by_path(
        cast(AsyncSession, _Db()), organization_id=uuid.uuid4(), recorded_by=None, since=at
    )
    assert out == {"relevant_threat": {("opencti", "i"): _row(4, at.isoformat(), 1)}}
    assert len(statements) == 1
    dialect = postgresql.dialect()  # type: ignore[no-untyped-call]
    assert "ctem_signals.trigger_path" in str(statements[0].compile(dialect=dialect)).split("GROUP BY")[1]


# ── what is stored ────────────────────────────────────────────────────────


@pytest.mark.parametrize("provider", ["wiz", "prisma_cloud"])
def test_a_cloud_configuration_finding_is_stored_as_a_misconfiguration(provider: str) -> None:
    fields = {"external_id": "cfg-1", "ref": "bucket-public", "label": "Public bucket", "evidence": {}}
    delivered = ef.from_signal_fields(fields, asset_key="bucket", trigger_path="code_flaw", provider=provider)
    read, _keys = ef.rows_of_read({"bucket": [fields]}, dict, trigger_path="code_flaw", provider=provider)
    assert delivered is not None and delivered.kind == "misconfiguration" and delivered.trigger_path == "code_flaw"
    assert [r.kind for r in read["bucket"]] == ["misconfiguration"]
    assert ef.stored_kind(provider, "code_flaw", "CVE-2026-0001") == "code_flaw"


def test_only_the_cloud_configuration_findings_change_kind() -> None:
    changed = {
        (s.provider, path)
        for path, sources in PATH_SOURCES.items()
        for s in sources
        if path in ef.PATH_KINDS and ef.stored_kind(s.provider, path) != ef.PATH_KINDS[path]
    }
    assert changed == {("wiz", "code_flaw"), ("prisma_cloud", "code_flaw")}
    assert correction.corrections() == [
        ("prisma_cloud", "code_flaw", "code_flaw", "misconfiguration"),
        ("wiz", "code_flaw", "code_flaw", "misconfiguration"),
    ]
    assert all(s.finding_kind != "secret" for p in declared_sources().values() for s in p.sources)


@pytest.mark.parametrize("provider", ["entra", "okta"])
def test_a_risky_account_keeps_only_a_fingerprint_and_stays_home(provider: str) -> None:
    fields = {"external_id": "user-1", "ref": "user-1", "label": "A user at risk", "evidence": {}}
    row = ef.from_signal_fields(fields, asset_key="user@acme.io", trigger_path="credential_leak", provider=provider)
    assert row is not None and row.kind == "secret" and row.secret_fingerprint
    assert "secret" not in crq.finding_filter({"finding_kinds": ["secret", "code_flaw"]}).kinds


def _where(kinds: list[str]) -> str:
    clauses = ef.filter_clauses(uuid.uuid4(), crq.finding_filter({"finding_kinds": kinds}))
    dialect = postgresql.dialect()  # type: ignore[no-untyped-call]
    return " AND ".join(str(c.compile(dialect=dialect, compile_kwargs={"literal_binds": True})) for c in clauses)


def test_a_destination_on_code_flaws_keeps_the_configuration_findings() -> None:
    kept = "exposure_findings.kind = 'misconfiguration' AND exposure_findings.trigger_path = 'code_flaw'"
    assert kept in _where(["code_flaw"])
    assert kept not in _where(["code_flaw", "misconfiguration"])
    assert kept not in _where(["vulnerability"])
