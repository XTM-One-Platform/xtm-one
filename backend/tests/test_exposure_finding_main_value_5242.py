# SPDX-License-Identifier: Apache-2.0

"""#5242: a finding is keyed and shown by its own value, never by the asset it is on.

An OpenAEV finding (a port, a service) carries no CVE, check or rule: its key fell back to the
signal's subject, the asset, so two ports of one host folded into one row and every findings list
showed the host name as the finding. The key is now the source's own finding id and every list reads
:func:`exposure_findings.main_value`; a migration re-keys the rows already folded.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from app.integrations.providers.openaev import deliveries as openaev
from app.services import exposure_distribution_opencrq as opencrq
from app.services import exposure_findings as ef
from app.services.ctem.signals import signal_listeners as listeners

HOST = "accenturestaging.example.org"


def _openaev(resource_id: str, value: str) -> dict[str, Any]:
    return {
        "_openaev_event": {
            "resource_type": "finding",
            "resource_id": resource_id,
            "event_type": "create",
            "finding_type": "portscan",
            "finding_value": value,
            "finding_asset_names": [HOST],
            "message": f"PORTSCAN {value} on {HOST}",
        }
    }


def _row(payload: dict[str, Any]) -> ef.FindingRow:
    row = next(r for r in listeners.LISTENERS if r.provider == "openaev")
    listener: Any = SimpleNamespace(object_types=(), trigger_path=row.trigger_path)
    fields = openaev.signal(listener, payload)
    assert fields is not None
    out = ef.from_signal_fields(fields, asset_key=HOST, trigger_path="new_exposure")
    assert out is not None
    return out


def test_two_ports_of_one_host_are_two_findings_never_one_keyed_on_the_host() -> None:
    first = _row(_openaev("f-1", "135.148.64.35:443 (http)"))
    second = _row(_openaev("f-2", "135.148.64.35:22 (ssh)"))
    assert first.asset_key == second.asset_key == HOST
    assert first.finding_key == "id:f-1"
    assert second.finding_key == "id:f-2"
    assert first.finding_key != HOST


def test_a_key_that_falls_back_to_the_asset_takes_the_source_id() -> None:
    fields = {"external_id": "x-9", "ref": HOST, "label": "Something on it", "evidence": {}}
    row = ef.from_signal_fields(fields, asset_key=HOST, trigger_path="new_exposure")
    assert row is not None and row.finding_key == "id:x-9"


def test_a_cve_check_and_rule_keep_their_keys() -> None:
    assert ef.finding_key({"cve_id": "CVE-2024-1234", "source_finding_id": "f"}) == "CVE-2024-1234"
    assert ef.finding_key({"check_id": "plugin-9", "source_finding_id": "f"}) == "check:plugin-9"
    assert ef.finding_key({"source_finding_id": "f-3", "rule": "r"}) == "id:f-3"


def _dict(**kw: Any) -> dict[str, Any]:
    base = {"asset_key": HOST, "finding_key": "", "kind": "exposure", "title": "", "identity_keys": []}
    return base | kw


def test_the_main_value_of_each_kind_is_the_finding_not_the_asset() -> None:
    port = _dict(finding_key="id:f-1", title=f"PORTSCAN 135.148.64.35:443 (http) on {HOST}")
    assert ef.main_value(port) == "135.148.64.35:443 (http)"
    vuln = _dict(kind="vulnerability", finding_key="CVE-2023-0286", installed_version="openssl 1.0", title="x")
    assert ef.main_value(vuln) == "CVE-2023-0286 openssl 1.0"
    misconf = _dict(kind="misconfiguration", finding_key="check:tls-weak", title="")
    assert ef.main_value(misconf) == "tls-weak"
    secret = _dict(kind="secret", finding_key="code:aws-key", title="AWS access key", secret_fingerprint="abcdef1234")
    assert ef.main_value(secret) == "AWS access key (abcdef12)"
    gap = _dict(kind="misconfiguration", finding_key="check:r", title=f"Detection rule Mimikatz missed on {HOST}")
    assert ef.main_value(gap) == "Detection rule Mimikatz missed"


def test_an_older_row_keyed_on_its_asset_shows_its_title_value() -> None:
    old = _dict(finding_key=HOST, title=f"PORTSCAN 10.0.0.1:80 (http) on {HOST}")
    assert ef.main_value(old) == "10.0.0.1:80 (http)"


def test_the_listed_row_carries_its_main_value() -> None:
    row = SimpleNamespace(
        id="1",
        source_provider="openaev",
        source_kind="listener",
        integration_id="",
        asset_key=HOST,
        finding_key="id:f-1",
        kind="exposure",
        severity=None,
        cvss=None,
        epss=None,
        kev=None,
        fix_available=None,
        installed_version=None,
        fixed_version=None,
        software_vendor=None,
        software_product=None,
        software_ecosystem=None,
        software_purl=None,
        cwes=None,
        state="open",
        title=f"PORTSCAN 1.2.3.4:443 (http) on {HOST}",
        source_link=None,
        external_id="f-1",
        secret_fingerprint=None,
        identity_keys=[HOST],
        asset_quality="weak",
        trigger_path="new_exposure",
        first_seen_at=None,
        last_seen_at=None,
        fixed_at=None,
        last_used_at=None,
    )
    assert ef.to_dict(row)["main_value"] == "1.2.3.4:443 (http)"


def test_the_opencrq_weakness_names_the_value_not_the_source_id() -> None:
    finding = _dict(source_provider="openaev", finding_key="id:f-1", title=f"PORTSCAN 1.2.3.4:443 (http) on {HOST}")
    assert opencrq.weakness_of(finding) == "openaev: 1.2.3.4:443 (http)"


_MIGRATION = Path(__file__).resolve().parents[1] / "alembic/versions/f5242fkey01_rekey_findings_folded_on_asset.py"


def test_the_migration_rekeys_only_rows_keyed_on_their_asset_with_an_external_id() -> None:
    spec = importlib.util.spec_from_file_location("f5242fkey01", _MIGRATION)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    sql = str(module.REKEY)
    assert "lower(c.finding_key) = lower(c.asset_key)" in sql
    assert "c.external_id <> ''" in sql
    assert "NOT EXISTS" in sql
    assert module.SOURCE_ID_PREFIX == ef.SOURCE_ID_PREFIX
    assert module.down_revision == "p5187orgprof01"
    backfill = str(module.BACKFILL)
    assert "SET main_value" in backfill and "' on ' || asset_key" in backfill
    # Rule 4 of dev-docs/reference/migrations-safety.md: bounded batches, never one full-table UPDATE.
    assert "LIMIT :batch" in sql and "LIMIT :batch" in backfill
    assert "WHERE main_value IS NULL" in backfill
    assert module.BATCH <= 10000


# ── #5245: the caption, the stored value and the sort of the Finding column ──


def test_the_caption_drops_the_asset_the_title_ends_on() -> None:
    vuln = _dict(kind="vulnerability", finding_key="CVE-2024-6387", title=f"OpenSSH regreSSHion on {HOST}")
    assert ef.bare_title(vuln) == "OpenSSH regreSSHion"
    assert ef.bare_title(_dict(title="Weak TLS")) == "Weak TLS"


def test_a_secret_without_a_title_has_no_server_word() -> None:
    assert ef.main_value(_dict(kind="secret", finding_key="code:k", secret_fingerprint="abcdef1234")) == "abcdef12"
    assert "Secret" not in ef.main_value(_dict(kind="secret", finding_key="code:k"))


def test_a_written_row_stores_its_main_value() -> None:
    row = _row(_openaev("f-1", "135.148.64.35:443 (http)"))
    assert row.values()["main_value"] == "135.148.64.35:443 (http)"


def test_the_finding_column_sorts_on_the_shown_value_on_both_tables() -> None:
    from app.services import exposure_finding_assets as links

    for column in (links._sort_column("finding"), ef._source_order("finding", "asc")[0]):
        sql = str(column.compile(compile_kwargs={"literal_binds": True}))
        assert "exposure_findings.main_value" in sql
        assert sql.index("main_value") < sql.index("finding_key")
