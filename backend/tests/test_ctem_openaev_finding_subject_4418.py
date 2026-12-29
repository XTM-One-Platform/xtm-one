# SPDX-License-Identifier: Apache-2.0

"""#4418: an OpenAEV finding signal takes its asset as subject, never the finding id."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.openaev import signal_resync as openaev_resync
from app.services.ctem.assets import primary_assets as primary
from app.services.ctem.assets.finding_reference import finding_ref_id
from app.services.ctem.reporting import cases_view as view
from app.services.ctem.scoping import fix_resolution
from app.services.ctem.signals import signal_listeners as listeners


def _fields(raw: dict[str, Any]) -> dict[str, Any]:
    payload = openaev_resync.finding_delivery(raw, "https://aev.example/")
    assert payload is not None
    found = listeners.match("openaev", "finding_created", payload)
    assert found is not None
    return found[1]


def _signal(fields: dict[str, Any], **extra: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "trigger_path": "new_exposure",
        "subject_kind": "asset",
        "subject_ref": fields["ref"],
        "subject_label": fields.get("label"),
        "evidence": fields["evidence"],
        "decision": {},
    }
    return SimpleNamespace(**(values | extra))


@pytest.mark.parametrize(
    ("finding_type", "value"),
    [
        ("cve", "CVE-2026-1234"),
        ("ipv4", "198.51.100.9"),
        ("text", "chat.example.com | A: 203.0.113.7"),
        ("text", "TLS 1.0 enabled"),
    ],
)
def test_a_finding_on_an_asset_has_that_asset_as_subject(finding_type: str, value: str) -> None:
    fields = _fields(
        {
            "finding_id": "f-1",
            "finding_type": finding_type,
            "finding_value": value,
            "finding_name": "discovered_hosts" if finding_type == "text" else "",
            "finding_assets": [{"asset_id": "a-1", "asset_name": "mac-endpoint-1"}],
        }
    )
    assert fields["external_id"] == "f-1"
    assert fields["ref"] == "mac-endpoint-1"
    assert not fields["ref"].startswith("openaev finding")
    # The finding link stays on the signal's evidence: the finding's page (#4566).
    assert fields["evidence"]["platform_url"] == "https://aev.example/admin/findings/f-1"
    fix = fix_resolution.fix_of(_signal(fields))
    assert fix.key == "close_exposure:asset/mac-endpoint-1"
    assert view.signal_detail(
        _signal(fields, first_seen_at=None, source_provider="openaev", source_external_id="f-1", lens="outside")
    )["assets"] == ["mac-endpoint-1"]


def test_a_finding_without_location_takes_the_host_its_value_names() -> None:
    fields = _fields({"finding_id": "f-2", "finding_type": "ipv4", "finding_value": "198.51.100.9"})
    assert fields["ref"] == "198.51.100.9"


def test_a_finding_naming_no_asset_keys_on_the_finding_and_is_no_asset_row() -> None:
    fields = _fields({"finding_id": "f-3", "finding_type": "cve", "finding_value": "CVE-2026-1234"})
    assert fields["ref"] == "openaev finding f-3"
    assert finding_ref_id(fields["ref"]) == "f-3"
    assert fix_resolution.fix_of(_signal(fields)).key == "close_exposure:finding/f-3"
    detail = view.signal_detail(
        _signal(fields, first_seen_at=None, source_provider="openaev", source_external_id="f-3", lens="outside")
    )
    assert detail["assets"] == []


def test_a_real_subject_is_never_read_as_a_finding_id() -> None:
    assert finding_ref_id("portal.example.com") is None
    assert finding_ref_id("openaev asset a-1") is None
    assert finding_ref_id("") is None


def test_an_older_decision_matching_the_finding_id_lists_no_pseudo_asset() -> None:
    """Retest of #4418: a decision stored before the fix matched ``openaev finding <id>`` as an asset."""
    decision = {"reconcile": {"assets": ["openaev finding 78bc7186", "mac-endpoint-1"]}}
    assert primary.decision_assets(decision) == ["mac-endpoint-1"]
