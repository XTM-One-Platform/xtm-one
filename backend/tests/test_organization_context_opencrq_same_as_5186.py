# SPDX-License-Identifier: Apache-2.0

"""#5186: the OpenCRQ inventory push names the connector records behind each asset, so nothing OpenCRQ holds is duplicated."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from app.services import organization_context_opencrq_outbound as crq

KIBANA_AEV: dict[str, Any] = {
    "name": "kibana.acme.io",
    "category": "web_application",
    "source": "openaev",
    "external_id": "aev-web-1",
}
REPO_AEV: dict[str, Any] = {
    "name": "Acme/platform: CI",
    "category": "source_code",
    "source": "openaev",
    "external_id": "aev-repo-1",
}
LAPTOP_AEV: dict[str, Any] = {
    "name": "Some-MacBook-Air",
    "category": "host",
    "source": "openaev",
    "external_id": "aev-host-1",
}
LAPTOP_INTUNE: dict[str, Any] = {
    "name": "Some-MacBook-Air",
    "category": "host",
    "source": "intune",
    "external_id": "int-7",
}
HAND: dict[str, Any] = {"name": "Payroll", "category": "web_application", "source": "manual", "external_id": ""}
FROM_CRQ: dict[str, Any] = {"name": "erp", "source": "opencrq", "external_id": "sa-9"}


def test_push_body_names_every_connector_record_and_never_opencrq_nor_a_hand_row() -> None:
    body = crq.push_body("a1", [LAPTOP_AEV, LAPTOP_INTUNE, FROM_CRQ, HAND])
    assert body is not None
    assert body["sameAs"] == [
        {"source": "openaev", "sourceAssetId": "aev-host-1"},
        {"source": "intune", "sourceAssetId": "int-7"},
    ]
    assert "sameAs" not in (crq.push_body("a2", [HAND]) or {})


def test_the_opencrq_asset_holding_the_openaev_record_is_linked_even_without_a_strong_key() -> None:
    existing = [
        {"id": "sa-web", "name": "kibana.acme.io", "sources": [{"source": "openaev", "sourceAssetId": "aev-web-1"}]},
        {
            "id": "sa-repo",
            "name": "Acme/platform: CI",
            "sources": [{"source": "openaev", "sourceAssetId": "aev-repo-1"}],
        },
        # XTM One's own observation names no source: never a key.
        {"id": "sa-pushed", "name": "kibana.acme.io", "sources": [{"source": None, "sourceAssetId": "xtm_one:a1"}]},
    ]
    plan = crq.plan_opencrq_assets_outbound(
        {"a1": [KIBANA_AEV], "a2": [REPO_AEV]}, {}, crq.opencrq_identity_index(existing)
    )
    assert sorted(plan.linked) == [("a1", "sa-web"), ("a2", "sa-repo")]
    assert not plan.create


def test_a_record_two_opencrq_assets_hold_links_neither() -> None:
    existing = [
        {"id": "sa-1", "sources": [{"source": "openaev", "sourceAssetId": "aev-web-1"}]},
        {"id": "sa-2", "sources": [{"source": "openaev", "sourceAssetId": "aev-web-1"}]},
    ]
    plan = crq.plan_opencrq_assets_outbound({"a1": [KIBANA_AEV]}, {}, crq.opencrq_identity_index(existing))
    assert not plan.linked and [n for n, _ in plan.create] == ["kibana.acme.io"]


def test_an_opencrq_without_same_as_is_refused() -> None:
    def manifest(inner: dict[str, Any]) -> Any:
        schema = {
            "type": "object",
            "properties": {"assets": {"type": "array", "items": {"type": "object", "properties": inner}}},
        }
        return SimpleNamespace(procedures={crq.PUSH_PROCEDURE: {"input": schema}})

    assert crq.accepts_same_as(manifest({"sourceAssetId": {}, "sameAs": {}}))
    assert not crq.accepts_same_as(manifest({"sourceAssetId": {}}))
    assert not crq.accepts_same_as(SimpleNamespace(procedures={}))
    assert "sameAs" in crq.NEEDS_OPENCRQ
